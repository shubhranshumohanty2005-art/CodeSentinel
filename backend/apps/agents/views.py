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
from . import repo_health_agent
from . import batch_state
from . import batch_agent

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}

_RUN_ALLOWED_FIELDS = frozenset({
    'repo',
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
                context='get_health_report',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        report = db.get_latest_health_report(clean_repo_id, uid=uid)
        if not report:
            response = Response({'error': 'No health report found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response({'report': report})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in get_health_report_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


_BATCH_ALLOWED_FIELDS = frozenset({
    'repos',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
})


@api_view(['POST'])
@throttle_classes([
    AIGenerationHourlyThrottle,
    AIGenerationDailyThrottle,
    AIGenerationIPHourlyThrottle,
    IPBurstRateThrottle,
])
def run_batch_health_view(request):
    """
    POST /api/agents/repo-health/batch/run/
    Body: { "repos": ["owner/name", ...], "ai_consent": true, "ai_consent_version": "...", "ai_consent_at": "..." }

    Starts a batched Repo Health Agent check across multiple repositories.
    Returns immediately with a runId; poll GET /api/agents/repo-health/batch/run/<run_id>/
    for status and results.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='batch_repo_health_run', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _BATCH_ALLOWED_FIELDS, allow_empty=False)
            require_ai_consent(data, require_current_version=True)
            repos = data.get('repos', [])
            if not isinstance(repos, list) or not repos:
                raise InputValidationError('repos must be a non-empty list of "owner/name" strings')
            # Validate each repo format
            for repo_full in repos:
                if not isinstance(repo_full, str):
                    raise InputValidationError('Each repo must be a string in "owner/name" format')
                parse_repo_full_name(repo_full)
        except ConsentRequiredError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='CONSENT_REQUIRED',
                default_message='Explicit AI processing consent is required.',
                status_code=400,
                context='run_batch_health_agent',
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
                context='run_batch_health_agent',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        run_id = f'batch_{uuid.uuid4().hex[:12]}'

        # Create run state in Firestore
        try:
            from apps.core import firestore_client as db
            db_client = db._get_firestore_client()
            if not db_client:
                return Response(
                    {'error': 'Firestore unavailable', 'code': 'FIRESTORE_UNAVAILABLE'},
                    status=503,
                )

            # De-duplicate repos while preserving order
            seen = set()
            unique_repos = []
            for r in repos:
                if r not in seen:
                    seen.add(r)
                    unique_repos.append(r)

            run_state = batch_state.create_run_state(
                uid=uid,
                repo_id=unique_repos[0].replace('/', '_'),
                repo_full_name=unique_repos[0],
                total_prs=0,
                total_issues=0,
                pr_batch_size=batch_state.DEFAULT_PR_BATCH_SIZE,
                issue_batch_size=batch_state.DEFAULT_ISSUE_BATCH_SIZE,
                max_retries=batch_state.DEFAULT_MAX_RETRIES,
            )
            if not run_state:
                return Response(
                    {'error': 'Failed to create run state', 'code': 'RUN_STATE_CREATE_FAILED'},
                    status=503,
                )
        except Exception:
            logger.exception('Unexpected error creating batch run state')
            return Response(_INTERNAL_ERROR_PAYLOAD, status=500)

        # Start batch processing asynchronously (fire and forget via SSE-like pattern)
        # For now, run synchronously but with per-repo rate limiting
        try:
            batch_result = batch_agent.run_batch_health(
                uid=uid,
                repo_fulls=unique_repos,
                run_id=run_id,
                progress_cb=None,
            )
        except ValueError as exc:
            return Response(
                {'error': str(exc), 'code': 'BATCH_START_FAILED'},
                status=400,
            )
        except Exception:
            logger.exception('Unexpected error in batch health agent')
            return Response(_INTERNAL_ERROR_PAYLOAD, status=500)

        response = Response({
            'runId': run_id,
            'status': batch_result.get('status', 'unknown'),
            'totalRepos': batch_result.get('totalRepos', 0),
            'message': 'Batch health check started. Poll GET /api/agents/repo-health/batch/run/<run_id>/ for results.',
        })
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in run_batch_health_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_batch_run_status_view(request, run_id):
    """
    GET /api/agents/repo-health/batch/run/<run_id>/

    Returns the current status and results of a batch health check run.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='batch_run_status', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            # Extract repo_id from run state - we need to look it up
            # Since run_id is unique per user, we need to search across repos.
            # For simplicity, store run_id -> repo_id mapping or just accept repo_id as param.
            # For now, we require repo_id as a query param.
            repo_id = request.GET.get('repoId')
            if not repo_id:
                return Response(
                    {'error': 'repoId query parameter is required', 'code': 'MISSING_REPO_ID'},
                    status=400,
                )

            run_state = batch_state.get_run_state(uid, repo_id, run_id)
            if not run_state:
                return Response(
                    {'error': 'Batch run not found', 'code': 'RUN_NOT_FOUND'},
                    status=404,
                )

            response = Response({
                'runId': run_state.get('runId'),
                'repoId': run_state.get('repoId'),
                'repoFullName': run_state.get('repoFullName'),
                'status': run_state.get('status'),
                'snapshotAt': run_state.get('snapshotAt'),
                'totalPrs': run_state.get('totalPrs'),
                'totalIssues': run_state.get('totalIssues'),
                'processedRepos': run_state.get('processedRepos'),
                'totalRepos': run_state.get('totalRepos'),
                'currentBatch': run_state.get('currentBatch'),
                'results': run_state.get('results'),
                'repoResults': run_state.get('repoResults'),
                'error': run_state.get('error'),
                'createdAt': run_state.get('createdAt'),
                'updatedAt': run_state.get('updatedAt'),
            })
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception:
            logger.exception('Unexpected error getting batch run status')
            return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
    except Exception:
        logger.exception('Unexpected error in get_batch_run_status_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
