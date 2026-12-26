# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""DRF throttling classes and public-endpoint rate-limit middleware backed by Redis with safe in-memory fallback."""
import hashlib
import ipaddress
import json
import logging
import os
import threading
import time
from django.conf import settings
from django.core.cache import cache as default_cache
from django.http import JsonResponse
from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle

from apps.core.origin_guard import is_edge_origin_verified

logger = logging.getLogger(__name__)

_MAX_FALLBACK_KEYS = 4096
_TRUSTED_PEER_NETWORKS = (
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.168.0.0/16'),
    ipaddress.ip_network('127.0.0.0/8'),
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('100.64.0.0/10'),
    ipaddress.ip_network('::1/128'),
    ipaddress.ip_network('fc00::/7'),
    ipaddress.ip_network('fe80::/10'),
)


def _parse_ip(raw_value):
    """Parse and normalize an IPv4/IPv6 address, returning None for invalid values."""
    if not raw_value or not isinstance(raw_value, str):
        return None
    candidate = raw_value.strip()
    if not candidate:
        return None
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _is_trusted_proxy_peer(ip_str):
    """Return True if the immediate TCP peer is an internal/loopback/CGNAT proxy ingress."""
    if not ip_str:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(ip_obj in net for net in _TRUSTED_PEER_NETWORKS if net.version == ip_obj.version)


def _get_trusted_proxy_hops():
    """Return configured trusted reverse-proxy hop count (0 disables XFF/CF trust)."""
    raw = getattr(settings, 'THROTTLE_TRUSTED_PROXIES', None)
    if raw is None:
        raw = api_settings.NUM_PROXIES
    if raw is None:
        raw = os.getenv('THROTTLE_TRUSTED_PROXIES', '3' if not getattr(settings, 'DEBUG', False) else '0')
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def get_client_ip(request):
    """
    Single trusted client-IP resolver shared by all throttles.
    - Ignores forwarded headers when the immediate peer (REMOTE_ADDR) is not a trusted internal proxy
      or when THROTTLE_TRUSTED_PROXIES == 0.
    - Trusts `CF-Connecting-IP` ONLY when `EDGE_ORIGIN_SECRET` is configured and verified on the request
      (via `EdgeOriginVerifyMiddleware` or constant-time `hmac.compare_digest`).
    - Otherwise indexes `X-Forwarded-For` strictly from the right (`-num_proxies`) so spoofed
      `CF-Connecting-IP`, spoofed leftmost client values, and rotating right-side proxy hops
      never bypass rate limits.
    """
    remote_ip = _parse_ip(request.META.get('REMOTE_ADDR'))
    num_proxies = _get_trusted_proxy_hops()

    if num_proxies > 0 and _is_trusted_proxy_peer(remote_ip):
        cf_ip = _parse_ip(request.META.get('HTTP_CF_CONNECTING_IP'))
        if cf_ip and is_edge_origin_verified(request):
            return cf_ip

        raw_xff = request.META.get('HTTP_X_FORWARDED_FOR') or ''
        if raw_xff:
            chain = [ip for part in raw_xff.split(',') if (ip := _parse_ip(part))]
            if len(chain) >= num_proxies:
                return chain[-num_proxies]

    return remote_ip or 'unknown'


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

    def get_ident(self, request):
        return get_client_ip(request)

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

    def get_ident(self, request):
        return get_client_ip(request)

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

    def get_ident(self, request):
        return get_client_ip(request)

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

    def get_ident(self, request):
        return get_client_ip(request)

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

    def get_ident(self, request):
        return get_client_ip(request)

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

    def get_ident(self, request):
        return get_client_ip(request)

    def get_cache_key(self, request, view):
        user_id = getattr(request, 'user_id', None)
        if not user_id:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': user_id}


class _PublicEndpointIPThrottle(ResilientRateThrottle):
    """Per-IP helper for extracting client identifiers and parsing rate limits."""
    _fallback_lock = threading.Lock()
    _fallback_history = {}

    def __init__(self, scope_name, rate_str):
        self.scope = scope_name
        self._configured_rate = rate_str
        super().__init__()

    def get_rate(self):
        return self._configured_rate

    def get_ident(self, request):
        return get_client_ip(request)

    def get_cache_key(self, request, view):
        ident = self.get_ident(request) or 'unknown'
        return self.cache_format % {'scope': self.scope, 'ident': ident}


def _get_health_rate():
    """Return explicit HEALTH_RATE_LIMIT or align with RL_PUBLIC_PER_MIN (default 60/min)."""
    explicit = (os.getenv('HEALTH_RATE_LIMIT') or '').strip()
    if explicit:
        return explicit
    raw_public = (os.getenv('RL_PUBLIC_PER_MIN') or '').strip()
    try:
        public_limit = int(raw_public)
        if public_limit > 0:
            return f'{public_limit}/min'
    except (TypeError, ValueError):
        pass
    return '60/min'


def _get_fallback_worker_limit(limit):
    """
    Divide per-worker in-memory fallback limit across GUNICORN_WORKERS so total throughput
    stays near the configured limit when Redis is unreachable. Preserves exact values for
    small explicit test overrides (<= 4).
    """
    if limit <= 4:
        return max(1, limit)
    raw_workers = (os.getenv('GUNICORN_WORKERS') or '2').strip()
    try:
        workers = max(1, int(raw_workers))
    except (TypeError, ValueError):
        workers = 2
    return max(1, limit // workers)


class _AtomicFixedWindowCounter:
    """
    Atomic fixed-window counter backed by cache.add + cache.incr (Redis SET NX / INCR)
    with a lock-protected in-memory fallback when Redis is unavailable.
    Never fails open on unexpected cache errors for auth endpoints.
    """
    _fallback_lock = threading.Lock()
    _fallback_counters = {}  # key -> (expires_at, count)
    _local_first_calls = 0
    _LOCAL_FIRST_SYNC_EVERY = 20

    @classmethod
    def clear(cls):
        with cls._fallback_lock:
            cls._fallback_counters.clear()
            cls._local_first_calls = 0

    @classmethod
    def _prune_locked(cls, now):
        if len(cls._fallback_counters) <= _MAX_FALLBACK_KEYS:
            return
        expired = [k for k, (exp, _) in cls._fallback_counters.items() if exp <= now]
        for k in expired:
            cls._fallback_counters.pop(k, None)
        if len(cls._fallback_counters) > _MAX_FALLBACK_KEYS:
            overflow = len(cls._fallback_counters) - _MAX_FALLBACK_KEYS
            for k in list(cls._fallback_counters.keys())[:overflow]:
                cls._fallback_counters.pop(k, None)

    @classmethod
    def _fallback_allow(cls, bucket_key, limit, duration, now):
        bucket_end = (int(now // duration) + 1) * duration
        with cls._fallback_lock:
            cls._prune_locked(now)
            exp, count = cls._fallback_counters.get(bucket_key, (bucket_end, 0))
            if exp <= now:
                count = 0
                exp = bucket_end
            count += 1
            cls._fallback_counters[bucket_key] = (exp, count)
        wait_sec = max(1, int(exp - now))
        remaining = max(0, limit - count)
        return count <= limit, wait_sec, limit, remaining, int(exp)

    @classmethod
    def allow_with_meta(
        cls,
        scope,
        ident,
        rate_str,
        default_rate='10/min',
        *,
        divide_fallback_by_workers=False,
        local_first=False,
        sync_every=None,
    ):
        """
        Enforce an atomic fixed-window count via Django's default_cache (add + incr),
        returning `(allowed, wait_sec, effective_limit, remaining, reset_epoch)`.

        With `local_first=True` the counter is enforced in process and Redis is only
        synced every `sync_every` call (default 20; 0 disables the sync entirely),
        so cheap public endpoints cost no Redis commands.
        """
        try:
            num_str, period = (rate_str or default_rate).split('/', 1)
            limit = int(num_str)
            duration = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[period[0]]
        except Exception:
            num_str, period = default_rate.split('/', 1)
            limit = int(num_str)
            duration = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[period[0]]

        now = time.time()
        if limit <= 0 or duration <= 0:
            return True, 1, 0, 0, int(now + 60)

        bucket = int(now // duration)
        bucket_end = (bucket + 1) * duration
        wait_sec = max(1, int(bucket_end - now))
        bucket_key = f'throttle:{scope}:{ident}:{bucket}'

        if local_first:
            with cls._fallback_lock:
                cls._local_first_calls += 1
                call_no = cls._local_first_calls
            result = cls._fallback_allow(
                bucket_key, _get_fallback_worker_limit(limit), duration, now
            )
            every = cls._LOCAL_FIRST_SYNC_EVERY if sync_every is None else int(sync_every)
            if every > 0 and call_no % every == 0:
                try:
                    default_cache.add(bucket_key, 0, timeout=duration + 5)
                    default_cache.incr(bucket_key)
                except Exception as exc:
                    logger.debug('Local-first Redis sync failed (scope=%s): %s', scope, type(exc).__name__)
            return result

        try:
            default_cache.add(bucket_key, 0, timeout=duration + 5)
            try:
                count = default_cache.incr(bucket_key)
            except ValueError:
                default_cache.add(bucket_key, 0, timeout=duration + 5)
                count = default_cache.incr(bucket_key)
            remaining = max(0, limit - count)
            return count <= limit, wait_sec, limit, remaining, int(bucket_end)
        except Exception as exc:
            logger.debug('Atomic Redis throttle fallback (scope=%s): %s', scope, type(exc).__name__)
            fallback_limit = _get_fallback_worker_limit(limit) if divide_fallback_by_workers else limit
            return cls._fallback_allow(bucket_key, fallback_limit, duration, now)

    @classmethod
    def allow(cls, scope, ident, rate_str, default_rate='10/min', *, local_first=False, sync_every=None):
        allowed, wait_sec, _limit, _remaining, _reset = cls.allow_with_meta(
            scope,
            ident,
            rate_str,
            default_rate=default_rate,
            local_first=local_first,
            sync_every=sync_every,
        )
        return allowed, wait_sec


def _extract_session_token_hash(request):
    """
    Return a short SHA-256 hex digest of a submitted Firebase token (never logging or storing it).
    Checks Authorization Bearer header first, then JSON body (`firebase_token` or `idToken`).
    """
    token = ''
    auth_header = (request.META.get('HTTP_AUTHORIZATION') or '').strip()
    if auth_header.lower().startswith('bearer '):
        token = auth_header[7:].strip()

    if not token:
        ctype = (request.META.get('CONTENT_TYPE') or '').lower()
        if 'application/json' in ctype:
            raw_body = request.body or b''
            if len(raw_body) <= 65536:
                try:
                    data = json.loads(raw_body.decode('utf-8'))
                    if isinstance(data, dict):
                        candidate = data.get('firebase_token') or data.get('idToken')
                        if isinstance(candidate, str):
                            token = candidate.strip()
                except Exception:
                    token = ''

    if not token:
        return None
    return hashlib.sha256(token.encode('utf-8')).hexdigest()[:16]


class PublicEndpointRateLimitMiddleware:
    """
    Enforce atomic per-IP / token-scoped rate limits on unauthenticated public endpoints
    (/api/auth/session/, /api/csp-report/, /api/status, /api/health), including plain Django views.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    @classmethod
    def clear_fallback_history(cls):
        with _PublicEndpointIPThrottle._fallback_lock:
            _PublicEndpointIPThrottle._fallback_history.clear()
        _AtomicFixedWindowCounter.clear()

    @staticmethod
    def _parse_rate_limit(rate_str, default_rate='10/min'):
        try:
            num_str, period = (rate_str or default_rate).split('/', 1)
            limit = int(num_str)
            duration = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[period[0]]
            return limit, duration
        except Exception:
            num_str, period = default_rate.split('/', 1)
            return int(num_str), {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[period[0]]

    @staticmethod
    def _rate_limit_response(wait_sec, *, limit=None, remaining=0, reset=None):
        safe_wait = max(1, int(wait_sec))
        response = JsonResponse(
            {
                'error': True,
                'code': 'RATE_LIMITED',
                'message': f'Rate limit exceeded. Try again in {safe_wait} seconds.',
                'retry_after': safe_wait,
                'retryAfter': safe_wait,
                'status_code': 429,
            },
            status=429,
        )
        response['Retry-After'] = str(safe_wait)
        if limit is not None:
            response['X-RateLimit-Limit'] = str(max(0, int(limit)))
            response['X-RateLimit-Remaining'] = str(max(0, int(remaining)))
            response['X-RateLimit-Reset'] = str(
                int(reset if reset is not None else time.time() + safe_wait)
            )
        return response

    def _get_client_ip(self, request):
        return get_client_ip(request)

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
            return 'health', _get_health_rate()
        return None, None

    def __call__(self, request):
        scope, rate = self._resolve_policy(request)
        if scope and rate:
            # Mark the request so views can skip running an identical limiter again.
            request._public_rl_scope = scope
            if scope == 'auth_session':
                client_ip = self._get_client_ip(request)
                token_hash = _extract_session_token_hash(request)
                if token_hash:
                    allowed_tok, wait_tok = _AtomicFixedWindowCounter.allow(
                        'auth_session_token',
                        f'{client_ip}:{token_hash}',
                        rate,
                        default_rate='10/min',
                    )
                    if not allowed_tok:
                        tok_limit, _ = self._parse_rate_limit(rate, '10/min')
                        return self._rate_limit_response(wait_tok, limit=tok_limit, remaining=0)
                    nat_rate = os.getenv('AUTH_SESSION_NAT_RATE_LIMIT', '40/min')
                    allowed_nat, wait_nat = _AtomicFixedWindowCounter.allow(
                        'auth_session_nat',
                        client_ip,
                        nat_rate,
                        default_rate='40/min',
                    )
                    if not allowed_nat:
                        nat_limit, _ = self._parse_rate_limit(nat_rate, '40/min')
                        return self._rate_limit_response(wait_nat, limit=nat_limit, remaining=0)
                else:
                    allowed_anon, wait_anon = _AtomicFixedWindowCounter.allow(
                        'auth_session_anon',
                        client_ip,
                        rate,
                        default_rate='10/min',
                    )
                    if not allowed_anon:
                        anon_limit, _ = self._parse_rate_limit(rate, '10/min')
                        return self._rate_limit_response(wait_anon, limit=anon_limit, remaining=0)
                return self.get_response(request)

            if scope == 'csp_report':
                client_ip = self._get_client_ip(request)
                allowed, wait_sec = _AtomicFixedWindowCounter.allow(
                    'csp_report',
                    client_ip,
                    rate,
                    default_rate='30/min',
                    local_first=True,
                )
                if not allowed:
                    csp_limit, _ = self._parse_rate_limit(rate, '30/min')
                    return self._rate_limit_response(wait_sec, limit=csp_limit, remaining=0)
                return self.get_response(request)

            if scope == 'health':
                try:
                    client_ip = self._get_client_ip(request)
                    allowed, wait_sec, eff_limit, remaining, reset_epoch = (
                        _AtomicFixedWindowCounter.allow_with_meta(
                            'health',
                            client_ip,
                            rate,
                            default_rate='60/min',
                            divide_fallback_by_workers=True,
                            local_first=True,
                        )
                    )
                    if not allowed:
                        return self._rate_limit_response(
                            wait_sec,
                            limit=eff_limit,
                            remaining=0,
                            reset=reset_epoch,
                        )
                    response = self.get_response(request)
                    if eff_limit > 0:
                        response['X-RateLimit-Limit'] = str(eff_limit)
                        response['X-RateLimit-Remaining'] = str(remaining)
                        response['X-RateLimit-Reset'] = str(reset_epoch)
                    return response
                except Exception as exc:
                    logger.warning('Public rate limit check failed open (scope=%s): %s', scope, type(exc).__name__)
                    return self.get_response(request)

            try:
                client_ip = self._get_client_ip(request)
                allowed, wait_sec, pub_limit, _remaining, _reset = (
                    _AtomicFixedWindowCounter.allow_with_meta(
                        scope,
                        client_ip,
                        rate,
                        default_rate='60/min',
                        local_first=True,
                        # /api/status must cost zero Redis commands: never sync.
                        sync_every=0,
                    )
                )
                if not allowed:
                    return self._rate_limit_response(wait_sec, limit=pub_limit, remaining=0)
            except Exception as exc:
                logger.warning('Public rate limit check failed open (scope=%s): %s', scope, type(exc).__name__)
        return self.get_response(request)


class GlobalApiRateLimitMiddleware:
    """
    Apply the GLOBAL sliding-window limit (RL_GLOBAL_PER_MIN, default 100/min)
    to /api/* routes without a stricter dedicated middleware policy, attaching
    X-RateLimit-* headers and returning 429 JSON cleanly when exceeded.
    """

    _DEDICATED_PATHS = frozenset({
        '/api/auth/session',
        '/api/csp-report',
        '/api/status',
        '/api/health',
        '/api/github/webhook',
    })

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path.rstrip('/')
        if not path.startswith('/api/') or path in self._DEDICATED_PATHS:
            return self.get_response(request)

        from apps.core.rate_limit import apply_rate_limit_headers, enforce_rate_limit

        result = enforce_rate_limit(request, 'GLOBAL', key_prefix='global_api')
        if not result.allowed:
            return result.error_response

        response = self.get_response(request)
        return apply_rate_limit_headers(response, result)


# Backwards-compatible alias kept for any existing imports
AIGenerationRateThrottle = AIGenerationHourlyThrottle
