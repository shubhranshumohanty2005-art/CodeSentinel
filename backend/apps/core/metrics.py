# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Anonymous aggregate daily usage counters (zero PII) backed by Redis."""
from datetime import datetime, timezone
import threading
from apps.core.redis_client import get_redis

_TTL_SECONDS = 7 * 24 * 3600
_local_lock = threading.Lock()
_local_counts = {}


def _today_key(metric_name):
    day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    return f"metrics:{metric_name}:{day}"


def increment(metric_name, amount=1):
    """Increment today's anonymous counter for `metric_name`."""
    key = _today_key(metric_name)
    r = get_redis()
    if r:
        try:
            pipe = r.pipeline()
            pipe.incrby(key, amount)
            pipe.expire(key, _TTL_SECONDS)
            pipe.execute()
            return
        except Exception:
            pass

    with _local_lock:
        _local_counts[key] = _local_counts.get(key, 0) + amount


def get_daily_count(metric_name):
    """Read today's anonymous counter for `metric_name`."""
    key = _today_key(metric_name)
    r = get_redis()
    if r:
        try:
            val = r.get(key)
            if val is not None:
                return int(val)
        except Exception:
            pass

    with _local_lock:
        return int(_local_counts.get(key, 0))
