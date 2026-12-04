"""Bug Triage views — JSON and SSE streaming endpoints."""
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
    parse_positive_int,
    require_ai_consent,
    ConsentRequiredError,
    InputValidationError,
)
from apps.core.view_helpers import handle_domain_exception, error_payload_from_exception
from . import services

logger = logging.getLogger(__name__)


@api_view(['POST'])
@throttle_classes([AIGenerationHourlyThrottle, AIGenerationDailyThrottle, IPBurstRateThrottle])
def analyze_issue_view(request):
    """
    POST /api/bug-triage/analyze/
    Body: { "repo": "owner/name", "issue_number": 42, "ai_consent": true }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        require_ai_consent(request.data)
        owner, repo_name, repo_id = parse_repo_full_name(request.data.get('repo', ''))
        issue_number = parse_positive_int(request.data.get('issue_number'), 'issue_number')
    except ConsentRequiredError as exc:
        return Response({'error': str(exc), 'code': 'CONSENT_REQUIRED'}, status=400)
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    token = db.get_github_token(uid)
    if not token:
        return Response(
            {
                'error': 'GitHub token not found. Please sign out and sign in again to re-authorize.',
                'code': 'GITHUB_TOKEN_MISSING',
                'reconnect': True,
            },
            status=401,
        )

    job_id = f"triage_{issue_number}_{uuid.uuid4().hex[:8]}"
    db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting triage...', uid=uid)

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': 'Starting triage...'})
            try:
                report = services.analyze_issue(
                    token, owner, repo_name, issue_number, repo_id, job_id,
                    progress_cb=lambda pct, st, msg: emit('progress', {
                        'job_id': job_id, 'status': st, 'percent': pct, 'message': msg,
                    }),
                    uid=uid,
                )
                metrics.increment('analyses')
                emit('result', {'report': report, 'job_id': job_id})
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                logger.error(f"Triage failed (status={status_code}): {exc}")
                db.update_job_status(repo_id, job_id, 'error', 0, payload['error'], uid=uid)
                emit('error', {**payload, 'status_code': status_code, 'job_id': job_id})

        return sse_job_response(_worker)

    try:
        report = services.analyze_issue(
            token, owner, repo_name, issue_number, repo_id, job_id, uid=uid
        )
        metrics.increment('analyses')
        return Response({'report': report, 'job_id': job_id})
    except Exception as e:
        db.update_job_status(repo_id, job_id, 'error', 0, str(e), uid=uid)
        return handle_domain_exception(e, uid=uid, context='analyze_issue')


@api_view(['POST'])
def apply_labels_view(request):
    """
    POST /api/bug-triage/apply-labels/
    Body: { "repo": "owner/name", "issue_number": 42, "labels": ["bug", "P2"] }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        owner, repo_name, _ = parse_repo_full_name(request.data.get('repo', ''))
        issue_number = parse_positive_int(request.data.get('issue_number'), 'issue_number')
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    labels = request.data.get('labels', [])
    if not isinstance(labels, list) or len(labels) > 20:
        return Response({'error': 'labels must be a list of at most 20 items', 'code': 'INVALID_INPUT'}, status=400)

    token = db.get_github_token(uid)
    if not token:
        return Response(
            {'error': 'GitHub token not found. Please reconnect GitHub.', 'code': 'GITHUB_TOKEN_MISSING', 'reconnect': True},
            status=401,
        )

    try:
        services.apply_labels_to_github(token, owner, repo_name, issue_number, labels)
        return Response({'message': 'Labels applied successfully'})
    except Exception as e:
        return handle_domain_exception(e, uid=uid, context='apply_labels')
