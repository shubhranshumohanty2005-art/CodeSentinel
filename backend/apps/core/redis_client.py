# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Shared Redis connection pool singleton and lightweight cache/lock helpers.

Gracefully degrades (fail-open cache miss with a short cooldown) when Redis is
unreachable or Upstash hits its free-tier command limit, so the app never
returns HTTP 500 or stalls on cache loss.
"""
import json
import logging
import os
import socket
import threading
import time
import uuid
from django.conf import settings
from apps.core.timing import timed

logger = logging.getLogger(__name__)


def _record_commands(count=1):
    """Best-effort daily Redis command counter (fail-open, non-recursive)."""
    try:
        from apps.core.usage import record_redis_commands
        record_redis_commands(count)
    except Exception:
        pass

_lock = threading.Lock()
_redis_pool = None
_redis_client = None
_redis_down_until = 0.0
_FAIL_OPEN_COOLDOWN_SEC = int(os.getenv('REDIS_FAIL_OPEN_COOLDOWN', '15'))
_REDIS_CONNECT_TIMEOUT_SECONDS = 3
_REDIS_SOCKET_TIMEOUT_SECONDS = 3
_REDIS_GET_RETRIES = 2


def _build_keepalive_options() -> dict[int, int]:
    """Return cross-platform TCP keepalive socket options supported on this OS."""
    options: dict[int, int] = {}
    if hasattr(socket, 'TCP_KEEPIDLE'):
        options[socket.TCP_KEEPIDLE] = 60
    if hasattr(socket, 'TCP_KEEPINTVL'):
        options[socket.TCP_KEEPINTVL] = 10
    if hasattr(socket, 'TCP_KEEPCNT'):
        options[socket.TCP_KEEPCNT] = 3
    return options


def _disconnect_pool_safely(pool) -> None:
    """Best-effort disconnect of a stale Redis ConnectionPool to avoid leaking sockets."""
    if pool is None:
        return
    try:
        pool.disconnect()
    except Exception as exc:
        logger.debug('Error disconnecting stale Redis pool: %s', type(exc).__name__)


def _trip_fail_open(exc):
    """Enter a short fail-open cooldown on Redis connection/quota errors."""
    global _redis_pool, _redis_client, _redis_down_until
    with _lock:
        old_pool = _redis_pool
        _redis_client = None
        _redis_pool = None
        _redis_down_until = time.time() + _FAIL_OPEN_COOLDOWN_SEC
    _disconnect_pool_safely(old_pool)
    logger.warning(f"Redis fail-open triggered for {_FAIL_OPEN_COOLDOWN_SEC}s: {exc}")


def get_redis():
    """Return a module-level Redis client backed by a shared ConnectionPool.

    Retries once with short backoff on connection failure, performs a health-check
    ping on the cached client before returning it (detects idle-connection resets
    after a Render cold start), and reconnects when the connection is dead.
    """
    global _redis_pool, _redis_client, _redis_down_until
    if _redis_client is not None:
        # Health-check-on-borrow: verify the cached connection is still alive.
        try:
            _redis_client.ping()
            return _redis_client
        except Exception:
            # Stale connection — reset and reconnect below.
            with _lock:
                _redis_client = None
                _redis_pool = None
    if time.time() < _redis_down_until:
        return None

    last_exc: Exception | None = None
    for attempt in range(_REDIS_GET_RETRIES):
        with _lock:
            if _redis_client is not None:
                try:
                    _redis_client.ping()
                    return _redis_client
                except Exception:
                    _redis_client = None
                    _redis_pool = None
            if time.time() < _redis_down_until:
                return None
        try:
            import redis
            pool_kwargs = {
                'decode_responses': True,
                'max_connections': int(os.getenv('REDIS_MAX_CONNECTIONS', '32')),
                'socket_connect_timeout': _REDIS_CONNECT_TIMEOUT_SECONDS,
                'socket_timeout': _REDIS_SOCKET_TIMEOUT_SECONDS,
                'socket_keepalive': True,
                'retry_on_timeout': True,
                'health_check_interval': 30,
            }
            keepalive_options = _build_keepalive_options()
            if keepalive_options:
                pool_kwargs['socket_keepalive_options'] = keepalive_options
            redis_url = (settings.REDIS_URL or '').strip()
            if redis_url.startswith('rediss://'):
                try:
                    import certifi
                    pool_kwargs['ssl_ca_certs'] = certifi.where()
                    pool_kwargs['ssl_cert_reqs'] = 'required'
                except ImportError:
                    pool_kwargs['ssl_cert_reqs'] = 'required'

            _redis_pool = redis.ConnectionPool.from_url(redis_url, **pool_kwargs)
            client = redis.Redis(connection_pool=_redis_pool)
            client.ping()
            _redis_client = client
            return _redis_client
        except Exception as e:
            last_exc = e
            if attempt < _REDIS_GET_RETRIES - 1:
                time.sleep(0.5 * (attempt + 1))
    _redis_down_until = time.time() + _FAIL_OPEN_COOLDOWN_SEC
    logger.warning(f"Redis unavailable (falling back to no-cache): {last_exc}")
    return None


def reset_redis_client():
    """Reset cached Redis singletons and fail-open cooldown (used in tests or reconnects)."""
    global _redis_pool, _redis_client, _redis_down_until
    with _lock:
        old_pool = _redis_pool
        _redis_client = None
        _redis_pool = None
        _redis_down_until = 0.0
    _disconnect_pool_safely(old_pool)


def _reset_after_fork():
    """Drop inherited locks, sockets, and pools inside forked Gunicorn workers."""
    global _lock, _redis_pool, _redis_client, _redis_down_until
    _lock = threading.Lock()
    _redis_pool = None
    _redis_client = None
    _redis_down_until = 0.0


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_after_fork)


def cache_get_json(key):
    """Fetch and JSON-decode a value from Redis, returning None on miss/error/quota."""
    client = get_redis()
    if not client:
        return None
    try:
        with timed('redis_get'):
            raw = client.get(key)
        _record_commands(1)
        return json.loads(raw) if raw is not None else None
    except Exception as e:
        _trip_fail_open(e)
        return None


def cache_mget_json(keys):
    """Batch-fetch and JSON-decode multiple keys in a single Redis round-trip."""
    if not keys:
        return {}
    client = get_redis()
    if not client:
        return {}
    try:
        with timed('redis_mget'):
            raw_values = client.mget(keys)
        _record_commands(1)
        return {
            k: json.loads(v)
            for k, v in zip(keys, raw_values, strict=False)
            if v is not None
        }
    except Exception as e:
        _trip_fail_open(e)
        return {}


def cache_set_json(key, value, ttl_seconds):
    """JSON-encode and store a value in Redis with TTL."""
    client = get_redis()
    if not client:
        return False
    try:
        payload = json.dumps(value)
        with timed('redis_set'):
            client.setex(key, int(ttl_seconds), payload)
        _record_commands(1)
        return True
    except Exception as e:
        _trip_fail_open(e)
        return False


def cache_delete(key):
    """Delete a key from Redis."""
    client = get_redis()
    if not client:
        return False
    try:
        client.delete(key)
        _record_commands(1)
        return True
    except Exception as e:
        _trip_fail_open(e)
        return False


def cache_delete_many(keys):
    """Delete multiple keys via one Redis pipeline round-trip."""
    if not keys:
        return False
    client = get_redis()
    if not client:
        return False
    try:
        pipe = client.pipeline()
        for k in keys:
            pipe.delete(k)
        pipe.execute()
        _record_commands(len(keys))
        return True
    except Exception as e:
        _trip_fail_open(e)
        return False


def acquire_lock(lock_key, ttl_seconds=30):
    """Acquire a short-lived distributed lock in Redis; returns token or fail-open fallback."""
    client = get_redis()
    if not client:
        return 'local-fallback'
    token = uuid.uuid4().hex
    try:
        acquired = client.set(lock_key, token, nx=True, ex=int(ttl_seconds))
        _record_commands(1)
        return token if acquired else None
    except Exception as e:
        _trip_fail_open(e)
        return 'local-fallback'


def release_lock(lock_key, token):
    """Release a distributed lock only if we still own the token."""
    if not token or token == 'local-fallback':
        return
    client = get_redis()
    if not client:
        return
    try:
        current = client.get(lock_key)
        if current == token:
            client.delete(lock_key)
            _record_commands(2)
        else:
            _record_commands(1)
    except Exception as e:
        _trip_fail_open(e)
