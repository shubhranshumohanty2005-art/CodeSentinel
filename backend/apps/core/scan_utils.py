"""
Shared helpers for CodeSentinel analysis endpoints (dep_health, coverage_gap, breaking_change).

Centralizes conditional AI throttling, per-user daily quota enforcement (Redis pipeline +
in-memory fallback + fail-open), secret redaction/key stripping, optional AI summarization,
and SSE/JSON view orchestration.
"""
from datetime import datetime, timedelta, timezone
import inspect
import logging
import os
import re
import threading
from django.conf import settings
from rest_framework.response import Response
from apps.ai.ai_client import generate_json
from apps.core import firestore_client as db
from apps.core import metrics
from apps.core.redis_client import get_redis
from apps.core.streaming import sse_job_response, wants_stream
from apps.core.throttling import (
    AIGenerationDailyThrottle,
    AIGenerationHourlyThrottle,
)
from apps.core.validation import (
    ConsentRequiredError,
    InputValidationError,
    parse_positive_int,
    parse_repo_full_name,
    require_ai_consent,
)
from apps.core.view_helpers import error_payload_from_exception, handle_domain_exception
from apps.security_scan.masking import redact_line_secrets

logger = logging.getLogger(__name__)

_DAILY_CAP_TTL_SECONDS = 48 * 3600
_BRANCH_RE = re.compile(r'^[A-Za-z0-9._/-]{1,120}$')

_STRIP_SECRET_KEYS = frozenset({
    'rawSecret',
    'raw_secret',
    'match',
    'rawMatch',
    'raw_match',
    'rawContent',
    'raw_content',
    'githubToken',
    'github_token',
    'password',
    'secret',
    'apiKey',
    'api_key',
})


class DailyScanRateLimitError(RuntimeError):
    """Raised when a user exceeds their daily per-feature scan quota."""

    def __init__(self, limit: int, retry_after: int, *, code: str, label: str):
        message = (
            f'Daily {label} limit ({limit}/day) reached. '
            f'Please try again in {retry_after} seconds (after UTC midnight).'
        )
        super().__init__(message)
        self.limit = int(limit)
        self.retry_after = int(retry_after)
        self.code = code


def parse_include_ai(data) -> bool:
    """Safely interpret `include_ai` flag from request payload (defaults to True)."""
    if not isinstance(data, dict):
        return True
    raw = data.get('include_ai', True)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() not in ('false', '0', 'no', '')
    return bool(raw)


def validate_optional_branch(raw_branch) -> str | None:
    """Validate optional branch parameter; returns cleaned branch or None if omitted/empty."""
    if raw_branch is None:
        return None
    if not isinstance(raw_branch, str):
        raise InputValidationError('Invalid branch')
    cleaned = raw_branch.strip()
    if not cleaned:
        return None
    if not _BRANCH_RE.match(cleaned) or '..' in cleaned or cleaned.startswith('/') or cleaned.endswith('/'):
        raise InputValidationError('Invalid branch')
    return cleaned


class ConditionalAIHourlyThrottle(AIGenerationHourlyThrottle):
    """Apply hourly AI throttle only when `include_ai` is enabled."""

    def allow_request(self, request, view):
        if not parse_include_ai(getattr(request, 'data', None)):
            return True
        return super().allow_request(request, view)


class ConditionalAIDailyThrottle(AIGenerationDailyThrottle):
    """Apply daily AI throttle only when `include_ai` is enabled."""

    def allow_request(self, request, view):
        if not parse_include_ai(getattr(request, 'data', None)):
            return True
        return super().allow_request(request, view)


def get_daily_limit(setting_name: str, default: int) -> int:
    """Resolve daily scan quota from Django settings override or environment variable."""
    override = getattr(settings, setting_name, None)
    if override is not None:
        return int(override)
    return int(os.getenv(setting_name, str(default)))


def seconds_until_utc_midnight() -> int:
    """Seconds remaining until the next UTC midnight."""
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def consume_daily_quota(
    uid: str,
    *,
    redis_prefix: str,
    setting_name: str,
    default_limit: int,
    error_code: str,
    label: str,
    local_counts: dict[str, int],
    local_lock: threading.Lock,
    get_redis_fn=None,
) -> None:
    """
    Enforce per-user daily scan limit via Redis pipeline (`incr` + `expire` 48h),
    with a thread-safe in-memory fallback and fail-open behavior on Redis errors.
    """
    limit = get_daily_limit(setting_name, default_limit)
    if limit <= 0:
        return

    day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    key = f'{redis_prefix}:daily:{uid}:{day}'
    retry_after = seconds_until_utc_midnight()

    redis_getter = get_redis_fn or get_redis
    r = redis_getter()
    if r is not None:
        try:
            pipe = r.pipeline()
            pipe.incr(key)
            pipe.expire(key, _DAILY_CAP_TTL_SECONDS)
            results = pipe.execute()
            count = int(results[0])
            if count > limit:
                raise DailyScanRateLimitError(
                    limit=limit,
                    retry_after=retry_after,
                    code=error_code,
                    label=label,
                )
            return
        except DailyScanRateLimitError:
            raise
        except Exception as exc:
            logger.warning(f"Redis error enforcing {label} daily cap (failing open): {type(exc).__name__}")
            return

    with local_lock:
        count = local_counts.get(key, 0) + 1
        local_counts[key] = count
    if count > limit:
        raise DailyScanRateLimitError(
            limit=limit,
            retry_after=retry_after,
            code=error_code,
            label=label,
        )


def report_job_progress(repo_id, job_id, progress_cb, status, percent, message, uid=None):
    """Emit progress updates to RTDB (if job_id set) and SSE callback (if provided)."""
    if job_id:
        db.update_job_status(repo_id, job_id, status, percent, message, uid=uid)
    if progress_cb:
        progress_cb(percent, status, message)


def sanitize_report_secrets(value):
    """
    Recursively strip unsafe raw-secret dict keys and redact secret patterns in strings.
    Guarantees raw secrets never reach responses, caches, Firestore, logs, or AI prompts.
    """
    if isinstance(value, str):
        return redact_line_secrets(value)
    if isinstance(value, list):
        return [sanitize_report_secrets(item) for item in value]
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            if k in _STRIP_SECRET_KEYS:
                continue
            cleaned[k] = sanitize_report_secrets(v)
        return cleaned
    return value


def run_optional_ai_summary(
    include_ai: bool,
    *,
    system: str,
    user_prompt: str,
    context_label: str,
    unavailable_message: str,
    generate_json_fn=None,
    normalizer=None,
) -> dict:
    """Invoke AI fallback chain on sanitized findings, degrading gracefully on any error."""
    if not include_ai:
        return {
            'aiSummary': None,
            'aiStatus': 'skipped',
            'aiMessage': None,
            'aiProvider': 'none',
        }

    ai_fn = generate_json_fn or generate_json
    try:
        result = ai_fn(user_prompt, system=system)
        data = result.get('data') if isinstance(result, dict) else None
        if normalizer and data is not None:
            data = normalizer(data)
        data = sanitize_report_secrets(data)
        return {
            'aiSummary': data,
            'aiStatus': 'completed',
            'aiMessage': None,
            'aiProvider': (result.get('provider') if isinstance(result, dict) else None) or 'unknown',
        }
    except Exception as exc:
        logger.warning(
            f"{context_label} AI summary unavailable: "
            f"{type(exc).__name__}: {redact_line_secrets(str(exc))}"
        )
        return {
            'aiSummary': None,
            'aiStatus': 'unavailable',
            'aiMessage': unavailable_message,
            'aiProvider': 'none',
        }


def call_pr_analyzer(fn, diff_text: str, tree_entries: list, fetch_file_fn):
    """Call an analyzer function while matching its exact parameter names cleanly."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(diff_text, tree_entries=tree_entries, fetch_file_fn=fetch_file_fn)

    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs = {}
    for tree_param in ('repo_tree_entries', 'repo_tree', 'tree_entries', 'tree', 'files_tree'):
        if tree_param in params:
            kwargs[tree_param] = tree_entries
            break
    else:
        if has_var_kw:
            kwargs['repo_tree_entries'] = tree_entries

    for fetch_param in ('fetch_file_fn', 'fetch_file', 'get_file_fn'):
        if fetch_param in params:
            kwargs[fetch_param] = fetch_file_fn
            break
    else:
        if has_var_kw:
            kwargs['fetch_file_fn'] = fetch_file_fn

    return fn(diff_text, **kwargs)


def fetch_pr_diff_capped(gh_mod, token: str, owner: str, repo: str, pr_number: int, max_chars: int = 1_000_000):
    """Fetch PR diff text and cap to `max_chars`; returns `(diff_text, was_truncated)`."""
    diff_text = gh_mod.get_pr_diff(token, owner, repo, pr_number) or ''
    if len(diff_text) > max_chars:
        return diff_text[:max_chars], True
    return diff_text, False


def fetch_pr_tree_fail_open(gh_mod, token: str, owner: str, repo: str, pr_info: dict, head_sha: str) -> list:
    """
    Fetch repository tree preferring `base.sha` with `head_sha` fallback.
    Fails open (returns empty list) on GitHub API errors so diff-only analysis still succeeds.
    """
    base_sha = ((pr_info or {}).get('base') or {}).get('sha') or ''
    refs = [r for r in (base_sha, head_sha) if r and r != 'unknown']
    seen: list[str] = []
    for ref in refs:
        if ref not in seen:
            seen.append(ref)

    for ref in seen:
        try:
            tree_data = gh_mod.get_repo_tree(token, owner, repo, ref=ref)
            if isinstance(tree_data, dict):
                return tree_data.get('tree') or []
        except (gh_mod.GitHubTokenExpiredError, gh_mod.GitHubRateLimitError):
            raise
        except Exception as exc:
            logger.warning(
                f"Failed to fetch repo tree for {owner}/{repo}@{ref[:12]} (failing open): "
                f"{type(exc).__name__}"
            )
    return []


def execute_analysis_request(
    request,
    *,
    job_prefix: str,
    start_message: str,
    context_name: str,
    require_pr_number: bool,
    runner_fn,
):
    """
    Shared view pipeline for POST analysis endpoints:
    authenticates uid, validates AI consent & inputs, checks GitHub token,
    and executes `runner_fn` either over SSE stream or JSON response.
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    data = request.data if isinstance(request.data, dict) else {}
    include_ai = parse_include_ai(data)

    try:
        if include_ai:
            consent_meta = require_ai_consent(data)
        else:
            consent_meta = {'version': '', 'consented_at': ''}
        owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
        pr_number = parse_positive_int(data.get('pr_number'), 'pr_number') if require_pr_number else None
        branch = None if require_pr_number else validate_optional_branch(data.get('branch'))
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

    suffix = f'{pr_number}_' if pr_number is not None else ''
    import uuid
    job_id = f'{job_prefix}_{suffix}{uuid.uuid4().hex[:8]}'

    def _invoke(target_job_id, progress_cb):
        return runner_fn(
            token=token,
            owner=owner,
            repo=repo_name,
            repo_id=repo_id,
            pr_number=pr_number,
            branch=branch,
            job_id=target_job_id,
            progress_cb=progress_cb,
            uid=uid,
            include_ai=include_ai,
            consent_meta=consent_meta,
        )

    if wants_stream(request):
        def _worker(emit):
            emit('progress', {
                'job_id': job_id,
                'status': 'queued',
                'percent': 0,
                'message': start_message,
            })
            try:
                report = _invoke(
                    None,
                    lambda pct, st, msg: emit('progress', {
                        'job_id': job_id,
                        'status': st,
                        'percent': pct,
                        'message': msg,
                    }),
                )
                metrics.increment('analyses')
                emit('result', {'report': report, 'job_id': job_id})
            except DailyScanRateLimitError as exc:
                emit('error', {
                    'error': str(exc),
                    'code': exc.code,
                    'retry_after': exc.retry_after,
                    'status_code': 429,
                    'job_id': job_id,
                })
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                logger.error(f"{context_name} failed (status={status_code}): {redact_line_secrets(str(exc))}")
                emit('error', {**payload, 'status_code': status_code, 'job_id': job_id})

        return sse_job_response(_worker)

    db.update_job_status(repo_id, job_id, 'queued', 0, start_message, uid=uid)

    try:
        report = _invoke(job_id, None)
        metrics.increment('analyses')
        return Response({'report': report, 'job_id': job_id})
    except DailyScanRateLimitError as exc:
        db.update_job_status(repo_id, job_id, 'error', 0, str(exc), uid=uid)
        return Response(
            {'error': str(exc), 'code': exc.code, 'retry_after': exc.retry_after},
            status=429,
            headers={'Retry-After': str(exc.retry_after)},
        )
    except Exception as exc:
        db.update_job_status(repo_id, job_id, 'error', 0, redact_line_secrets(str(exc)), uid=uid)
        return handle_domain_exception(exc, uid=uid, context=context_name)
