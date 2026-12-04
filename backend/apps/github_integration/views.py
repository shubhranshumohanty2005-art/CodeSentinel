"""GitHub integration views — slim repo listing with SWR caching and connection management."""
import logging
from rest_framework.decorators import api_view
from rest_framework.response import Response
from apps.core import firestore_client as db
from . import services

logger = logging.getLogger(__name__)


@api_view(['GET'])
def list_repos(request):
    """
    GET /api/repos (and /api/github/repos/ alias)

    Returns slim repository records (`id`, `full_name`, `private`, `default_branch`,
    `updated_at`, `connected`) backed by Redis SWR + ETag conditional requests.
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    token = db.get_github_token(uid)
    if not token:
        return Response({'error': 'GitHub token not found. Please re-authenticate.'}, status=400)

    try:
        result = services.get_repos_for_user(uid, token)
        response = Response({'repos': result['repos']})
        response['Cache-Control'] = 'private, max-age=60, stale-while-revalidate=240'
        response['Vary'] = 'Authorization'
        response['X-Cache-Status'] = result['cache_status']
        return response
    except Exception as e:
        logger.error(f"Failed to list repos: {e}")
        return Response({'error': str(e)}, status=500)


@api_view(['POST'])
def connect_repo(request):
    """POST /api/github/repos/connect/ — Connect a repo to the user's account."""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    repo_id = request.data.get('repo_id')
    full_name = request.data.get('full_name')

    if not repo_id or not full_name:
        return Response({'error': 'repo_id and full_name are required'}, status=400)

    db.connect_repo(uid, str(repo_id), {'fullName': full_name})
    services.update_repo_connection_in_cache(uid, repo_id, True)
    return Response({'message': f'Connected {full_name}'})


@api_view(['POST'])
def disconnect_repo(request):
    """POST /api/github/repos/disconnect/ — Disconnect a repo."""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    repo_id = request.data.get('repo_id')
    if not repo_id:
        return Response({'error': 'repo_id is required'}, status=400)

    db.disconnect_repo(uid, str(repo_id))
    services.update_repo_connection_in_cache(uid, repo_id, False)
    return Response({'message': 'Disconnected successfully'})
