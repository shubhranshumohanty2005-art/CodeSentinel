"""
Core views — session creation, user profile, and health check.
"""
from datetime import datetime, timezone
import logging
import time
from django.conf import settings
from django.http import JsonResponse
from rest_framework.decorators import api_view
from rest_framework.response import Response
from . import firestore_client as db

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
            checks['redis'] = {'status': 'error', 'message': str(e)}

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
            checks['firebase'] = {'status': 'error', 'message': str(e)}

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

    Body: { "firebase_token": "...", "github_token": "...", "github_login": "..." }
    """
    firebase_token = request.data.get('firebase_token', '')
    github_token = request.data.get('github_token', '')
    github_login = request.data.get('github_login', '')

    if not firebase_token:
        return Response({'error': 'firebase_token is required'}, status=400)

    # Verify the Firebase ID token using the shared cached verifier
    try:
        from apps.core.firebase_auth import verify_firebase_token
        decoded = verify_firebase_token(firebase_token)
        if decoded:
            uid = decoded['uid']
        else:
            uid = 'dev-user'
    except Exception as e:
        logger.warning(f"Token verification failed in session creation: {e}")
        return Response({'error': 'Invalid Firebase token'}, status=401)

    existing_user = db.get_user(uid)

    # Encrypt and store GitHub token
    encrypted_token = db.encrypt_github_token(github_token) if github_token else ''

    user_data = {
        'githubLogin': github_login,
        'githubTokenEncrypted': encrypted_token,
    }
    oauth_scope = request.data.get('oauth_scope')
    if oauth_scope in ('public_repo', 'repo'):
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

    from apps.core.validation import validate_repo_id, validate_job_id, InputValidationError
    try:
        clean_repo_id = validate_repo_id(repo_id)
        clean_job_id = validate_job_id(job_id)
    except InputValidationError as exc:
        return Response({'error': str(exc)}, status=400)

    from apps.core.scan_utils import get_job_record
    job = get_job_record(uid, clean_repo_id, clean_job_id) or db.get_job_status(uid, clean_repo_id, clean_job_id)
    if not job:
        return Response({'error': 'Job not found'}, status=404)

    return Response({'job': job})
