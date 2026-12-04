"""Agents views — Repo Health Agent endpoints (JSON and SSE streaming)."""
import uuid
import logging
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core import metrics
from apps.core.streaming import wants_stream, sse_job_response
from apps.core.throttling import AIGenerationHourlyThrottle, AIGenerationDailyThrottle, IPBurstRateThrottle
from apps.core.validation import (
    parse_repo_full_name,
    validate_repo_id,
    require_ai_consent,
    ConsentRequiredError,
    InputValidationError,
)
from apps.core.view_helpers import handle_domain_exception, error_payload_from_exception
from . import repo_health_agent

logger = logging.getLogger(__name__)


@api_view(['POST'])
@throttle_classes([AIGenerationHourlyThrottle, AIGenerationDailyThrottle, IPBurstRateThrottle])
def run_health_agent_view(request):
    """
    POST /api/agents/repo-health/run/
    Body: { "repo": "owner/name", "ai_consent": true }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        require_ai_consent(request.data)
        owner, repo_name, repo_id = parse_repo_full_name(request.data.get('repo', ''))
    except ConsentRequiredError as exc:
        return Response({'error': str(exc), 'code': 'CONSENT_REQUIRED'}, status=400)
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    clean_full = f"{owner}/{repo_name}"
    job_id = f"health_{uuid.uuid4().hex[:8]}"
    db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting health agent...', uid=uid)

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': 'Starting health agent...'})
            try:
                report = repo_health_agent.run(
                    clean_full, uid, job_id,
                    progress_cb=lambda pct, st, msg: emit('progress', {
                        'job_id': job_id, 'status': st, 'percent': pct, 'message': msg,
                    }),
                )
                metrics.increment('analyses')
                emit('result', {'report': report, 'job_id': job_id})
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                logger.error(f"Health agent failed (status={status_code}): {exc}")
                db.update_job_status(repo_id, job_id, 'error', 0, payload['error'], uid=uid)
                emit('error', {**payload, 'status_code': status_code, 'job_id': job_id})

        return sse_job_response(_worker)

    try:
        report = repo_health_agent.run(clean_full, uid, job_id)
        metrics.increment('analyses')
        return Response({'report': report, 'job_id': job_id})
    except Exception as e:
        db.update_job_status(repo_id, job_id, 'error', 0, str(e), uid=uid)
        return handle_domain_exception(e, uid=uid, context='run_health_agent')


@api_view(['GET'])
def get_health_report_view(request, repo_id):
    """GET /api/agents/repo-health/report/<repo_id>/"""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        clean_repo_id = validate_repo_id(repo_id)
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    report = db.get_latest_health_report(clean_repo_id, uid=uid)
    if not report:
        return Response({'error': 'No health report found'}, status=404)

    return Response({'report': report})
