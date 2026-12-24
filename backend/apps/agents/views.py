# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Agents views — Repo Health Agent endpoints (JSON and SSE streaming)."""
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
    reject_unknown_fields,
    require_ai_consent,
    validate_repo_id,
)
from apps.core.view_helpers import (
    error_payload_from_exception,
    get_request_id,
    handle_domain_exception,
    safe_error_response,
)
from . import repo_health_agent, batch_agent
from .batch_state import (
    STATUS_CANCELLED,
    get_run_state,
    resolve_repo_id_for_run,
    update_run_state,
)


logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}

_RUN_ALLOWED_FIELDS = frozenset({
    'repo',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
    'summary_only',
})

_BATCH_RUN_ALLOWED_FIELDS = frozenset({
    'repo',
    'run_id',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
    'retry_failed_only',
})

_ACTIVE_CONTINUATION_STATUSES = frozenset({'queued', 'running', 'paused'})


def _is_verified_active_batch_continuation(request) -> bool:
    """Return True only when request continues an existing active run owned by request.user_id."""
    cached = getattr(request, '_verified_batch_continuation', None)
    if cached is not None:
        return bool(cached)
    result = False
    try:
        uid = getattr(request, 'user_id', None)
        data = getattr(request, 'data', None)
        if not isinstance(data, dict):
            return False
        if uid and not data.get('retry_failed_only'):
            raw_run_id = data.get('run_id')
            raw_repo = data.get('repo')
            if isinstance(raw_run_id, str) and raw_run_id.strip() and isinstance(raw_repo, str) and raw_repo.strip():
                _, _, repo_id = parse_repo_full_name(raw_repo)
                run_state = get_run_state(uid, repo_id, raw_run_id.strip())
                if isinstance(run_state, dict) and run_state.get('status') in _ACTIVE_CONTINUATION_STATUSES:
                    result = True
    except Exception:
        result = False
    try:
        request._verified_batch_continuation = result
    except Exception:
        pass
    return result


class BatchStartAIHourlyThrottle(AIGenerationHourlyThrottle):
    """Apply hourly AI throttle only on new batch starts; continuations use IP burst + GLOBAL."""

    def allow_request(self, request, view):
        if _is_verified_active_batch_continuation(request):
            return True
        return super().allow_request(request, view)


class BatchStartAIDailyThrottle(AIGenerationDailyThrottle):
    """Apply daily AI throttle only on new batch starts; continuations use IP burst + GLOBAL."""

    def allow_request(self, request, view):
        if _is_verified_active_batch_continuation(request):
            return True
        return super().allow_request(request, view)


class BatchStartAIIPHourlyThrottle(AIGenerationIPHourlyThrottle):
    """Apply per-IP hourly AI throttle only on new batch starts; continuations use IP burst + GLOBAL."""

    def allow_request(self, request, view):
        if _is_verified_active_batch_continuation(request):
            return True
        return super().allow_request(request, view)


@api_view(['POST'])
@throttle_classes([
    AIGenerationHourlyThrottle,
    AIGenerationDailyThrottle,
    AIGenerationIPHourlyThrottle,
    IPBurstRateThrottle,
])
def run_health_agent_view(request):
    """
    POST /api/agents/repo-health/run/
    Body: { "repo": "owner/name", "ai_consent": true, "summary_only": false }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='repo_health_run', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _RUN_ALLOWED_FIELDS, allow_empty=False)
            require_ai_consent(data)
            owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
            if 'summary_only' in data:
                if not isinstance(data['summary_only'], bool):
                    raise InputValidationError('summary_only must be a boolean')
                summary_only = data['summary_only']
            else:
                summary_only = False
        except ConsentRequiredError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='CONSENT_REQUIRED',
                default_message='Explicit AI processing consent is required.',
                status_code=400,
                context='run_health_agent',
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository name or request payload.',
                status_code=400,
                context='run_health_agent',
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

        clean_full = f'{owner}/{repo_name}'
        job_id = f'health_{uuid.uuid4().hex[:8]}'

        if wants_stream(request):
            def _worker(emit):
                emit('progress', {
                    'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': 'Starting health agent...',
                })
                try:
                    report = repo_health_agent.run(
                        clean_full, uid, None,
                        progress_cb=lambda pct, st, msg: emit('progress', {
                            'job_id': job_id, 'status': st, 'percent': pct, 'message': msg,
                        }),
                        summary_only=summary_only,
                    )
                    metrics.increment('analyses')
                    emit('result', {'report': report, 'job_id': job_id})
                except Exception as exc:
                    req_id = get_request_id(request)
                    payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                    safe_payload = sanitize_error_payload(payload, status_code)
                    logger.error(
                        'Health agent failed (status=%s, type=%s, request_id=%s)',
                        status_code,
                        type(exc).__name__, req_id,
                    )
                    emit(
                        'error',
                        {**safe_payload, 'status_code': status_code, 'job_id': job_id, 'request_id': req_id},
                    )

            response = sse_job_response(_worker, uid=uid)
            apply_rate_limit_headers(response, rl_result)
            return response

        db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting health agent...', uid=uid)

        try:
            report = repo_health_agent.run(clean_full, uid, job_id, summary_only=summary_only)
            metrics.increment('analyses')
            response = Response({'report': report, 'job_id': job_id})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            resp = sanitize_domain_response(
                handle_domain_exception(e, uid=uid, context='run_health_agent', request=request)
            )
            safe_msg = (
                resp.data.get('error', 'Health agent failed.')
                if isinstance(resp.data, dict)
                else 'Health agent failed.'
            )
            db.update_job_status(repo_id, job_id, 'error', 0, str(safe_msg), uid=uid)
            apply_rate_limit_headers(resp, rl_result)
            return resp
    except Exception:
        logger.exception('Unexpected error in run_health_agent_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
@throttle_classes([
    BatchStartAIHourlyThrottle,
    BatchStartAIDailyThrottle,
    BatchStartAIIPHourlyThrottle,
    IPBurstRateThrottle,
])
def batch_run_health_agent_view(request):
    """
    POST /api/agents/repo-health/batch/run/
    Body: { "repo": "owner/name", "run_id": "<optional>", "ai_consent": true, "retry_failed_only": false }
    Runs or continues one resumable batch step for a single repository.
    Counts ONE batch run as ONE EXPENSIVE request; verified active continuations use GLOBAL tier.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        is_continuation = _is_verified_active_batch_continuation(request)
        if is_continuation:
            rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='batch_continue_health', user_id=uid)
        else:
            rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='batch_run_health', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _BATCH_RUN_ALLOWED_FIELDS, allow_empty=False)
            require_ai_consent(data, require_current_version=True)
            owner, repo_name, _ = parse_repo_full_name(data.get('repo', ''))
            raw_run_id = data.get('run_id')
            if raw_run_id is not None:
                if not isinstance(raw_run_id, str) or not raw_run_id.strip():
                    raise InputValidationError('run_id must be a non-empty string')
                run_id = raw_run_id.strip()
            else:
                run_id = None
            if 'retry_failed_only' in data:
                if not isinstance(data['retry_failed_only'], bool):
                    raise InputValidationError('retry_failed_only must be a boolean')
                retry_failed_only = data['retry_failed_only']
            else:
                retry_failed_only = False
        except ConsentRequiredError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='CONSENT_REQUIRED',
                default_message='Explicit AI processing consent is required.',
                status_code=400,
                context='batch_run_health_agent',
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository name or request payload.',
                status_code=400,
                context='batch_run_health_agent',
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

        clean_full = f'{owner}/{repo_name}'

        if wants_stream(request):
            def _worker(emit):
                try:
                    result = batch_agent.run_batch_step(
                        uid=uid,
                        repo_full=clean_full,
                        run_id=run_id,
                        progress_cb=lambda payload: emit('progress', payload),
                        retry_failed_only=retry_failed_only,
                    )
                    if result.get('status') == 'lock_contended':
                        emit('error', {
                            'error': result.get('error') or 'Batch run is already in progress.',
                            'code': 'RUN_LOCK_CONTENDED',
                            'status_code': 409,
                            'runId': result.get('runId'),
                        })
                        return
                    emit('result', result)
                except LookupError:
                    emit('error', {
                        'error': 'Batch run not found.',
                        'code': 'BATCH_RUN_NOT_FOUND',
                        'status_code': 404,
                    })
                except Exception as exc:
                    req_id = get_request_id(request)
                    logger.error(
                        'Batch health SSE failed (type=%s, request_id=%s)',
                        type(exc).__name__, req_id,
                    )
                    emit('error', {
                        'error': 'Batch health check failed.',
                        'code': 'INTERNAL_ERROR',
                        'status_code': 500,
                        'request_id': req_id,
                    })

            response = sse_job_response(_worker, uid=uid)
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            result = batch_agent.run_batch_step(
                uid=uid,
                repo_full=clean_full,
                run_id=run_id,
                retry_failed_only=retry_failed_only,
            )
        except LookupError:
            response = Response({'error': 'Batch run not found.', 'code': 'BATCH_RUN_NOT_FOUND'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response
        except RuntimeError:
            response = Response(
                {'error': 'Failed to create batch run state.', 'code': 'RUN_STATE_UNAVAILABLE'},
                status=500,
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as exc:
            resp = sanitize_domain_response(
                handle_domain_exception(exc, uid=uid, context='batch_run_health_agent', request=request)
            )
            apply_rate_limit_headers(resp, rl_result)
            return resp

        status_code = 409 if result.get('status') == 'lock_contended' else 200
        if status_code == 409:
            result['code'] = 'RUN_LOCK_CONTENDED'
        response = Response(result, status=status_code)
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in batch_run_health_agent_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


def _resolve_batch_repo_id(request, uid: str, run_id: str) -> str | None:
    raw_repo = request.query_params.get('repo') or (
        request.data.get('repo') if isinstance(getattr(request, 'data', None), dict) else None
    )
    if raw_repo:
        _, _, repo_id = parse_repo_full_name(str(raw_repo))
        return repo_id
    return resolve_repo_id_for_run(uid, run_id)


@api_view(['GET'])
def batch_run_status_view(request, run_id):
    """
    GET /api/agents/repo-health/batch/run/<run_id>/?repo=owner/name
    Returns the current status of a batch run.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='batch_run_status', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            repo_id = _resolve_batch_repo_id(request, uid, run_id)
        except InputValidationError as exc:
            response = safe_error_response(
                exc, request=request, code='INVALID_INPUT',
                default_message='Invalid repository name.', status_code=400,
                context='batch_run_status',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        run_state = get_run_state(uid, repo_id, run_id) if repo_id else None
        if not run_state:
            response = Response({'error': 'Batch run not found', 'code': 'BATCH_RUN_NOT_FOUND'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response(batch_agent._format_status_response(run_state))
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in batch_run_status_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def batch_run_cancel_view(request, run_id):
    """
    POST /api/agents/repo-health/batch/run/<run_id>/cancel/
    Body (optional): { "repo": "owner/name" }
    Cancels a running or paused batch run.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='batch_run_cancel', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            repo_id = _resolve_batch_repo_id(request, uid, run_id)
        except InputValidationError as exc:
            response = safe_error_response(
                exc, request=request, code='INVALID_INPUT',
                default_message='Invalid repository name.', status_code=400,
                context='batch_run_cancel',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        if not repo_id:
            response = Response({'error': 'Batch run not found', 'code': 'BATCH_RUN_NOT_FOUND'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        run_state = get_run_state(uid, repo_id, run_id)
        if not run_state:
            response = Response({'error': 'Batch run not found', 'code': 'BATCH_RUN_NOT_FOUND'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        success = update_run_state(
            uid, repo_id, run_id, {
                'status': STATUS_CANCELLED,
                'paused': False,
                'message': 'Batch run cancelled by user.',
                'error': 'Batch run cancelled by user',
            },
        )
        if not success:
            response = Response({'error': 'Failed to cancel batch run'}, status=500)
            apply_rate_limit_headers(response, rl_result)
            return response

        updated = get_run_state(uid, repo_id, run_id) or {**run_state, 'status': STATUS_CANCELLED}
        response = Response(batch_agent._format_status_response(updated))
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in batch_run_cancel_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def repo_health_estimate_view(request):
    """GET /api/agents/repo-health/estimate/?repo=owner/name

    Returns the batch estimate (counts, cached reviews, AI calls, batches,
    remaining quota) computed with GitHub + cache only - no AI calls.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='repo_health_estimate', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        repo_full = request.query_params.get('repo', '')
        try:
            owner, repo_name, _ = parse_repo_full_name(repo_full)
        except InputValidationError as exc:
            response = safe_error_response(
                exc, request=request, code='INVALID_INPUT',
                default_message='Invalid repository name.', status_code=400,
                context='repo_health_estimate',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            estimate = repo_health_agent.build_repo_health_estimate(uid, f'{owner}/{repo_name}')
        except PermissionError:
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

        response = Response(estimate)
        response['Cache-Control'] = 'no-store'
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in repo_health_estimate_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_health_report_view(request, repo_id):
    """GET /api/agents/repo-health/report/<repo_id>/"""
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='repo_health_report', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            clean_repo_id = validate_repo_id(repo_id)
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository ID.',
                status_code=400,
                context='agents.get_health_report',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        report = db.get_latest_health_report(clean_repo_id, uid=uid)
        if not report:
            response = Response({'error': 'Report not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response({'report': report})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in get_health_report_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
