"""GitHub integration views — slim repo listing with SWR caching and connection management."""
import logging
from django.http import JsonResponse
from rest_framework.decorators import api_view
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.validation import (
    InputValidationError,
    parse_positive_int,
    parse_repo_full_name,
    reject_unknown_fields,
)
from apps.core.view_helpers import handle_domain_exception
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
        return Response(
            {
                'error': 'GitHub token not found or expired. Please reconnect GitHub.',
                'code': 'GITHUB_TOKEN_MISSING',
                'reconnect': True,
            },
            status=401,
        )

    try:
        result = services.get_repos_for_user(uid, token)
        response = JsonResponse({'repos': result['repos']}, json_dumps_params={'separators': (',', ':')})
        response['Cache-Control'] = 'private, max-age=60, stale-while-revalidate=240'
        response['Vary'] = 'Authorization'
        response['X-Cache-Status'] = result['cache_status']
        return response
    except Exception as e:
        return handle_domain_exception(e, uid=uid, context='list_repos')


@api_view(['POST'])
def connect_repo(request):
    """POST /api/github/repos/connect/ — Connect a repo to the user's account."""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        data = reject_unknown_fields(request.data, {'repo_id', 'full_name'}, allow_empty=False)
        repo_id = parse_positive_int(data.get('repo_id'), 'repo_id', max_value=10_000_000_000)
        owner, repo_name, _ = parse_repo_full_name(data.get('full_name'))
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    clean_full = f"{owner}/{repo_name}"
    db.connect_repo(uid, str(repo_id), {'fullName': clean_full})
    services.update_repo_connection_in_cache(uid, repo_id, True)
    return Response({'message': f'Connected {clean_full}'})


@api_view(['POST'])
def disconnect_repo(request):
    """POST /api/github/repos/disconnect/ — Disconnect a repo."""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        data = reject_unknown_fields(request.data, {'repo_id'}, allow_empty=False)
        repo_id = parse_positive_int(data.get('repo_id'), 'repo_id', max_value=10_000_000_000)
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    db.disconnect_repo(uid, str(repo_id))
    services.update_repo_connection_in_cache(uid, repo_id, False)
    return Response({'message': 'Disconnected successfully'})
