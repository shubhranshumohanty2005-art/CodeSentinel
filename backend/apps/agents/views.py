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
    create_run_state,
    get_run_state,
    update_run_state,
    acquire_run_lock,
    release_run_lock,
)


logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}

_RUN_ALLOWED_FIELDS = frozenset({
    'repo',
    'repos',
    'total_prs',
    'total_issues',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
    'summary_only',
})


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
    AIGenerationHourlyThrottle,
    AIGenerationDailyThrottle,
    AIGenerationIPHourlyThrottle,
    IPBurstRateThrottle,
])
def batch_run_health_agent_view(request):
    """
    POST /api/agents/repo-health/batch/run/
    Body: { "repos": ["owner/name1", "owner/name2"], "ai_consent": true, "ai_consent_version": "2026-12-23" }
    Starts a batch health check across multiple repositories.
    Returns a run_id that can be used to check progress via GET.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='batch_run_health', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _RUN_ALLOWED_FIELDS, allow_empty=False)
            require_ai_consent(data, require_current_version=True)
            if 'summary_only' in data and not isinstance(data['summary_only'], bool):
                raise InputValidationError('summary_only must be a boolean')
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

        repo_fulls = data.get('repos', [])
        if not repo_fulls:
            response = Response(
                {'error': 'At least one repository is required in "repos" list.'},
                status=400,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        # Use first repo as lock scope
        first_repo_full = repo_fulls[0]
        try:
            first_owner, first_repo_name, first_repo_id = parse_repo_full_name(first_repo_full)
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

        run_id = create_run_state(
            uid=uid,
            repo_id=first_repo_id,
            repo_full_name=first_repo_full,
            total_prs=data.get('total_prs', 0),
            total_issues=data.get('total_issues', 0),
        )
        if not run_id:
            response = Response(
                {'error': 'Failed to create batch run state.'},
                status=500,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        # If SSE streaming is requested, use streaming response
        if wants_stream(request):
            def _worker(emit):
                try:
                    result = batch_agent.run_batch_health(
                        uid=uid,
                        repo_fulls=repo_fulls,
                        run_id=run_id,
                        progress_cb=lambda run_id, uid, pct, st, msg: emit('progress', {
                            'run_id': run_id, 'status': st, 'percent': pct, 'message': msg,
                        }),
                    )
                    # Final result emit
                    emit('result', {'run_id': run_id, 'status': result.get('status'), 'data': result}, uid=uid)
                except Exception as exc:
                    logger.error('Batch health SSE failed: %s', type(exc).__name__, exc_info=True)
                    emit('error', {'error': str(exc), 'run_id': run_id}, uid=uid)

            response = sse_job_response(_worker, uid=uid)
            apply_rate_limit_headers(response, rl_result)
            return response

        # Non-streaming: acquire lock and run batch
        holder_id = f'{uid}:batch_{uuid.uuid4().hex[:8]}'
        if not acquire_run_lock(
            uid, first_repo_id, run_id, holder_id,
        ):
            response = Response(
                {'error': 'Batch run is already in progress.'},
                status=409,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            result = batch_agent.run_batch_health(
                uid=uid,
                repo_fulls=repo_fulls,
                run_id=run_id,
                progress_cb=lambda run_id, uid, pct, st, msg: None,  # progress handled via SSE or polling,
            )
            # Release lock
            release_run_lock(uid, first_repo_id, run_id, holder_id)
        except Exception as exc:
            release_run_lock(uid, first_repo_id, run_id, holder_id)
            resp = sanitize_domain_response(
                handle_domain_exception(exc, uid=uid, context='batch_run_health_agent', request=request)
            )
            apply_rate_limit_headers(resp, rl_result)
            return resp

        response = Response({
            'runId': run_id,
            'status': result.get('status'),
            'totalRepos': result.get('totalRepos', len(repo_fulls)),
            'completedRepos': result.get('completedRepos', 0),
            'totalPrs': result.get('totalPrs', 0),
            'totalIssues': result.get('totalIssues', 0),
            'results': result.get('results', {}),
        })
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in batch_run_health_agent_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def batch_run_status_view(request, run_id):
    """
    GET /api/agents/repo-health/batch/run/<run_id>/
    Returns the current status of a batch run.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='batch_run_status', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        run_state = get_run_state(uid, '', run_id)
        if not run_state:
            response = Response({'error': 'Batch run not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response_data = {
            'runId': run_state.get('runId'),
            'status': run_state.get('status'),
            'expireAt': run_state.get('expireAt'),
            'processedRepos': run_state.get('processedRepos', 0),
            'totalRepos': run_state.get('totalRepos', 0),
            'totalPrs': run_state.get('totalPrs', 0),
            'totalIssues': run_state.get('totalIssues', 0),
            'error': run_state.get('error'),
        }
        response = Response(response_data)
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in batch_run_status_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def batch_run_cancel_view(request, run_id):
    """
    POST /api/agents/repo-health/batch/run/<run_id>/cancel/
    Cancels a running batch run.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='batch_run_cancel', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        # Mark the run state as cancelled
        success = update_run_state(
            uid, '', run_id, {
                'status': STATUS_CANCELLED,
                'error': 'Batch run cancelled by user',
            },
        )
        if not success:
            response = Response({'error': 'Failed to cancel batch run'}, status=500)
            apply_rate_limit_headers(response, rl_result)
            return response

        # Try to release the lock if held
        # We need a repo_id - use the first repo from the run state
        run_state = get_run_state(uid, '', run_id)
        if run_state:
            repo_id = run_state.get('repoId', '')
            holder_id = run_state.get('lockHeldBy', '')
            if holder_id:
                release_run_lock(uid, repo_id, run_id, holder_id)

        response = Response({'status': 'cancelled'})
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
