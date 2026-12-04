"""
Shared Redis connection pool singleton and lightweight cache/lock helpers.

Gracefully degrades (returns None / False) if Redis is unreachable or the
`redis` package is not installed, so the application never crashes on cache loss.
"""
import json
import logging
import os
import threading
import uuid
from django.conf import settings
from apps.core.timing import timed

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_redis_pool = None
_redis_client = None


def get_redis():
    """Return a module-level Redis client backed by a shared ConnectionPool."""
    global _redis_pool, _redis_client
    if _redis_client is not None:
        return _redis_client

    with _lock:
        if _redis_client is not None:
            return _redis_client
        try:
            import redis
            pool_kwargs = {
                'decode_responses': True,
                'max_connections': int(os.getenv('REDIS_MAX_CONNECTIONS', '32')),
                'socket_connect_timeout': 2,
                'socket_timeout': 3,
                'retry_on_timeout': True,
                'health_check_interval': 30,
            }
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
            logger.warning(f"Redis unavailable (falling back to no-cache): {e}")
            return None


def reset_redis_client():
    """Reset cached Redis singletons (useful in tests or reconnects)."""
    global _redis_pool, _redis_client
    with _lock:
        _redis_client = None
        _redis_pool = None


def cache_get_json(key):
    """Fetch and JSON-decode a value from Redis, returning None on miss/error."""
    client = get_redis()
    if not client:
        return None
    try:
        with timed('redis_get'):
            raw = client.get(key)
        return json.loads(raw) if raw is not None else None
    except Exception as e:
        logger.debug(f"Redis GET failed for {key}: {e}")
        return None


def cache_set_json(key, value, ttl_seconds):
    """JSON-encode and store a value in Redis with TTL."""
    client = get_redis()
    if not client:
        return False
    try:
        payload = json.dumps(value)
        with timed('redis_set'):
            client.setex(key, int(ttl_seconds), payload)
        return True
    except Exception as e:
        logger.debug(f"Redis SETEX failed for {key}: {e}")
        return False


def cache_delete(key):
    """Delete a key from Redis."""
    client = get_redis()
    if not client:
        return False
    try:
        client.delete(key)
        return True
    except Exception:
        return False


def acquire_lock(lock_key, ttl_seconds=30):
    """Acquire a short-lived distributed lock in Redis; returns token or None."""
    client = get_redis()
    if not client:
        return 'local-fallback'
    token = uuid.uuid4().hex
    try:
        acquired = client.set(lock_key, token, nx=True, ex=int(ttl_seconds))
        return token if acquired else None
    except Exception:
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
    except Exception:
        pass
