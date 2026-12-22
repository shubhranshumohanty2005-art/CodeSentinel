# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Core views — session creation, user profile, and health check.
"""
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
import time
from urllib.parse import urlsplit
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from rest_framework.decorators import api_view
from rest_framework.response import Response
from . import firestore_client as db
from apps.core.client_integrity import attach_integrity_token_header, mint_integrity_token
from apps.core.rate_limit import apply_rate_limit_headers, enforce_rate_limit, get_degraded_mode_state
from .validation import (
    InputValidationError,
    parse_enum,
    parse_string,
    reject_unknown_fields,
    validate_job_id,
    validate_repo_id,
)

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}


def health_check(request):
    """
    GET /api/health (or /api/health/)

    Lightweight liveness check with zero DB/Redis/Firebase work by default
    (PublicEndpointRateLimitMiddleware enforces HEALTH_RATE_LIMIT via cache).
    Pass ?deep=true to verify Redis and Firebase connectivity (stricter 15/min cap).
    """
    try:
        deep = request.GET.get('deep', 'false').lower() == 'true'
        rl_result = None
        # PublicEndpointRateLimitMiddleware already enforces health_deep (15/min) and
        # health (60/min) for this path; only run the sliding-window check when the
        # middleware did not apply its policy (e.g. direct view calls in tests).
        if deep and getattr(request, '_public_rl_scope', None) != 'health_deep':
            rl_result = enforce_rate_limit(
                request,
                'PUBLIC',
                key_prefix='health_deep',
                limit_override=15,
            )
            if not rl_result.allowed:
                return rl_result.error_response

        if request.method not in ('GET', 'HEAD'):
            response = JsonResponse({'error': 'Method not allowed'}, status=405)
            apply_rate_limit_headers(response, rl_result)
            return response

        checks = {}

        if deep:
            from apps.core.redis_client import get_redis

            try:
                start = time.perf_counter()
                r = get_redis()
                if r:
                    r.ping()
                    checks['redis'] = {'status': 'ok', 'latency_ms': round((time.perf_counter() - start) * 1000, 1)}
                else:
                    checks['redis'] = {'status': 'unavailable'}
            except Exception as e:
                logger.warning('Health check — Redis unreachable: %s', type(e).__name__)
                checks['redis'] = {
                    'status': 'error',
                    'message': 'Connectivity check failed.',
                }

            try:
                from apps.core.firebase_auth import _get_firebase_app, get_firebase_diagnostics
                start = time.perf_counter()
                app = _get_firebase_app()
                latency_ms = round((time.perf_counter() - start) * 1000, 1)
                diag = get_firebase_diagnostics()
                if app:
                    checks['firebase'] = {
                        'status': 'ok',
                        'latency_ms': latency_ms,
                        'project_id': diag.get('project_id'),
                        'credential_source': diag.get('credential_source'),
                        'private_key_id': diag.get('private_key_id'),
                    }
                else:
                    checks['firebase'] = {'status': 'not_configured'}
            except Exception as e:
                logger.warning('Health check — Firebase error: %s', type(e).__name__)
                checks['firebase'] = {
                    'status': 'error',
                    'message': 'Connectivity check failed.',
                }

        all_ok = all(c.get('status') in ('ok', 'not_configured') for c in checks.values())
        response = JsonResponse({
            'status': 'healthy' if all_ok else 'degraded',
            'service': 'codesentinel-backend',
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'checks': checks,
        })
        response['Cache-Control'] = 'no-store'
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in health_check')
        return JsonResponse(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def create_session(request):
    """
    POST /api/auth/session/

    Receives Firebase ID token and GitHub access token from the frontend.
    Verifies the ID token, encrypts and stores the GitHub token in Firestore,
    and creates/updates the user profile.

    Body: { "firebase_token": "...", "github_token": "...", "github_login": "...", "oauth_scope"?: "..." }
    """
    try:
        try:
            raw_payload = request.data if isinstance(request.data, dict) else {}
        except Exception:
            raw_payload = {}

        extra_key = None
        raw_fb_for_key = raw_payload.get('firebase_token')
        raw_login_for_key = raw_payload.get('github_login')
        if isinstance(raw_fb_for_key, str) and raw_fb_for_key.strip():
            extra_key = hashlib.sha256(raw_fb_for_key.strip().encode('utf-8')).hexdigest()[:16]
        elif isinstance(raw_login_for_key, str) and raw_login_for_key.strip():
            extra_key = hashlib.sha256(raw_login_for_key.strip().lower().encode('utf-8')).hexdigest()[:16]

        rl_result = enforce_rate_limit(request, 'AUTH', key_prefix='auth_session', extra_key=extra_key)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(
                request.data,
                {'firebase_token', 'github_token', 'github_login', 'oauth_scope'},
                allow_empty=False,
            )
            raw_fb_token = data.get('firebase_token')
            if not raw_fb_token:
                raise InputValidationError('firebase_token is required')
            firebase_token = parse_string(raw_fb_token, 'firebase_token', min_len=1, max_len=8192, strip=True)
            if any(ch.isspace() for ch in firebase_token):
                raise InputValidationError('firebase_token must not contain whitespace')

            raw_gh_token = data.get('github_token')
            github_token = ''
            if raw_gh_token is not None:
                github_token = parse_string(raw_gh_token, 'github_token', min_len=0, max_len=512, strip=True)
                if github_token and any(ch.isspace() for ch in github_token):
                    raise InputValidationError('github_token must not contain whitespace')

            raw_gh_login = data.get('github_login')
            github_login = ''
            if raw_gh_login is not None:
                github_login = parse_string(raw_gh_login, 'github_login', min_len=0, max_len=255, strip=True)

            raw_scope = data.get('oauth_scope')
            oauth_scope = None
            if raw_scope is not None and raw_scope != '':
                oauth_scope = parse_enum(raw_scope, 'oauth_scope', ('public_repo', 'repo'))
        except InputValidationError:
            response = Response({'error': 'Invalid session request payload.', 'code': 'INVALID_INPUT'}, status=400)
            apply_rate_limit_headers(response, rl_result)
            return response

        # Verify the Firebase ID token using the shared cached verifier
        try:
            from apps.core.firebase_auth import _classify_token_error, verify_firebase_token
            decoded = verify_firebase_token(firebase_token)
            if decoded is None:
                if settings.DEBUG:
                    uid = 'dev-user'
                else:
                    response = Response(
                        {'error': 'Authentication service unavailable', 'code': 'AUTH_UNAVAILABLE'},
                        status=503,
                    )
                    apply_rate_limit_headers(response, rl_result)
                    return response
            else:
                uid = decoded.get('uid') if isinstance(decoded, dict) else None
                if not isinstance(uid, str) or not uid.strip():
                    response = Response({'error': 'Invalid Firebase token', 'code': 'AUTH_TOKEN_INVALID'}, status=401)
                    apply_rate_limit_headers(response, rl_result)
                    return response
        except Exception as e:
            status_code, code, message = _classify_token_error(e)
            logger.warning(f"Token verification failed in session creation (code={code}): {e}")
            response = Response({'error': message, 'code': code}, status=status_code)
            apply_rate_limit_headers(response, rl_result)
            return response

        existing_user = db.get_user(uid)

        # Encrypt and store GitHub token
        encrypted_token = db.encrypt_github_token(github_token) if github_token else ''

        user_data = {
            'githubLogin': github_login,
            'githubTokenEncrypted': encrypted_token,
        }
        if oauth_scope:
            user_data['oauthScope'] = oauth_scope

        db.create_or_update_user(uid, user_data)

        if not existing_user:
            from apps.core import metrics
            metrics.increment('signups')

        if github_token:
            from apps.github_integration.services import warm_repos_cache_async
            warm_repos_cache_async(uid, token=github_token)

        integrity_token = mint_integrity_token(request, uid)
        response = Response({
            'uid': uid,
            'githubLogin': github_login,
            'message': 'Session created successfully',
            'integrityToken': integrity_token,
        })
        attach_integrity_token_header(response, integrity_token)
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in create_session')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_integrity_token(request):
    """
    GET /api/auth/integrity-token/

    Mints a fresh short-lived HMAC-signed client integrity token bound to the
    authenticated caller's hashed UID and client IP.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='integrity_token', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        ttl = int(getattr(settings, 'CLIENT_INTEGRITY_TTL_SECONDS', 900))
        token = mint_integrity_token(request, uid, ttl_seconds=ttl)
        response = Response({
            'integrityToken': token,
            'expiresIn': ttl,
        })
        response['Cache-Control'] = 'no-store'
        attach_integrity_token_header(response, token)
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in get_integrity_token')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_current_user(request):
    """
    GET /api/auth/me/

    Returns the current user's profile from Firestore.
    Requires a valid Firebase ID token in the Authorization header.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='auth_me', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        user = db.get_user(uid)
        if not user:
            response = Response({'error': 'User not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        # Don't return the encrypted token
        user.pop('githubTokenEncrypted', None)

        response = Response({
            'uid': uid,
            **user,
        })
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in get_current_user')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


def public_status(request):
    """
    GET /api/status (or /api/status/)

    Public lightweight service status + aggregate anonymous daily usage counts (zero PII).
    Reads no Redis: provider/quota/usage values come from an in-process snapshot that
    real traffic refreshes at most every 10 minutes (unknown fields when none exists).
    """
    try:
        # PublicEndpointRateLimitMiddleware already enforces public_status (60/min) for
        # this path; only run the sliding-window check when it did not apply its policy.
        rl_result = None
        if getattr(request, '_public_rl_scope', None) != 'public_status':
            rl_result = enforce_rate_limit(request, 'PUBLIC', key_prefix='status')
            if not rl_result.allowed:
                return rl_result.error_response

        if request.method not in ('GET', 'HEAD'):
            response = JsonResponse({'error': 'Method not allowed'}, status=405)
            apply_rate_limit_headers(response, rl_result)
            return response

        from apps.core.status_snapshot import get_status_snapshot

        snapshot = get_status_snapshot()
        rate_limit_state = get_degraded_mode_state()

        resp = JsonResponse({
            'status': 'operational',
            'service': 'codesentinel-backend',
            'version': getattr(settings, 'APP_VERSION', '1.4.1'),
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'ai': snapshot['ai'],
            'providers': snapshot['providers'],
            'metrics': snapshot['metrics'],
            'usage': snapshot['usage'],
            'rate_limit': rate_limit_state,
            'snapshot': {
                'available': snapshot['available'],
                'captured_at': (
                    datetime.fromtimestamp(snapshot['captured_at'], tz=timezone.utc).isoformat()
                    if snapshot.get('captured_at')
                    else None
                ),
                'max_age_seconds': 600,
            },
        })
        resp['Cache-Control'] = 'public, max-age=30'
        apply_rate_limit_headers(resp, rl_result)
        return resp
    except Exception:
        logger.exception('Unexpected error in public_status')
        return JsonResponse(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_job_status_view(request, repo_id, job_id):
    """
    GET /api/jobs/<repo_id>/<job_id>/

    Return job progress strictly scoped to the authenticated caller `uid`.
    Returns 404 when not found or owned by another user.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='job_status', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            clean_repo_id = validate_repo_id(repo_id)
            clean_job_id = validate_job_id(job_id)
        except InputValidationError:
            response = Response({'error': 'Invalid repository or job identifier.', 'code': 'INVALID_INPUT'}, status=400)
            apply_rate_limit_headers(response, rl_result)
            return response

        from apps.core.scan_utils import get_job_record
        job = get_job_record(uid, clean_repo_id, clean_job_id) or db.get_job_status(uid, clean_repo_id, clean_job_id)
        if not job:
            response = Response({'error': 'Job not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response({'job': job})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in get_job_status_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


_MAX_CSP_REPORT_BYTES = 16384
_SAFE_CSP_TOKEN_RE = re.compile(r'[^A-Za-z0-9._:/-]+')


def _clean_csp_value(value, is_url=False):
    """Sanitize a CSP report field so logs never record query strings, secrets, or control chars."""
    if not isinstance(value, str) or not value:
        return 'none'
    candidate = value.strip()
    if is_url and '://' in candidate:
        try:
            parts = urlsplit(candidate)
            candidate = f'{parts.scheme}://{parts.netloc}{parts.path}'
        except Exception:
            candidate = candidate.split('?', 1)[0].split('#', 1)[0]
    cleaned = _SAFE_CSP_TOKEN_RE.sub('_', candidate[:80])
    return cleaned or 'none'


def csp_report_view(request):
    """
    POST /api/csp-report/

    Free, rate-limited CSP violation collector supporting both legacy report-uri
    (`application/csp-report`) and Reporting API v1 (`application/reports+json`).
    Logs sanitized directives/origins only (never query strings, bodies, or tokens).
    """
    try:
        rl_result = enforce_rate_limit(request, 'PUBLIC', key_prefix='csp_report', limit_override=30)
        if not rl_result.allowed:
            return rl_result.error_response

        if request.method != 'POST':
            response = JsonResponse({'error': True, 'message': 'Method not allowed.', 'status_code': 405}, status=405)
            apply_rate_limit_headers(response, rl_result)
            return response

        raw_body = request.body or b''
        if len(raw_body) > _MAX_CSP_REPORT_BYTES:
            response = JsonResponse(
                {'error': True, 'code': 'PAYLOAD_TOO_LARGE', 'message': 'CSP report exceeds size limit.'},
                status=413,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            payload = json.loads(raw_body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            response = JsonResponse(
                {'error': True, 'code': 'INVALID_INPUT', 'message': 'Invalid CSP report JSON.'},
                status=400,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        reports = []
        if isinstance(payload, dict):
            if isinstance(payload.get('csp-report'), dict):
                reports.append(payload['csp-report'])
            elif isinstance(payload.get('body'), dict):
                reports.append(payload['body'])
            else:
                reports.append(payload)
        elif isinstance(payload, list):
            for item in payload[:10]:
                if isinstance(item, dict):
                    reports.append(item.get('body') if isinstance(item.get('body'), dict) else item)

        for entry in reports[:10]:
            raw_directive = (
                entry.get('effective-directive')
                or entry.get('effectiveDirective')
                or entry.get('violated-directive')
            )
            directive = _clean_csp_value(raw_directive)
            blocked = _clean_csp_value(entry.get('blocked-uri') or entry.get('blockedURL'), is_url=True)
            logger.warning('CSP violation recorded directive=%s blocked=%s', directive, blocked)

        response = HttpResponse(status=204)
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in csp_report_view')
        return JsonResponse(_INTERNAL_ERROR_PAYLOAD, status=500)
