"""Coverage Gap views — run PR test coverage gap analysis (JSON or SSE) and fetch reports."""
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.scan_utils import (
    ConditionalAIDailyThrottle,
    ConditionalAIHourlyThrottle,
    execute_analysis_request,
)
from apps.core.throttling import IPBurstRateThrottle
from apps.core.validation import InputValidationError, parse_positive_int, validate_repo_id
from . import services


@api_view(['POST'])
@throttle_classes([ConditionalAIHourlyThrottle, ConditionalAIDailyThrottle, IPBurstRateThrottle])
def analyze_coverage_gaps_view(request):
    """
    POST /api/coverage-gaps/
    Body: { "repo": "owner/name", "pr_number": 123, "include_ai"?: true, "ai_consent"?: true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    return execute_analysis_request(
        request,
        job_prefix='coverage_gap',
        start_message='Starting test coverage gap analysis...',
        context_name='coverage_gap',
        require_pr_number=True,
        runner_fn=services.analyze_pr,
    )


@api_view(['GET'])
def get_report_view(request, repo_id, pr_number):
    """GET /api/coverage-gaps/report/<repo_id>/<pr_number>/"""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        clean_repo_id = validate_repo_id(repo_id)
        clean_pr = parse_positive_int(pr_number, 'pr_number')
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    report = db.get_coverage_gap_report(clean_repo_id, clean_pr, uid=uid)
    if not report:
        return Response({'error': 'Report not found'}, status=404)

    return Response({'report': report})
