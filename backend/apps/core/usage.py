# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Daily free-tier usage tracking and automatic protective mode (zero PII).

Tracks anonymous daily counters keyed by UTC date in Redis (`INCR`/`EXPIRE 48h`,
fail-open) with a thread-safe in-memory fallback. Optional per-actor tracking
hashes UIDs via `sha256[:12]` so no raw UIDs, emails, or secrets are ever stored.
"""
from datetime import datetime, timezone
import logging
import os
import threading

from apps.core.logging_utils import hash_uid
from apps.core.redis_client import get_redis

logger = logging.getLogger(__name__)

_TTL_SECONDS = 48 * 3600
WARNING_THRESHOLD_PERCENT = 80.0
PROTECTIVE_THRESHOLD_PERCENT = 95.0

DEFAULT_DAILY_LIMITS = {
    'ai': 400,
    'redis': 16666,
    'firestore_reads': 50000,
    'firestore_writes': 20000,
}

VALID_METRICS = (
    'ai_calls',
    'redis_commands',
    'firestore_reads',
    'firestore_writes',
)

SUMMARY_METRIC_MAP = {
    'ai': 'ai_calls',
    'redis': 'redis_commands',
    'firestore_reads': 'firestore_reads',
    'firestore_writes': 'firestore_writes',
}

_local_lock = threading.Lock()
_local_counts = {}
_recording_guard = threading.local()


def _utc_day(day=None):
    if day:
        return str(day)
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')


def _global_key(metric_name, day=None):
    return f"usage:daily:{metric_name}:{_utc_day(day)}"


def _actor_key(metric_name, uid_hash, day=None):
    return f"usage:actor:{_utc_day(day)}:{uid_hash}:{metric_name}"


def _parse_positive_int_env(env_name, default):
    raw = os.getenv(env_name, '').strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def get_daily_limits():
    """Return configured daily free-tier limits for AI, Redis, and Firestore."""
    return {
        'ai': _parse_positive_int_env('AI_DAILY_GLOBAL_BUDGET', DEFAULT_DAILY_LIMITS['ai']),
        'redis': _parse_positive_int_env('UPSTASH_DAILY_COMMAND_LIMIT', DEFAULT_DAILY_LIMITS['redis']),
        'firestore_reads': _parse_positive_int_env(
            'FIRESTORE_DAILY_READ_LIMIT', DEFAULT_DAILY_LIMITS['firestore_reads']
        ),
        'firestore_writes': _parse_positive_int_env(
            'FIRESTORE_DAILY_WRITE_LIMIT', DEFAULT_DAILY_LIMITS['firestore_writes']
        ),
    }


def get_protective_max_tokens():
    """Return the capped AI max_tokens value used during protective mode (>= 95%)."""
    cap = _parse_positive_int_env('AI_PROTECTIVE_MAX_TOKENS', 1024)
    return max(256, cap)


def _increment_counter(key, amount):
    """Increment a single counter in Redis directly (no wrapper recursion) or local fallback."""
    r = get_redis()
    if r is not None:
        try:
            new_val = r.incr(key) if amount == 1 else r.incrby(key, amount)
            if isinstance(new_val, int) and not isinstance(new_val, bool) and new_val <= amount:
                r.expire(key, _TTL_SECONDS)
            return new_val if isinstance(new_val, int) and not isinstance(new_val, bool) else amount
        except Exception as exc:
            logger.debug(f"Usage counter Redis fallback for {key}: {exc}")

    with _local_lock:
        updated = _local_counts.get(key, 0) + amount
        _local_counts[key] = updated
        return updated


def _read_counter(key):
    """Read a counter from Redis directly with fail-open fallback to in-memory storage."""
    r = get_redis()
    if r is not None:
        try:
            val = r.get(key)
            return int(val) if val is not None else 0
        except Exception as exc:
            logger.debug(f"Usage read Redis fallback for {key}: {exc}")

    with _local_lock:
        return int(_local_counts.get(key, 0))


def record_usage(metric_name, amount=1, uid=None):
    """
    Increment today's UTC daily counter for `metric_name` (fail-open).

    When `uid` is provided, only its non-reversible `sha256[:12]` hash is used
    for the per-actor counter key. Guarded against recursive Redis counting.
    """
    if metric_name not in VALID_METRICS:
        raise ValueError(f"Unsupported usage metric: {metric_name}")
    qty = int(amount)
    if qty <= 0:
        return 0
    if getattr(_recording_guard, 'active', False):
        return 0

    _recording_guard.active = True
    try:
        day = _utc_day()
        total = _increment_counter(_global_key(metric_name, day), qty)
        uid_hash = hash_uid(uid)
        if uid_hash:
            _increment_counter(_actor_key(metric_name, uid_hash, day), qty)
        return total
    except Exception as exc:
        logger.debug(f"Usage recording failed open for {metric_name}: {exc}")
        return 0
    finally:
        _recording_guard.active = False


def record_ai_call(amount=1, uid=None):
    """Record daily AI call count (and optional hashed actor counter)."""
    return record_usage('ai_calls', amount=amount, uid=uid)


def record_redis_commands(amount=1):
    """Record daily Redis command count."""
    return record_usage('redis_commands', amount=amount)


def record_firestore_reads(amount=1, uid=None):
    """Record daily Firestore document read count."""
    return record_usage('firestore_reads', amount=amount, uid=uid)


def record_firestore_writes(amount=1, uid=None):
    """Record daily Firestore document write count."""
    return record_usage('firestore_writes', amount=amount, uid=uid)


def get_daily_usage(metric_name, day=None):
    """Read today's (or given UTC date's) global counter for `metric_name`."""
    if metric_name not in VALID_METRICS:
        raise ValueError(f"Unsupported usage metric: {metric_name}")
    return _read_counter(_global_key(metric_name, day))


def get_actor_daily_usage(metric_name, uid, day=None):
    """Read today's per-actor counter using only the hashed `sha256[:12]` UID."""
    if metric_name not in VALID_METRICS:
        raise ValueError(f"Unsupported usage metric: {metric_name}")
    uid_hash = hash_uid(uid)
    if not uid_hash:
        return 0
    return _read_counter(_actor_key(metric_name, uid_hash, day))


def get_usage_status_summary(day=None):
    """
    Compute daily free-tier usage percentages, warning (>= 80%), and
    protective_mode (>= 95%) status for `/api/status` and `ai_client`.
    """
    target_day = _utc_day(day)
    limits = get_daily_limits()
    counts = {
        summary_key: get_daily_usage(metric_name, day=target_day)
        for summary_key, metric_name in SUMMARY_METRIC_MAP.items()
    }
    percentages = {}
    for key, limit in limits.items():
        if limit > 0:
            percentages[key] = round((counts[key] / limit) * 100.0, 2)
        else:
            percentages[key] = 0.0

    max_percent = max(percentages.values()) if percentages else 0.0
    highest_metric = max(percentages, key=percentages.get) if max_percent > 0 else None
    warning = max_percent >= WARNING_THRESHOLD_PERCENT
    protective_mode = max_percent >= PROTECTIVE_THRESHOLD_PERCENT

    if protective_mode:
        message = (
            "High daily free-tier demand — protective mode is active with concise AI "
            "responses to keep the service available for everyone."
        )
    elif warning:
        message = (
            "High daily free-tier demand today — service is operating normally while "
            "approaching daily capacity."
        )
    else:
        message = None

    return {
        'date': target_day,
        'limits': limits,
        'counts': counts,
        'percentages': percentages,
        'max_percent': max_percent,
        'warning': warning,
        'protective_mode': protective_mode,
        'highest_metric': highest_metric,
        'message': message,
    }


def is_protective_mode():
    """Return True when any free-tier daily quota is at or above 95% (fails open)."""
    try:
        return bool(get_usage_status_summary().get('protective_mode', False))
    except Exception:
        return False


def reset_local_usage():
    """Clear in-memory fallback usage counters (primarily for test isolation)."""
    with _local_lock:
        _local_counts.clear()
