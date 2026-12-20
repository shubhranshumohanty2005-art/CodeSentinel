# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Breaking Change Detector views — run PR analysis (JSON or SSE) and fetch reports."""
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
def analyze_breaking_changes_view(request):
    """
    POST /api/breaking-changes/
    Body: { "repo": "owner/name", "pr_number": 123, "include_ai"?: true, "ai_consent"?: true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='breaking_changes', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        response = execute_analysis_request(
            request,
            job_prefix='breaking_change',
            start_message='Starting breaking change analysis...',
            context_name='breaking_change',
            require_pr_number=True,
            runner_fn=services.analyze_pr,
        )
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in analyze_breaking_changes_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_report_view(request, repo_id, pr_number):
    """GET /api/breaking-changes/report/<repo_id>/<pr_number>/"""
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='breaking_changes_report', user_id=uid)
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
                context='breaking_change.get_report',
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        report = db.get_breaking_change_report(clean_repo_id, clean_pr, uid=uid)
        if not report:
            response = Response({'error': 'Report not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response({'report': report})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in breaking_change.get_report_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
