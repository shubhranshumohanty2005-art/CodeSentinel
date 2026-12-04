"""
Core views — session creation, user profile, and health check.
"""
import logging
from rest_framework.decorators import api_view
from rest_framework.response import Response
from . import firestore_client as db

logger = logging.getLogger(__name__)


@api_view(['GET'])
def health_check(request):
    """
    GET /api/health (or /api/health/)

    Lightweight liveness check with zero DB/Redis/Firebase work by default.
    Pass ?deep=true to verify Redis and Firebase connectivity.
    """
    from datetime import datetime, timezone

    deep = request.query_params.get('deep', 'false').lower() == 'true'
    checks = {}

    if deep:
        import time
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
            from apps.core.firebase_auth import _get_firebase_app
            start = time.perf_counter()
            app = _get_firebase_app()
            latency_ms = round((time.perf_counter() - start) * 1000, 1)
            checks['firebase'] = {'status': 'ok', 'latency_ms': latency_ms} if app else {'status': 'not_configured'}
        except Exception as e:
            logger.warning(f"Health check — Firebase error: {e}")
            checks['firebase'] = {'status': 'error', 'message': str(e)}

    all_ok = all(c.get('status') in ('ok', 'not_configured') for c in checks.values())
    response = Response({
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

    # Encrypt and store GitHub token
    encrypted_token = db.encrypt_github_token(github_token) if github_token else ''

    user_data = {
        'githubLogin': github_login,
        'githubTokenEncrypted': encrypted_token,
    }

    db.create_or_update_user(uid, user_data)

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
