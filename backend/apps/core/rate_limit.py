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
from apps.github_integration.url_safety import _is_forbidden_ip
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

# ── In-process tiers and Redis command budget ───────────────────────────────
# PUBLIC and GLOBAL are cheap, read-only tiers: they are enforced by a
# per-worker in-process fixed-window counter, and Redis is only consulted as a
# rare shared sync (every Nth request) to keep cross-worker state fresh.
_IN_PROCESS_TIERS = frozenset({'PUBLIC', 'GLOBAL'})
_BUDGET_WARNING_RATIO = 0.70
_BUDGET_CRITICAL_RATIO = 0.90
_DEFAULT_REDIS_DAILY_BUDGET = 3000
_BUDGET_KEY_PREFIX = 'rl:budget:'

_inproc_lock = threading.Lock()
_inproc_state: dict[str, tuple[float, int]] = {}  # key -> (window_end_epoch, count)

_budget_lock = threading.Lock()
_budget_value = 0
_budget_day = ''
_budget_last_mode = 'normal'

# Sanitized ring buffer of the last Redis store failures (per worker, max 5).
# Only whitelisted labels are stored so URLs, tokens, passwords or keys can never leak.
_STORE_ERROR_MAX = 5
_store_error_lock = threading.Lock()
_store_errors: list[dict[str, str]] = []

_STORE_CAP_COOLDOWN_SECONDS = 15 * 60
_STORE_CAP_ERROR_LABELS = frozenset({
    'max_requests_limit_exceeded',
    'max_daily_request_limit_exceeded',
})
_store_cap_lock = threading.Lock()
_store_cap_until = 0.0
_store_cap_probing = False

# Ordered (needle, label) pairs. The label is a fixed token; the raw message is never kept.
_STORE_ERROR_PATTERNS: tuple[tuple[str, str], ...] = (
    ('oom command not allowed', 'OOM'),
    ('maxmemory', 'OOM'),
    ('max daily request limit exceeded', 'max_daily_request_limit_exceeded'),
    ('max requests limit exceeded', 'max_requests_limit_exceeded'),
    ('max request size exceeded', 'max_request_size_exceeded'),
    ('max number of clients reached', 'max_clients_reached'),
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


_SAFE_EXC_NAME_RE = re.compile(r'^[A-Za-z0-9_]{1,64}$')


def _classify_store_error(exc: Exception) -> str:
    """Map an exception to a fixed label or sanitized subclass name; never returns raw text."""
    message = str(exc).lower()
    if isinstance(exc, ConnectionError) and message == 'redis client unavailable':
        return 'redis_unavailable'
    for needle, label in _STORE_ERROR_PATTERNS:
        if needle in message:
            return label
    exc_name = type(exc).__name__
    if _SAFE_EXC_NAME_RE.fullmatch(exc_name):
        return exc_name
    return 'other'


def _is_live_connection_error(exc: Exception) -> bool:
    """Return True for live socket/Redis ConnectionErrors (excluding 'Redis client unavailable')."""
    if str(exc) == 'Redis client unavailable':
        return False
    if isinstance(exc, ConnectionError):
        return True
    try:
        from redis.exceptions import ConnectionError as RedisConnectionError

        return isinstance(exc, RedisConnectionError)
    except Exception:
        return False


def _trip_store_cap_cooldown(now: float | None = None) -> None:
    """Pause Redis rate-limit attempts for 15 minutes after a store request-cap error."""
    global _store_cap_until, _store_cap_probing
    ts = time.time() if now is None else float(now)
    with _store_cap_lock:
        _store_cap_until = ts + _STORE_CAP_COOLDOWN_SECONDS
        _store_cap_probing = False


def _clear_store_cap_cooldown() -> None:
    """Clear the store request-cap cooldown after a successful probe."""
    global _store_cap_until, _store_cap_probing
    with _store_cap_lock:
        _store_cap_until = 0.0
        _store_cap_probing = False


def _check_store_cap_gate(now: float) -> bool:
    """
    Gate Redis calls while in store-cap cooldown.

    Returns False during the 15-minute cooldown, allows exactly one probe once
    the cooldown expires, and returns False to concurrent callers while probing.
    """
    global _store_cap_probing
    with _store_cap_lock:
        if _store_cap_until <= 0.0:
            return True
        if now < _store_cap_until:
            return False
        if _store_cap_probing:
            return False
        _store_cap_probing = True
        return True


def is_store_capped() -> bool:
    """Return True when the latest store error is a request cap or cooldown is active."""
    with _store_cap_lock:
        if _store_cap_until > 0.0:
            return True
    with _store_error_lock:
        if _store_errors and _store_errors[-1].get('error') in _STORE_CAP_ERROR_LABELS:
            return True
    return False


def reset_store_cap_cooldown() -> None:
    """Clear the store request-cap cooldown (for tests)."""
    _clear_store_cap_cooldown()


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
    if entry['error'] in _STORE_CAP_ERROR_LABELS:
        _trip_store_cap_cooldown()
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
    """Clear the sanitized store-error ring buffer and cap cooldown (for tests)."""
    with _store_error_lock:
        _store_errors.clear()
    _clear_store_cap_cooldown()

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


# ── Redis command budget ────────────────────────────────────────────────────


def _worker_count() -> int:
    raw = (os.getenv('GUNICORN_WORKERS') or '2').strip()
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 2


def get_redis_daily_budget() -> int:
    """Return the configured daily Redis command budget (RL_REDIS_DAILY_BUDGET, default 3000)."""
    return _get_env_int('RL_REDIS_DAILY_BUDGET', _DEFAULT_REDIS_DAILY_BUDGET)


def _budget_ratio() -> float:
    budget = get_redis_daily_budget()
    if budget <= 0:
        return 0.0
    with _budget_lock:
        used = _budget_value
    return min(1.0, used / budget)


def _budget_mode() -> str:
    """Return 'store_capped', 'normal', 'warning' (>=70%) or 'critical' (>=90%)."""
    if is_store_capped():
        return 'store_capped'
    ratio = _budget_ratio()
    if ratio >= _BUDGET_CRITICAL_RATIO:
        return 'critical'
    if ratio >= _BUDGET_WARNING_RATIO:
        return 'warning'
    return 'normal'


def _note_budget_spend(total: int) -> None:
    """Update the cached daily spend from a pipeline INCRBY result and log threshold crossings."""
    global _budget_value, _budget_last_mode
    with _budget_lock:
        _budget_value = max(_budget_value, int(total))
    mode = _budget_mode()
    with _budget_lock:
        previous = _budget_last_mode
        _budget_last_mode = mode
    if mode != previous and mode in ('warning', 'critical'):
        budget = get_redis_daily_budget()
        logger.warning(
            'Redis daily command budget at %.1f%% (%d/%d) — mode=%s',
            _budget_ratio() * 100.0,
            _budget_value,
            budget,
            mode,
            extra={
                'event': 'rate_limit_budget_warning',
                'used': _budget_value,
                'budget': budget,
                'percent': round(_budget_ratio() * 100.0, 2),
                'mode': mode,
            },
        )


def get_redis_budget_state() -> dict:
    """Expose the Redis command budget for /api/status (no secrets)."""
    with _budget_lock:
        used = _budget_value
    budget = get_redis_daily_budget()
    return {
        'budget': budget,
        'used': used,
        'percent': round((used / budget) * 100.0, 2) if budget > 0 else 0.0,
        'mode': _budget_mode(),
    }


def reset_redis_budget_state() -> None:
    """Reset the cached budget counters (for tests)."""
    global _budget_value, _budget_day, _budget_last_mode
    with _budget_lock:
        _budget_value = 0
        _budget_day = ''
        _budget_last_mode = 'normal'


def _budget_key_and_count(now: float, command_count: int) -> tuple[str, int]:
    day = datetime.fromtimestamp(now, tz=timezone.utc).strftime('%Y-%m-%d')
    return f'{_BUDGET_KEY_PREFIX}{day}', max(1, int(command_count))


def _budget_expire_pending(budget_key: str) -> bool:
    with _budget_lock:
        return _budget_day != budget_key


def _mark_budget_day(budget_key: str) -> None:
    global _budget_day
    with _budget_lock:
        _budget_day = budget_key


# ── In-process fixed-window counters (PUBLIC / GLOBAL) ─────────────────────


def _in_process_check(
    key: str,
    limit: int,
    window_seconds: int,
    now: float,
) -> tuple[bool, int, int, int, str]:
    """
    Enforce a pure in-process per-worker fixed-window counter (zero Redis calls).

    The configured limit is split across Gunicorn workers so the aggregate
    stays near the intended cap. Returns the same tuple shape as `_check_window`.
    """
    workers = _worker_count()
    worker_limit = max(1, limit // workers) if limit > 4 else max(1, limit)
    window_end = (int(now // window_seconds) + 1) * window_seconds

    with _inproc_lock:
        end, count = _inproc_state.get(key, (window_end, 0))
        if end <= now:
            end, count = window_end, 0
        count += 1
        _inproc_state[key] = (end, count)

    allowed = count <= worker_limit
    remaining = max(0, worker_limit - count)
    retry_after = 0 if allowed else max(1, int(math.ceil(window_end - now)))
    return allowed, remaining, int(window_end), retry_after, 'in_process'


def reset_in_process_state() -> None:
    """Clear in-process tier counters (for tests)."""
    with _inproc_lock:
        _inproc_state.clear()


def _validate_upstash_url(raw_url: str) -> str:
    """Strictly allow only https:// public Upstash REST base URLs without embedded credentials."""
    import ipaddress

    cleaned = (raw_url or '').strip().rstrip('/')
    if not cleaned or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError('UPSTASH_REDIS_REST_URL must be a valid https:// URL')
    parsed = urlparse(cleaned)
    hostname = (parsed.hostname or '').strip().lower().rstrip('.')
    if parsed.scheme.lower() != 'https' or not hostname:
        raise ValueError('UPSTASH_REDIS_REST_URL must be a valid https:// URL')
    if parsed.username or parsed.password or '@' in (parsed.netloc or ''):
        raise ValueError('UPSTASH_REDIS_REST_URL must not contain embedded credentials')
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError('UPSTASH_REDIS_REST_URL contains an invalid port') from exc
    if port is not None and port != 443:
        raise ValueError('UPSTASH_REDIS_REST_URL must use standard HTTPS port 443')
    if parsed.query or parsed.fragment:
        raise ValueError('UPSTASH_REDIS_REST_URL must not contain query or fragment components')
    if (
        hostname == 'localhost'
        or hostname.endswith('.localhost')
        or hostname.endswith('.local')
        or hostname.endswith('.internal')
    ):
        raise ValueError('UPSTASH_REDIS_REST_URL must not target local or internal hosts')
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_forbidden_ip(ip_obj):
            raise ValueError('UPSTASH_REDIS_REST_URL must not target private or reserved IPs')
        raise ValueError('UPSTASH_REDIS_REST_URL must use a hostname, not a raw IP literal')
    return cleaned


def _get_upstash_credentials() -> tuple[str, str] | None:
    url = (os.getenv('UPSTASH_REDIS_REST_URL') or '').strip()
    token = (os.getenv('UPSTASH_REDIS_REST_TOKEN') or '').strip()
    if url and token:
        return url, token
    return None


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


def _check_window(key: str, limit: int, window_seconds: int, now: float) -> tuple[bool, int, int, int, str]:
    """Run a single sliding-window check through the shared pipeline executor.

    Falls back from Upstash REST to REDIS_URL when the REST path fails, so a bad or
    expired Upstash REST credential never takes down rate limiting entirely.
    """
    counts, backend = _execute_window_checks(
        [(key, window_seconds, max(window_seconds + 2, 61))], now
    )
    return _make_window_result(counts[0], limit, window_seconds, now, backend)


_WINDOW_COUNTER_TTL_SECONDS = 300
_DAILY_COUNTER_TTL_SECONDS = 48 * 3600


def _execute_window_checks(checks: list[tuple[str, int, int]], now: float) -> tuple[list[int], str]:
    """
    Run sliding-window increments for several keys in ONE Redis round trip.

    `checks` holds `(key, window_seconds, ttl_seconds)` tuples. Each check issues
    ZREMRANGEBYSCORE + ZADD + ZCARD + PEXPIRE, and the returned list holds the
    post-increment ZCARD count per check in the same order.

    Returns `(counts, backend)` where backend is 'upstash_rest' or 'redis'.
    """
    if not _check_store_cap_gate(now):
        raise ConnectionError('Redis store request cap cooldown active')

    upstash = _get_upstash_credentials()
    if upstash is not None:
        try:
            _validate_upstash_url(upstash[0])
        except ValueError as cfg_exc:
            # Bad REST URL is a config error, not a transient one: go straight to REDIS_URL.
            logger.warning('Invalid UPSTASH_REDIS_REST_URL (%s); using REDIS_URL only', cfg_exc)
            upstash = None

    now_ms = int(now * 1000)
    last_exc: Exception | None = None
    budget_key, budget_count = _budget_key_and_count(now, 4 * len(checks))
    include_budget_expire = _budget_expire_pending(budget_key)

    def execute(force_tcp: bool = False) -> list[int]:
        if upstash is not None and not force_tcp:
            base_url, token = upstash
            endpoint = f'{_validate_upstash_url(base_url)}/pipeline'
            commands: list[list] = []
            for key, window_seconds, ttl_seconds in checks:
                member = f'{now_ms}:{uuid.uuid4().hex[:12]}'
                commands.append(['ZREMRANGEBYSCORE', key, '-inf', str(now_ms - window_seconds * 1000)])
                commands.append(['ZADD', key, str(now_ms), member])
                commands.append(['ZCARD', key])
                commands.append(['PEXPIRE', key, str(ttl_seconds * 1000)])
            if include_budget_expire:
                commands.append(['EXPIRE', budget_key, str(48 * 3600)])
            commands.append(['INCRBY', budget_key, str(budget_count)])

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
            if not isinstance(payload, list) or len(payload) < len(commands):
                raise RuntimeError('Unexpected Upstash REST pipeline response shape')
            for entry in payload:
                if isinstance(entry, dict) and entry.get('error'):
                    raise RuntimeError('Upstash REST pipeline command error')
            return [
                int(entry.get('result', 0)) if isinstance(entry, dict) else int(entry)
                for entry in payload
            ]

        from apps.core.redis_client import get_redis

        client = get_redis()
        if client is None:
            raise ConnectionError('Redis client unavailable')
        pipe = client.pipeline(transaction=True)
        for key, window_seconds, ttl_seconds in checks:
            member = f'{now_ms}:{uuid.uuid4().hex[:12]}'
            pipe.zremrangebyscore(key, '-inf', now_ms - window_seconds * 1000)
            pipe.zadd(key, {member: now_ms})
            pipe.zcard(key)
            pipe.pexpire(key, ttl_seconds * 1000)
        if include_budget_expire:
            pipe.expire(budget_key, 48 * 3600)
        pipe.incrby(budget_key, budget_count)
        return pipe.execute()

    for attempt in range(_UPSTASH_MAX_RETRIES):
        try:
            results = execute()
            backend = 'upstash_rest' if upstash is not None else 'redis'
            break
        except Exception as exc:
            last_exc = exc
            _record_store_error(
                exc,
                path='rest' if upstash is not None else 'redis_url',
                command='zset_pipeline',
            )
            if _classify_store_error(exc) in _STORE_CAP_ERROR_LABELS:
                _trip_store_cap_cooldown(now)
                raise exc
            if attempt < _UPSTASH_MAX_RETRIES - 1:
                if upstash is None and _is_live_connection_error(exc):
                    try:
                        from apps.core.redis_client import reset_redis_client

                        reset_redis_client()
                    except Exception:
                        pass
                time.sleep(_UPSTASH_RETRY_BACKOFF_SECONDS * (attempt + 1))
    else:
        assert last_exc is not None
        # Fall back from Upstash REST to TCP Redis if REST is configured but failing.
        if upstash is not None:
            logger.warning(
                'Upstash REST pipeline failed, falling back to REDIS_URL: %s',
                type(last_exc).__name__,
            )
            try:
                results = execute(force_tcp=True)
                backend = 'redis'
            except Exception as exc2:
                _record_store_error(exc2, path='redis_url', command='zset_pipeline')
                raise RuntimeError(
                    f'Upstash REST failed ({type(last_exc).__name__}); '
                    f'Redis TCP failed ({type(exc2).__name__})'
                ) from exc2
        else:
            raise last_exc

    # The trailing INCRBY returns the new daily total: update the local budget cache.
    _clear_store_cap_cooldown()
    if include_budget_expire:
        _mark_budget_day(budget_key)
    try:
        _note_budget_spend(int(results[-1]))
    except (TypeError, ValueError, IndexError):
        pass
    # A real request already touched Redis: opportunistically refresh the
    # /api/status snapshot (at most once every 10 minutes).
    try:
        from apps.core.status_snapshot import maybe_refresh

        maybe_refresh(now)
    except Exception:
        pass
    return [int(results[i * 4 + 2]) for i in range(len(checks))], backend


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
    *,
    redis_allowed: bool = True,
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
        'redis_budget': get_redis_budget_state(),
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


_CLONE_BAN_CACHE_TTL_SECONDS = 60
_clone_ban_cache_lock = threading.Lock()
_clone_ban_cache: dict[str, tuple[bool, float]] = {}


def _clone_ban_cache_get(actor: str) -> bool | None:
    now = time.time()
    with _clone_ban_cache_lock:
        entry = _clone_ban_cache.get(actor)
        if entry is None:
            return None
        banned, expires_at = entry
        if expires_at <= now:
            _clone_ban_cache.pop(actor, None)
            return None
        return banned


def _clone_ban_cache_set(actor: str, banned: bool) -> None:
    now = time.time()
    with _clone_ban_cache_lock:
        _clone_ban_cache[actor] = (banned, now + _CLONE_BAN_CACHE_TTL_SECONDS)
        if len(_clone_ban_cache) > 4096:
            for key in [k for k, (_, exp) in _clone_ban_cache.items() if exp <= now]:
                _clone_ban_cache.pop(key, None)


def reset_clone_ban_cache() -> None:
    """Clear the in-process clone-ban cache (for tests)."""
    with _clone_ban_cache_lock:
        _clone_ban_cache.clear()


def mark_clone_banned(client_ip: str | None, user_id: str | None = None) -> None:
    """Prime the in-process cache after a fresh ban so it applies immediately."""
    actors: list[str] = []
    if user_id:
        actors.append(f'rl:clone_ban:{_hash_component(str(user_id))}')
    if client_ip and client_ip != 'unknown':
        actors.append(f'rl:clone_ban:{_hash_component(client_ip)}')
    for actor in actors:
        _clone_ban_cache_set(actor, True)


def is_clone_banned(
    client_ip: str | None,
    user_id: str | None = None,
    *,
    trusted: bool = False,
) -> bool:
    """
    Check whether the actor (hashed UID or IP) holds an active honeypot ban in Redis.

    Results (banned or not) are cached in process for 60 seconds. When `trusted`
    is True (valid session + integrity token, no prior flag) only the UID key is
    looked up, never the IP. Always fails open when Redis is unavailable.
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

    actor = keys[0]
    cached = _clone_ban_cache_get(actor)
    if cached is not None:
        return cached

    lookup_keys = keys[:1] if (trusted and user_id) else keys
    try:
        from apps.core.redis_client import get_redis

        client = get_redis()
        if client is None:
            return False
        # Single MGET round trip for all actor keys (was one GET per key).
        raw_values = client.mget(lookup_keys)
        banned = False
        for raw in raw_values:
            if isinstance(raw, (bytes, bytearray)) and raw in (b'1', b'true'):
                banned = True
            elif isinstance(raw, str) and raw in ('1', 'true'):
                banned = True
            elif raw is True or (isinstance(raw, int) and not isinstance(raw, bool) and raw == 1):
                banned = True
        _clone_ban_cache_set(actor, banned)
        return banned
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

        # Bot cadence costs 2 Redis commands; skip it when the budget is critical.
        if getattr(settings, 'ENABLE_BOT_HEURISTICS', True) and _budget_mode() != 'critical':
            bot_result = evaluate_bot_heuristics(request, user_id=effective_uid, now=now)
            if bot_result.flagged:
                effective_limit = min(effective_limit, get_bot_expensive_limit())

    # A trusted actor (valid session + integrity token) only needs the UID ban key,
    # and cached "not banned" results avoid the lookup entirely for 60 seconds.
    trusted_actor = False
    if effective_uid:
        if config.name == 'EXPENSIVE':
            trusted_actor = integrity_passed
        else:
            try:
                from apps.core.client_integrity import extract_integrity_token, verify_integrity_token

                token = extract_integrity_token(request)
                if token:
                    valid, _reason, _payload = verify_integrity_token(token, request, effective_uid, now=now)
                    trusted_actor = bool(valid)
            except Exception:
                trusted_actor = False

    if is_clone_banned(client_ip, effective_uid, trusted=trusted_actor):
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
        window_reset = int(math.ceil(now + config.window_seconds))

        # Phase 1: per-user window only. A denied request stops here without any
        # daily-cap or global-breaker writes (4 commands instead of 12).
        try:
            window_counts, backend = _execute_window_checks(
                [(window_key, config.window_seconds, _WINDOW_COUNTER_TTL_SECONDS)], now
            )
        except Exception as exc:
            return _handle_backend_failure(
                config, effective_limit, key_prefix, now, exc,
                effective_uid=effective_uid,
                has_valid_integrity=has_valid_integrity,
            )

        window_count = window_counts[0]
        if window_count > effective_limit:
            _record_429_abuse(
                config.name, key_prefix, client_ip, effective_uid, now,
                redis_allowed=_budget_mode() != 'critical',
            )
            retry_after = max(1, window_reset - int(now))
            err_resp = rate_limit_response(
                retry_after=retry_after,
                limit=effective_limit,
                remaining=0,
                reset=window_reset,
            )
            return RateLimitResult(
                allowed=False,
                limit=effective_limit,
                remaining=0,
                reset=window_reset,
                retry_after=retry_after,
                tier=config.name,
                backend=backend,
                error_response=err_resp,
            )

        # Phase 2: daily cap + global breaker share one pipeline.
        second_checks: list[tuple[str, int, int]] = []
        if daily_key and daily_limit:
            second_checks.append((daily_key, secs_to_midnight + 60, _DAILY_COUNTER_TTL_SECONDS))
        second_checks.append(('rl:expensive_global:all', 60, _WINDOW_COUNTER_TTL_SECONDS))
        try:
            second_counts, backend = _execute_window_checks(second_checks, now)
        except Exception as exc:
            return _handle_backend_failure(
                config, global_cap, f'{key_prefix}:global_cb', now, exc,
                effective_uid=effective_uid,
                has_valid_integrity=has_valid_integrity,
            )

        if daily_key and daily_limit:
            daily_count = second_counts[0]
            if daily_count > daily_limit:
                _record_429_abuse(
                    config.name, f'{key_prefix}:daily', client_ip, effective_uid, now,
                    redis_allowed=_budget_mode() != 'critical',
                )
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
                    backend=backend,
                    error_response=err_resp,
                )

        global_count = second_counts[-1]
        if global_count > global_cap:
            retry_after = max(1, window_reset - int(now))
            logger.warning(
                'Global expensive circuit breaker open (limit=%d/min retry_after=%ds)',
                global_cap,
                retry_after,
                extra={
                    'event': 'expensive_circuit_breaker_open',
                    'tier': 'EXPENSIVE',
                    'prefix': _sanitize_key_prefix(key_prefix),
                    'global_limit': global_cap,
                    'retry_after': retry_after,
                    'status_code': 503,
                },
            )
            err_resp = rate_limit_response(
                retry_after=retry_after,
                limit=global_cap,
                remaining=0,
                reset=window_reset,
                message='Service temporarily busy — global capacity reached. Please retry shortly.',
                status_code=503,
            )
            return RateLimitResult(
                allowed=False,
                limit=global_cap,
                remaining=0,
                reset=window_reset,
                retry_after=retry_after,
                tier=config.name,
                backend=backend,
                error_response=err_resp,
            )

        return RateLimitResult(
            allowed=True,
            limit=effective_limit,
            remaining=max(0, effective_limit - window_count),
            reset=window_reset,
            retry_after=0,
            tier=config.name,
            backend=backend,
            error_response=None,
            integrity_refresh_token=integrity_refresh_token,
        )

    # Non-EXPENSIVE tiers:
    # - PUBLIC/GLOBAL are always pure in-process (zero Redis commands).
    # - Above 70% daily Redis budget (warning/critical/store_capped), WEBHOOK
    #   also shifts to in-process so Redis stays reserved for AUTH & EXPENSIVE.
    use_in_process = config.name in _IN_PROCESS_TIERS or (
        config.name == 'WEBHOOK' and _budget_mode() in ('warning', 'critical', 'store_capped')
    )
    if use_in_process:
        allowed, remaining, reset, retry_after, backend = _in_process_check(
            window_key, effective_limit, config.window_seconds, now
        )
    else:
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
        _record_429_abuse(
            config.name, key_prefix, client_ip, effective_uid, now,
            redis_allowed=_budget_mode() != 'critical',
        )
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
    reset_in_process_state()
    reset_redis_budget_state()
    reset_store_cap_cooldown()
    reset_clone_ban_cache()
    try:
        from apps.core.status_snapshot import reset_status_snapshot

        # Warm the gate so test pipelines do not trigger a status snapshot collection.
        reset_status_snapshot(warm=True)
    except Exception:
        pass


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
    'get_redis_budget_state',
    'reset_redis_budget_state',
    'get_redis_daily_budget',
    'reset_in_process_state',
    'reset_clone_ban_cache',
    'RateLimitReset',
]
