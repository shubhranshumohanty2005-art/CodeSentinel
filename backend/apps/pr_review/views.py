"""PR Review views — analyze PRs (JSON or SSE stream) and post comments to GitHub."""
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
    validate_repo_id,
    require_ai_consent,
    ConsentRequiredError,
    InputValidationError,
)
from apps.core.view_helpers import handle_domain_exception, error_payload_from_exception
from . import services

logger = logging.getLogger(__name__)


@api_view(['POST'])
@throttle_classes([AIGenerationHourlyThrottle, AIGenerationDailyThrottle, IPBurstRateThrottle])
def analyze_pr_view(request):
    """
    POST /api/pr-review/analyze/
    Body: { "repo": "owner/name", "pr_number": 123, "ai_consent": true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        require_ai_consent(request.data)
        owner, repo_name, repo_id = parse_repo_full_name(request.data.get('repo', ''))
        pr_number = parse_positive_int(request.data.get('pr_number'), 'pr_number')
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

    job_id = f"pr_review_{pr_number}_{uuid.uuid4().hex[:8]}"
    db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting PR review...', uid=uid)

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': 'Starting PR review...'})
            try:
                report = services.analyze_pr(
                    token, owner, repo_name, pr_number, repo_id, job_id,
                    progress_cb=lambda pct, st, msg: emit('progress', {
                        'job_id': job_id, 'status': st, 'percent': pct, 'message': msg,
                    }),
                    uid=uid,
                )
                metrics.increment('analyses')
                emit('result', {'report': report, 'job_id': job_id})
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                logger.error(f"PR review failed (status={status_code}): {exc}")
                db.update_job_status(repo_id, job_id, 'error', 0, payload['error'], uid=uid)
                emit('error', {**payload, 'status_code': status_code, 'job_id': job_id})

        return sse_job_response(_worker)

    try:
        report = services.analyze_pr(
            token, owner, repo_name, pr_number, repo_id, job_id, uid=uid
        )
        metrics.increment('analyses')
        return Response({'report': report, 'job_id': job_id})
    except Exception as e:
        db.update_job_status(repo_id, job_id, 'error', 0, str(e), uid=uid)
        return handle_domain_exception(e, uid=uid, context='analyze_pr')


@api_view(['POST'])
def post_to_github_view(request):
    """
    POST /api/pr-review/post-to-github/
    Body: { "repo": "owner/name", "pr_number": 123 }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        owner, repo_name, repo_id = parse_repo_full_name(request.data.get('repo', ''))
        pr_number = parse_positive_int(request.data.get('pr_number'), 'pr_number')
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    token = db.get_github_token(uid)
    if not token:
        return Response(
            {'error': 'GitHub token not found. Please reconnect GitHub.', 'code': 'GITHUB_TOKEN_MISSING', 'reconnect': True},
            status=401,
        )

    report = db.get_pr_review(repo_id, pr_number, uid=uid)
    if not report:
        return Response({'error': 'No review report found. Run analysis first.'}, status=404)

    try:
        services.post_review_to_github(token, owner, repo_name, pr_number, report)
        return Response({'message': 'Review posted to GitHub successfully'})
    except Exception as e:
        return handle_domain_exception(e, uid=uid, context='post_to_github')


@api_view(['GET'])
def get_report_view(request, repo_id, pr_number):
    """GET /api/pr-review/report/<repo_id>/<pr_number>/"""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        clean_repo_id = validate_repo_id(repo_id)
        clean_pr = parse_positive_int(pr_number, 'pr_number')
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    report = db.get_pr_review(clean_repo_id, clean_pr, uid=uid)
    if not report:
        return Response({'error': 'Report not found'}, status=404)

    return Response({'report': report})
