# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Test Scaffolding views — JSON and SSE streaming endpoints."""
import logging
import uuid
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core import metrics
from apps.core.exceptions import sanitize_domain_response, sanitize_error_payload
from apps.core.rate_limit import apply_rate_limit_headers, enforce_rate_limit
from apps.core.streaming import sse_job_response, wants_stream
from apps.core.throttling import (
    AIGenerationDailyThrottle,
    AIGenerationHourlyThrottle,
    AIGenerationIPHourlyThrottle,
    IPBurstRateThrottle,
)
from apps.core.validation import (
    ConsentRequiredError,
    InputValidationError,
    parse_repo_full_name,
    parse_string,
    reject_unknown_fields,
    require_ai_consent,
    sanitize_repo_path,
    validate_function_name,
)
from apps.core.view_helpers import (
    error_payload_from_exception,
    get_request_id,
    handle_domain_exception,
    safe_error_response,
)
from . import services

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}

_GENERATE_ALLOWED_FIELDS = frozenset({
    'repo',
    'file_path',
    'function_name',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
})
_COMMIT_ALLOWED_FIELDS = frozenset({'repo', 'test_path', 'content', 'message'})


@api_view(['POST'])
@throttle_classes([
    AIGenerationHourlyThrottle,
    AIGenerationDailyThrottle,
    AIGenerationIPHourlyThrottle,
    IPBurstRateThrottle,
])
def generate_tests_view(request):
    """
    POST /api/test-scaffolding/generate/
    Body: { "repo": "owner/name", "file_path": "src/utils.py", "function_name?": "my_func", "ai_consent": true }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='test_scaffold_generate', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _GENERATE_ALLOWED_FIELDS, allow_empty=False)
            require_ai_consent(data)
            owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
            file_path = sanitize_repo_path(data.get('file_path', ''), 'file_path')
            function_name = validate_function_name(data.get('function_name'))
        except ConsentRequiredError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='CONSENT_REQUIRED',
                default_message='Explicit AI processing consent is required.',
                status_code=400,
                context='generate_tests',
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository, file path, or function name.',
                status_code=400,
                context='generate_tests',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        token = db.get_github_token(uid)
        if not token:
            response = Response(
                {
                    'error': 'GitHub token not found. Please sign out and sign in again to re-authorize.',
                    'code': 'GITHUB_TOKEN_MISSING',
                    'reconnect': True,
                },
                status=401,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        job_id = f'test_{uuid.uuid4().hex[:8]}'

        if wants_stream(request):
            def _worker(emit):
                emit('progress', {
                    'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': 'Starting test generation...',
                })
                try:
                    result = services.generate_tests(
                        token, owner, repo_name, file_path, repo_id, function_name, None,
                        progress_cb=lambda pct, st, msg: emit('progress', {
                            'job_id': job_id, 'status': st, 'percent': pct, 'message': msg,
                        }),
                        uid=uid,
                    )
                    metrics.increment('analyses')
                    emit('result', {'result': result, 'job_id': job_id})
                except Exception as exc:
                    req_id = get_request_id(request)
                    payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                    safe_payload = sanitize_error_payload(payload, status_code)
                    logger.error(
                        'Test generation failed (status=%s, type=%s, request_id=%s)',
                        status_code,
                        type(exc).__name__,
                        req_id,
                    )
                    emit(
                        'error',
                        {**safe_payload, 'status_code': status_code, 'job_id': job_id, 'request_id': req_id},
                    )

            response = sse_job_response(_worker, uid=uid)
            apply_rate_limit_headers(response, rl_result)
            return response

        db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting test generation...', uid=uid)

        try:
            result = services.generate_tests(
                token, owner, repo_name, file_path, repo_id, function_name, job_id, uid=uid
            )
            metrics.increment('analyses')
            response = Response({'result': result, 'job_id': job_id})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            resp = sanitize_domain_response(
                handle_domain_exception(e, uid=uid, context='generate_tests', request=request)
            )
            safe_msg = (
                resp.data.get('error', 'Test generation failed.')
                if isinstance(resp.data, dict)
                else 'Test generation failed.'
            )
            db.update_job_status(repo_id, job_id, 'error', 0, str(safe_msg), uid=uid)
            apply_rate_limit_headers(resp, rl_result)
            return resp
    except Exception:
        logger.exception('Unexpected error in generate_tests_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def commit_test_view(request):
    """
    POST /api/test-scaffolding/commit/
    Body: { "repo": "owner/name", "test_path": "tests/test_utils.py", "content": "...", "message": "..." }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='test_scaffold_commit', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _COMMIT_ALLOWED_FIELDS, allow_empty=False)
            owner, repo_name, _ = parse_repo_full_name(data.get('repo', ''))
            test_path = sanitize_repo_path(data.get('test_path', ''), 'test_path')
            content = parse_string(
                data.get('content'),
                'content',
                min_len=1,
                max_len=1_000_000,
                strip=False,
                allow_newlines=True,
            )
            message = parse_string(
                data.get('message'),
                'message',
                min_len=1,
                max_len=1000,
                strip=True,
                allow_none=True,
                default='test: add generated unit tests',
                allow_newlines=True,
            )
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository, test path, content, or commit message.',
                status_code=400,
                context='commit_test',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        token = db.get_github_token(uid)
        if not token:
            response = Response(
                {
                    'error': 'GitHub token not found. Please reconnect GitHub.',
                    'code': 'GITHUB_TOKEN_MISSING',
                    'reconnect': True,
                },
                status=401,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            result = services.commit_test_to_github(token, owner, repo_name, test_path, content, message)
            response = Response({'message': 'Test file committed successfully', 'result': result})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            response = sanitize_domain_response(
                handle_domain_exception(e, uid=uid, context='commit_test', request=request)
            )
            apply_rate_limit_headers(response, rl_result)
            return response
    except Exception:
        logger.exception('Unexpected error in commit_test_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
