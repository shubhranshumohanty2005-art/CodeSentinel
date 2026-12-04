"""
Firebase Authentication Middleware and cached token verifier for Django.

Verifies Firebase ID tokens once per request, caching decoded claims by
token SHA-256 hash in an in-process LRU and Redis (capped to token expiry).
"""
from collections import OrderedDict
import hashlib
import logging
import os
import threading
import time
from django.http import JsonResponse
from django.conf import settings
from apps.core.redis_client import cache_delete, cache_get_json, cache_set_json
from apps.core.timing import timed

logger = logging.getLogger(__name__)

# Endpoints that don't require authentication
PUBLIC_PATHS = [
    '/api/auth/session/',
    '/api/health',
    '/api/status',
]

# Sensitive mutating / destructive endpoints that always enforce check_revoked=True
SENSITIVE_PATHS = (
    '/api/auth/data/delete/',
    '/api/auth/data/disconnect-github/',
    '/api/pr-review/post-to-github/',
    '/api/docs/commit/',
    '/api/test-scaffolding/commit/',
)

_TOKEN_CACHE_TTL = 60  # seconds (short window on read routes; capped by token exp)
_TOKEN_CACHE_MAX = 512

_app_lock = threading.Lock()
_firebase_app = None
_token_cache_lock = threading.Lock()
_token_cache = OrderedDict()  # sha256 -> (expires_at, decoded_dict)


def _get_firebase_app():
    global _firebase_app
    if _firebase_app is not None:
        return _firebase_app

    with _app_lock:
        if _firebase_app is not None:
            return _firebase_app
        try:
            import json as _json
            import firebase_admin
            from firebase_admin import credentials

            json_path = (settings.FIREBASE_ADMIN_SDK_JSON_PATH or '').strip()
            json_raw = (getattr(settings, 'FIREBASE_ADMIN_SDK_JSON', '') or '').strip()
            if json_path and os.path.exists(json_path):
                cred = credentials.Certificate(json_path)
                cred_source = 'file:FIREBASE_ADMIN_SDK_JSON_PATH'
            elif json_raw:
                cred = credentials.Certificate(_json.loads(json_raw))
                cred_source = 'env:FIREBASE_ADMIN_SDK_JSON'
            else:
                if json_path:
                    if json_path.lstrip().startswith('{'):
                        logger.warning(
                            "FIREBASE_ADMIN_SDK_JSON_PATH appears to contain inline JSON "
                            "(set FIREBASE_ADMIN_SDK_JSON instead); falling back to ADC/projectId"
                        )
                    else:
                        logger.warning(f"FIREBASE_ADMIN_SDK_JSON_PATH not found at {json_path}; falling back to ADC/projectId")
                if not settings.FIREBASE_PROJECT_ID:
                    cred = credentials.ApplicationDefault()
                    cred_source = 'application_default'
                else:
                    cred = None
                    cred_source = 'project_id_only'

            options = {}
            if settings.FIREBASE_PROJECT_ID:
                options['projectId'] = settings.FIREBASE_PROJECT_ID
            if settings.FIREBASE_RTDB_URL:
                options['databaseURL'] = settings.FIREBASE_RTDB_URL

            try:
                _firebase_app = firebase_admin.get_app()
            except ValueError:
                if cred:
                    _firebase_app = firebase_admin.initialize_app(cred, options)
                else:
                    _firebase_app = firebase_admin.initialize_app(options=options)

            logger.info(f"Firebase Admin SDK initialized (credential_source={cred_source})")
            return _firebase_app
        except Exception as e:
            logger.warning(f"Firebase Admin SDK not initialized: {e}")
            return None


def _token_hash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _get_cached_claims(tok_hash):
    now = time.time()
    with _token_cache_lock:
        entry = _token_cache.get(tok_hash)
        if entry is not None:
            exp_at, decoded = entry
            if exp_at > now:
                _token_cache.move_to_end(tok_hash)
                return decoded
            _token_cache.pop(tok_hash, None)

    cached = cache_get_json(f"fb_tok:{tok_hash}")
    if cached and float(cached.get('exp', 0)) > now:
        exp_at = min(now + _TOKEN_CACHE_TTL, float(cached['exp']))
        with _token_cache_lock:
            _token_cache[tok_hash] = (exp_at, cached)
            while len(_token_cache) > _TOKEN_CACHE_MAX:
                _token_cache.popitem(last=False)
        return cached
    return None


def _store_cached_claims(tok_hash, decoded):
    now = time.time()
    token_exp = float(decoded.get('exp', now + _TOKEN_CACHE_TTL))
    ttl = int(max(1, min(_TOKEN_CACHE_TTL, token_exp - now)))
    exp_at = now + ttl
    with _token_cache_lock:
        _token_cache[tok_hash] = (exp_at, decoded)
        _token_cache.move_to_end(tok_hash)
        while len(_token_cache) > _TOKEN_CACHE_MAX:
            _token_cache.popitem(last=False)

    cache_set_json(f"fb_tok:{tok_hash}", decoded, ttl)


def _evict_cached_claims(tok_hash):
    with _token_cache_lock:
        _token_cache.pop(tok_hash, None)
    cache_delete(f"fb_tok:{tok_hash}")


def clear_token_cache():
    """Clear in-process verified Firebase token cache (used in tests)."""
    with _token_cache_lock:
        _token_cache.clear()


def verify_firebase_token(token, check_revoked=False):
    """
    Verify a Firebase ID token with L1 (process LRU) + L2 (Redis) caching.

    When `check_revoked=True` (sensitive endpoints), bypasses caches and calls
    `auth.verify_id_token(token, check_revoked=True)` directly.
    """
    app = _get_firebase_app()
    if app is None:
        return None

    tok_hash = _token_hash(token)
    if not check_revoked:
        cached = _get_cached_claims(tok_hash)
        if cached is not None:
            return cached

    from firebase_admin import auth
    try:
        with timed('firebase_verify'):
            if check_revoked:
                decoded = auth.verify_id_token(token, check_revoked=True)
            else:
                decoded = auth.verify_id_token(token)
    except Exception:
        if check_revoked:
            _evict_cached_claims(tok_hash)
        raise

    _store_cached_claims(tok_hash, decoded)
    return decoded


class FirebaseAuthMiddleware:
    """
    Django middleware that verifies Firebase ID tokens once per request.

    Extracts the token from the Authorization header (Bearer <token>),
    verifies it via the cached verifier, and attaches request.user_id and
    request.firebase_token.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if any(request.path.startswith(p) for p in PUBLIC_PATHS):
            request.user_id = None
            request.firebase_token = None
            return self.get_response(request)

        auth_header = request.META.get('HTTP_AUTHORIZATION', '')
        if not auth_header.startswith('Bearer '):
            request.user_id = None
            request.firebase_token = None
            return self.get_response(request)

        token = auth_header.split('Bearer ', 1)[1].strip()
        if not token:
            request.user_id = None
            request.firebase_token = None
            return self.get_response(request)

        try:
            require_revocation_check = any(request.path.startswith(p) for p in SENSITIVE_PATHS)
            decoded_token = verify_firebase_token(token, check_revoked=require_revocation_check)
            if decoded_token is None:
                if settings.DEBUG:
                    request.user_id = 'dev-user'
                    request.firebase_token = None
                    return self.get_response(request)
                return JsonResponse(
                    {'error': 'Authentication service unavailable'},
                    status=503,
                )

            request.user_id = decoded_token['uid']
            request.firebase_token = decoded_token
        except Exception as e:
            logger.warning(f"Firebase token verification failed: {e}")
            if settings.DEBUG:
                request.user_id = 'dev-user'
                request.firebase_token = None
                return self.get_response(request)
            return JsonResponse(
                {'error': 'Invalid or expired authentication token'},
                status=401,
            )

        return self.get_response(request)
