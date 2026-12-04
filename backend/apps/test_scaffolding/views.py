"""Test Scaffolding views — JSON and SSE streaming endpoints."""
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
    require_ai_consent,
    ConsentRequiredError,
    InputValidationError,
)
from apps.core.view_helpers import handle_domain_exception, error_payload_from_exception
from . import services

logger = logging.getLogger(__name__)


@api_view(['POST'])
@throttle_classes([AIGenerationHourlyThrottle, AIGenerationDailyThrottle, IPBurstRateThrottle])
def generate_tests_view(request):
    """
    POST /api/test-scaffolding/generate/
    Body: { "repo": "owner/name", "file_path": "src/utils.py", "function_name?": "my_func", "ai_consent": true }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    function_name = request.data.get('function_name')
    try:
        require_ai_consent(request.data)
        owner, repo_name, repo_id = parse_repo_full_name(request.data.get('repo', ''))
        file_path = sanitize_repo_path(request.data.get('file_path', ''), 'file_path')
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

    job_id = f"test_{uuid.uuid4().hex[:8]}"
    db.update_job_status(repo_id, job_id, 'queued', 0, 'Starting test generation...', uid=uid)

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': 'Starting test generation...'})
            try:
                result = services.generate_tests(
                    token, owner, repo_name, file_path, repo_id, function_name, job_id,
                    progress_cb=lambda pct, st, msg: emit('progress', {
                        'job_id': job_id, 'status': st, 'percent': pct, 'message': msg,
                    }),
                    uid=uid,
                )
                metrics.increment('analyses')
                emit('result', {'result': result, 'job_id': job_id})
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                logger.error(f"Test generation failed (status={status_code}): {exc}")
                db.update_job_status(repo_id, job_id, 'error', 0, payload['error'], uid=uid)
                emit('error', {**payload, 'status_code': status_code, 'job_id': job_id})

        return sse_job_response(_worker)

    try:
        result = services.generate_tests(
            token, owner, repo_name, file_path, repo_id, function_name, job_id, uid=uid
        )
        metrics.increment('analyses')
        return Response({'result': result, 'job_id': job_id})
    except Exception as e:
        db.update_job_status(repo_id, job_id, 'error', 0, str(e), uid=uid)
        return handle_domain_exception(e, uid=uid, context='generate_tests')


@api_view(['POST'])
def commit_test_view(request):
    """
    POST /api/test-scaffolding/commit/
    Body: { "repo": "owner/name", "test_path": "tests/test_utils.py", "content": "...", "message": "..." }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    try:
        owner, repo_name, _ = parse_repo_full_name(request.data.get('repo', ''))
        test_path = sanitize_repo_path(request.data.get('test_path', ''), 'test_path')
    except InputValidationError as exc:
        return Response({'error': str(exc), 'code': 'INVALID_INPUT'}, status=400)

    content = request.data.get('content', '')
    message = request.data.get('message', 'test: add generated unit tests')

    token = db.get_github_token(uid)
    if not token:
        return Response(
            {'error': 'GitHub token not found. Please reconnect GitHub.', 'code': 'GITHUB_TOKEN_MISSING', 'reconnect': True},
            status=401,
        )

    try:
        result = services.commit_test_to_github(token, owner, repo_name, test_path, content, message)
        return Response({'message': 'Test file committed successfully', 'result': result})
    except Exception as e:
        return handle_domain_exception(e, uid=uid, context='commit_test')
