# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
In-process snapshot of the data served by GET /api/status.

The status endpoint is polled by uptime workflows and monitoring, so it must
cost zero Redis commands. Values are therefore refreshed opportunistically
from real traffic: after a request has already executed a Redis pipeline, the
snapshot is refreshed at most once every 10 minutes. Until a snapshot exists,
callers get explicit "unknown" fields instead of a Redis query.
"""
from __future__ import annotations

import copy
import logging
import threading
import time

logger = logging.getLogger(__name__)

SNAPSHOT_TTL_SECONDS = 600

_lock = threading.Lock()
_snapshot: dict | None = None
_last_refresh = float('-inf')

_PROVIDER_NAMES = ('nvidia', 'gemini', 'groq')


def _unknown_snapshot() -> dict:
    """Explicit unknown payload used before any real traffic has refreshed the snapshot."""
    return {
        'available': False,
        'ai': {
            'enabled': None,
            'daily_budget': None,
            'daily_used': None,
            'quota_exhausted': None,
            'open_circuits': [],
        },
        'providers': {
            name: {'status': 'unknown', 'used': None, 'cap': None, 'percent': None}
            for name in _PROVIDER_NAMES
        },
        'metrics': {'signups_today': None, 'analyses_today': None},
        'usage': {
            'date': None,
            'limits': {},
            'counts': {},
            'percentages': {},
            'max_percent': None,
            'warning': None,
            'protective_mode': None,
            'highest_metric': None,
            'message': 'Usage data unavailable: no recent Redis activity.',
        },
        'captured_at': None,
    }


def _collect() -> dict:
    """Read the status values from Redis-backed sources (only called on refresh)."""
    from apps.ai.ai_client import get_ai_guard_status
    from apps.ai.provider_quota import get_provider_health_summary
    from apps.core import metrics
    from apps.core.usage import get_usage_status_summary

    return {
        'available': True,
        'ai': get_ai_guard_status(),
        'providers': get_provider_health_summary(),
        'metrics': {
            'signups_today': metrics.get_daily_count('signups'),
            'analyses_today': metrics.get_daily_count('analyses'),
        },
        'usage': get_usage_status_summary(),
        'captured_at': time.time(),
    }


def maybe_refresh(now: float | None = None) -> bool:
    """
    Refresh the snapshot if 10 minutes have passed since the last refresh.

    Call this only after a request already touched Redis successfully, so the
    status endpoint never causes Redis traffic itself. Returns True if refreshed.
    """
    global _snapshot, _last_refresh

    current = time.time() if now is None else now
    with _lock:
        if current - _last_refresh < SNAPSHOT_TTL_SECONDS:
            return False
        # Claim the refresh slot before doing the work to avoid a stampede.
        _last_refresh = current

    try:
        data = _collect()
    except Exception as exc:
        logger.debug('Status snapshot refresh failed open: %s', type(exc).__name__)
        return False

    with _lock:
        _snapshot = data
    return True


def get_status_snapshot() -> dict:
    """Return the last snapshot, or explicit unknown fields when none exists (no Redis)."""
    with _lock:
        snapshot = copy.deepcopy(_snapshot) if _snapshot is not None else None
    return snapshot if snapshot is not None else _unknown_snapshot()


def reset_status_snapshot(warm: bool = False) -> None:
    """
    Clear the snapshot and refresh timer (for tests).

    `warm=True` also treats the snapshot as freshly refreshed, so subsequent
    Redis pipelines in the same test do not trigger a collection.
    """
    global _snapshot, _last_refresh
    with _lock:
        _snapshot = None
        _last_refresh = time.time() if warm else float('-inf')
