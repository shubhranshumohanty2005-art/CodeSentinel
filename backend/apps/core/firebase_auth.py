# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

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
from apps.core.local_dev import local_dev_enabled
from apps.core.redis_client import cache_delete, cache_get_json, cache_set_json
from apps.core.timing import timed

logger = logging.getLogger(__name__)

# Endpoints that don't require authentication (matched as normalized exact paths)
PUBLIC_PATHS = frozenset({
    '/api/auth/session',
    '/api/csp-report',
    '/api/github/webhook',
    '/api/health',
    '/api/status',
})

# Sensitive mutating / destructive / export endpoints that always enforce check_revoked=True
SENSITIVE_PATHS = frozenset({
    '/api/auth/data/delete',
    '/api/auth/data/disconnect-github',
    '/api/auth/data/download',
    '/api/pr-review/post-to-github',
    '/api/docs/commit',
    '/api/test-scaffolding/commit',
    '/api/bug-triage/apply-labels',
    '/api/security-scan/post-to-github',
    '/api/github/repos/connect',
    '/api/github/repos/disconnect',
})

_TOKEN_CACHE_TTL = 60  # seconds (short window on read routes; capped by token exp)
_TOKEN_CACHE_MAX = 512

_app_lock = threading.Lock()
_firebase_app = None
_firebase_app_meta = {'credential_source': None, 'project_id': None, 'private_key_id': None}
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
            key_id_prefix = None
            if json_path and os.path.exists(json_path):
                with open(json_path, 'r', encoding='utf-8') as _f:
                    _raw_file = _json.load(_f)
                if isinstance(_raw_file, dict) and _raw_file.get('private_key_id'):
                    key_id_prefix = str(_raw_file['private_key_id'])[:8]
                cred = credentials.Certificate(json_path)
                cred_source = 'file:FIREBASE_ADMIN_SDK_JSON_PATH'
            elif json_raw:
                cred_data = _json.loads(json_raw)
                if isinstance(cred_data, dict):
                    if isinstance(cred_data.get('private_key'), str):
                        # Normalize escaped \n sequences if pasted into single-line env UI
                        cred_data['private_key'] = cred_data['private_key'].replace('\\n', '\n')
                    if cred_data.get('private_key_id'):
                        key_id_prefix = str(cred_data['private_key_id'])[:8]
                cred = credentials.Certificate(cred_data)
                cred_source = 'env:FIREBASE_ADMIN_SDK_JSON'
                cred_project = cred_data.get('project_id') if isinstance(cred_data, dict) else None
                if cred_project and settings.FIREBASE_PROJECT_ID and cred_project != settings.FIREBASE_PROJECT_ID:
                    logger.warning(
                        f"Firebase credential project_id ({cred_project}) differs from "
                        f"FIREBASE_PROJECT_ID ({settings.FIREBASE_PROJECT_ID})"
                    )
            else:
                if json_path:
                    if json_path.lstrip().startswith('{'):
                        logger.warning(
                            "FIREBASE_ADMIN_SDK_JSON_PATH appears to contain inline JSON "
                            "(set FIREBASE_ADMIN_SDK_JSON instead); falling back to ADC/projectId"
                        )
                    else:
                        logger.warning(
                            f"FIREBASE_ADMIN_SDK_JSON_PATH not found at {json_path}; "
                            "falling back to ADC/projectId"
                        )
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

            _firebase_app_meta['credential_source'] = cred_source
            _firebase_app_meta['project_id'] = (
                getattr(_firebase_app, 'project_id', None) or settings.FIREBASE_PROJECT_ID or None
            )
            _firebase_app_meta['private_key_id'] = key_id_prefix
            logger.info(
                f"Firebase Admin SDK initialized (credential_source={cred_source}, "
                f"project_id={_firebase_app_meta['project_id']})"
            )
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


def get_firebase_diagnostics():
    """Return non-secret Firebase initialization metadata for deep health checks."""
    return dict(_firebase_app_meta)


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
            kwargs = {'clock_skew_seconds': 10}
            if check_revoked:
                kwargs['check_revoked'] = True
            try:
                decoded = auth.verify_id_token(token, **kwargs)
            except TypeError:
                # Fallback for simple unit-test mocks that do not accept clock_skew_seconds
                if check_revoked:
                    decoded = auth.verify_id_token(token, check_revoked=True)
                else:
                    decoded = auth.verify_id_token(token)
    except Exception:
        _evict_cached_claims(tok_hash)
        raise

    _store_cached_claims(tok_hash, decoded)
    return decoded


def _classify_token_error(exc):
    """Map Firebase Admin verification exceptions to safe, specific error codes and messages."""
    cls_name = exc.__class__.__name__
    msg_lower = str(exc).lower()

    if cls_name == 'ExpiredIdTokenError' or 'expired' in msg_lower or 'too late' in msg_lower:
        return (
            401,
            'AUTH_TOKEN_EXPIRED',
            'Authentication token has expired. Refreshing or signing in again is required.',
        )
    if cls_name == 'RevokedIdTokenError' or 'revoked' in msg_lower:
        return (
            401,
            'AUTH_TOKEN_REVOKED',
            'Authentication session was revoked. Please sign in again.',
        )
    if cls_name == 'CertificateFetchError':
        return (
            503,
            'AUTH_CERT_UNAVAILABLE',
            'Authentication verification certificates are temporarily unavailable. Please try again.',
        )
    if 'aud' in msg_lower or 'audience' in msg_lower or 'iss' in msg_lower or 'project' in msg_lower:
        return (
            401,
            'AUTH_WRONG_PROJECT',
            'Authentication token project does not match backend configuration. Please sign in again.',
        )
    if 'too early' in msg_lower or 'clock' in msg_lower or 'iat' in msg_lower:
        return (
            401,
            'AUTH_CLOCK_SKEW',
            'Authentication token is not yet valid due to clock skew. Please try again.',
        )
    if (
        'segment' in msg_lower
        or 'malformed' in msg_lower
        or 'could not parse' in msg_lower
        or 'padding' in msg_lower
        or 'header' in msg_lower
        or isinstance(exc, ValueError)
    ):
        return (
            401,
            'AUTH_TOKEN_MALFORMED',
            'Malformed authentication token. Please sign in again.',
        )
    return (
        401,
        'AUTH_TOKEN_INVALID',
        'Invalid or expired authentication token. Please sign in again.',
    )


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
        normalized_path = request.path.rstrip('/') or '/'
        if normalized_path in PUBLIC_PATHS:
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

        # Local-only auth bypass: requires an explicit opt-in flag, DEBUG/TESTING,
        # and no hosting-platform markers. Never active in production / on Render.
        local_auth = local_dev_enabled('LOCAL_DEV_AUTH')

        try:
            require_revocation_check = normalized_path in SENSITIVE_PATHS
            decoded_token = verify_firebase_token(token, check_revoked=require_revocation_check)
            if decoded_token is None:
                if local_auth:
                    request.user_id = 'dev-user'
                    request.firebase_token = None
                    return self.get_response(request)
                return JsonResponse(
                    {'error': 'Authentication service unavailable', 'code': 'AUTH_UNAVAILABLE'},
                    status=503,
                )

            uid = decoded_token.get('uid') if isinstance(decoded_token, dict) else None
            if not isinstance(uid, str) or not uid.strip():
                if local_auth:
                    request.user_id = 'dev-user'
                    request.firebase_token = None
                    return self.get_response(request)
                return JsonResponse(
                    {
                        'error': 'Invalid or expired authentication token. Please sign in again.',
                        'code': 'AUTH_TOKEN_INVALID',
                    },
                    status=401,
                )

            request.user_id = uid
            request.firebase_token = decoded_token
        except Exception as e:
            status_code, code, message = _classify_token_error(e)
            logger.warning(f"Firebase token verification failed (code={code}): {e}")
            if local_auth:
                request.user_id = 'dev-user'
                request.firebase_token = None
                return self.get_response(request)
            return JsonResponse(
                {'error': message, 'code': code},
                status=status_code,
            )

        return self.get_response(request)
