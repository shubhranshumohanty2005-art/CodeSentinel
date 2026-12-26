# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
HTTP endpoints for the lightweight Redis-backed background job queue.

Endpoints:
- ``POST /api/queue/jobs/`` — enqueue one of the 4 allowlisted long-job types
  (``batch_repo_health``, ``security_scan``, ``dep_health``, ``ai_summary``).
  Existing synchronous/SSE endpoints remain 100% backwards-compatible.
- ``GET /api/queue/jobs/<job_id>/`` — uid-scoped status polling (404 cross-user).
"""
import logging
from rest_framework.decorators import api_view
from rest_framework.response import Response

from apps.core.job_queue import (
    ALLOWED_TASK_TYPES,
    QueueFullError,
    QueueUnavailableError,
    QueueValidationError,
    enqueue_job,
    get_job,
)
from apps.core.rate_limit import apply_rate_limit_headers, enforce_rate_limit
from apps.core.validation import (
    ConsentRequiredError,
    InputValidationError,
    parse_string,
    reject_unknown_fields,
    require_ai_consent,
    validate_job_id,
    validate_repo_id,
)
from apps.core.view_helpers import safe_error_response

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}

_ENQUEUE_ALLOWED_FIELDS = frozenset({
    'task_type',
    'repo_id',
    'params',
    'idempotency_key',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
    'max_retries',
})


def _requires_ai_consent(task_type: str, params: dict) -> bool:
    if task_type in ('ai_summary', 'batch_repo_health'):
        return True
    if task_type in ('security_scan', 'dep_health'):
        return params.get('include_ai', True) is not False
    return False


@api_view(['POST'])
def enqueue_job_view(request):
    """
    POST /api/queue/jobs/

    Body:
      {
        "task_type": "batch_repo_health" | "security_scan" | "dep_health" | "ai_summary",
        "repo_id": "owner_repo",          # optional
        "params": { ... },                # small reference-only dict
        "idempotency_key": "...",         # optional (also reads Idempotency-Key header)
        "ai_consent": true,               # required for AI tasks
        "max_retries": 3                  # optional (1..10)
      }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='queue_enqueue', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _ENQUEUE_ALLOWED_FIELDS, allow_empty=False)
            raw_task_type = parse_string(data.get('task_type'), 'task_type', min_len=1, max_len=64, strip=True)
            if raw_task_type not in ALLOWED_TASK_TYPES:
                raise InputValidationError('Unsupported task_type')

            raw_repo_id = data.get('repo_id')
            repo_id = validate_repo_id(raw_repo_id) if raw_repo_id else ''

            raw_params = data.get('params')
            if raw_params is None:
                params = {}
            elif isinstance(raw_params, dict):
                params = raw_params
            else:
                raise InputValidationError('params must be a JSON object')

            if _requires_ai_consent(raw_task_type, params):
                require_ai_consent(data)

            raw_idem = data.get('idempotency_key')
            if raw_idem is None:
                header_idem = request.headers.get('Idempotency-Key') if hasattr(request, 'headers') else None
                raw_idem = header_idem.strip() if isinstance(header_idem, str) and header_idem.strip() else None
            idempotency_key = (
                parse_string(raw_idem, 'idempotency_key', min_len=1, max_len=128, strip=True)
                if raw_idem is not None
                else None
            )

            raw_max_retries = data.get('max_retries')
            max_retries = None
            if raw_max_retries is not None:
                if isinstance(raw_max_retries, bool) or not isinstance(raw_max_retries, int):
                    raise InputValidationError('max_retries must be an integer')
                if raw_max_retries < 1 or raw_max_retries > 10:
                    raise InputValidationError('max_retries must be between 1 and 10')
                max_retries = raw_max_retries
        except ConsentRequiredError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='CONSENT_REQUIRED',
                default_message='Explicit AI processing consent is required.',
                status_code=400,
                context='queue_enqueue',
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid queue job request payload.',
                status_code=400,
                context='queue_enqueue',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            enqueued = enqueue_job(
                raw_task_type,
                uid,
                repo_id=repo_id,
                params=params,
                idempotency_key=idempotency_key,
                max_retries=max_retries,
            )
        except QueueValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid queue job parameters.',
                status_code=400,
                context='queue_enqueue',
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except QueueFullError:
            response = Response(
                {
                    'error': 'Background job queue is full. Please retry shortly.',
                    'code': 'QUEUE_FULL',
                },
                status=429,
                headers={'Retry-After': '10'},
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except QueueUnavailableError:
            response = Response(
                {
                    'error': 'Background job queue is temporarily unavailable.',
                    'code': 'QUEUE_UNAVAILABLE',
                },
                status=503,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response(enqueued, status=202)
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in enqueue_job_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_queued_job_view(request, job_id):
    """
    GET /api/queue/jobs/<job_id>/

    Returns job status strictly scoped to the authenticated user.
    Returns HTTP 404 when the job does not exist or belongs to another user.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='queue_job_status', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            clean_job_id = validate_job_id(job_id)
        except InputValidationError:
            response = Response({'error': 'Invalid job identifier.', 'code': 'INVALID_INPUT'}, status=400)
            apply_rate_limit_headers(response, rl_result)
            return response

        job = get_job(clean_job_id, uid=uid)
        if not job:
            response = Response({'error': 'Job not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response(job)
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in get_queued_job_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
