# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Short-TTL Redis JSON cache and thread-safe singleflight request deduplication."""
import hashlib
import json
import logging
import re
import threading
from apps.core.redis_client import cache_get_json, cache_set_json

logger = logging.getLogger(__name__)

_SAFE_PREFIX_RE = re.compile(r'[^A-Za-z0-9:_-]+')


class _Flight:
    __slots__ = ('event', 'value', 'error')

    def __init__(self):
        self.event = threading.Event()
        self.value = None
        self.error = None


class SingleFlight:
    """Thread-safe per-key leader/follower coordinator preventing duplicate concurrent work."""

    def __init__(self, max_keys: int = 1024):
        self._max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._inflight: dict[str, _Flight] = {}

    def do(self, key: str, fn, *, max_wait_seconds: float = 20.0):
        """Execute ``fn`` once per concurrent ``key``; followers wait for the leader result."""
        flight = None
        is_leader = False
        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None:
                flight = existing
            elif len(self._inflight) < self._max_keys:
                flight = _Flight()
                self._inflight[key] = flight
                is_leader = True
            else:
                # Bounded capacity reached: run directly without unbounded map growth.
                is_leader = True

        if not is_leader:
            if not flight.event.wait(timeout=max_wait_seconds):
                raise TimeoutError(f'Timed out waiting for in-flight call ({max_wait_seconds:.1f}s)')
            if flight.error is not None:
                raise flight.error
            return flight.value

        if flight is None:
            return fn()

        try:
            value = fn()
            flight.value = value
            return value
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(key) is flight:
                    self._inflight.pop(key, None)
            flight.event.set()


_default_singleflight = SingleFlight()


def build_safe_call_key(prefix: str, *parts) -> str:
    """Build a deterministic SHA-256 Redis key without embedding raw prompts or secrets."""
    safe_prefix = _SAFE_PREFIX_RE.sub('_', str(prefix or 'call')).strip(':') or 'call'
    payload = json.dumps(parts, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')
    digest = hashlib.sha256(payload).hexdigest()
    return f'{safe_prefix}:{digest}'


def deduped_cached_call(
    cache_key: str,
    ttl_seconds: int,
    fn,
    *,
    max_wait_seconds: float = 20.0,
    singleflight: SingleFlight | None = None,
):
    """
    Execute an expensive JSON-returning callable with:
      1) Fail-open Redis JSON cache lookup.
      2) In-process singleflight deduplication for concurrent identical misses.
      3) Short-TTL Redis cache write on success only (exceptions are never cached).
    """
    ttl = max(0, int(ttl_seconds))
    if ttl > 0:
        try:
            cached = cache_get_json(cache_key)
        except Exception as exc:
            logger.warning(f'deduped_cached_call cache read failed (fail-open): {exc}')
            cached = None
        if cached is not None:
            return cached

    coordinator = singleflight if singleflight is not None else _default_singleflight

    def _load_and_cache():
        result = fn()
        if ttl > 0 and result is not None:
            try:
                # Verify JSON-serializability before caching (fail-open if Redis/serialization fails).
                json.dumps(result)
                cache_set_json(cache_key, result, ttl)
            except Exception as exc:
                logger.warning(f'deduped_cached_call cache write skipped: {exc}')
        return result

    return coordinator.do(cache_key, _load_and_cache, max_wait_seconds=max_wait_seconds)
