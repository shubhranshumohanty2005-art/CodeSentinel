# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Coverage Gap views — run PR test coverage gap analysis (JSON or SSE) and fetch reports."""
import logging
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.rate_limit import apply_rate_limit_headers, enforce_rate_limit
from apps.core.scan_utils import (
    ConditionalAIDailyThrottle,
    ConditionalAIHourlyThrottle,
    execute_analysis_request,
)
from apps.core.throttling import IPBurstRateThrottle
from apps.core.validation import InputValidationError, parse_positive_int, validate_repo_id
from apps.core.view_helpers import safe_error_response
from . import services

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}


@api_view(['POST'])
@throttle_classes([ConditionalAIHourlyThrottle, ConditionalAIDailyThrottle, IPBurstRateThrottle])
def analyze_coverage_gaps_view(request):
    """
    POST /api/coverage-gaps/
    Body: { "repo": "owner/name", "pr_number": 123, "include_ai"?: true, "ai_consent"?: true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='coverage_gaps', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        response = execute_analysis_request(
            request,
            job_prefix='coverage_gap',
            start_message='Starting test coverage gap analysis...',
            context_name='coverage_gap',
            require_pr_number=True,
            runner_fn=services.analyze_pr,
        )
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in analyze_coverage_gaps_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_report_view(request, repo_id, pr_number):
    """GET /api/coverage-gaps/report/<repo_id>/<pr_number>/"""
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='coverage_gaps_report', user_id=uid)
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
                context='coverage_gap.get_report',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        report = db.get_coverage_gap_report(clean_repo_id, clean_pr, uid=uid)
        if not report:
            response = Response({'error': 'Report not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response({'report': report})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in coverage_gap.get_report_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
