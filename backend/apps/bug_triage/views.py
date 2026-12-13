"""Bug Triage views — JSON and SSE streaming endpoints."""
import logging
import uuid
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core import metrics
from apps.core.exceptions import sanitize_domain_response, sanitize_error_payload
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
    parse_string_list,
    reject_unknown_fields,
    require_ai_consent,
)
from apps.core.view_helpers import error_payload_from_exception, handle_domain_exception
from . import services

logger = logging.getLogger(__name__)

_ANALYZE_ALLOWED_FIELDS = frozenset({
    'repo',
    'issue_number',
    'ai_consent',
    'ai_consent_version',
    'ai_consent_at',
})
_LABELS_ALLOWED_FIELDS = frozenset({'repo', 'issue_number', 'labels'})


@api_view(['POST'])
@throttle_classes([
    AIGenerationHourlyThrottle,
    AIGenerationDailyThrottle,
    AIGenerationIPHourlyThrottle,
    IPBurstRateThrottle,
])
def analyze_issue_view(request):
    """
    POST /api/bug-triage/analyze/
    Body: { "repo": "owner/name", "issue_number": 42, "ai_consent": true }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        data = reject_unknown_fields(request.data, _ANALYZE_ALLOWED_FIELDS, allow_empty=False)
        require_ai_consent(data)
        owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
        issue_number = parse_positive_int(data.get('issue_number'), 'issue_number')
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

    job_id = f'triage_{issue_number}_{uuid.uuid4().hex[:8]}'

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': 'Starting triage...'})
            try:
                report = services.analyze_issue(
                    token, owner, repo_name, issue_number, repo_id, None,
                    progress_cb=lambda pct, st, msg: emit('progress', {
                        'job_id': job_id, 'status': st, 'percent': pct, 'message': msg,
                    }),
                    uid=uid,
                )
                metrics.increment('analyses')
                emit('result', {'report': report, 'job_id': job_id})
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                safe_payload = sanitize_error_payload(payload, status_code)
                logger.error(f'Triage failed (status={status_code}): {exc}')
                emit('error', {**safe_payload, 'status_code': status_code, 'job_id': job_id})

        return sse_job_response(_worker)

    db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting triage...', uid=uid)

    try:
        report = services.analyze_issue(
            token, owner, repo_name, issue_number, repo_id, job_id, uid=uid
        )
        metrics.increment('analyses')
        return Response({'report': report, 'job_id': job_id})
    except Exception as e:
        resp = sanitize_domain_response(handle_domain_exception(e, uid=uid, context='analyze_issue'))
        safe_msg = resp.data.get('error', 'Bug triage failed.') if isinstance(resp.data, dict) else 'Bug triage failed.'
        db.update_job_status(repo_id, job_id, 'error', 0, str(safe_msg), uid=uid)
        return resp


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
        data = reject_unknown_fields(request.data, _LABELS_ALLOWED_FIELDS, allow_empty=False)
        owner, repo_name, _ = parse_repo_full_name(data.get('repo', ''))
        issue_number = parse_positive_int(data.get('issue_number'), 'issue_number')
        labels = parse_string_list(
            data.get('labels'),
            'labels',
            max_items=20,
            min_items=0,
            item_min_len=1,
            item_max_len=50,
            default=[],
        )
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    token = db.get_github_token(uid)
    if not token:
        return Response(
            {
                'error': 'GitHub token not found. Please reconnect GitHub.',
                'code': 'GITHUB_TOKEN_MISSING',
                'reconnect': True,
            },
            status=401,
        )

    try:
        services.apply_labels_to_github(token, owner, repo_name, issue_number, labels)
        return Response({'message': 'Labels applied successfully'})
    except Exception as e:
        return sanitize_domain_response(handle_domain_exception(e, uid=uid, context='apply_labels'))
