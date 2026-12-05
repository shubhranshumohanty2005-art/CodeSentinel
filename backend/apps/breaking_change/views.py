"""Breaking Change Detector views — run PR analysis (JSON or SSE) and fetch reports."""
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
def analyze_breaking_changes_view(request):
    """
    POST /api/breaking-changes/
    Body: { "repo": "owner/name", "pr_number": 123, "include_ai"?: true, "ai_consent"?: true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    return execute_analysis_request(
        request,
        job_prefix='breaking_change',
        start_message='Starting breaking change analysis...',
        context_name='breaking_change',
        require_pr_number=True,
        runner_fn=services.analyze_pr,
    )


@api_view(['GET'])
def get_report_view(request, repo_id, pr_number):
    """GET /api/breaking-changes/report/<repo_id>/<pr_number>/"""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        clean_repo_id = validate_repo_id(repo_id)
        clean_pr = parse_positive_int(pr_number, 'pr_number')
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    report = db.get_breaking_change_report(clean_repo_id, clean_pr, uid=uid)
    if not report:
        return Response({'error': 'Report not found'}, status=404)

    return Response({'report': report})
