# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Shared sliding-window rate-limiting core for CodeSentinel.

Supports:
1. Upstash Redis REST API (/pipeline over HTTPS with strict TLS verification & 2.0s timeout)
   when both UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN are configured.
2. Existing Redis TCP connection pool (apps.core.redis_client.get_redis()) using an atomic
   sorted-set sliding-window pipeline (ZREMRANGEBYSCORE + ZADD + ZCARD + PEXPIRE).

Failure policy:
- PUBLIC, GLOBAL, WEBHOOK: fail-open with logger.warning if the store is unreachable.
- AUTH, EXPENSIVE: fail-closed with logger.error returning HTTP 503 if the store is unreachable.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import math
import os
import re
import threading
import time
from urllib.parse import urlparse
import uuid

from django.conf import settings
from django.http import JsonResponse
import requests

from apps.core.throttling import get_client_ip as _trusted_get_client_ip

logger = logging.getLogger(__name__)

_UPSTASH_TIMEOUT_SECONDS = 2.0
_UPSTASH_MAX_RETRIES = 2
_UPSTASH_RETRY_BACKOFF_SECONDS = 0.5
_REDIS_CONNECT_TIMEOUT_SECONDS = 3
_REDIS_SOCKET_TIMEOUT_SECONDS = 3
_SAFE_KEY_PART_RE = re.compile(r'[^a-zA-Z0-9_.:-]+')

_local_lock = threading.Lock()
_local_state: dict[str, list[float]] = {}

# Degraded mode: in-process per-user request timestamps when Redis is unreachable.
# Keyed by hashed UID; each entry is a list of request timestamps (monotonic clock).
_degraded_lock = threading.Lock()
_degraded_state: dict[str, list[float]] = {}
_degraded_mode_active = False
_degraded_mode_counter = 0
_degraded_last_at = 0.0
_DEGRADED_ACTIVE_TTL_SECONDS = 300

# Strict per-worker degraded limit for authenticated EXPENSIVE users:
# 1 request per 60 seconds per user, split across Gunicorn workers.
_DEGRADED_PER_USER_PER_MIN = 1
_DEGRADED_WINDOW_SECONDS = 60

# Sanitized ring buffer of the last Redis store failures (per worker, max 5).
# Only whitelisted labels are stored so URLs, tokens, passwords or keys can never leak.
_STORE_ERROR_MAX = 5
_store_error_lock = threading.Lock()
_store_errors: list[dict[str, str]] = []

# Ordered (needle, label) pairs. The label is a fixed token; the raw message is never kept.
_STORE_ERROR_PATTERNS: tuple[tuple[str, str], ...] = (
    ('oom command not allowed', 'OOM'),
    ('maxmemory', 'OOM'),
    ('max daily request limit exceeded', 'max_daily_request_limit_exceeded'),
    ('max requests limit exceeded', 'max_requests_limit_exceeded'),
    ('max request size exceeded', 'max_request_size_exceeded'),
    ('noauth', 'NOAUTH'),
    ('wrongpass', 'WRONGPASS'),
    ('invalid username-password pair', 'WRONGPASS'),
    ('readonly', 'READONLY'),
    ('wrongtype', 'WRONGTYPE'),
    ('noperm', 'NOPERM'),
    ('connection reset', 'connection_reset'),
    ('connection refused', 'connection_refused'),
    ('getaddrinfo', 'dns_failure'),
    ('name or service not known', 'dns_failure'),
    ('certificate', 'tls_error'),
    ('ssl', 'tls_error'),
    ('tls', 'tls_error'),
    ('timed out', 'timeout'),
    ('timeout', 'timeout'),
)


def _classify_store_error(exc: Exception) -> str:
    """Map an exception message to a fixed label; never returns raw text."""
    message = str(exc).lower()
    for needle, label in _STORE_ERROR_PATTERNS:
        if needle in message:
            return label
    return 'other'


def _record_store_error(exc: Exception, *, path: str, command: str) -> None:
    """
    Record a sanitized Redis failure (class name, labeled error, path, command, timestamp).

    `path` is 'rest' or 'redis_url'; `command` is a fixed label supplied by the caller.
    Keeps only the last 5 entries per worker and emits `rate_limit_store_error`.
    """
    entry = {
        'exception': type(exc).__name__,
        'error': _classify_store_error(exc),
        'path': str(path),
        'command': str(command),
        'timestamp': datetime.now(timezone.utc).isoformat(),
    }
    with _store_error_lock:
        _store_errors.append(entry)
        if len(_store_errors) > _STORE_ERROR_MAX:
            del _store_errors[: len(_store_errors) - _STORE_ERROR_MAX]
    logger.warning(
        'Rate limit store error (%s path=%s command=%s): %s',
        entry['exception'],
        entry['path'],
        entry['command'],
        entry['error'],
        extra={
            'event': 'rate_limit_store_error',
            'exception_type': entry['exception'],
            'store_error': entry['error'],
            'store_path': entry['path'],
            'store_command': entry['command'],
            'ts': entry['timestamp'],
        },
    )


def get_recent_store_errors() -> list[dict[str, str]]:
    """Return a copy of the sanitized recent store failures for /api/status."""
    with _store_error_lock:
        return [dict(item) for item in _store_errors]


def reset_store_errors() -> None:
    """Clear the sanitized store-error ring buffer (for tests)."""
    with _store_error_lock:
        _store_errors.clear()

_TIER_ENV_SPECS: dict[str, tuple[str, int, int, bool, bool]] = {
    # tier: (env_var, default_limit, window_seconds, fail_closed, uses_daily_user_cap)
    'GLOBAL': ('RL_GLOBAL_PER_MIN', 100, 60, False, False),
    'AUTH': ('RL_AUTH_PER_MIN', 5, 60, True, False),
    'EXPENSIVE': ('RL_EXPENSIVE_PER_MIN', 8, 60, True, True),
    'PUBLIC': ('RL_PUBLIC_PER_MIN', 60, 60, False, False),
    'WEBHOOK': ('RL_WEBHOOK_PER_MIN', 30, 60, False, False),
}


@dataclass(frozen=True)
class TierConfig:
    """Configuration for a single rate-limit tier."""

    name: str
    limit: int
    window_seconds: int
    fail_closed: bool
    daily_user_limit: int | None = None


@dataclass(frozen=True)
class RateLimitResult:
    """Outcome of a single sliding-window rate-limit check."""

    allowed: bool
    limit: int
    remaining: int
    reset: int
    retry_after: int
    tier: str
    backend: str
    error_response: JsonResponse | None = None
    integrity_refresh_token: str | None = None


def _get_env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
        return value if value > 0 else default
    except (TypeError, ValueError):
        logger.warning('Invalid integer env %s; using default %d', name, default)
        return default


def _build_tier_config(tier_name: str) -> TierConfig:
    env_var, default_limit, window_seconds, fail_closed, uses_daily = _TIER_ENV_SPECS[tier_name]
    limit = _get_env_int(env_var, default_limit)
    daily_user_limit = _get_env_int('RL_EXPENSIVE_DAILY_PER_USER', 100) if uses_daily else None
    return TierConfig(
        name=tier_name,
        limit=limit,
        window_seconds=window_seconds,
        fail_closed=fail_closed,
        daily_user_limit=daily_user_limit,
    )


LIMITER_CONFIGS: dict[str, TierConfig] = {
    name: _build_tier_config(name) for name in _TIER_ENV_SPECS
}


def get_tier_config(tier: str) -> TierConfig:
    """Return the active TierConfig for a tier, honoring live environment overrides."""
    normalized = (tier or '').strip().upper()
    if normalized not in _TIER_ENV_SPECS:
        raise ValueError(f'Unknown rate-limit tier: {tier!r}')
    return _build_tier_config(normalized)


def get_client_ip(request) -> str:
    """Resolve the trusted client IP via apps.core.throttling.get_client_ip."""
    return _trusted_get_client_ip(request)


getClientIp = get_client_ip


def _hash_component(value: str) -> str:
    """Return a fixed-length SHA-256 hex digest so raw secrets/PII never enter keys or logs."""
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]


def _sanitize_key_prefix(key_prefix: str) -> str:
    cleaned = _SAFE_KEY_PART_RE.sub('_', (key_prefix or '').strip()).strip('_')
    return cleaned[:64] or 'default'


def _build_rate_limit_key(
    tier: str,
    key_prefix: str,
    client_ip: str,
    *,
    extra_key: str | None = None,
    user_id: str | None = None,
) -> str:
    prefix = _sanitize_key_prefix(key_prefix)
    parts = ['rl', tier.lower(), prefix]

    if tier == 'AUTH':
        parts.append(client_ip)
        if extra_key:
            parts.append(_hash_component(str(extra_key)))
    elif tier == 'EXPENSIVE':
        if user_id:
            parts.append(f'u:{_hash_component(str(user_id))}')
        else:
            parts.append(f'ip:{client_ip}')
        if extra_key:
            parts.append(_hash_component(str(extra_key)))
    else:
        parts.append(client_ip)
        if extra_key:
            parts.append(_hash_component(str(extra_key)))

    return ':'.join(parts)


def _validate_upstash_url(raw_url: str) -> str:
    """Strictly allow only https:// Upstash REST base URLs without embedded credentials."""
    cleaned = (raw_url or '').strip().rstrip('/')
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != 'https' or not parsed.hostname:
        raise ValueError('UPSTASH_REDIS_REST_URL must be a valid https:// URL')
    if parsed.username or parsed.password:
        raise ValueError('UPSTASH_REDIS_REST_URL must not contain embedded credentials')
    if parsed.query or parsed.fragment:
        raise ValueError('UPSTASH_REDIS_REST_URL must not contain query or fragment components')
    return cleaned


def _get_upstash_credentials() -> tuple[str, str] | None:
    url = (os.getenv('UPSTASH_REDIS_REST_URL') or '').strip()
    token = (os.getenv('UPSTASH_REDIS_REST_TOKEN') or '').strip()
    if url and token:
        return url, token
    return None


def _sliding_window_upstash_rest(
    base_url: str,
    token: str,
    key: str,
    window_seconds: int,
    now: float,
) -> int:
    validated_url = _validate_upstash_url(base_url)
    endpoint = f'{validated_url}/pipeline'
    now_ms = int(now * 1000)
    window_start_ms = now_ms - (window_seconds * 1000)
    ttl_ms = (window_seconds + 1) * 1000
    member = f'{now_ms}:{uuid.uuid4().hex[:12]}'

    commands = [
        ['ZREMRANGEBYSCORE', key, '-inf', str(window_start_ms)],
        ['ZADD', key, str(now_ms), member],
        ['ZCARD', key],
        ['PEXPIRE', key, str(ttl_ms)],
    ]

    resp = requests.post(
        endpoint,
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
        },
        json=commands,
        timeout=_UPSTASH_TIMEOUT_SECONDS,
        verify=True,
        allow_redirects=False,
    )
    if resp.status_code != 200:
        raise RuntimeError(f'Upstash REST pipeline returned HTTP {resp.status_code}')

    payload = resp.json()
    if not isinstance(payload, list) or len(payload) < 3:
        raise RuntimeError('Unexpected Upstash REST pipeline response shape')
    for entry in payload:
        if isinstance(entry, dict) and entry.get('error'):
            raise RuntimeError('Upstash REST pipeline command error')

    zcard_entry = payload[2]
    count_val = zcard_entry.get('result') if isinstance(zcard_entry, dict) else zcard_entry
    return int(count_val)


def _sliding_window_redis(key: str, window_seconds: int, now: float) -> int:
    from apps.core.redis_client import get_redis

    client = get_redis()
    if client is None:
        raise ConnectionError('Redis client unavailable')

    now_ms = int(now * 1000)
    window_start_ms = now_ms - (window_seconds * 1000)
    ttl_ms = (window_seconds + 1) * 1000
    member = f'{now_ms}:{uuid.uuid4().hex[:12]}'

    pipe = client.pipeline(transaction=True)
    pipe.zremrangebyscore(key, '-inf', window_start_ms)
    pipe.zadd(key, {member: now_ms})
    pipe.zcard(key)
    pipe.pexpire(key, ttl_ms)
    results = pipe.execute()
    if not results or len(results) < 3:
        raise RuntimeError('Unexpected Redis pipeline response')
    return int(results[2])


def _make_window_result(
    count: int,
    limit: int,
    window_seconds: int,
    now: float,
    backend: str,
) -> tuple[bool, int, int, int, str]:
    """Build the standard sliding-window result tuple from a count."""
    reset = int(math.ceil(now + window_seconds))
    remaining = max(0, limit - count)
    allowed = count <= limit
    retry_after = 0 if allowed else max(1, int(math.ceil(reset - now)))
    return allowed, remaining, reset, retry_after, backend


def _sliding_window_upstash_rest_with_retry(
    base_url: str,
    token: str,
    key: str,
    window_seconds: int,
    now: float,
) -> int:
    """Upstash REST sliding window with short retry + backoff on transient failure."""
    last_exc: Exception | None = None
    for attempt in range(_UPSTASH_MAX_RETRIES):
        try:
            return _sliding_window_upstash_rest(base_url, token, key, window_seconds, now)
        except Exception as exc:
            last_exc = exc
            if attempt < _UPSTASH_MAX_RETRIES - 1:
                time.sleep(_UPSTASH_RETRY_BACKOFF_SECONDS * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _sliding_window_redis_with_retry(key: str, window_seconds: int, now: float) -> int:
    """TCP Redis sliding window with short retry + backoff on transient failure."""
    last_exc: Exception | None = None
    for attempt in range(_UPSTASH_MAX_RETRIES):
        try:
            return _sliding_window_redis(key, window_seconds, now)
        except Exception as exc:
            last_exc = exc
            if attempt < _UPSTASH_MAX_RETRIES - 1:
                time.sleep(_UPSTASH_RETRY_BACKOFF_SECONDS * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def _check_window(key: str, limit: int, window_seconds: int, now: float) -> tuple[bool, int, int, int, str]:
    """Run sliding-window check on Upstash REST (if configured) else Redis TCP pool.

    Falls back from Upstash REST to REDIS_URL when the REST path fails, so a bad or
    expired Upstash REST credential never takes down rate limiting entirely.
    """
    upstash = _get_upstash_credentials()
    if upstash is not None:
        try:
            _validate_upstash_url(upstash[0])
        except ValueError as cfg_exc:
            logger.warning('Invalid UPSTASH_REDIS_REST_URL (%s); using REDIS_URL only', cfg_exc)
            upstash = None
    last_exc: Exception | None = None

    # Try Upstash REST first when credentials are configured.
    if upstash is not None:
        base_url, token = upstash
        try:
            count = _sliding_window_upstash_rest_with_retry(base_url, token, key, window_seconds, now)
            return _make_window_result(count, limit, window_seconds, now, 'upstash_rest')
        except Exception as exc:
            last_exc = exc
            _record_store_error(exc, path='rest', command='zset_pipeline')
            logger.warning(
                'Upstash REST rate-limit check failed, falling back to REDIS_URL: %s',
                type(exc).__name__,
            )

    # Fall back to existing Redis TCP connection pool.
    try:
        count = _sliding_window_redis_with_retry(key, window_seconds, now)
        return _make_window_result(count, limit, window_seconds, now, 'redis')
    except Exception as exc:
        _record_store_error(exc, path='redis_url', command='zset_pipeline')
        # Both paths failed. Chain the Upstash error into the message for debugging.
        if last_exc is not None:
            raise RuntimeError(
                f'Upstash REST failed ({type(last_exc).__name__}); Redis TCP failed ({type(exc).__name__})'
            ) from exc
        raise


def _check_expensive_windows_combined(
    window_key: str,
    window_limit: int,
    window_seconds: int,
    daily_key: str | None,
    daily_limit: int | None,
    daily_window_seconds: int | None,
    global_key: str,
    global_limit: int,
    now: float,
) -> tuple[bool, int, int, int, str, dict[str, int] | None]:
    """
    Run all three EXPENSIVE sliding-window checks (per-user window, daily cap,
    global circuit breaker) in a single Redis pipeline round trip.

    Returns (allowed, remaining, reset, retry_after, backend, counts) where
    counts is a dict with the raw ZCARD values for debugging. When not allowed,
    the first failing check determines the response.
    """
    upstash = _get_upstash_credentials()
    if upstash is not None:
        try:
            _validate_upstash_url(upstash[0])
        except ValueError as cfg_exc:
            # Bad REST URL is a config error, not a transient one: go straight to REDIS_URL.
            logger.warning('Invalid UPSTASH_REDIS_REST_URL (%s); using REDIS_URL only', cfg_exc)
            upstash = None
    last_exc: Exception | None = None
    now_ms = int(now * 1000)
    ttl_ms = (window_seconds + 1) * 1000

    def build_pipe(pipe):
        # Per-user sliding window
        ws = now_ms - window_seconds * 1000
        member = f'{now_ms}:{uuid.uuid4().hex[:12]}'
        pipe.zremrangebyscore(window_key, '-inf', ws)
        pipe.zadd(window_key, {member: now_ms})
        pipe.zcard(window_key)
        pipe.pexpire(window_key, ttl_ms)

        # Daily user cap (window until ~midnight)
        if daily_key is not None and daily_limit is not None and daily_window_seconds is not None:
            dw = now_ms - daily_window_seconds * 1000
            dmember = f'{now_ms}:{uuid.uuid4().hex[:12]}'
            pipe.zremrangebyscore(daily_key, '-inf', dw)
            pipe.zadd(daily_key, {dmember: now_ms})
            pipe.zcard(daily_key)
            pipe.pexpire(daily_key, (daily_window_seconds + 1) * 1000)

        # Global circuit breaker (60s)
        gs = now_ms - 60 * 1000
        gmember = f'{now_ms}:{uuid.uuid4().hex[:12]}'
        pipe.zremrangebyscore(global_key, '-inf', gs)
        pipe.zadd(global_key, {gmember: now_ms})
        pipe.zcard(global_key)
        pipe.pexpire(global_key, ttl_ms)

    def execute_pipe(force_tcp: bool = False) -> list[int]:
        if upstash is not None and not force_tcp:
            base_url, token = upstash
            validated_url = _validate_upstash_url(base_url)
            endpoint = f'{validated_url}/pipeline'
            commands: list[list] = []
            # Rebuild commands list for REST (can't reuse redis-py pipeline)
            ws = now_ms - window_seconds * 1000
            member = f'{now_ms}:{uuid.uuid4().hex[:12]}'
            commands.append(['ZREMRANGEBYSCORE', window_key, '-inf', str(ws)])
            commands.append(['ZADD', window_key, str(now_ms), member])
            commands.append(['ZCARD', window_key])
            commands.append(['PEXPIRE', window_key, str(ttl_ms)])
            if daily_key is not None and daily_limit is not None and daily_window_seconds is not None:
                dw = now_ms - daily_window_seconds * 1000
                dmember = f'{now_ms}:{uuid.uuid4().hex[:12]}'
                commands.append(['ZREMRANGEBYSCORE', daily_key, '-inf', str(dw)])
                commands.append(['ZADD', daily_key, str(now_ms), dmember])
                commands.append(['ZCARD', daily_key])
                commands.append(['PEXPIRE', daily_key, str((daily_window_seconds + 1) * 1000)])
            gs = now_ms - 60 * 1000
            gmember = f'{now_ms}:{uuid.uuid4().hex[:12]}'
            commands.append(['ZREMRANGEBYSCORE', global_key, '-inf', str(gs)])
            commands.append(['ZADD', global_key, str(now_ms), gmember])
            commands.append(['ZCARD', global_key])
            commands.append(['PEXPIRE', global_key, str(ttl_ms)])

            resp = requests.post(
                endpoint,
                headers={
                    'Authorization': f'Bearer {token}',
                    'Content-Type': 'application/json',
                },
                json=commands,
                timeout=_UPSTASH_TIMEOUT_SECONDS,
                verify=True,
                allow_redirects=False,
            )
            if resp.status_code != 200:
                raise RuntimeError(f'Upstash REST pipeline returned HTTP {resp.status_code}')
            payload = resp.json()
            if not isinstance(payload, list):
                raise RuntimeError('Unexpected Upstash REST pipeline response shape')
            for entry in payload:
                if isinstance(entry, dict) and entry.get('error'):
                    raise RuntimeError('Upstash REST pipeline command error')
            results: list[int] = []
            for entry in payload:
                if isinstance(entry, dict):
                    results.append(int(entry.get('result', 0)))
                else:
                    results.append(int(entry))
            return results
        else:
            from apps.core.redis_client import get_redis

            client = get_redis()
            if client is None:
                raise ConnectionError('Redis client unavailable')
            pipe = client.pipeline(transaction=True)
            build_pipe(pipe)
            return pipe.execute()

    # Execute with retry (Upstash REST has its own retry inside _sliding_window_upstash_rest_with_retry,
    # but here we retry the whole combined pipeline once on transient failure).
    for attempt in range(_UPSTASH_MAX_RETRIES):
        try:
            results = execute_pipe()
            backend = 'upstash_rest' if upstash is not None else 'redis'
            break
        except Exception as exc:
            last_exc = exc
            _record_store_error(
                exc,
                path='rest' if upstash is not None else 'redis_url',
                command='zset_pipeline',
            )
            if attempt < _UPSTASH_MAX_RETRIES - 1:
                time.sleep(_UPSTASH_RETRY_BACKOFF_SECONDS * (attempt + 1))
    else:
        assert last_exc is not None
        # Fall back from Upstash REST to TCP Redis if REST is configured but failing.
        if upstash is not None:
            logger.warning(
                'Combined Upstash REST pipeline failed, falling back to REDIS_URL: %s',
                type(last_exc).__name__,
            )
            try:
                results = execute_pipe(force_tcp=True)
                backend = 'redis'
            except Exception as exc2:
                _record_store_error(exc2, path='redis_url', command='zset_pipeline')
                if last_exc is not None:
                    raise RuntimeError(
                        f'Combined Upstash REST failed ({type(last_exc).__name__}); '
                        f'Redis TCP failed ({type(exc2).__name__})'
                    ) from exc2
                raise
        else:
            raise last_exc

    # Parse results: [window_del, window_zadd, window_zcard, window_expire,
    #   (daily_del, daily_zadd, daily_zcard, daily_expire)?,
    #   global_del, global_zadd, global_zcard, global_expire]
    idx = 0
    window_count = int(results[2])  # ZCARD result
    idx = 4
    daily_count = None
    if daily_key is not None and daily_limit is not None and daily_window_seconds is not None:
        daily_count = int(results[6])  # ZCARD result for daily
        idx = 8
    global_count = int(results[idx + 2])  # ZCARD result for global

    reset = int(math.ceil(now + window_seconds))

    # Evaluate checks in order: per-user window → daily cap → global breaker.
    if window_count > window_limit:
        remaining = max(0, window_limit - window_count)
        retry_after = max(1, int(math.ceil(reset - now)))
        return False, remaining, reset, retry_after, backend, {
            'window': window_count, 'daily': daily_count, 'global': global_count,
        }

    if daily_count is not None and daily_count > daily_limit:
        remaining = max(0, daily_limit - daily_count)
        retry_after = daily_window_seconds  # retry after daily window
        reset_daily = int(math.ceil(now + daily_window_seconds))
        return False, remaining, reset_daily, retry_after, backend, {
            'window': window_count, 'daily': daily_count, 'global': global_count,
        }

    if global_count > global_limit:
        remaining = max(0, global_limit - global_count)
        retry_after = max(1, int(math.ceil(reset - now)))
        return False, remaining, reset, retry_after, backend, {
            'window': window_count, 'daily': daily_count, 'global': global_count,
        }

    remaining = max(0, window_limit - window_count)
    return True, remaining, reset, 0, backend, {
        'window': window_count, 'daily': daily_count, 'global': global_count,
    }


def rate_limit_response(
    retry_after: int,
    limit: int,
    remaining: int,
    reset: int,
    *,
    message: str = 'Too many requests',
    status_code: int = 429,
) -> JsonResponse:
    """Build a standardized JSON 429 (or 503 fail-closed) rate-limit response."""
    safe_retry = max(1, int(retry_after))
    response = JsonResponse(
        {
            'error': message,
            'retryAfter': safe_retry,
        },
        status=status_code,
    )
    response['Retry-After'] = str(safe_retry)
    response['X-RateLimit-Limit'] = str(max(0, int(limit)))
    response['X-RateLimit-Remaining'] = str(max(0, int(remaining)))
    response['X-RateLimit-Reset'] = str(int(reset))
    return response


rateLimitResponse = rate_limit_response


def apply_rate_limit_headers(response, result: RateLimitResult):
    """Attach X-RateLimit-* headers (and Retry-After when blocked) onto any HttpResponse/DRF Response."""
    if response is None or result is None:
        return response
    response['X-RateLimit-Limit'] = str(max(0, int(result.limit)))
    response['X-RateLimit-Remaining'] = str(max(0, int(result.remaining)))
    response['X-RateLimit-Reset'] = str(int(result.reset))
    if not result.allowed and result.retry_after > 0:
        response['Retry-After'] = str(max(1, int(result.retry_after)))
    if result.integrity_refresh_token:
        response['X-Integrity-Token'] = result.integrity_refresh_token
    return response


def _seconds_until_utc_midnight(now: float) -> tuple[str, int, int]:
    """Return `(utc_YYYY-MM-DD, next_midnight_epoch, seconds_remaining)`."""
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    utc_day = dt.strftime('%Y-%m-%d')
    next_midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    next_epoch = int(next_midnight.timestamp())
    return utc_day, next_epoch, max(1, next_epoch - int(now))


def _record_429_abuse(
    tier: str,
    key_prefix: str,
    client_ip: str,
    user_id: str | None,
    now: float,
) -> None:
    """
    Track 429 events per actor (hashed uid when authenticated, else hashed IP) over a
    rolling window (default 10 min). Emit a structured warning when the actor exceeds
    RL_ABUSE_ALERT_THRESHOLD (default 20) 429s in that window.
    """
    threshold = _get_env_int('RL_ABUSE_ALERT_THRESHOLD', 20)
    window_s = _get_env_int('RL_ABUSE_ALERT_WINDOW_SECONDS', 600)
    actor_type = 'user' if user_id else 'ip'
    actor_raw = str(user_id) if user_id else (client_ip or 'unknown')
    actor_hash = _hash_component(actor_raw)
    abuse_key = f'rl:abuse:{actor_type}:{actor_hash}'
    safe_prefix = _sanitize_key_prefix(key_prefix)

    count = 0
    try:
        count = _sliding_window_redis(abuse_key, window_s, now)
    except Exception:
        cutoff = now - window_s
        with _local_lock:
            hits = [t for t in _local_state.get(abuse_key, []) if t > cutoff]
            hits.append(now)
            _local_state[abuse_key] = hits
            count = len(hits)

    # Alert when crossing the threshold and periodically thereafter to prevent log flooding
    if count == threshold + 1 or (count > threshold and (count - threshold - 1) % threshold == 0):
        logger.warning(
            'Repeated rate-limit abuse detected (actor_type=%s actor_hash=%s count=%d window_s=%d tier=%s)',
            actor_type,
            actor_hash,
            count,
            window_s,
            tier,
            extra={
                'event': 'rate_limit_abuse_detected',
                'actor_type': actor_type,
                'actor_hash': actor_hash,
                'count': count,
                'window_seconds': window_s,
                'tier': tier,
                'prefix': safe_prefix,
            },
        )


def _degraded_check(effective_uid: str | None, now: float) -> tuple[bool, int]:
    """
    Local in-process per-user limiter used when Redis is unreachable (degraded mode).

    Returns (allowed, retry_after). Tracks request timestamps per hashed UID in memory.
    Limit is split across Gunicorn workers so total throughput stays near the configured
    per-user cap.
    """
    global _degraded_mode_active, _degraded_mode_counter, _degraded_last_at

    if not effective_uid:
        return False, 5

    actor_hash = _hash_component(str(effective_uid))
    cutoff = now - _DEGRADED_WINDOW_SECONDS

    # Derive per-worker limit from total cap and worker count.
    total_limit = _DEGRADED_PER_USER_PER_MIN
    raw_workers = (os.getenv('GUNICORN_WORKERS') or '2').strip()
    try:
        workers = max(1, int(raw_workers))
    except (TypeError, ValueError):
        workers = 2
    per_worker_limit = max(1, total_limit // workers)

    with _degraded_lock:
        hits = [t for t in _degraded_state.get(actor_hash, []) if t > cutoff]
        _degraded_mode_active = True
        _degraded_mode_counter += 1
        _degraded_last_at = now
        if len(hits) >= per_worker_limit:
            retry_after = max(1, int(math.ceil((hits[0] + _DEGRADED_WINDOW_SECONDS) - now))) if hits else 5
            return False, retry_after
        hits.append(now)
        _degraded_state[actor_hash] = hits

    return True, 0


def get_degraded_mode_state() -> dict:
    """Expose degraded mode status for /api/status without secrets."""
    with _degraded_lock:
        # The flag matters only while degraded traffic is recent; it clears itself
        # 5 minutes after the last degraded request so recovery is visible.
        active = _degraded_mode_active and (time.time() - _degraded_last_at) < _DEGRADED_ACTIVE_TTL_SECONDS
        counter = _degraded_mode_counter
        tracked_users = len(_degraded_state)
    return {
        'active': active,
        'degraded_mode_requests': counter,
        'tracked_users': tracked_users,
        'last_errors': get_recent_store_errors(),
    }


def reset_degraded_mode() -> None:
    """Reset degraded mode state (for tests)."""
    global _degraded_mode_active, _degraded_mode_counter, _degraded_last_at
    with _degraded_lock:
        _degraded_state.clear()
        _degraded_mode_active = False
        _degraded_mode_counter = 0
        _degraded_last_at = 0.0
    reset_store_errors()


def _handle_backend_failure(
    config: TierConfig,
    effective_limit: int,
    key_prefix: str,
    now: float,
    exc: Exception,
    *,
    effective_uid: str | None = None,
    has_valid_integrity: bool = False,
) -> RateLimitResult:
    safe_prefix = _sanitize_key_prefix(key_prefix)
    if config.fail_closed:
        # Degraded mode: authenticated EXPENSIVE users with a valid integrity token
        # are served through a strict local in-process limiter instead of a hard 503.
        if (
            config.name == 'EXPENSIVE'
            and effective_uid is not None
            and has_valid_integrity
        ):
            allowed, retry_after = _degraded_check(effective_uid, now)
            reset = int(math.ceil(now + (retry_after or config.window_seconds)))
            logger.warning(
                'Rate limit store unavailable for tier=%s prefix=%s — degraded mode active, '
                'authenticated user %sallowed (uid_hash=%s): %s',
                config.name,
                safe_prefix,
                '' if allowed else 'not ',
                _hash_component(str(effective_uid)),
                type(exc).__name__,
                extra={
                    'event': 'rate_limit_degraded_mode',
                    'tier': config.name,
                    'prefix': safe_prefix,
                    'error_type': type(exc).__name__,
                    'uid_hash': _hash_component(str(effective_uid)),
                    'allowed': allowed,
                    'retry_after': retry_after,
                    'status_code': 200 if allowed else 503,
                },
            )
            if allowed:
                return RateLimitResult(
                    allowed=True,
                    limit=_DEGRADED_PER_USER_PER_MIN,
                    remaining=max(0, _DEGRADED_PER_USER_PER_MIN - 1),
                    reset=reset,
                    retry_after=0,
                    tier=config.name,
                    backend='degraded',
                    error_response=None,
                )
            err_resp = rate_limit_response(
                retry_after=retry_after,
                limit=_DEGRADED_PER_USER_PER_MIN,
                remaining=0,
                reset=reset,
                message='Service is busy, retrying automatically',
                status_code=503,
            )
            return RateLimitResult(
                allowed=False,
                limit=_DEGRADED_PER_USER_PER_MIN,
                remaining=0,
                reset=reset,
                retry_after=retry_after,
                tier=config.name,
                backend='degraded',
                error_response=err_resp,
            )

        logger.error(
            'Rate limit store unavailable for tier=%s prefix=%s (failing closed): %s',
            config.name,
            safe_prefix,
            type(exc).__name__,
            extra={
                'event': 'rate_limit_fail_closed',
                'tier': config.name,
                'prefix': safe_prefix,
                'error_type': type(exc).__name__,
                'status_code': 503,
            },
        )
        retry_after = 5
        reset = int(math.ceil(now + retry_after))
        err_resp = rate_limit_response(
            retry_after=retry_after,
            limit=effective_limit,
            remaining=0,
            reset=reset,
            message='Rate limit service temporarily unavailable',
            status_code=503,
        )
        return RateLimitResult(
            allowed=False,
            limit=effective_limit,
            remaining=0,
            reset=reset,
            retry_after=retry_after,
            tier=config.name,
            backend='fail_closed',
            error_response=err_resp,
        )

    logger.warning(
        'Rate limit store unavailable for tier=%s prefix=%s (failing open): %s',
        config.name,
        safe_prefix,
        type(exc).__name__,
        extra={
            'event': 'rate_limit_fail_open',
            'tier': config.name,
            'prefix': safe_prefix,
            'error_type': type(exc).__name__,
        },
    )
    reset = int(math.ceil(now + config.window_seconds))
    return RateLimitResult(
        allowed=True,
        limit=effective_limit,
        remaining=effective_limit,
        reset=reset,
        retry_after=0,
        tier=config.name,
        backend='fail_open',
        error_response=None,
    )


def is_clone_banned(client_ip: str | None, user_id: str | None = None) -> bool:
    """
    Check whether the actor (hashed UID or IP) holds an active honeypot ban in Redis.
    Always fails open (returns False) when Redis is unavailable or raises.
    """
    keys: list[str] = []
    if user_id:
        keys.append(f'rl:clone_ban:{_hash_component(str(user_id))}')
    if client_ip and client_ip != 'unknown':
        ip_key = f'rl:clone_ban:{_hash_component(client_ip)}'
        if ip_key not in keys:
            keys.append(ip_key)
    if not keys:
        return False

    try:
        from apps.core.redis_client import get_redis

        client = get_redis()
        if client is None:
            return False
        # Single MGET round trip for all actor keys (was one GET per key).
        raw_values = client.mget(keys)
        for raw in raw_values:
            if isinstance(raw, (bytes, bytearray)) and raw in (b'1', b'true'):
                return True
            if isinstance(raw, str) and raw in ('1', 'true'):
                return True
            if raw is True or (isinstance(raw, int) and not isinstance(raw, bool) and raw == 1):
                return True
        return False
    except Exception as exc:
        logger.debug('Clone ban check failed open: %s', type(exc).__name__)
        return False


def enforce_rate_limit(
    request,
    tier: str,
    key_prefix: str = '',
    *,
    extra_key: str | None = None,
    user_id: str | None = None,
    limit_override: int | None = None,
) -> RateLimitResult:
    """
    Enforce the sliding-window rate limit for the given request and tier.

    Returns a RateLimitResult. When allowed is False, error_response is populated and
    ready to return directly (429 when over quota, 503 when fail-closed store fails,
    403 when clone-banned or client integrity fails).
    """
    config = get_tier_config(tier)
    effective_limit = (
        int(limit_override)
        if limit_override is not None and int(limit_override) > 0
        else config.limit
    )
    effective_uid = user_id or getattr(request, 'user_id', None)
    client_ip = get_client_ip(request)
    now = time.time()

    if is_clone_banned(client_ip, effective_uid):
        reset = int(math.ceil(now + config.window_seconds))
        return RateLimitResult(
            allowed=False,
            limit=0,
            remaining=0,
            reset=reset,
            retry_after=0,
            tier=config.name,
            backend='clone_ban',
            error_response=JsonResponse({'error': 'Access denied.'}, status=403),
        )

    integrity_refresh_token: str | None = None
    integrity_passed = True
    if config.name == 'EXPENSIVE':
        from apps.core.bot_heuristics import evaluate_bot_heuristics, get_bot_expensive_limit
        from apps.core.client_integrity import enforce_client_integrity

        integrity_err = enforce_client_integrity(request, effective_uid, now=now)
        if integrity_err is not None:
            integrity_passed = False
            reset = int(math.ceil(now + config.window_seconds))
            return RateLimitResult(
                allowed=False,
                limit=effective_limit,
                remaining=0,
                reset=reset,
                retry_after=0,
                tier=config.name,
                backend='integrity',
                error_response=integrity_err,
            )
        integrity_refresh_token = getattr(request, '_integrity_refresh_token', None)

        if getattr(settings, 'ENABLE_BOT_HEURISTICS', True):
            bot_result = evaluate_bot_heuristics(request, user_id=effective_uid, now=now)
            if bot_result.flagged:
                effective_limit = min(effective_limit, get_bot_expensive_limit())

    window_key = _build_rate_limit_key(
        config.name,
        key_prefix,
        client_ip,
        extra_key=extra_key,
        user_id=effective_uid,
    )

    # Degraded-mode eligibility: authenticated actor whose integrity check passed
    # (a valid integrity token, or integrity enforcement disabled).
    has_valid_integrity = integrity_passed

    if config.name == 'EXPENSIVE':
        # Combined pipeline: per-user sliding window + daily cap + global breaker
        # in a single Redis round trip (was 3 round trips / 12 commands before).
        utc_day, next_midnight_epoch, secs_to_midnight = _seconds_until_utc_midnight(now)
        daily_key = (
            f'rl:expensive_daily:u:{_hash_component(str(effective_uid))}:{utc_day}'
            if effective_uid and config.daily_user_limit
            else None
        )
        daily_limit = config.daily_user_limit if effective_uid else None
        global_cap = _get_env_int('RL_EXPENSIVE_GLOBAL_PER_MIN', 60)

        try:
            allowed, remaining, reset, retry_after, backend, counts = (
                _check_expensive_windows_combined(
                    window_key=window_key,
                    window_limit=effective_limit,
                    window_seconds=config.window_seconds,
                    daily_key=daily_key,
                    daily_limit=daily_limit,
                    daily_window_seconds=secs_to_midnight + 60 if daily_key else None,
                    global_key='rl:expensive_global:all',
                    global_limit=global_cap,
                    now=now,
                )
            )
        except Exception as exc:
            return _handle_backend_failure(
                config, effective_limit, key_prefix, now, exc,
                effective_uid=effective_uid,
                has_valid_integrity=has_valid_integrity,
            )

        if not allowed:
            # Determine which check failed for the message/headers.
            fail_limit = effective_limit
            fail_reset = reset
            fail_retry_after = retry_after
            fail_message = 'Too many requests'
            fail_status = 429
            if counts and counts.get('daily') is not None and counts.get('daily', 0) > (daily_limit or 0):
                _record_429_abuse(config.name, key_prefix, client_ip, effective_uid, now)
                fail_limit = daily_limit or effective_limit
                fail_reset = next_midnight_epoch
                fail_retry_after = secs_to_midnight
                fail_message = 'Too many requests'
                fail_status = 429
            elif counts and counts.get('global', 0) > global_cap:
                fail_limit = global_cap
                fail_message = 'Service temporarily busy — global capacity reached. Please retry shortly.'
                fail_status = 503
                logger.warning(
                    'Global expensive circuit breaker open (limit=%d/min retry_after=%ds)',
                    global_cap,
                    fail_retry_after,
                    extra={
                        'event': 'expensive_circuit_breaker_open',
                        'tier': 'EXPENSIVE',
                        'prefix': _sanitize_key_prefix(key_prefix),
                        'global_limit': global_cap,
                        'retry_after': fail_retry_after,
                        'status_code': fail_status,
                    },
                )
            else:
                _record_429_abuse(config.name, key_prefix, client_ip, effective_uid, now)
            err_resp = rate_limit_response(
                retry_after=fail_retry_after,
                limit=fail_limit,
                remaining=0,
                reset=fail_reset,
                message=fail_message,
                status_code=fail_status,
            )
            return RateLimitResult(
                allowed=False,
                limit=fail_limit,
                remaining=0,
                reset=fail_reset,
                retry_after=fail_retry_after,
                tier=config.name,
                backend=backend,
                error_response=err_resp,
            )

        return RateLimitResult(
            allowed=True,
            limit=effective_limit,
            remaining=remaining,
            reset=reset,
            retry_after=0,
            tier=config.name,
            backend=backend,
            error_response=None,
            integrity_refresh_token=integrity_refresh_token,
        )

    # Non-EXPENSIVE tiers: single sliding-window check.
    try:
        allowed, remaining, reset, retry_after, backend = _check_window(
            window_key, effective_limit, config.window_seconds, now
        )
    except Exception as exc:
        return _handle_backend_failure(
            config, effective_limit, key_prefix, now, exc,
            effective_uid=effective_uid,
            has_valid_integrity=has_valid_integrity,
        )

    if not allowed:
        _record_429_abuse(config.name, key_prefix, client_ip, effective_uid, now)
        err_resp = rate_limit_response(
            retry_after=retry_after,
            limit=effective_limit,
            remaining=0,
            reset=reset,
        )
        return RateLimitResult(
            allowed=False,
            limit=effective_limit,
            remaining=0,
            reset=reset,
            retry_after=retry_after,
            tier=config.name,
            backend=backend,
            error_response=err_resp,
        )

    return RateLimitResult(
        allowed=True,
        limit=effective_limit,
        remaining=remaining,
        reset=reset,
        retry_after=0,
        tier=config.name,
        backend=backend,
        error_response=None,
        integrity_refresh_token=integrity_refresh_token,
    )


enforceRateLimit = enforce_rate_limit


def reset_local_state() -> None:
    """Clear any module-local rate-limit tracking state (intended for tests)."""
    with _local_lock:
        _local_state.clear()
    reset_degraded_mode()


class RateLimitReset:
    """Lightweight helper/context manager to clear local rate-limit state in tests."""

    def __call__(self) -> None:
        reset_local_state()

    def __enter__(self) -> 'RateLimitReset':
        reset_local_state()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        reset_local_state()


__all__ = [
    'TierConfig',
    'RateLimitResult',
    'LIMITER_CONFIGS',
    'get_tier_config',
    'get_client_ip',
    'getClientIp',
    '_hash_component',
    'is_clone_banned',
    'enforce_rate_limit',
    'enforceRateLimit',
    'rate_limit_response',
    'rateLimitResponse',
    'apply_rate_limit_headers',
    'reset_local_state',
    'reset_degraded_mode',
    'get_degraded_mode_state',
    'get_recent_store_errors',
    'reset_store_errors',
    'RateLimitReset',
]
