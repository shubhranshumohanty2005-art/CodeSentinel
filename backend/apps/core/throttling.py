"""DRF throttling classes backed by Redis with safe in-memory fallback and Retry-After support."""
import os
import threading
import time
from rest_framework.throttling import SimpleRateThrottle


class ResilientRateThrottle(SimpleRateThrottle):
    """
    Base throttle keyed by verified Firebase `request.user_id` (or client IP),
    with an in-process sliding window fallback if Django's Redis cache is unreachable.
    """
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def get_cache_key(self, request, view):
        user_id = getattr(request, 'user_id', None)
        ident = user_id or self.get_ident(request)
        return self.cache_format % {'scope': self.scope, 'ident': ident}

    def allow_request(self, request, view):
        if self.rate is None:
            return True
        try:
            return super().allow_request(request, view)
        except Exception:
            return self._allow_request_local(request, view)

    def _allow_request_local(self, request, view):
        if self.rate is None:
            return True
        self.key = self.get_cache_key(request, view)
        if self.key is None:
            return True
        self.num_requests, self.duration = self.parse_rate(self.rate)
        now = time.time()
        with self._fallback_lock:
            history = [t for t in self._fallback_history.get(self.key, []) if t > now - self.duration]
            if len(history) >= self.num_requests:
                self.history = history
                self.now = now
                self._fallback_history[self.key] = history
                return False
            history.insert(0, now)
            self._fallback_history[self.key] = history
            self.history = history
            self.now = now
            return True


class AIGenerationHourlyThrottle(ResilientRateThrottle):
    """Per-user hourly throttle for AI endpoints (default: 10/hour)."""
    scope = 'ai_hourly'

    def get_rate(self):
        return os.getenv('AI_RATE_LIMIT_HOURLY', '10/hour')


class AIGenerationDailyThrottle(ResilientRateThrottle):
    """Per-user daily throttle for AI endpoints (default: 50/day)."""
    scope = 'ai_daily'

    def get_rate(self):
        return os.getenv('AI_RATE_LIMIT_DAILY', '50/day')


class IPBurstRateThrottle(SimpleRateThrottle):
    """Per-IP burst limit across API routes to protect against unauthenticated floods."""
    scope = 'ip_burst'
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def get_rate(self):
        return os.getenv('API_IP_RATE_LIMIT', '120/min')

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}

    def allow_request(self, request, view):
        if self.rate is None:
            return True
        try:
            return super().allow_request(request, view)
        except Exception:
            return True


# Backwards-compatible alias kept for any existing imports
AIGenerationRateThrottle = AIGenerationHourlyThrottle
