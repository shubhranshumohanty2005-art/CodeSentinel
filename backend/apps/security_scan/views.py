"""Security Scan views — run PR security scans (JSON or SSE), fetch reports, and post to GitHub."""
import logging
import uuid
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core import metrics
from apps.core.streaming import sse_job_response, wants_stream
from apps.core.throttling import AIGenerationDailyThrottle, AIGenerationHourlyThrottle, IPBurstRateThrottle
from apps.core.validation import (
    ConsentRequiredError,
    InputValidationError,
    parse_positive_int,
    parse_repo_full_name,
    require_ai_consent,
    validate_repo_id,
)
from apps.core.view_helpers import error_payload_from_exception, handle_domain_exception
from . import services

logger = logging.getLogger(__name__)


def _parse_include_ai(data) -> bool:
    """Safely interpret `include_ai` flag from request payload (defaults to True)."""
    if not isinstance(data, dict):
        return True
    raw = data.get('include_ai', True)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() not in ('false', '0', 'no', '')
    return bool(raw)


class ConditionalAIHourlyThrottle(AIGenerationHourlyThrottle):
    """Apply hourly AI throttle only when `include_ai` is enabled."""

    def allow_request(self, request, view):
        if not _parse_include_ai(getattr(request, 'data', None)):
            return True
        return super().allow_request(request, view)


class ConditionalAIDailyThrottle(AIGenerationDailyThrottle):
    """Apply daily AI throttle only when `include_ai` is enabled."""

    def allow_request(self, request, view):
        if not _parse_include_ai(getattr(request, 'data', None)):
            return True
        return super().allow_request(request, view)


@api_view(['POST'])
@throttle_classes([ConditionalAIHourlyThrottle, ConditionalAIDailyThrottle, IPBurstRateThrottle])
def scan_pr_view(request):
    """
    POST /api/security-scan/
    Body: { "repo": "owner/name", "pr_number": 123, "include_ai": true, "ai_consent": true }
    Supports SSE streaming when `?stream=true` or `Accept: text/event-stream`.
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    data = request.data if isinstance(request.data, dict) else {}
    include_ai = _parse_include_ai(data)

    try:
        if include_ai:
            consent_meta = require_ai_consent(data)
        else:
            consent_meta = {'version': '', 'consented_at': ''}
        owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
        pr_number = parse_positive_int(data.get('pr_number'), 'pr_number')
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

    skip_dep_check = bool(data.get('skip_dependency_check', False))
    job_id = f'sec_scan_{pr_number}_{uuid.uuid4().hex[:8]}'

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {
                'job_id': job_id,
                'status': 'queued',
                'percent': 0,
                'message': 'Starting security scan...',
            })
            try:
                report = services.scan_pr(
                    token,
                    owner,
                    repo_name,
                    pr_number,
                    repo_id,
                    None,
                    progress_cb=lambda pct, st, msg: emit('progress', {
                        'job_id': job_id,
                        'status': st,
                        'percent': pct,
                        'message': msg,
                    }),
                    uid=uid,
                    include_ai=include_ai,
                    consent_meta=consent_meta,
                    skip_dependency_check=skip_dep_check,
                )
                metrics.increment('analyses')
                emit('result', {'report': report, 'job_id': job_id})
            except services.SecurityScanRateLimitError as exc:
                emit('error', {
                    'error': str(exc),
                    'code': exc.code,
                    'retry_after': exc.retry_after,
                    'status_code': 429,
                    'job_id': job_id,
                })
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                logger.error(f"Security scan failed (status={status_code}): {exc}")
                emit('error', {**payload, 'status_code': status_code, 'job_id': job_id})

        return sse_job_response(_worker)

    db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting security scan...', uid=uid)

    try:
        report = services.scan_pr(
            token,
            owner,
            repo_name,
            pr_number,
            repo_id,
            job_id,
            uid=uid,
            include_ai=include_ai,
            consent_meta=consent_meta,
            skip_dependency_check=skip_dep_check,
        )
        metrics.increment('analyses')
        return Response({'report': report, 'job_id': job_id})
    except services.SecurityScanRateLimitError as exc:
        db.update_job_status(repo_id, job_id, 'error', 0, str(exc), uid=uid)
        return Response(
            {'error': str(exc), 'code': exc.code, 'retry_after': exc.retry_after},
            status=429,
            headers={'Retry-After': str(exc.retry_after)},
        )
    except Exception as exc:
        db.update_job_status(repo_id, job_id, 'error', 0, str(exc), uid=uid)
        return handle_domain_exception(exc, uid=uid, context='security_scan')


@api_view(['POST'])
def post_to_github_view(request):
    """
    POST /api/security-scan/post-to-github/
    Body: { "repo": "owner/name", "pr_number": 123 }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    data = request.data if isinstance(request.data, dict) else {}
    try:
        owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
        pr_number = parse_positive_int(data.get('pr_number'), 'pr_number')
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

    report = db.get_security_scan(repo_id, pr_number, uid=uid)
    if not report:
        return Response({'error': 'No security scan report found. Run scan first.'}, status=404)

    try:
        services.post_scan_to_github(token, owner, repo_name, pr_number, report)
        return Response({'message': 'Security scan report posted to GitHub successfully'})
    except Exception as exc:
        return handle_domain_exception(exc, uid=uid, context='security_scan_post_to_github')


@api_view(['GET'])
def get_report_view(request, repo_id, pr_number):
    """GET /api/security-scan/report/<repo_id>/<pr_number>/"""
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        clean_repo_id = validate_repo_id(repo_id)
        clean_pr = parse_positive_int(pr_number, 'pr_number')
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    report = db.get_security_scan(clean_repo_id, clean_pr, uid=uid)
    if not report:
        return Response({'error': 'Report not found'}, status=404)

    return Response({'report': report})
