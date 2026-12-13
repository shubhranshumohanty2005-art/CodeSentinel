"""
Core views — session creation, user profile, and health check.
"""
from datetime import datetime, timezone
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
from .validation import (
    InputValidationError,
    parse_enum,
    parse_string,
    reject_unknown_fields,
    validate_job_id,
    validate_repo_id,
)

logger = logging.getLogger(__name__)


def health_check(request):
    """
    GET /api/health (or /api/health/)

    Lightweight liveness check with zero DB/Redis/Firebase work by default.
    Pass ?deep=true to verify Redis and Firebase connectivity.
    """
    if request.method not in ('GET', 'HEAD'):
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    deep = request.GET.get('deep', 'false').lower() == 'true'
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
            logger.warning(f"Health check — Redis unreachable: {e}")
            checks['redis'] = {
                'status': 'error',
                'message': str(e) if settings.DEBUG else 'Connectivity check failed.',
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
            logger.warning(f"Health check — Firebase error: {e}")
            checks['firebase'] = {
                'status': 'error',
                'message': str(e) if settings.DEBUG else 'Connectivity check failed.',
            }

    all_ok = all(c.get('status') in ('ok', 'not_configured') for c in checks.values())
    response = JsonResponse({
        'status': 'healthy' if all_ok else 'degraded',
        'service': 'codesentinel-backend',
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'checks': checks,
    })
    response['Cache-Control'] = 'no-store'
    return response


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
        return Response({'error': 'Invalid session request payload.', 'code': 'INVALID_INPUT'}, status=400)

    # Verify the Firebase ID token using the shared cached verifier
    try:
        from apps.core.firebase_auth import _classify_token_error, verify_firebase_token
        decoded = verify_firebase_token(firebase_token)
        if decoded is None:
            if settings.DEBUG:
                uid = 'dev-user'
            else:
                return Response(
                    {'error': 'Authentication service unavailable', 'code': 'AUTH_UNAVAILABLE'},
                    status=503,
                )
        else:
            uid = decoded.get('uid') if isinstance(decoded, dict) else None
            if not isinstance(uid, str) or not uid.strip():
                return Response({'error': 'Invalid Firebase token', 'code': 'AUTH_TOKEN_INVALID'}, status=401)
    except Exception as e:
        status_code, code, message = _classify_token_error(e)
        logger.warning(f"Token verification failed in session creation (code={code}): {e}")
        return Response({'error': message, 'code': code}, status=status_code)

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

    return Response({
        'uid': uid,
        'githubLogin': github_login,
        'message': 'Session created successfully',
    })


@api_view(['GET'])
def get_current_user(request):
    """
    GET /api/auth/me/

    Returns the current user's profile from Firestore.
    Requires a valid Firebase ID token in the Authorization header.
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    user = db.get_user(uid)
    if not user:
        return Response({'error': 'User not found'}, status=404)

    # Don't return the encrypted token
    user.pop('githubTokenEncrypted', None)

    return Response({
        'uid': uid,
        **user,
    })


def public_status(request):
    """
    GET /api/status (or /api/status/)

    Public lightweight service status + aggregate anonymous daily usage counts (zero PII).
    """
    if request.method not in ('GET', 'HEAD'):
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    from apps.ai.ai_client import get_ai_guard_status
    from apps.core import metrics
    from apps.core.usage import get_usage_status_summary

    resp = JsonResponse({
        'status': 'operational',
        'service': 'codesentinel-backend',
        'version': getattr(settings, 'APP_VERSION', '1.4.1'),
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'ai': get_ai_guard_status(),
        'metrics': {
            'signups_today': metrics.get_daily_count('signups'),
            'analyses_today': metrics.get_daily_count('analyses'),
        },
        'usage': get_usage_status_summary(),
    })
    resp['Cache-Control'] = 'public, max-age=30'
    return resp


@api_view(['GET'])
def get_job_status_view(request, repo_id, job_id):
    """
    GET /api/jobs/<repo_id>/<job_id>/

    Return job progress strictly scoped to the authenticated caller `uid`.
    Returns 404 when not found or owned by another user.
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        clean_repo_id = validate_repo_id(repo_id)
        clean_job_id = validate_job_id(job_id)
    except InputValidationError:
        return Response({'error': 'Invalid repository or job identifier.', 'code': 'INVALID_INPUT'}, status=400)

    from apps.core.scan_utils import get_job_record
    job = get_job_record(uid, clean_repo_id, clean_job_id) or db.get_job_status(uid, clean_repo_id, clean_job_id)
    if not job:
        return Response({'error': 'Job not found'}, status=404)

    return Response({'job': job})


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
    if request.method != 'POST':
        return JsonResponse({'error': True, 'message': 'Method not allowed.', 'status_code': 405}, status=405)

    raw_body = request.body or b''
    if len(raw_body) > _MAX_CSP_REPORT_BYTES:
        return JsonResponse(
            {'error': True, 'code': 'PAYLOAD_TOO_LARGE', 'message': 'CSP report exceeds size limit.'},
            status=413,
        )

    try:
        payload = json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': True, 'code': 'INVALID_INPUT', 'message': 'Invalid CSP report JSON.'}, status=400)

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

    return HttpResponse(status=204)
