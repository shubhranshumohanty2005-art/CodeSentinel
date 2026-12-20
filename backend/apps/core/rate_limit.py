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
_SAFE_KEY_PART_RE = re.compile(r'[^a-zA-Z0-9_.:-]+')

_local_lock = threading.Lock()
_local_state: dict[str, list[float]] = {}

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


def _check_window(key: str, limit: int, window_seconds: int, now: float) -> tuple[bool, int, int, int, str]:
    """Run sliding-window check on Upstash REST (if configured) else Redis TCP pool."""
    upstash = _get_upstash_credentials()
    if upstash is not None:
        base_url, token = upstash
        count = _sliding_window_upstash_rest(base_url, token, key, window_seconds, now)
        backend = 'upstash_rest'
    else:
        count = _sliding_window_redis(key, window_seconds, now)
        backend = 'redis'

    reset = int(math.ceil(now + window_seconds))
    remaining = max(0, limit - count)
    allowed = count <= limit
    retry_after = 0 if allowed else max(1, int(math.ceil(reset - now)))
    return allowed, remaining, reset, retry_after, backend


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


def _handle_backend_failure(
    config: TierConfig,
    effective_limit: int,
    key_prefix: str,
    now: float,
    exc: Exception,
) -> RateLimitResult:
    safe_prefix = _sanitize_key_prefix(key_prefix)
    if config.fail_closed:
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
        for key in keys:
            raw = client.get(key)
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
    if config.name == 'EXPENSIVE':
        from apps.core.bot_heuristics import evaluate_bot_heuristics, get_bot_expensive_limit
        from apps.core.client_integrity import enforce_client_integrity

        integrity_err = enforce_client_integrity(request, effective_uid, now=now)
        if integrity_err is not None:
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

    try:
        allowed, remaining, reset, retry_after, backend = _check_window(
            window_key, effective_limit, config.window_seconds, now
        )
    except Exception as exc:
        return _handle_backend_failure(config, effective_limit, key_prefix, now, exc)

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

    if config.name == 'EXPENSIVE' and effective_uid and config.daily_user_limit:
        utc_day, next_midnight_epoch, secs_to_midnight = _seconds_until_utc_midnight(now)
        # Keyed strictly by UTC date + hashed UID (no IP) so IP rotation never bypasses the daily cap
        daily_key = f'rl:expensive_daily:u:{_hash_component(str(effective_uid))}:{utc_day}'
        daily_limit = config.daily_user_limit
        try:
            d_allowed, _d_remaining, _d_reset, _d_retry_after, d_backend = _check_window(
                daily_key, daily_limit, secs_to_midnight + 60, now
            )
        except Exception as exc:
            return _handle_backend_failure(config, daily_limit, f'{key_prefix}:daily', now, exc)

        if not d_allowed:
            _record_429_abuse(config.name, f'{key_prefix}:daily', client_ip, effective_uid, now)
            err_resp = rate_limit_response(
                retry_after=secs_to_midnight,
                limit=daily_limit,
                remaining=0,
                reset=next_midnight_epoch,
            )
            return RateLimitResult(
                allowed=False,
                limit=daily_limit,
                remaining=0,
                reset=next_midnight_epoch,
                retry_after=secs_to_midnight,
                tier=config.name,
                backend=d_backend,
                error_response=err_resp,
            )

    if config.name == 'EXPENSIVE':
        global_cap = _get_env_int('RL_EXPENSIVE_GLOBAL_PER_MIN', 60)
        try:
            g_allowed, _g_remaining, g_reset, g_retry_after, g_backend = _check_window(
                'rl:expensive_global:all', global_cap, 60, now
            )
        except Exception as exc:
            return _handle_backend_failure(config, global_cap, f'{key_prefix}:global_cb', now, exc)

        if not g_allowed:
            logger.warning(
                'Global expensive circuit breaker open (limit=%d/min retry_after=%ds)',
                global_cap,
                g_retry_after,
                extra={
                    'event': 'expensive_circuit_breaker_open',
                    'tier': 'EXPENSIVE',
                    'prefix': _sanitize_key_prefix(key_prefix),
                    'global_limit': global_cap,
                    'retry_after': g_retry_after,
                    'status_code': 503,
                },
            )
            err_resp = rate_limit_response(
                retry_after=g_retry_after,
                limit=global_cap,
                remaining=0,
                reset=g_reset,
                message='Service temporarily busy — global capacity reached. Please retry shortly.',
                status_code=503,
            )
            return RateLimitResult(
                allowed=False,
                limit=global_cap,
                remaining=0,
                reset=g_reset,
                retry_after=g_retry_after,
                tier=config.name,
                backend=g_backend,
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
    'RateLimitReset',
]
