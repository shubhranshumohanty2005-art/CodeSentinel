"""Docs Generator views — JSON and SSE streaming endpoints."""
import uuid
import logging
from rest_framework.decorators import api_view
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.streaming import wants_stream, sse_job_response
from . import services

logger = logging.getLogger(__name__)


@api_view(['POST'])
def generate_docs_view(request):
    """
    POST /api/docs/generate/
    Body: { "repo": "owner/name", "mode": "readme"|"changelog", "base_ref?": "...", "head_ref?": "..." }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        logger.warning("Docs generate: no user_id on request")
        return Response({'error': 'Not authenticated'}, status=401)

    repo_full = request.data.get('repo', '')
    mode = request.data.get('mode', 'readme')
    base_ref = request.data.get('base_ref', 'main~10')
    head_ref = request.data.get('head_ref', 'main')

    if not repo_full or not repo_full.strip():
        return Response({'error': 'Repository name is required (e.g. "owner/repo")'}, status=400)

    parts = repo_full.strip().split('/')
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return Response({'error': f'repo must be in "owner/name" format, got: "{repo_full}"'}, status=400)

    owner, repo_name = parts
    repo_id = repo_full.replace('/', '_')
    job_id = f"docs_{mode}_{uuid.uuid4().hex[:8]}"

    token = db.get_github_token(uid)
    if not token:
        return Response({'error': 'GitHub token not found. Please sign out and sign in again to re-authorize.'}, status=400)

    db.update_job_status(repo_id, job_id, 'queued', 0, f'Starting {mode} generation...')

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {'job_id': job_id, 'status': 'queued', 'percent': 0, 'message': f'Starting {mode} generation...'})
            cb = lambda pct, st, msg: emit('progress', {'job_id': job_id, 'status': st, 'percent': pct, 'message': msg})
            try:
                if mode == 'changelog':
                    result = services.generate_changelog(
                        token, owner, repo_name, base_ref, head_ref, repo_id, job_id, progress_cb=cb, uid=uid
                    )
                else:
                    result = services.generate_readme(
                        token, owner, repo_name, repo_id, job_id, progress_cb=cb, uid=uid
                    )
                emit('result', {'result': result, 'job_id': job_id})
            except Exception as exc:
                logger.error(f"Docs generation failed: {exc}")
                db.update_job_status(repo_id, job_id, 'error', 0, str(exc))
                emit('error', {'error': str(exc), 'job_id': job_id})

        return sse_job_response(_worker)

    try:
        if mode == 'changelog':
            result = services.generate_changelog(
                token, owner, repo_name, base_ref, head_ref, repo_id, job_id, uid=uid
            )
        else:
            result = services.generate_readme(
                token, owner, repo_name, repo_id, job_id, uid=uid
            )
        return Response({'result': result, 'job_id': job_id})
    except Exception as e:
        logger.error(f"Docs generation failed: {e}")
        db.update_job_status(repo_id, job_id, 'error', 0, str(e))
        return Response({'error': str(e)}, status=500)


@api_view(['POST'])
def commit_docs_view(request):
    """
    POST /api/docs/commit/
    Body: { "repo": "owner/name", "file_path": "README.md", "content": "...", "message": "..." }
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    repo_full = request.data.get('repo', '')
    file_path = request.data.get('file_path', 'README.md')
    content = request.data.get('content', '')
    message = request.data.get('message', 'docs: update generated documentation')

    parts = repo_full.split('/')
    if len(parts) != 2:
        return Response({'error': 'Invalid repo format'}, status=400)

    owner, repo_name = parts
    token = db.get_github_token(uid)

    try:
        result = services.commit_docs_to_github(token, owner, repo_name, file_path, content, message)
        return Response({'message': 'Docs committed successfully', 'result': result})
    except Exception as e:
        return Response({'error': str(e)}, status=500)
