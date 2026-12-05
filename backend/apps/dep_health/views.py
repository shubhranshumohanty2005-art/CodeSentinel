"""Dependency Health views — run repo dependency health analysis (JSON or SSE) and fetch reports."""
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.scan_utils import (
    ConditionalAIDailyThrottle,
    ConditionalAIHourlyThrottle,
    execute_analysis_request,
)
from apps.core.throttling import IPBurstRateThrottle
from apps.core.validation import InputValidationError, validate_repo_id
from . import services


@api_view(['POST'])
@throttle_classes([ConditionalAIHourlyThrottle, ConditionalAIDailyThrottle, IPBurstRateThrottle])
def analyze_dep_health_view(request):
    """
    POST /api/dep-health/
    Body: { "repo": "owner/name", "branch"?: "main", "include_ai"?: true, "ai_consent"?: true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    return execute_analysis_request(
        request,
        job_prefix='dep_health',
        start_message='Starting dependency health scan...',
        context_name='dep_health',
        require_pr_number=False,
        runner_fn=services.analyze_repo,
    )


@api_view(['GET'])
def get_report_view(request, repo_id):
    """GET /api/dep-health/report/<repo_id>/"""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        clean_repo_id = validate_repo_id(repo_id)
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    report = db.get_dep_health_report(clean_repo_id, uid=uid)
    if not report:
        return Response({'error': 'Report not found'}, status=404)

    return Response({'report': report})
