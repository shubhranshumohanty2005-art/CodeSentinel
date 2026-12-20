# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""PR Review views — analyze PRs (JSON or SSE stream) and post comments to GitHub."""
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
    parse_positive_int,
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
from . import services

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}

_ANALYZE_ALLOWED_FIELDS = frozenset({
    'repo',
    'pr_number',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
})
_POST_ALLOWED_FIELDS = frozenset({'repo', 'pr_number'})


@api_view(['POST'])
@throttle_classes([
    AIGenerationHourlyThrottle,
    AIGenerationDailyThrottle,
    AIGenerationIPHourlyThrottle,
    IPBurstRateThrottle,
])
def analyze_pr_view(request):
    """
    POST /api/pr-review/analyze/
    Body: { "repo": "owner/name", "pr_number": 123, "ai_consent": true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='pr_review_analyze', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _ANALYZE_ALLOWED_FIELDS, allow_empty=False)
            require_ai_consent(data)
            owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
            pr_number = parse_positive_int(data.get('pr_number'), 'pr_number')
        except ConsentRequiredError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='CONSENT_REQUIRED',
                default_message='Explicit AI processing consent is required.',
                status_code=400,
                context='analyze_pr',
            )
            apply_rate_limit_headers(response, rl_result)
            return response
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository or PR number.',
                status_code=400,
                context='analyze_pr',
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

        job_id = f'pr_review_{pr_number}_{uuid.uuid4().hex[:8]}'

        if wants_stream(request):
            def _worker(emit):
                emit(
                    'progress',
                    {'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': 'Starting PR review...'},
                )
                try:
                    report = services.analyze_pr(
                        token, owner, repo_name, pr_number, repo_id, None,
                        progress_cb=lambda pct, st, msg: emit('progress', {
                            'job_id': job_id, 'status': st, 'percent': pct, 'message': msg,
                        }),
                        uid=uid,
                    )
                    metrics.increment('analyses')
                    emit('result', {'report': report, 'job_id': job_id})
                except Exception as exc:
                    req_id = get_request_id(request)
                    payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                    safe_payload = sanitize_error_payload(payload, status_code)
                    logger.error(
                        'PR review failed (status=%s, type=%s, request_id=%s)',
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

        db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting PR review...', uid=uid)

        try:
            report = services.analyze_pr(
                token, owner, repo_name, pr_number, repo_id, job_id, uid=uid
            )
            metrics.increment('analyses')
            response = Response({'report': report, 'job_id': job_id})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            resp = sanitize_domain_response(
                handle_domain_exception(e, uid=uid, context='analyze_pr', request=request)
            )
            safe_msg = (
                resp.data.get('error', 'PR review failed.')
                if isinstance(resp.data, dict)
                else 'PR review failed.'
            )
            db.update_job_status(repo_id, job_id, 'error', 0, str(safe_msg), uid=uid)
            apply_rate_limit_headers(resp, rl_result)
            return resp
    except Exception:
        logger.exception('Unexpected error in analyze_pr_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def post_to_github_view(request):
    """
    POST /api/pr-review/post-to-github/
    Body: { "repo": "owner/name", "pr_number": 123 }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='pr_review_post', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, _POST_ALLOWED_FIELDS, allow_empty=False)
            owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
            pr_number = parse_positive_int(data.get('pr_number'), 'pr_number')
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository or PR number.',
                status_code=400,
                context='post_to_github',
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

        report = db.get_pr_review(repo_id, pr_number, uid=uid)
        if not report:
            response = Response({'error': 'No review report found. Run analysis first.'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            services.post_review_to_github(token, owner, repo_name, pr_number, report)
            response = Response({'message': 'Review posted to GitHub successfully'})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as e:
            response = sanitize_domain_response(
                handle_domain_exception(e, uid=uid, context='post_to_github', request=request)
            )
            apply_rate_limit_headers(response, rl_result)
            return response
    except Exception:
        logger.exception('Unexpected error in pr_review.post_to_github_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_report_view(request, repo_id, pr_number):
    """GET /api/pr-review/report/<repo_id>/<pr_number>/"""
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='pr_review_report', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            clean_repo_id = validate_repo_id(repo_id)
            clean_pr = parse_positive_int(pr_number, 'pr_number')
        except InputValidationError as exc:
            response = safe_error_response(
                exc,
                request=request,
                code='INVALID_INPUT',
                default_message='Invalid repository ID or PR number.',
                status_code=400,
                context='pr_review.get_report',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        report = db.get_pr_review(clean_repo_id, clean_pr, uid=uid)
        if not report:
            response = Response({'error': 'Report not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response({'report': report})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in pr_review.get_report_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
