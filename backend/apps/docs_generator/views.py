# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Docs Generator views — JSON and SSE streaming endpoints."""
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
    parse_enum,
    parse_repo_full_name,
    parse_string,
    reject_unknown_fields,
    require_ai_consent,
    sanitize_repo_path,
    validate_git_ref,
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
    'mode',
    'base_ref',
    'head_ref',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
})
_COMMIT_ALLOWED_FIELDS = frozenset({'repo', 'file_path', 'content', 'message'})


@api_view(['POST'])
@throttle_classes([
    AIGenerationHourlyThrottle,
    AIGenerationDailyThrottle,
    AIGenerationIPHourlyThrottle,
    IPBurstRateThrottle,
])
def generate_docs_view(request):
    """
    POST /api/docs/generate/
    Body: {
        "repo": "owner/name", "mode": "readme"|"changelog",
        "base_ref?": "...", "head_ref?": "...", "ai_consent": true
    }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            logger.warning('Docs generate: no user_id on request')
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='docs_generate', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _GENERATE_ALLOWED_FIELDS, allow_empty=False)
            require_ai_consent(data)
            mode = parse_enum(data.get('mode'), 'mode', ('readme', 'changelog'), default='readme')
            owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
            raw_base = data.get('base_ref')
            raw_head = data.get('head_ref')
            base_ref = validate_git_ref(raw_base if raw_base not in (None, '') else 'main~10', 'base_ref')
            head_ref = validate_git_ref(raw_head if raw_head not in (None, '') else 'main', 'head_ref')
        except ConsentRequiredError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='CONSENT_REQUIRED',
                default_message='Explicit AI processing consent is required.',
                status_code=400,
                context='generate_docs',
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository, mode, or git reference.',
                status_code=400,
                context='generate_docs',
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

        job_id = f'docs_{mode}_{uuid.uuid4().hex[:8]}'

        if wants_stream(request):
            def _worker(emit):
                emit('progress', {
                    'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': f'Starting {mode} generation...',
                })

                def cb(pct, st, msg):
                    emit('progress', {'job_id': job_id, 'status': st, 'percent': pct, 'message': msg})
                try:
                    if mode == 'changelog':
                        result = services.generate_changelog(
                            token, owner, repo_name, base_ref, head_ref, repo_id, None, progress_cb=cb, uid=uid
                        )
                    else:
                        result = services.generate_readme(
                            token, owner, repo_name, repo_id, None, progress_cb=cb, uid=uid
                        )
                    metrics.increment('analyses')
                    emit('result', {'result': result, 'job_id': job_id})
                except Exception as exc:
                    req_id = get_request_id(request)
                    payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                    safe_payload = sanitize_error_payload(payload, status_code)
                    logger.error(
                        'Docs generation failed (status=%s, type=%s, request_id=%s)',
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

        db.update_job_status(repo_id, job_id, 'queued', 0, f'Starting {mode} generation...', uid=uid)

        try:
            if mode == 'changelog':
                result = services.generate_changelog(
                    token, owner, repo_name, base_ref, head_ref, repo_id, job_id, uid=uid
                )
            else:
                result = services.generate_readme(
                    token, owner, repo_name, repo_id, job_id, uid=uid
                )
            metrics.increment('analyses')
            response = Response({'result': result, 'job_id': job_id})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            resp = sanitize_domain_response(
                handle_domain_exception(e, uid=uid, context='generate_docs', request=request)
            )
            safe_msg = (
                resp.data.get('error', 'Docs generation failed.')
                if isinstance(resp.data, dict)
                else 'Docs generation failed.'
            )
            db.update_job_status(repo_id, job_id, 'error', 0, str(safe_msg), uid=uid)
            apply_rate_limit_headers(resp, rl_result)
            return resp
    except Exception:
        logger.exception('Unexpected error in generate_docs_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def commit_docs_view(request):
    """
    POST /api/docs/commit/
    Body: { "repo": "owner/name", "file_path": "README.md", "content": "...", "message": "..." }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='docs_commit', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _COMMIT_ALLOWED_FIELDS, allow_empty=False)
            owner, repo_name, _ = parse_repo_full_name(data.get('repo', ''))
            raw_path = data.get('file_path')
            file_path = sanitize_repo_path(raw_path if raw_path is not None else 'README.md', 'file_path')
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
                default='docs: update generated documentation',
                allow_newlines=True,
            )
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository, file path, content, or commit message.',
                status_code=400,
                context='commit_docs',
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
            result = services.commit_docs_to_github(token, owner, repo_name, file_path, content, message)
            response = Response({'message': 'Docs committed successfully', 'result': result})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            response = sanitize_domain_response(
                handle_domain_exception(e, uid=uid, context='commit_docs', request=request)
            )
            apply_rate_limit_headers(response, rl_result)
            return response
    except Exception:
        logger.exception('Unexpected error in commit_docs_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
