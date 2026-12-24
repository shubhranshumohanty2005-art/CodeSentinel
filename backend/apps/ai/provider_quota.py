# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Per-provider daily AI quota tracking and health summary.

Tracks daily call counters for NVIDIA NIM, Gemini, and Groq in Redis keyed by
UTC date (`ai:prov_quota:<provider>:<YYYY-MM-DD>`) with TTL until UTC midnight
plus one hour. Fails open with an in-memory fallback when Redis is unavailable.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
import os
import threading
import time

from django.conf import settings

from apps.core.redis_client import get_redis

logger = logging.getLogger(__name__)

PROVIDERS = ('nvidia', 'gemini', 'groq')
KEY_PREFIX = 'ai:prov_quota'
_EXTRA_TTL_SECONDS = 3600
_HEALTH_CACHE_TTL_SECONDS = 30.0
_DEFAULT_WARNING_RATIO = 0.8

_PROVIDER_CAP_DEFAULTS = {
    'nvidia': 150,
    'gemini': 150,
    'groq': 100,
}

_PROVIDER_CAP_SETTINGS = {
    'nvidia': 'AI_CAP_NVIDIA_DAILY',
    'gemini': 'AI_CAP_GEMINI_DAILY',
    'groq': 'AI_CAP_GROQ_DAILY',
}

_local_lock = threading.Lock()
_local_counts: dict[str, int] = {}
_firestore_hydrated_days: set[str] = set()

_health_cache_lock = threading.Lock()
_health_cache_value: dict[str, dict] | None = None
_health_cache_expires_at = 0.0


def _normalize_provider(provider: str) -> str:
    name = str(provider or '').strip().lower()
    if name not in _PROVIDER_CAP_DEFAULTS:
        raise ValueError(f'Unsupported AI provider: {provider}')
    return name


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_day(now: datetime | None = None) -> str:
    dt = now if now is not None else _utc_now()
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%d')


def seconds_until_utc_midnight(now: datetime | None = None) -> int:
    """Return positive seconds remaining until the next UTC midnight."""
    dt = (now if now is not None else _utc_now()).astimezone(timezone.utc)
    next_midnight = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int(math.ceil((next_midnight - dt).total_seconds())))


def _quota_ttl_seconds(now: datetime | None = None) -> int:
    """TTL until the next UTC midnight plus one hour buffer."""
    return seconds_until_utc_midnight(now) + _EXTRA_TTL_SECONDS


def _quota_key(provider: str, now: datetime | None = None) -> str:
    return f'{KEY_PREFIX}:{provider}:{_utc_day(now)}'


def get_provider_cap(provider: str) -> int:
    """Return configured daily hard cap for `provider`."""
    name = _normalize_provider(provider)
    setting_name = _PROVIDER_CAP_SETTINGS[name]
    default = _PROVIDER_CAP_DEFAULTS[name]
    raw = getattr(settings, setting_name, None)
    if raw is None:
        raw = os.getenv(setting_name)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        value = int(str(raw).strip())
        return value if value >= 0 else default
    except (TypeError, ValueError):
        return default


def get_warning_ratio() -> float:
    """Return quota warning threshold ratio in (0.0, 1.0], defaulting to 0.8."""
    raw = getattr(settings, 'AI_QUOTA_WARNING_RATIO', None)
    if raw is None:
        raw = os.getenv('AI_QUOTA_WARNING_RATIO')
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return _DEFAULT_WARNING_RATIO
    try:
        ratio = float(str(raw).strip())
    except (TypeError, ValueError):
        return _DEFAULT_WARNING_RATIO
    if 0.0 < ratio <= 1.0:
        return ratio
    return _DEFAULT_WARNING_RATIO


def _hydrate_from_firestore_once(day: str) -> None:
    """
    One-time startup read of provider quota counters from Firestore per UTC day.

    Never writes to Firestore per request and fails open silently if unavailable.
    """
    with _local_lock:
        if day in _firestore_hydrated_days:
            return
        _firestore_hydrated_days.add(day)
    try:
        from apps.core import firestore_client as db

        client = db._get_firestore_client()
        if client is None:
            return
        doc = client.collection('system_metrics').document(f'provider_quota_{day}').get()
        if not getattr(doc, 'exists', False):
            return
        data = doc.to_dict() or {}
        with _local_lock:
            for provider in PROVIDERS:
                raw = data.get(provider)
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    key = f'{KEY_PREFIX}:{provider}:{day}'
                    _local_counts[key] = max(_local_counts.get(key, 0), raw)
    except Exception as exc:
        logger.debug('Provider quota Firestore startup hydration skipped: %s', type(exc).__name__)


def _read_provider_count(provider: str, now: datetime | None = None) -> int:
    day = _utc_day(now)
    key = f'{KEY_PREFIX}:{provider}:{day}'
    r = get_redis()
    if r is not None:
        try:
            raw = r.get(key)
            if raw is not None:
                return int(raw)
        except Exception as exc:
            logger.debug('Provider quota Redis read failed open for %s: %s', provider, type(exc).__name__)
    _hydrate_from_firestore_once(day)
    with _local_lock:
        return int(_local_counts.get(key, 0))


def _increment_provider_count(provider: str, now: datetime | None = None) -> int:
    key = _quota_key(provider, now=now)
    ttl = _quota_ttl_seconds(now=now)
    r = get_redis()
    if r is not None:
        try:
            pipe = r.pipeline(transaction=True)
            pipe.incr(key)
            pipe.expire(key, ttl)
            results = pipe.execute()
            if results and results[0] is not None and not isinstance(results[0], bool):
                return int(results[0])
            return 1
        except Exception as exc:
            logger.debug('Provider quota Redis write failed open for %s: %s', provider, type(exc).__name__)
            return 0

    with _local_lock:
        updated = _local_counts.get(key, 0) + 1
        _local_counts[key] = updated
        return updated


def _compute_percent(used: int, cap: int) -> float:
    if cap <= 0:
        return 100.0
    return round((used / cap) * 100.0, 2)


def invalidate_health_cache() -> None:
    """Clear the 30-second in-process provider health summary cache."""
    global _health_cache_value, _health_cache_expires_at
    with _health_cache_lock:
        _health_cache_value = None
        _health_cache_expires_at = 0.0


def reset_local_provider_quota() -> None:
    """Clear in-memory fallback counters and cached health summary (for tests)."""
    with _local_lock:
        _local_counts.clear()
        _firestore_hydrated_days.clear()
    invalidate_health_cache()


def check_provider_available(provider: str) -> tuple[bool, int, int, int]:
    """
    Check whether `provider` still has remaining daily quota.

    Returns `(allowed, used, cap, retry_after_seconds)`. Fails open when Redis
    errors so transient cache outages never block AI generation.
    """
    name = _normalize_provider(provider)
    now = _utc_now()
    cap = get_provider_cap(name)
    used = _read_provider_count(name, now=now)
    if used < cap:
        return True, used, cap, 0
    return False, used, cap, seconds_until_utc_midnight(now)


def record_provider_usage(provider: str) -> int:
    """
    Atomically increment today's UTC usage counter for `provider` (pipeline INCR + EXPIRE).

    Emits a structured warning log when crossing the warning ratio (default 80%)
    and when reaching 100% of the configured daily cap.
    """
    name = _normalize_provider(provider)
    now = _utc_now()
    cap = get_provider_cap(name)
    used = _increment_provider_count(name, now=now)
    invalidate_health_cache()

    if used <= 0:
        return 0

    pct = _compute_percent(used, cap)
    if cap <= 0:
        if used == 1:
            logger.warning(
                'AI provider daily quota reached for %s (%d/%d, %.1f%%)',
                name,
                used,
                cap,
                pct,
                extra={
                    'event': 'ai_quota_warning',
                    'provider': name,
                    'used': used,
                    'cap': cap,
                    'percent': pct,
                },
            )
        return used

    warning_ratio = get_warning_ratio()
    warning_threshold = max(1, math.ceil(cap * warning_ratio))

    if used == cap:
        logger.warning(
            'AI provider daily quota reached for %s (%d/%d, %.1f%%)',
            name,
            used,
            cap,
            pct,
            extra={
                'event': 'ai_quota_warning',
                'provider': name,
                'used': used,
                'cap': cap,
                'percent': pct,
            },
        )
    elif used == warning_threshold:
        logger.warning(
            'AI provider daily quota approaching cap for %s (%d/%d, %.1f%%)',
            name,
            used,
            cap,
            pct,
            extra={
                'event': 'ai_quota_warning',
                'provider': name,
                'used': used,
                'cap': cap,
                'percent': pct,
            },
        )
    return used


def _decrement_provider_count(provider: str, amount: int = 1, now: datetime | None = None) -> int:
    delta = max(0, int(amount))
    if delta == 0:
        return _read_provider_count(provider, now=now)

    key = _quota_key(provider, now=now)
    ttl = _quota_ttl_seconds(now=now)
    r = get_redis()
    if r is not None:
        try:
            new_val = int(r.decrby(key, delta))
            if new_val < 0:
                r.setex(key, ttl, '0')
                return 0
            return new_val
        except Exception as exc:
            logger.debug('Provider quota Redis refund failed open for %s: %s', provider, type(exc).__name__)
            return 0

    with _local_lock:
        updated = max(0, int(_local_counts.get(key, 0)) - delta)
        _local_counts[key] = updated
        return updated


def refund_provider_usage(provider: str, amount: int = 1) -> int:
    """
    Decrement today's UTC usage counter for `provider`, clamped at >= 0.

    Invalidates the health summary cache and fails open when Redis errors.
    """
    name = _normalize_provider(provider)
    now = _utc_now()
    updated = _decrement_provider_count(name, amount=amount, now=now)
    invalidate_health_cache()
    return updated


def _is_provider_circuit_open(provider: str) -> bool:
    try:
        from apps.ai.ai_client import _is_circuit_open
        return bool(_is_circuit_open(provider))
    except Exception:
        return False


def get_provider_health_summary() -> dict[str, dict]:
    """
    Return a 30s-cached, secret-free health/quota summary for all AI providers.

    Shape:
        {
            '<provider>': {
                'status': 'ok' | 'warning' | 'capped' | 'circuit_open',
                'used': int,
                'cap': int,
                'percent': float,
            },
            ...
        }
    """
    global _health_cache_value, _health_cache_expires_at
    now_mono = time.monotonic()
    with _health_cache_lock:
        if _health_cache_value is not None and now_mono < _health_cache_expires_at:
            return {k: dict(v) for k, v in _health_cache_value.items()}

    now = _utc_now()
    warning_ratio = get_warning_ratio()
    summary: dict[str, dict] = {}
    for name in PROVIDERS:
        cap = get_provider_cap(name)
        used = _read_provider_count(name, now=now)
        pct = _compute_percent(used, cap)
        if _is_provider_circuit_open(name):
            status = 'circuit_open'
        elif cap <= 0 or used >= cap:
            status = 'capped'
        elif (used / cap) >= warning_ratio:
            status = 'warning'
        else:
            status = 'ok'
        summary[name] = {
            'status': status,
            'used': used,
            'cap': cap,
            'percent': pct,
        }

    with _health_cache_lock:
        _health_cache_value = {k: dict(v) for k, v in summary.items()}
        _health_cache_expires_at = now_mono + _HEALTH_CACHE_TTL_SECONDS

    return summary


def __getattr__(name: str):
    if name == 'AllProvidersCappedError':
        from apps.ai.ai_client import AllProvidersCappedError
        return AllProvidersCappedError
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
