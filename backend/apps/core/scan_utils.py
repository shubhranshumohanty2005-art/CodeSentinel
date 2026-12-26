# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Shared helpers for CodeSentinel analysis endpoints (dep_health, coverage_gap, breaking_change).

Centralizes conditional AI throttling, per-user daily quota enforcement (Redis pipeline +
in-memory fallback + fail-open), secret redaction/key stripping, optional AI summarization,
and SSE/JSON view orchestration.
"""
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import inspect
import logging
import os
import re
import threading
import uuid
from django.conf import settings
from rest_framework.response import Response
from apps.ai.ai_client import generate_json
from apps.core import firestore_client as db
from apps.core import metrics
from apps.core.redis_client import cache_get_json, cache_set_json, get_redis
from apps.github_integration.url_safety import sanitize_cache_segment
from apps.core.streaming import make_json_safe, sse_job_response, wants_stream
from apps.core.throttling import (
    AIGenerationDailyThrottle,
    AIGenerationHourlyThrottle,
)
from apps.core.validation import (
    ConsentRequiredError,
    InputValidationError,
    parse_positive_int,
    parse_repo_full_name,
    reject_unknown_fields,
    require_ai_consent,
)
from apps.core.view_helpers import (
    error_payload_from_exception,
    get_request_id,
    handle_domain_exception,
    safe_error_response,
)
from apps.security_scan.masking import redact_line_secrets

logger = logging.getLogger(__name__)

_DAILY_CAP_TTL_SECONDS = 48 * 3600
_JOB_RECORD_TTL_SECONDS = 900  # 15 minutes
_JOB_RECORD_LOCAL_MAX = 200
_BRANCH_RE = re.compile(r'^[A-Za-z0-9._/-]{1,120}$')

_job_record_lock = threading.Lock()
_local_job_records: OrderedDict[tuple[str, str, str], dict] = OrderedDict()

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


_DAILY_LIMIT_MESSAGES = {
    'SECURITY_SCAN_DAILY_LIMIT_EXCEEDED': 'Daily security scan limit reached.',
    'DEP_HEALTH_DAILY_LIMIT_EXCEEDED': 'Daily dependency health limit reached.',
    'COVERAGE_GAP_DAILY_LIMIT_EXCEEDED': 'Daily coverage gap limit reached.',
    'BREAKING_CHANGE_DAILY_LIMIT_EXCEEDED': 'Daily breaking change limit reached.',
}


def _daily_limit_message(exc: 'DailyScanRateLimitError') -> str:
    safe_retry = max(1, int(getattr(exc, 'retry_after', 60)))
    base = _DAILY_LIMIT_MESSAGES.get(
        getattr(exc, 'code', ''),
        'Daily analysis limit reached.',
    )
    return f'{base} Please try again in {safe_retry} seconds (after UTC midnight).'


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
    Recursively strip unsafe raw-secret dict keys, convert non-JSON types,
    and redact secret patterns in strings.
    Guarantees raw secrets never reach responses, caches, Firestore, logs, or AI prompts.
    """
    safe = make_json_safe(value)
    if isinstance(safe, str):
        return redact_line_secrets(safe)
    if isinstance(safe, list):
        return [sanitize_report_secrets(item) for item in safe]
    if isinstance(safe, dict):
        cleaned = {}
        for k, v in safe.items():
            if k in _STRIP_SECRET_KEYS:
                continue
            cleaned[k] = sanitize_report_secrets(v)
        return cleaned
    return safe


def _job_record_cache_key(uid: str, repo_id: str, job_id: str) -> str:
    safe_uid = sanitize_cache_segment(uid)
    safe_repo = sanitize_cache_segment(repo_id, max_len=205)
    safe_job = sanitize_cache_segment(job_id, max_len=128)
    return f'job_rec:{safe_uid}:{safe_repo}:{safe_job}'


def reset_local_job_records() -> None:
    """Clear in-memory fallback job records (intended for tests)."""
    with _job_record_lock:
        _local_job_records.clear()


def save_job_record(uid: str, repo_id: str, job_id: str, payload: dict) -> dict:
    """
    Persist sanitized, JSON-safe uid-scoped job status/result for recovery polling.

    Writes to an in-memory LRU and Redis (15-min TTL, fail-open).
    """
    safe_payload = sanitize_report_secrets(make_json_safe(payload))
    if not isinstance(safe_payload, dict):
        safe_payload = {'status': 'error', 'error': 'Invalid job payload'}
    safe_payload.setdefault('job_id', job_id)
    safe_payload.setdefault('repo_id', repo_id)
    safe_payload['uid'] = uid
    safe_payload['updatedAt'] = datetime.now(timezone.utc).isoformat()

    local_key = (str(uid), str(repo_id), str(job_id))
    with _job_record_lock:
        _local_job_records[local_key] = safe_payload
        _local_job_records.move_to_end(local_key)
        while len(_local_job_records) > _JOB_RECORD_LOCAL_MAX:
            _local_job_records.popitem(last=False)

    cache_set_json(_job_record_cache_key(uid, repo_id, job_id), safe_payload, _JOB_RECORD_TTL_SECONDS)
    return safe_payload


def get_job_record(uid: str, repo_id: str, job_id: str) -> dict | None:
    """Read a sanitized uid-scoped job status/result from Redis or in-memory fallback."""
    if not uid or not repo_id or not job_id:
        return None
    cached = cache_get_json(_job_record_cache_key(uid, repo_id, job_id))
    if isinstance(cached, dict) and cached.get('uid') == uid:
        return cached
    local_key = (str(uid), str(repo_id), str(job_id))
    with _job_record_lock:
        record = _local_job_records.get(local_key)
        if isinstance(record, dict) and record.get('uid') == uid:
            _local_job_records.move_to_end(local_key)
            return dict(record)
    return None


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
            '%s AI summary unavailable: %s',
            context_label,
            type(exc).__name__,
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
    extra_runner_kwargs: dict | None = None,
    allowed_fields: set[str] | frozenset[str] | None = None,
):
    """
    Shared view pipeline for POST analysis endpoints:
    authenticates uid, validates AI consent & inputs, checks GitHub token,
    writes uid-scoped job state/results before emitting terminal events,
    and executes `runner_fn` either over SSE stream or JSON response.
    """
    uid = getattr(request, 'user_id', None)
    if not uid:
        return Response({'error': 'Not authenticated'}, status=401)

    default_fields = {'repo', 'pr_number', 'include_ai', 'ai_consent', 'ai_consent_version', 'ai_consent_at'}
    if not require_pr_number:
        default_fields = {'repo', 'branch', 'include_ai', 'ai_consent', 'ai_consent_version', 'ai_consent_at'}

    req_id = get_request_id(request)
    try:
        data = reject_unknown_fields(
            request.data if request.data is not None else {},
            allowed_fields or default_fields,
            allow_empty=True,
        )
        include_ai = parse_include_ai(data)
        if include_ai:
            consent_meta = require_ai_consent(data)
        else:
            consent_meta = {'version': '', 'consented_at': ''}
        owner, repo_name, repo_id = parse_repo_full_name(data.get('repo', ''))
        pr_number = parse_positive_int(data.get('pr_number'), 'pr_number') if require_pr_number else None
        branch = None if require_pr_number else validate_optional_branch(data.get('branch'))
    except ConsentRequiredError as exc:
        return safe_error_response(
            exc,
            request=request,
            code='CONSENT_REQUIRED',
            default_message='Explicit AI processing consent is required.',
            status_code=400,
            context=context_name,
        )
    except InputValidationError as exc:
        hint = (
            'Invalid repository or PR number.'
            if require_pr_number
            else 'Invalid repository or branch.'
        )
        return safe_error_response(
            exc,
            request=request,
            code='INVALID_INPUT',
            default_message=hint,
            status_code=400,
            context=context_name,
        )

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
    job_id = f'{job_prefix}_{suffix}{uuid.uuid4().hex[:8]}'
    extra_kwargs = dict(extra_runner_kwargs or {})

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
            **extra_kwargs,
        )

    save_job_record(uid, repo_id, job_id, {
        'status': 'queued',
        'percent': 0,
        'message': start_message,
    })

    if wants_stream(request):
        def _worker(emit):
            last_saved = {'status': 'queued', 'percent': 0}

            def _emit_progress(pct, st, msg):
                payload = {
                    'job_id': job_id,
                    'status': st,
                    'percent': pct,
                    'message': msg,
                }
                emit('progress', payload)
                try:
                    pct_num = int(pct or 0)
                except (TypeError, ValueError):
                    pct_num = 0
                if st != last_saved['status'] or abs(pct_num - last_saved['percent']) >= 10:
                    last_saved['status'] = st
                    last_saved['percent'] = pct_num
                    save_job_record(uid, repo_id, job_id, {
                        'status': st,
                        'percent': pct_num,
                        'message': msg,
                    })

            emit('progress', {
                'job_id': job_id,
                'status': 'queued',
                'percent': 0,
                'message': start_message,
            })
            try:
                report = _invoke(None, _emit_progress)
                safe_report = sanitize_report_secrets(make_json_safe(report))
                save_job_record(uid, repo_id, job_id, {
                    'status': 'done',
                    'percent': 100,
                    'message': 'Analysis complete!',
                    'report': safe_report,
                })
                metrics.increment('analyses')
                emit('result', {'report': safe_report, 'job_id': job_id})
            except DailyScanRateLimitError as exc:
                safe_msg = _daily_limit_message(exc)
                err_payload = {
                    'error': safe_msg,
                    'code': exc.code,
                    'retry_after': int(exc.retry_after),
                    'status_code': 429,
                    'job_id': job_id,
                    'request_id': req_id,
                }
                save_job_record(uid, repo_id, job_id, {
                    'status': 'error',
                    'percent': 0,
                    **err_payload,
                })
                emit('error', err_payload)
            except Exception as exc:
                payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
                logger.error(
                    '%s failed (status=%s, type=%s, request_id=%s)',
                    context_name,
                    status_code,
                    type(exc).__name__,
                    req_id,
                )
                err_payload = {
                    **payload,
                    'status_code': status_code,
                    'job_id': job_id,
                    'request_id': req_id,
                }
                save_job_record(uid, repo_id, job_id, {
                    'status': 'error',
                    'percent': 0,
                    **err_payload,
                })
                emit('error', err_payload)

        return sse_job_response(_worker, uid=uid)

    db.update_job_status(repo_id, job_id, 'queued', 0, start_message, uid=uid)

    try:
        report = _invoke(job_id, None)
        safe_report = sanitize_report_secrets(make_json_safe(report))
        save_job_record(uid, repo_id, job_id, {
            'status': 'done',
            'percent': 100,
            'message': 'Analysis complete!',
            'report': safe_report,
        })
        metrics.increment('analyses')
        return Response({'report': safe_report, 'job_id': job_id})
    except DailyScanRateLimitError as exc:
        safe_retry = max(1, int(exc.retry_after))
        safe_msg = _daily_limit_message(exc)
        save_job_record(uid, repo_id, job_id, {
            'status': 'error',
            'percent': 0,
            'error': safe_msg,
            'code': exc.code,
            'retry_after': safe_retry,
            'status_code': 429,
            'request_id': req_id,
        })
        db.update_job_status(repo_id, job_id, 'error', 0, safe_msg, uid=uid)
        resp = Response(
            {
                'error': safe_msg,
                'code': exc.code,
                'retry_after': safe_retry,
                'request_id': req_id,
            },
            status=429,
            headers={'Retry-After': str(safe_retry)},
        )
        resp['X-Request-ID'] = req_id
        return resp
    except Exception as exc:
        payload, status_code, _ = error_payload_from_exception(exc, uid=uid)
        safe_msg = payload.get('error', 'An internal server error occurred.')
        save_job_record(uid, repo_id, job_id, {
            'status': 'error',
            'percent': 0,
            **payload,
            'status_code': status_code,
            'request_id': req_id,
        })
        db.update_job_status(repo_id, job_id, 'error', 0, safe_msg, uid=uid)
        return handle_domain_exception(exc, uid=uid, context=context_name, request=request)
