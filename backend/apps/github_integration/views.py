# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""GitHub integration views — slim repo listing with SWR caching and connection management."""
import logging
from django.http import JsonResponse
from rest_framework.decorators import api_view
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.rate_limit import apply_rate_limit_headers, enforce_rate_limit
from apps.core.validation import (
    InputValidationError,
    parse_positive_int,
    parse_repo_full_name,
    reject_unknown_fields,
)
from apps.core.view_helpers import handle_domain_exception, safe_error_response
from . import services

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}


@api_view(['GET'])
def list_repos(request):
    """
    GET /api/repos (and /api/github/repos/ alias)

    Returns slim repository records (`id`, `full_name`, `private`, `default_branch`,
    `updated_at`, `connected`) backed by Redis SWR + ETag conditional requests.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='repos_list', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        token = db.get_github_token(uid)
        if not token:
            response = Response(
                {
                    'error': 'GitHub token not found or expired. Please reconnect GitHub.',
                    'code': 'GITHUB_TOKEN_MISSING',
                    'reconnect': True,
                },
                status=401,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            result = services.get_repos_for_user(uid, token)
            response = JsonResponse({'repos': result['repos']}, json_dumps_params={'separators': (',', ':')})
            response['Cache-Control'] = 'private, max-age=60, stale-while-revalidate=240'
            response['Vary'] = 'Authorization'
            response['X-Cache-Status'] = result['cache_status']
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            response = handle_domain_exception(e, uid=uid, context='list_repos', request=request)
            apply_rate_limit_headers(response, rl_result)
            return response
    except Exception:
        logger.exception('Unexpected error in list_repos')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def connect_repo(request):
    """POST /api/github/repos/connect/ — Connect a repo to the user's account."""
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='repos_connect', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, {'repo_id', 'full_name'}, allow_empty=False)
            repo_id = parse_positive_int(data.get('repo_id'), 'repo_id', max_value=10_000_000_000)
            owner, repo_name, _ = parse_repo_full_name(data.get('full_name'))
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository ID or repository name.',
                status_code=400,
                context='connect_repo',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        clean_full = f"{owner}/{repo_name}"
        db.connect_repo(uid, str(repo_id), {'fullName': clean_full})
        services.update_repo_connection_in_cache(uid, repo_id, True)
        response = Response({'message': f'Connected {clean_full}'})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in connect_repo')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def disconnect_repo(request):
    """POST /api/github/repos/disconnect/ — Disconnect a repo."""
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='repos_disconnect', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, {'repo_id'}, allow_empty=False)
            repo_id = parse_positive_int(data.get('repo_id'), 'repo_id', max_value=10_000_000_000)
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository ID.',
                status_code=400,
                context='disconnect_repo',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        db.disconnect_repo(uid, str(repo_id))
        services.update_repo_connection_in_cache(uid, repo_id, False)
        response = Response({'message': 'Disconnected successfully'})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in disconnect_repo')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
