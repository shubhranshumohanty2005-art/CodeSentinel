"""DRF throttling classes and public-endpoint rate-limit middleware backed by Redis with safe in-memory fallback."""
import logging
import os
import threading
import time
from django.http import JsonResponse
from rest_framework.throttling import SimpleRateThrottle

logger = logging.getLogger(__name__)

_MAX_FALLBACK_KEYS = 4096


def _prune_fallback_history(history_dict, now, max_age=3600):
    """Bound in-memory fallback dict size by evicting stale or oldest keys."""
    if len(history_dict) <= _MAX_FALLBACK_KEYS:
        return
    cutoff = now - max_age
    stale = [k for k, vals in history_dict.items() if not vals or vals[0] <= cutoff]
    for k in stale:
        history_dict.pop(k, None)
    if len(history_dict) > _MAX_FALLBACK_KEYS:
        for k in list(history_dict.keys())[:len(history_dict) - _MAX_FALLBACK_KEYS]:
            history_dict.pop(k, None)


class ResilientRateThrottle(SimpleRateThrottle):
    """
    Base throttle keyed by verified Firebase `request.user_id` (or client IP),
    with an in-process sliding window fallback if Django's Redis cache is unreachable.
    """
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def __init__(self):
        try:
            super().__init__()
        except Exception as exc:
            logger.warning(
                'Invalid throttle rate for scope=%s (failing open): %s',
                getattr(self, 'scope', 'unknown'),
                type(exc).__name__,
            )
            self.rate = None
            self.num_requests = None
            self.duration = None

    @classmethod
    def clear_fallback_history(cls):
        """Clear in-process fallback rate-limit history (intended for tests)."""
        with cls._fallback_lock:
            cls._fallback_history.clear()

    def get_cache_key(self, request, view):
        user_id = getattr(request, 'user_id', None)
        ident = user_id or self.get_ident(request)
        return self.cache_format % {'scope': self.scope, 'ident': ident}

    def allow_request(self, request, view):
        if self.rate is None:
            return True
        try:
            return super().allow_request(request, view)
        except Exception as exc:
            logger.debug('Redis throttle error for scope=%s (using local fallback): %s', self.scope, type(exc).__name__)
            return self._allow_request_local(request, view)

    def _allow_request_local(self, request, view):
        if self.rate is None:
            return True
        try:
            self.key = self.get_cache_key(request, view)
            if self.key is None:
                return True
            parsed = self.parse_rate(self.rate)
            self.num_requests, self.duration = parsed
            if not self.num_requests or not self.duration:
                return True
        except Exception as exc:
            logger.warning(
                'Invalid throttle configuration for scope=%s (failing open): %s',
                self.scope,
                type(exc).__name__,
            )
            return True

        now = time.time()
        with self._fallback_lock:
            _prune_fallback_history(self._fallback_history, now, max_age=max(3600, int(self.duration)))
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
    """Per-user daily throttle for AI endpoints (default: 25/day)."""
    scope = 'ai_daily'

    def get_rate(self):
        return os.getenv('AI_RATE_LIMIT_DAILY', '25/day')


class AIGenerationIPHourlyThrottle(ResilientRateThrottle):
    """Per-IP hourly throttle for AI endpoints to prevent multi-account abuse (default: 40/hour)."""
    scope = 'ai_ip_hourly'
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def get_rate(self):
        return os.getenv('AI_IP_RATE_LIMIT_HOURLY', '40/hour')

    def get_cache_key(self, request, view):
        ident = self.get_ident(request) or 'unknown'
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class AuthDataUserThrottle(ResilientRateThrottle):
    """Per-user throttle for sensitive `/api/auth/data/*` endpoints (default: 15/hour)."""
    scope = 'auth_data_user'
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def get_rate(self):
        return os.getenv('AUTH_DATA_USER_RATE_LIMIT', '15/hour')

    def get_cache_key(self, request, view):
        user_id = getattr(request, 'user_id', None)
        ident = user_id or self.get_ident(request) or 'unknown'
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class AuthDataIPThrottle(ResilientRateThrottle):
    """Per-IP throttle for sensitive `/api/auth/data/*` endpoints (default: 30/hour)."""
    scope = 'auth_data_ip'
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def get_rate(self):
        return os.getenv('AUTH_DATA_IP_RATE_LIMIT', '30/hour')

    def get_cache_key(self, request, view):
        ident = self.get_ident(request) or 'unknown'
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class IPBurstRateThrottle(ResilientRateThrottle):
    """Per-IP burst limit across API routes to protect against unauthenticated and authenticated floods."""
    scope = 'ip_burst'
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def get_rate(self):
        return os.getenv('API_IP_RATE_LIMIT', '120/min')

    def get_cache_key(self, request, view):
        ident = self.get_ident(request) or 'unknown'
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class UserBurstRateThrottle(ResilientRateThrottle):
    """Per-authenticated-user burst limit across API routes."""
    scope = 'user_burst'
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def get_rate(self):
        return os.getenv('API_USER_RATE_LIMIT', '120/min')

    def get_cache_key(self, request, view):
        user_id = getattr(request, 'user_id', None)
        if not user_id:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': user_id}


class _PublicEndpointIPThrottle(ResilientRateThrottle):
    """Per-IP rate limiter for public/unauthenticated Django views and auth session creation."""
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def __init__(self, scope_name, rate_str):
        self.scope = scope_name
        self._configured_rate = rate_str
        super().__init__()

    def get_rate(self):
        return self._configured_rate

    def get_cache_key(self, request, view):
        ident = self.get_ident(request) or 'unknown'
        return self.cache_format % {'scope': self.scope, 'ident': ident}


class PublicEndpointRateLimitMiddleware:
    """
    Enforce per-IP rate limits on unauthenticated public endpoints
    (/api/auth/session/, /api/status, /api/health), including plain Django views.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    @classmethod
    def clear_fallback_history(cls):
        with _PublicEndpointIPThrottle._fallback_lock:
            _PublicEndpointIPThrottle._fallback_history.clear()

    def _resolve_policy(self, request):
        path = request.path.rstrip('/')
        if path == '/api/auth/session':
            return 'auth_session', os.getenv('AUTH_SESSION_RATE_LIMIT', '10/min')
        if path == '/api/csp-report':
            return 'csp_report', os.getenv('CSP_REPORT_RATE_LIMIT', '30/min')
        if path == '/api/status':
            return 'public_status', os.getenv('PUBLIC_STATUS_RATE_LIMIT', '60/min')
        if path == '/api/health':
            if 'deep=true' in request.META.get('QUERY_STRING', '').lower():
                return 'health_deep', os.getenv('HEALTH_DEEP_RATE_LIMIT', '15/min')
            return 'health', os.getenv('HEALTH_RATE_LIMIT', '120/min')
        return None, None

    def __call__(self, request):
        scope, rate = self._resolve_policy(request)
        if scope and rate:
            try:
                throttle = _PublicEndpointIPThrottle(scope, rate)
                if not throttle.allow_request(request, None):
                    wait_sec = max(1, int(throttle.wait() or 60))
                    response = JsonResponse(
                        {
                            'error': True,
                            'code': 'RATE_LIMITED',
                            'message': f'Rate limit exceeded. Try again in {wait_sec} seconds.',
                            'retry_after': wait_sec,
                            'status_code': 429,
                        },
                        status=429,
                    )
                    response['Retry-After'] = str(wait_sec)
                    return response
            except Exception as exc:
                logger.warning('Public rate limit check failed open (scope=%s): %s', scope, type(exc).__name__)
        return self.get_response(request)


# Backwards-compatible alias kept for any existing imports
AIGenerationRateThrottle = AIGenerationHourlyThrottle
