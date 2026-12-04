"""Docs Generator views — JSON and SSE streaming endpoints."""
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
    sanitize_repo_path,
    validate_git_ref,
    require_ai_consent,
    ConsentRequiredError,
    InputValidationError,
)
from apps.core.view_helpers import handle_domain_exception, error_payload_from_exception
from . import services

logger = logging.getLogger(__name__)


@api_view(['POST'])
@throttle_classes([AIGenerationHourlyThrottle, AIGenerationDailyThrottle, IPBurstRateThrottle])
def generate_docs_view(request):
    """
    POST /api/docs/generate/
    Body: {
        "repo": "owner/name", "mode": "readme"|"changelog",
        "base_ref?": "...", "head_ref?": "...", "ai_consent": true
    }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        logger.warning("Docs generate: no user_id on request")
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        require_ai_consent(request.data)
    except ConsentRequiredError as exc:
        return Response({'error': str(exc), 'code': 'CONSENT_REQUIRED'}, status=400)

    mode = request.data.get('mode', 'readme')
    if mode not in ('readme', 'changelog'):
        return Response({'error': 'mode must be "readme" or "changelog"', 'code': 'INVALID_INPUT'}, status=400)

    try:
        owner, repo_name, repo_id = parse_repo_full_name(request.data.get('repo', ''))
        base_ref = validate_git_ref(request.data.get('base_ref', 'main~10'), 'base_ref')
        head_ref = validate_git_ref(request.data.get('head_ref', 'main'), 'head_ref')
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

    job_id = f"docs_{mode}_{uuid.uuid4().hex[:8]}"

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {
                'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': f'Starting {mode} generation...',
            })

            def cb(pct, st, msg):
                emit('progress', {'job_id': job_id, 'status': st, 'percent': pct, 'message': msg})
            try:
                if mode == 'changelog':
                    result = services.generate_changelog(
                        token, owner, repo_name, base_ref, head_ref, repo_id, None, progress_cb=cb, uid=uid
                    )
                else:
                    result = services.generate_readme(
                        token, owner, repo_name, repo_id, None, progress_cb=cb, uid=uid
                    )
                metrics.increment('analyses')
                emit('result', {'result': result, 'job_id': job_id})
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                logger.error(f"Docs generation failed (status={status_code}): {exc}")
                emit('error', {**payload, 'status_code': status_code, 'job_id': job_id})

        return sse_job_response(_worker)

    db.update_job_status(repo_id, job_id, 'queued', 0, f'Starting {mode} generation...', uid=uid)

    try:
        if mode == 'changelog':
            result = services.generate_changelog(
                token, owner, repo_name, base_ref, head_ref, repo_id, job_id, uid=uid
            )
        else:
            result = services.generate_readme(
                token, owner, repo_name, repo_id, job_id, uid=uid
            )
        metrics.increment('analyses')
        return Response({'result': result, 'job_id': job_id})
    except Exception as e:
        db.update_job_status(repo_id, job_id, 'error', 0, str(e), uid=uid)
        return handle_domain_exception(e, uid=uid, context='generate_docs')


@api_view(['POST'])
def commit_docs_view(request):
    """
    POST /api/docs/commit/
    Body: { "repo": "owner/name", "file_path": "README.md", "content": "...", "message": "..." }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        owner, repo_name, _ = parse_repo_full_name(request.data.get('repo', ''))
        file_path = sanitize_repo_path(request.data.get('file_path', 'README.md'), 'file_path')
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    content = request.data.get('content', '')
    message = request.data.get('message', 'docs: update generated documentation')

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
        result = services.commit_docs_to_github(token, owner, repo_name, file_path, content, message)
        return Response({'message': 'Docs committed successfully', 'result': result})
    except Exception as e:
        return handle_domain_exception(e, uid=uid, context='commit_docs')
