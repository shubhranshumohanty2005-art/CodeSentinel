# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Security Scan views — run PR security scans (JSON or SSE), fetch reports, and post to GitHub."""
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
from apps.core.validation import (
    InputValidationError,
    parse_bool,
    parse_positive_int,
    parse_repo_full_name,
    reject_unknown_fields,
    validate_repo_id,
)
from apps.core.view_helpers import handle_domain_exception
from . import services

logger = logging.getLogger(__name__)

_INTERNAL_ERROR_PAYLOAD = {'error': 'An internal server error occurred.', 'code': 'INTERNAL_ERROR'}


@api_view(['POST'])
@throttle_classes([ConditionalAIHourlyThrottle, ConditionalAIDailyThrottle, IPBurstRateThrottle])
def scan_pr_view(request):
    """
    POST /api/security-scan/
    Body: { "repo": "owner/name", "pr_number": 123, "include_ai": true, "ai_consent": true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='security_scan', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        raw_data = request.data if isinstance(request.data, dict) else {}
        try:
            skip_dep_check = parse_bool(
                raw_data.get('skip_dependency_check', False),
                'skip_dependency_check',
                default=False,
            )
        except InputValidationError:
            response = Response(
                {'error': 'skip_dependency_check must be a boolean', 'code': 'INVALID_INPUT'},
                status=400,
            )
            apply_rate_limit_headers(response, rl_result)
            return response

        response = execute_analysis_request(
            request,
            job_prefix='sec_scan',
            start_message='Starting security scan...',
            context_name='security_scan',
            require_pr_number=True,
            runner_fn=services.scan_pr,
            extra_runner_kwargs={'skip_dependency_check': skip_dep_check},
            allowed_fields={
                'repo',
                'pr_number',
                'include_ai',
                'ai_consent',
                'ai_consent_version',
                'ai_consent_at',
                'skip_dependency_check',
            },
        )
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in scan_pr_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['POST'])
def post_to_github_view(request):
    """
    POST /api/security-scan/post-to-github/
    Body: { "repo": "owner/name", "pr_number": 123 }
    """
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'EXPENSIVE', key_prefix='security_scan_post', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            data = reject_unknown_fields(request.data, {'repo', 'pr_number'}, allow_empty=False)
            owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
            pr_number = parse_positive_int(data.get('pr_number'), 'pr_number')
        except InputValidationError:
            response = Response({'error': 'Invalid repository or PR number.', 'code': 'INVALID_INPUT'}, status=400)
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

        report = db.get_security_scan(repo_id, pr_number, uid=uid)
        if not report:
            response = Response({'error': 'No security scan report found. Run scan first.'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        try:
            services.post_scan_to_github(token, owner, repo_name, pr_number, report)
            response = Response({'message': 'Security scan report posted to GitHub successfully'})
            apply_rate_limit_headers(response, rl_result)
            return response
        except Exception as exc:
            response = handle_domain_exception(exc, uid=uid, context='security_scan_post_to_github')
            apply_rate_limit_headers(response, rl_result)
            return response
    except Exception:
        logger.exception('Unexpected error in security_scan.post_to_github_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)


@api_view(['GET'])
def get_report_view(request, repo_id, pr_number):
    """GET /api/security-scan/report/<repo_id>/<pr_number>/"""
    try:
        uid = getattr(request, 'user_id', None)
        if not uid:
            return Response({'error': 'Not authenticated'}, status=401)

        rl_result = enforce_rate_limit(request, 'GLOBAL', key_prefix='security_scan_report', user_id=uid)
        if not rl_result.allowed:
            return rl_result.error_response

        try:
            clean_repo_id = validate_repo_id(repo_id)
            clean_pr = parse_positive_int(pr_number, 'pr_number')
        except InputValidationError:
            response = Response({'error': 'Invalid repository or PR number.', 'code': 'INVALID_INPUT'}, status=400)
            apply_rate_limit_headers(response, rl_result)
            return response

        report = db.get_security_scan(clean_repo_id, clean_pr, uid=uid)
        if not report:
            response = Response({'error': 'Report not found'}, status=404)
            apply_rate_limit_headers(response, rl_result)
            return response

        response = Response({'report': report})
        apply_rate_limit_headers(response, rl_result)
        return response
    except Exception:
        logger.exception('Unexpected error in security_scan.get_report_view')
        return Response(_INTERNAL_ERROR_PAYLOAD, status=500)
