# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Repo Health Agent — Custom Autonomous Agent with bounded parallel PR/issue
processing, access-scoped per-PR caching, compact summary prompts, quota
accounting, and graceful non-AI fallback.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import logging
import os
import time

from apps.ai import ai_client
from apps.ai.diff_utils import filter_and_cap_diff
from apps.ai.guardrails import (
    ANTI_INJECTION_SYSTEM_NOTICE,
    redact_text_secrets,
    sanitize_inline_metadata,
    wrap_untrusted_data,
)
from apps.ai.skills.github_diff_summarizer import (
    SKILL_VERSION as PR_REVIEW_PROMPT_VERSION,
    summarize_diff,
)
from apps.core import firestore_client as db
from apps.core.redis_client import cache_get_json, cache_set_json
from apps.core.usage import record_ai_call
from apps.github_integration import github_client as gh
from apps.github_integration.url_safety import make_safe_repo_key_segment

logger = logging.getLogger(__name__)

MAX_PR_CONCURRENCY = 2
DEFAULT_PR_CACHE_TTL = 3600
MIN_PR_CACHE_TTL = 60
MAX_PR_CACHE_TTL = 3600
DEFAULT_TOTAL_DEADLINE_SECONDS = 70.0
MIN_TOTAL_DEADLINE_SECONDS = 10.0
MAX_TOTAL_DEADLINE_SECONDS = 75.0
SUMMARY_DEADLINE_RESERVE_SECONDS = 15.0
MAX_PR_WAVE_TIMEOUT_SECONDS = 18.0
DEFAULT_MAX_SUMMARY_PROMPT_CHARS = 8000
MIN_SUMMARY_PROMPT_CHARS = 1000
MAX_SUMMARY_PROMPT_CHARS = 16000
FALLBACK_PROVIDER_NAME = 'fallback-rule'

# Batch sizes per AI call (per-repo, per-run)
PR_BATCH_SIZE = 5      # 5 PRs reviewed per AI call
ISSUE_BATCH_SIZE = 15  # 15 issues triaged per AI call
MAX_RETRIES_PER_ITEM = 3  # per-PR/per-issue retry budget

_VALID_RISK_LEVELS = frozenset({'low', 'medium', 'high'})
_PRIORITY_ISSUE_LABELS = frozenset({'bug', 'critical', 'security', 'urgent', 'p0', 'p1', 'high'})

def _retry_with_max_attempts(func, max_retries: int = MAX_RETRIES_PER_ITEM, *args, **kwargs):
    """Retry a function up to max_retries times with exponential backoff.

    Pause exceptions (quota / rate limit / service unavailable) are raised
    immediately without retrying so the run can pause right away.
    """
    last_exception: Exception | None = None
    for attempt in range(max_retries):
        try:
            return func(*args, **kwargs)
        except (ai_client.AIRateLimitError, ai_client.AIServiceUnavailableError):
            raise
        except Exception as exc:
            last_exception = exc
            wait_seconds = min(2.0 * (2 ** attempt), 10.0)
            logger.warning(
                '[RepoHealthAgent] Attempt %d/%d failed for %s: %s',
                attempt + 1,
                max_retries,
                getattr(func, '__name__', 'target'),
                type(exc).__name__,
            )
            time.sleep(wait_seconds)
    raise last_exception


_SAFE_SUMMARY_ERROR_MESSAGES = {
    'AI_ALL_PROVIDERS_CAPPED': (
        'All AI providers have reached their daily quota. Please try again after UTC midnight.'
    ),
    'AI_DAILY_BUDGET_EXCEEDED': (
        'Daily AI analysis budget reached. Please try again after UTC midnight.'
    ),
    'AI_CONCURRENCY_LIMIT': 'AI servers are currently busy. Please retry the summary shortly.',
    'AI_RATE_LIMITED': 'AI providers are temporarily rate-limited. Please retry the summary shortly.',
    'AI_SERVICE_UNAVAILABLE': 'AI analysis is temporarily paused. Please try again later.',
    'AI_OUTPUT_CAP_EXCEEDED': 'Daily AI output quota reached. Please try again tomorrow.',
}

_SUMMARY_SYSTEM_PROMPT = (
    'You are a software engineering manager analyzing repository health. '
    'Be specific and actionable. '
    f'{ANTI_INJECTION_SYSTEM_NOTICE}'
)


def _get_pr_cache_ttl() -> int:
    raw = os.getenv('REPO_HEALTH_PR_CACHE_TTL', str(DEFAULT_PR_CACHE_TTL))
    try:
        ttl = int(str(raw).strip())
    except (TypeError, ValueError):
        ttl = DEFAULT_PR_CACHE_TTL
    return max(MIN_PR_CACHE_TTL, min(MAX_PR_CACHE_TTL, ttl))


def _get_max_summary_prompt_chars() -> int:
    raw = os.getenv('REPO_HEALTH_MAX_SUMMARY_PROMPT_CHARS', str(DEFAULT_MAX_SUMMARY_PROMPT_CHARS))
    try:
        limit = int(str(raw).strip())
    except (TypeError, ValueError):
        limit = DEFAULT_MAX_SUMMARY_PROMPT_CHARS
    return max(MIN_SUMMARY_PROMPT_CHARS, min(MAX_SUMMARY_PROMPT_CHARS, limit))


def _get_total_deadline_seconds() -> float:
    raw = os.getenv('REPO_HEALTH_DEADLINE_SECONDS', str(DEFAULT_TOTAL_DEADLINE_SECONDS))
    try:
        secs = float(str(raw).strip())
    except (TypeError, ValueError):
        secs = DEFAULT_TOTAL_DEADLINE_SECONDS
    return max(MIN_TOTAL_DEADLINE_SECONDS, min(MAX_TOTAL_DEADLINE_SECONDS, secs))


def build_pr_cache_key(repo_full: str, pr_number: int, head_sha: str) -> str:
    """Build the Redis cache key for a single PR review keyed by prompt version, repo, number, and head SHA."""
    lower = str(repo_full or '').lower()
    if '/' in lower:
        owner_part, repo_part = lower.split('/', 1)
        safe_repo_key = (
            f'{make_safe_repo_key_segment(owner_part, max_len=39)}'
            f'/{make_safe_repo_key_segment(repo_part, max_len=100)}'
        )
    else:
        safe_repo_key = make_safe_repo_key_segment(lower, max_len=100)
    return f'repo_health:pr_review:v{PR_REVIEW_PROMPT_VERSION}:{safe_repo_key}:{int(pr_number)}:{head_sha}'


def _normalize_risk_level(value) -> str:
    level = str(value or '').strip().lower()
    return level if level in _VALID_RISK_LEVELS else 'unknown'


def _sanitize_key_changes(items, *, max_items: int = 5, max_len: int = 300) -> list[str]:
    if not isinstance(items, list):
        return []
    cleaned: list[str] = []
    for item in items[:max_items]:
        text = sanitize_inline_metadata(item, max_len=max_len)
        if text:
            cleaned.append(text)
    return cleaned


def _sanitize_pr_review(review: dict, *, cached: bool | None = None) -> dict:
    """Return a clean, secret-redacted PR review dict safe for caching and API responses."""
    sanitized = {
        'number': int(review['number']),
        'title': sanitize_inline_metadata(review.get('title', ''), max_len=200),
        'url': str(review.get('url', '') or ''),
        'author': sanitize_inline_metadata(review.get('author', 'unknown'), max_len=100) or 'unknown',
        'headSha': str(review.get('headSha', '') or '').strip(),
        'summary': redact_text_secrets(str(review.get('summary', 'N/A') or 'N/A')),
        'risk_level': _normalize_risk_level(review.get('risk_level')),
        'change_type': sanitize_inline_metadata(review.get('change_type', 'unknown'), max_len=40) or 'unknown',
        'key_changes': _sanitize_key_changes(review.get('key_changes')),
        'provider': sanitize_inline_metadata(review.get('provider', 'unknown'), max_len=40) or 'unknown',
    }
    if cached is not None:
        sanitized['cached'] = bool(cached)
    return sanitized


def get_cached_pr_review(repo_full: str, pr_number: int, head_sha: str) -> dict | None:
    """Fetch a cached PR review for an exact head SHA. Fails open on Redis errors."""
    clean_sha = str(head_sha or '').strip()
    if not repo_full or not clean_sha:
        return None
    try:
        cached = cache_get_json(build_pr_cache_key(repo_full, pr_number, clean_sha))
    except Exception as exc:
        logger.warning('[RepoHealthAgent] Cache read failed for PR #%s: %s', pr_number, type(exc).__name__)
        return None
    if not isinstance(cached, dict) or 'error' in cached or 'summary' not in cached:
        return None
    try:
        return _sanitize_pr_review({**cached, 'number': pr_number, 'headSha': clean_sha}, cached=True)
    except Exception as exc:
        logger.warning('[RepoHealthAgent] Invalid cached entry for PR #%s: %s', pr_number, type(exc).__name__)
        return None


def set_cached_pr_review(repo_full: str, pr_number: int, head_sha: str, review: dict) -> bool:
    """Cache a succeeded, secret-redacted PR review for an exact head SHA. Fails open on Redis errors."""
    clean_sha = str(head_sha or '').strip()
    if not repo_full or not clean_sha or not isinstance(review, dict) or 'error' in review:
        return False
    try:
        payload = _sanitize_pr_review({**review, 'number': pr_number, 'headSha': clean_sha}, cached=None)
        return bool(cache_set_json(build_pr_cache_key(repo_full, pr_number, clean_sha), payload, _get_pr_cache_ttl()))
    except Exception as exc:
        logger.warning('[RepoHealthAgent] Cache write failed for PR #%s: %s', pr_number, type(exc).__name__)
        return False


def _is_access_error(exc: Exception) -> bool:
    """Return True when an exception indicates missing/expired GitHub token or 401/403/404 repo access."""
    if isinstance(exc, (gh.GitHubTokenExpiredError, gh.GitHubPermissionError, gh.GitHubOrgRestrictionError)):
        return True
    status_code = getattr(exc, 'status_code', None)
    if isinstance(exc, gh.GitHubAPIError):
        return status_code in (401, 403, 404)
    return status_code in (401, 403, 404)


def _safe_pr_error(exc: Exception) -> tuple[str, str]:
    raw_code = getattr(exc, 'code', None)
    code = raw_code if isinstance(raw_code, str) and raw_code.strip() else 'PR_REVIEW_FAILED'
    if code in _SAFE_SUMMARY_ERROR_MESSAGES:
        return _SAFE_SUMMARY_ERROR_MESSAGES[code], code
    if isinstance(exc, gh.GitHubRateLimitError):
        return 'GitHub API rate limit exceeded while fetching PR diff.', 'GITHUB_RATE_LIMIT'
    if isinstance(exc, gh.GitHubAPIError):
        return 'Failed to fetch pull request diff from GitHub.', code
    return 'Failed to analyze this pull request.', code


def _map_summary_error(exc: Exception) -> tuple[str, str]:
    raw_code = getattr(exc, 'code', None)
    code = raw_code if isinstance(raw_code, str) and raw_code.strip() else 'AI_SUMMARY_FAILED'
    message = _SAFE_SUMMARY_ERROR_MESSAGES.get(
        code,
        'AI summary generation is temporarily unavailable. Please retry the summary later.',
    )
    return message, code


# PR-review error codes that mean "AI quota/rate limit exhausted": the run must
# PAUSE (leave the remaining items unprocessed for Continue), not mark them failed.
_PAUSE_ERROR_CODES = frozenset({
    'AI_ALL_PROVIDERS_CAPPED',
    'AI_RATE_LIMITED',
    'AI_SERVICE_UNAVAILABLE',
})

_PAUSE_MESSAGE = 'AI quota or rate limit reached. Run paused; use Continue after the limit resets.'


def _is_pause_exception(exc: Exception) -> bool:
    """True when an exception means AI quota/rate limit (pause) rather than a hard failure."""
    return isinstance(exc, (ai_client.AIRateLimitError, ai_client.AIServiceUnavailableError))


def _safe_refund_daily_budget(reservation_key: str | None, amount: int = 1) -> None:
    if not reservation_key:
        return
    try:
        ai_client.refund_daily_budget(reservation_key, amount)
    except Exception as exc:
        logger.warning('[RepoHealthAgent] Failed to refund daily AI budget: %s', type(exc).__name__)


def _report_progress(repo_id, job_id, progress_cb, status, percent, message, uid=None):
    if job_id:
        db.update_job_status(repo_id, job_id, status, percent, message, uid=uid)
    if progress_cb:
        progress_cb(percent, status, message)


def _extract_head_sha(pr: dict) -> str:
    head = pr.get('head')
    if isinstance(head, dict):
        return str(head.get('sha') or '').strip()
    return ''


def _review_single_pr(
    token: str,
    owner: str,
    repo_name: str,
    pr: dict,
    *,
    chain_timeout: float | None = None,
) -> tuple[bool, dict]:
    pr_number = int(pr['number'])
    pr_title = sanitize_inline_metadata(pr.get('title', ''), max_len=200)
    pr_url = str(pr.get('html_url', '') or '')
    pr_author = sanitize_inline_metadata((pr.get('user') or {}).get('login', 'unknown'), max_len=100) or 'unknown'
    head_sha = _extract_head_sha(pr)
    repo_full = f'{owner}/{repo_name}'
    try:
        diff = gh.get_pr_diff(token, owner, repo_name, pr_number)
        capped_diff, _, _ = filter_and_cap_diff(diff, max_total_chars=12000, max_file_chars=6000)
        summary_kwargs = {
            'context': f'PR #{pr_number}: {pr_title}',
            'charge_quota': False,
        }
        if chain_timeout is not None:
            summary_kwargs['chain_timeout'] = chain_timeout
        # Retry the AI diff summary up to MAX_RETRIES_PER_ITEM times
        summary_result = _retry_with_max_attempts(
            summarize_diff,
            MAX_RETRIES_PER_ITEM,
            capped_diff,
            context=f'PR #{pr_number}: {pr_title}',
            charge_quota=False,
            chain_timeout=chain_timeout,
        )
        data = summary_result.get('data') or {}
        review = _sanitize_pr_review(
            {
                'number': pr_number,
                'title': pr_title,
                'url': pr_url,
                'author': pr_author,
                'headSha': head_sha,
                'summary': data.get('summary', 'N/A'),
                'risk_level': data.get('risk_level', 'unknown'),
                'change_type': data.get('change_type', 'unknown'),
                'key_changes': data.get('key_changes') or [],
                'provider': summary_result.get('provider', 'unknown'),
            },
            cached=False,
        )
        if head_sha:
            set_cached_pr_review(repo_full, pr_number, head_sha, review)
        return True, review
    except Exception as exc:
        safe_msg, err_code = _safe_pr_error(exc)
        logger.warning(
            '[RepoHealthAgent] Failed to review PR #%s (code=%s, type=%s)',
            pr_number,
            err_code,
            type(exc).__name__,
        )
        return False, {
            'number': pr_number,
            'title': pr_title,
            'url': pr_url,
            'author': pr_author,
            'error': safe_msg,
            'code': err_code,
        }


def _count_risk_levels(pr_reviews: list[dict]) -> dict[str, int]:
    counts = {'high': 0, 'medium': 0, 'low': 0, 'unknown': 0}
    for review in pr_reviews:
        level = _normalize_risk_level(review.get('risk_level'))
        counts[level] = counts.get(level, 0) + 1
    return counts


def _format_compact_pr_lines(pr_reviews: list[dict]) -> list[str]:
    lines: list[str] = []
    for review in pr_reviews:
        title = sanitize_inline_metadata(review.get('title', ''), max_len=100)
        risk = _normalize_risk_level(review.get('risk_level'))
        change_type = sanitize_inline_metadata(review.get('change_type', 'unknown'), max_len=32) or 'unknown'
        author = sanitize_inline_metadata(review.get('author', 'unknown'), max_len=40) or 'unknown'
        summary = sanitize_inline_metadata(review.get('summary', 'N/A'), max_len=160)
        line = f'- PR #{review.get("number")} ({title}): risk={risk}, type={change_type}, by {author}. {summary}'
        key_changes = _sanitize_key_changes(review.get('key_changes'), max_items=2, max_len=120)
        if key_changes:
            line += f' Key changes: {"; ".join(key_changes)}'
        lines.append(line)
    return lines


def _format_compact_issue_lines(issue_summaries: list[dict]) -> list[str]:
    lines: list[str] = []
    for issue in issue_summaries:
        title = sanitize_inline_metadata(issue.get('title', ''), max_len=100)
        raw_labels = issue.get('labels') or []
        labels = ', '.join(
            lbl for lbl in (sanitize_inline_metadata(item, max_len=24) for item in raw_labels[:4]) if lbl
        ) or 'unlabeled'
        lines.append(f'- Issue #{issue.get("number")} ({title}): [{labels}]')
    return lines


def build_repo_health_estimate(uid: str, repo_full: str) -> dict:
    """Estimate the batch cost for a repo WITHOUT making any AI calls.

    Fetches open PRs/issues (GitHub) and checks the review cache (Redis) only.
    """
    owner, _, repo_name = repo_full.partition('/')
    token = db.get_github_token(uid)
    if not token:
        raise PermissionError('GitHub token not found.')

    prs, prs_truncated = gh.list_all_pull_requests(token, owner, repo_name)
    issues, issues_truncated = gh.list_all_issues(token, owner, repo_name)

    cached_reviews = 0
    for pr in prs:
        head_sha = _extract_head_sha(pr)
        if head_sha and get_cached_pr_review(repo_full, int(pr['number']), head_sha):
            cached_reviews += 1

    pr_count = len(prs)
    issue_count = len(issues)
    uncached_prs = max(0, pr_count - cached_reviews)
    issue_calls = (issue_count + ISSUE_BATCH_SIZE - 1) // ISSUE_BATCH_SIZE if issue_count else 0
    ai_calls = uncached_prs + issue_calls + 1  # +1 for the summary
    batches = _compute_batch_totals(pr_count, issue_count)

    guard = ai_client.get_ai_guard_status()
    remaining_quota = max(0, int(guard.get('daily_budget', 0)) - int(guard.get('daily_used', 0)))

    return {
        'repoFullName': repo_full,
        'openPRs': pr_count,
        'openIssues': issue_count,
        'cachedReviews': cached_reviews,
        'uncachedPRs': uncached_prs,
        'aiCalls': ai_calls,
        'batches': batches,
        'remainingQuota': remaining_quota,
        'quotaExhausted': bool(guard.get('quota_exhausted')),
        'prsTruncated': bool(prs_truncated),
        'issuesTruncated': bool(issues_truncated),
    }


def _select_pr_targets(all_prs: list[dict], limit: int = PR_BATCH_SIZE) -> tuple[list[dict], str]:
    """Order PRs for review (most recently updated first) and describe the plan.

    ALL open PRs are returned as review targets; ``limit`` is only the batch
    size used to group AI calls (PR_BATCH_SIZE per batch, 1 AI call per PR).
    Nothing is left unreviewed.
    """
    total = len(all_prs)
    if total == 0:
        return [], 'No open PRs found.'
    ordered = sorted(
        all_prs,
        key=lambda p: str(p.get('updated_at') or p.get('created_at') or ''),
        reverse=True,
    )
    if total <= limit:
        note = f'Reviewed all {total} open PR(s).'
    else:
        note = f'Processing all {total} open PRs in batches of {limit}.'
    return ordered, note


def build_compact_summary_prompt(
    repo_full: str,
    pr_reviews: list[dict],
    failed_prs: list[dict],
    issue_summaries: list[dict],
    max_chars: int | None = None,
    *,
    total_open_prs: int | None = None,
    unreviewed_pr_count: int | None = None,
    total_open_issues: int | None = None,
    selection_note: str | None = None,
    prs_truncated: bool = False,
    issues_truncated: bool = False,
) -> str:
    """
    Build a compact, prompt-injection-safe health summary prompt from per-PR results
    (never raw diffs), enforcing an explicit maximum character limit and accurate
    partial-sample scoping.
    """
    limit = _get_max_summary_prompt_chars() if max_chars is None else max(1, int(max_chars))
    safe_repo = sanitize_inline_metadata(repo_full, max_len=140)
    risk_counts = _count_risk_levels(pr_reviews)

    resolved_total_prs = (
        int(total_open_prs)
        if total_open_prs is not None
        else len(pr_reviews) + len(failed_prs)
    )
    resolved_unreviewed_prs = (
        int(unreviewed_pr_count)
        if unreviewed_pr_count is not None
        else max(0, resolved_total_prs - len(pr_reviews) - len(failed_prs))
    )
    resolved_total_issues = (
        int(total_open_issues) if total_open_issues is not None else len(issue_summaries)
    )
    pr_total_label = f'{resolved_total_prs}+' if prs_truncated else str(resolved_total_prs)
    issue_total_label = f'{resolved_total_issues}+' if issues_truncated else str(resolved_total_issues)
    safe_selection_note = (
        sanitize_inline_metadata(selection_note, max_len=180)
        if selection_note
        else (
            f'Selected {len(pr_reviews) + len(failed_prs)} of {pr_total_label} open PRs.'
            if resolved_unreviewed_prs > 0
            else f'Included all {pr_total_label} open PR(s).'
        )
    )

    risk_parts = [
        f'high={risk_counts["high"]}',
        f'medium={risk_counts["medium"]}',
        f'low={risk_counts["low"]}',
    ]
    if risk_counts['unknown']:
        risk_parts.append(f'unknown={risk_counts["unknown"]}')

    failed_numbers = ', '.join(f'#{fp.get("number")}' for fp in failed_prs[:10])
    failed_line = (
        f'Failed PR reviews: {len(failed_prs)} ({failed_numbers})'
        if failed_prs
        else 'Failed PR reviews: 0'
    )

    sample_warning = ''
    if resolved_unreviewed_prs > 0 or failed_prs or prs_truncated:
        sample_warning = (
            '\nIMPORTANT SAMPLE SCOPE: Only '
            f'{len(pr_reviews)} of {pr_total_label} open PRs were reviewed '
            f'({len(failed_prs)} failed, {resolved_unreviewed_prs} unreviewed). '
            'Do NOT describe "all open PRs" or generalize beyond the reviewed sample. '
            'Explicitly state that the health score reflects only the reviewed PRs and '
            f'the {issue_total_label} open issues (excluding PRs), and note unreviewed PRs as a coverage gap.\n'
        )

    header = (
        'Analyze this repository health data and provide a concise health report.\n\n'
        f'Repository: {safe_repo}\n'
        f'Total open PRs: {pr_total_label} '
        f'(reviewed: {len(pr_reviews)}, failed: {len(failed_prs)}, unreviewed: {resolved_unreviewed_prs})\n'
        f'Reviewed PR risk counts: {", ".join(risk_parts)}\n'
        f'Selection method: {safe_selection_note}\n'
        f'{failed_line}\n'
        f'Total open issues (excluding PRs): {issue_total_label} (shown below: {len(issue_summaries)})\n'
        f'{sample_warning}'
    )
    footer = (
        '\nProvide:\n'
        '1. A health score (0-100, scoped explicitly to the reviewed sample when unreviewed PRs exist)\n'
        '2. A 2-3 paragraph executive summary\n'
        '3. Top 3 action items (most urgent things to address)\n'
        '4. Risk assessment (low/medium/high)'
    )

    pr_lines = _format_compact_pr_lines(pr_reviews)
    failed_lines = []
    for fp in failed_prs:
        failed_lines.append(
            f'- PR #{fp.get("number")} ({sanitize_inline_metadata(fp.get("title", ""), max_len=80)}): '
            f'code={sanitize_inline_metadata(fp.get("code", "PR_REVIEW_FAILED"), max_len=40)}'
        )
    issue_lines = _format_compact_issue_lines(issue_summaries)

    def _assemble(p_lines: list[str], f_lines: list[str], i_lines: list[str]) -> str:
        sections: list[str] = []
        if p_lines:
            sections.append('PR Summaries:\n' + '\n'.join(p_lines))
        else:
            sections.append('PR Summaries:\n(No reviewed open PRs)')
        if f_lines:
            sections.append('Failed PRs:\n' + '\n'.join(f_lines))
        if i_lines:
            sections.append('Open Issues:\n' + '\n'.join(i_lines))
        else:
            sections.append('Open Issues:\n(No open issues)')
        wrapped = wrap_untrusted_data('repo_health_data', '\n\n'.join(sections), max_chars=max(200, limit))
        return f'{header}\n{wrapped}\n{footer}'

    prompt = _assemble(pr_lines, failed_lines, issue_lines)
    if len(prompt) <= limit:
        return prompt

    # Progressively trim issue lines, then failed PR lines, then PR lines while keeping summary intact.
    while issue_lines and len(prompt) > limit:
        issue_lines.pop()
        prompt = _assemble(pr_lines, failed_lines, issue_lines)
    while failed_lines and len(prompt) > limit:
        failed_lines.pop()
        prompt = _assemble(pr_lines, failed_lines, issue_lines)
    if len(prompt) > limit and pr_lines:
        trimmed_prs = [line[:120] for line in pr_lines]
        prompt = _assemble(trimmed_prs, failed_lines, issue_lines)
        while trimmed_prs and len(prompt) > limit:
            trimmed_prs.pop()
            prompt = _assemble(trimmed_prs, failed_lines, issue_lines)

    if len(prompt) > limit:
        marker = '\n... [truncated]'
        if limit > len(marker):
            return f'{prompt[:limit - len(marker)]}{marker}'
        return prompt[:limit]
    return prompt


def build_fallback_summary(
    repo_full: str,
    pr_reviews: list[dict],
    failed_prs: list[dict],
    issue_summaries: list[dict],
    reason: str | None = None,
    *,
    total_open_prs: int | None = None,
    unreviewed_pr_count: int | None = None,
    total_open_issues: int | None = None,
    prs_truncated: bool = False,
    issues_truncated: bool = False,
) -> str:
    """Build a deterministic executive summary when AI summary generation is unavailable."""
    safe_repo = sanitize_inline_metadata(repo_full, max_len=140)
    risk_counts = _count_risk_levels(pr_reviews)
    priority_issues = [
        issue for issue in issue_summaries
        if any(str(lbl).strip().lower() in _PRIORITY_ISSUE_LABELS for lbl in (issue.get('labels') or []))
    ]
    resolved_total_prs = (
        int(total_open_prs)
        if total_open_prs is not None
        else len(pr_reviews) + len(failed_prs)
    )
    resolved_unreviewed_prs = (
        int(unreviewed_pr_count)
        if unreviewed_pr_count is not None
        else max(0, resolved_total_prs - len(pr_reviews) - len(failed_prs))
    )
    resolved_total_issues = (
        int(total_open_issues) if total_open_issues is not None else len(issue_summaries)
    )
    pr_total_label = f'{resolved_total_prs}+' if prs_truncated else str(resolved_total_prs)
    issue_total_label = f'{resolved_total_issues}+' if issues_truncated else str(resolved_total_issues)

    score = 100
    score -= risk_counts['high'] * 15
    score -= risk_counts['medium'] * 7
    score -= len(failed_prs) * 5
    score -= min(20, resolved_total_issues * 2)
    if priority_issues:
        score -= 5
    score = max(0, min(100, score))

    if score < 50 or risk_counts['high'] > 0:
        risk_assessment = 'high'
    elif score < 80 or risk_counts['medium'] > 0 or failed_prs:
        risk_assessment = 'medium'
    else:
        risk_assessment = 'low'

    scope_suffix = (
        f' (scoped to reviewed sample; {resolved_unreviewed_prs} PR(s) unreviewed)'
        if resolved_unreviewed_prs > 0 or prs_truncated
        else ''
    )
    lines = [
        f'Health Score: {score}/100{scope_suffix} (Risk Assessment: {risk_assessment})',
        '',
        (
            f'Repository {safe_repo}: reviewed {len(pr_reviews)} of {pr_total_label} open PR(s) '
            f'(high: {risk_counts["high"]}, medium: {risk_counts["medium"]}, low: {risk_counts["low"]}), '
            f'{len(failed_prs)} failed, {resolved_unreviewed_prs} unreviewed, '
            f'and {issue_total_label} open issue(s) excluding PRs.'
        ),
    ]

    attention_prs = [
        r for r in pr_reviews if _normalize_risk_level(r.get('risk_level')) in ('high', 'medium')
    ]
    if attention_prs:
        lines.append('')
        lines.append('PRs Requiring Attention:')
        for pr in attention_prs:
            title = sanitize_inline_metadata(pr.get('title', ''), max_len=100)
            lines.append(f'- PR #{pr.get("number")} ({title}) — risk: {_normalize_risk_level(pr.get("risk_level"))}')

    if failed_prs:
        failed_nums = ', '.join(f'#{fp.get("number")}' for fp in failed_prs)
        lines.append('')
        lines.append(f'Failed PR Reviews: {len(failed_prs)} ({failed_nums}) could not be analyzed.')

    if issue_summaries:
        lines.append('')
        if priority_issues:
            lines.append(
                f'Open Issues Summary: {len(issue_summaries)} open issue(s), '
                f'including {len(priority_issues)} priority-labeled issue(s).'
            )
        else:
            lines.append(f'Open Issues Summary: {len(issue_summaries)} open issue(s) tracked.')

    actions: list[str] = []
    if risk_counts['high'] > 0:
        high_nums = ', '.join(
            f'#{r.get("number")}' for r in pr_reviews if _normalize_risk_level(r.get('risk_level')) == 'high'
        )
        actions.append(f'Prioritize manual review of high-risk PR(s): {high_nums}.')
    elif risk_counts['medium'] > 0:
        med_nums = ', '.join(
            f'#{r.get("number")}' for r in pr_reviews if _normalize_risk_level(r.get('risk_level')) == 'medium'
        )
        actions.append(f'Review medium-risk PR(s) before merge: {med_nums}.')

    if failed_prs:
        actions.append('Retry or manually inspect PR(s) that could not be automatically reviewed.')

    if priority_issues:
        issue_nums = ', '.join(f'#{i.get("number")}' for i in priority_issues[:3])
        actions.append(f'Triage priority-labeled open issue(s): {issue_nums}.')
    elif issue_summaries:
        actions.append('Review and label open issues to keep backlog triage current.')

    while len(actions) < 3:
        defaults = [
            'Retry AI summary generation once provider capacity recovers.',
            'Monitor open pull requests and keep reviews timely.',
            'Verify automated checks and CI status before merging changes.',
        ]
        for candidate in defaults:
            if candidate not in actions:
                actions.append(candidate)
                break

    lines.append('')
    lines.append('Top 3 Action Items:')
    for idx, action in enumerate(actions[:3], start=1):
        lines.append(f'{idx}. {action}')

    safe_reason = (
        sanitize_inline_metadata(reason, max_len=160)
        if reason
        else 'AI summary service unavailable'
    )
    lines.append('')
    lines.append(
        f'Note: AI summary generation was unavailable ({safe_reason}). '
        'Showing a deterministic rule-based summary instead.'
    )
    return '\n'.join(lines)


def _load_saved_pr_reviews_map(repo_id: str, uid: str) -> dict[tuple[int, str], dict]:
    try:
        latest = db.get_latest_health_report(repo_id, uid=uid)
    except Exception as exc:
        logger.warning('[RepoHealthAgent] Failed to load latest health report: %s', type(exc).__name__)
        return {}
    if not isinstance(latest, dict):
        return {}
    saved_map: dict[tuple[int, str], dict] = {}
    for entry in latest.get('prReviews') or []:
        if not isinstance(entry, dict) or 'error' in entry:
            continue
        head_sha = str(entry.get('headSha') or '').strip()
        number = entry.get('number')
        if not head_sha or not isinstance(number, int) or isinstance(number, bool):
            continue
        try:
            saved_map[(number, head_sha)] = _sanitize_pr_review(entry, cached=True)
        except Exception:
            continue
    return saved_map


def run(repo_full, uid, job_id=None, progress_cb=None, summary_only=False):
    """Run the Repo Health Agent autonomously."""
    parts = repo_full.split('/')
    if len(parts) != 2:
        raise ValueError("repo must be in 'owner/name' format")

    owner, repo_name = parts
    repo_id = repo_full.replace('/', '_')

    token = db.get_github_token(uid)
    if not token:
        raise ValueError('GitHub token not found for user')

    logger.info('[RepoHealthAgent] Starting health check for %s (summary_only=%s)', repo_full, bool(summary_only))
    deadline = time.monotonic() + _get_total_deadline_seconds()
    pr_deadline = deadline - SUMMARY_DEADLINE_RESERVE_SECONDS
    _report_progress(repo_id, job_id, progress_cb, 'fetching_diff', 10, 'Fetching open PRs and issues...', uid=uid)

    # Fetch ALL open PRs and issues (paginated, PRs sorted by updated desc, PRs excluded
    # from issues) within the 70s health-check deadline BEFORE any cache reads (access scoping).
    fetch_deadline = min(pr_deadline, time.monotonic() + 20.0)
    prs = []
    prs_truncated = False
    issues = []
    issues_truncated = False
    with ThreadPoolExecutor(max_workers=2) as executor:
        pr_future = executor.submit(
            gh.list_all_pull_requests,
            token,
            owner,
            repo_name,
            state='open',
            sort='updated',
            direction='desc',
            deadline=fetch_deadline,
        )
        issue_future = executor.submit(
            gh.list_all_issues,
            token,
            owner,
            repo_name,
            state='open',
            deadline=fetch_deadline,
        )
        try:
            prs, prs_truncated = pr_future.result()
        except Exception as exc:
            if _is_access_error(exc):
                raise
            prs_truncated = True
            logger.error('[RepoHealthAgent] Failed to fetch PRs: %s', type(exc).__name__)
        try:
            raw_issues, issues_truncated = issue_future.result()
            issues = [i for i in (raw_issues or []) if isinstance(i, dict) and 'pull_request' not in i]
        except Exception as exc:
            if _is_access_error(exc):
                raise
            issues_truncated = True
            logger.error('[RepoHealthAgent] Failed to fetch issues: %s', type(exc).__name__)

    all_prs = prs or []
    total_open_prs = len(all_prs)
    total_open_issues = len(issues or [])
    _, pr_selection_note = _select_pr_targets(all_prs, PR_BATCH_SIZE)
    pr_reviews: list[dict] = []
    failed_prs: list[dict] = []
    cached_pr_count = 0
    ai_pr_success_count = 0
    paused = False
    pause_reason = None

    # Reserve one daily AI budget slot per health check run after access is verified.
    reservation_key = ai_client.reserve_daily_budget(1)

    if summary_only:
        _report_progress(
            repo_id, job_id, progress_cb, 'calling_ai', 40,
            'Reusing cached PR reviews for summary retry...', uid=uid,
        )
        saved_map = _load_saved_pr_reviews_map(repo_id, uid)
        for pr in all_prs:
            pr_number = int(pr['number'])
            head_sha = _extract_head_sha(pr)
            cached = get_cached_pr_review(repo_full, pr_number, head_sha) if head_sha else None
            if cached:
                pr_reviews.append(cached)
                cached_pr_count += 1
                continue
            saved = saved_map.get((pr_number, head_sha)) if head_sha else None
            if saved:
                pr_reviews.append(saved)
                cached_pr_count += 1
                continue
            failed_prs.append({
                'number': pr_number,
                'title': sanitize_inline_metadata(pr.get('title', ''), max_len=200),
                'url': str(pr.get('html_url', '') or ''),
                'author': sanitize_inline_metadata(
                    (pr.get('user') or {}).get('login', 'unknown'),
                    max_len=100,
                ) or 'unknown',
                'error': 'No cached or saved review available for this PR commit.',
                'code': 'NOT_CACHED',
            })
    elif all_prs:
        # Review ALL open PRs in most-recently-updated order, reusing cached/saved
        # reviews. Uncached PRs are reviewed with 1 AI call each, grouped in
        # batches of PR_BATCH_SIZE for progress checkpoints.
        saved_map = _load_saved_pr_reviews_map(repo_id, uid)
        ordered_prs = sorted(
            all_prs,
            key=lambda p: str(p.get('updated_at') or p.get('created_at') or ''),
            reverse=True,
        )

        completed = 0
        ai_reviews_this_run = 0
        for pr in ordered_prs:
            pr_number = int(pr['number'])
            head_sha = _extract_head_sha(pr)

            # Prefer the short-lived cache, then the durable saved map.
            cached_review = get_cached_pr_review(repo_full, pr_number, head_sha) if head_sha else None
            if cached_review is None:
                cached_review = saved_map.get((pr_number, head_sha if head_sha else ''))

            if cached_review is not None:
                sanitized = _sanitize_pr_review(
                    {
                        **cached_review,
                        'number': pr_number,
                        'headSha': head_sha if head_sha else cached_review.get('headSha', ''),
                    },
                    cached=True,
                )
                pr_reviews.append(sanitized)
                cached_pr_count += 1
                completed += 1
                continue

            try:
                ok, entry = _review_single_pr(
                    token, owner, repo_name, pr, chain_timeout=15.0
                )
                if ok:
                    pr_reviews.append(entry)
                    ai_pr_success_count += 1
                elif entry.get('code') in _PAUSE_ERROR_CODES:
                    # Quota/rate limit: pause; the remaining PRs resume on Continue.
                    paused = True
                    pause_reason = _PAUSE_MESSAGE
                    logger.warning(
                        '[RepoHealthAgent] Pausing PR review at #%s (code=%s)',
                        pr_number, entry.get('code'),
                    )
                    break
                else:
                    failed_prs.append(entry)
                completed += 1
            except Exception as exc:
                if _is_pause_exception(exc):
                    paused = True
                    pause_reason = _PAUSE_MESSAGE
                    logger.warning(
                        '[RepoHealthAgent] Pausing PR review at #%s (%s)',
                        pr_number, type(exc).__name__,
                    )
                    break
                logger.warning(
                    '[RepoHealthAgent] AI review failed for PR #%s: %s',
                    pr_number, type(exc).__name__
                )
                failed_prs.append({
                    'number': pr_number,
                    'title': sanitize_inline_metadata(pr.get('title', ''), max_len=200),
                    'url': str(pr.get('html_url', '') or ''),
                    'author': sanitize_inline_metadata(
                        (pr.get('user') or {}).get('login', 'unknown'), max_len=100,
                    ) or 'unknown',
                    'error': 'AI review failed for PR.',
                    'code': 'AI_REVIEW_FAILED',
                })
                completed += 1
            finally:
                ai_reviews_this_run += 1
                # Batch checkpoint every PR_BATCH_SIZE AI reviews (progress only;
                # all PRs are still reviewed in this run).
                if ai_reviews_this_run % PR_BATCH_SIZE == 0:
                    _report_progress(
                        repo_id, job_id, progress_cb, 'calling_ai', 25,
                        f'Reviewed {ai_reviews_this_run} PRs so far (batch of {PR_BATCH_SIZE})...',
                        uid=uid,
                    )

        # Report progress for AI-reviewed selected PRs
        if completed > 0 or cached_pr_count > 0:
            _report_progress(
                repo_id, job_id, progress_cb, 'calling_ai', 25,
                f'Reviewed {completed} PRs (cached: {cached_pr_count}, new: {ai_reviews_this_run})...', uid=uid,
            )

    all_issues = issues or []
    # Process issues in batches of ISSUE_BATCH_SIZE (15 per AI call)
    issue_summaries = []
    for batch_start in range(0, len(all_issues), ISSUE_BATCH_SIZE):
        if paused:
            # Paused earlier (quota/rate limit): leave the remaining issues unprocessed.
            break
        batch = all_issues[batch_start:batch_start + ISSUE_BATCH_SIZE]
        if not batch:
            continue
        # Build issue descriptions for this batch
        issue_descriptions = []
        for issue in batch:
            lbls = ', '.join(
                lbl.get('name', '') for lbl in issue.get('labels', []) if lbl.get('name')
            ) or 'unlabeled'
            issue_descriptions.append(
                f"Issue #{issue['number']}: {issue.get('title', '')} [labels: {lbls}]"
            )
        issues_text = '\n'.join(issue_descriptions)
        triage_prompt = (
            f'Triage these {len(batch)} GitHub issues. For each issue, provide '
            'suggested labels (array), severity P0-P3, and a one-sentence reasoning. '
            'Respond in JSON array format: [{'
            '"issue_number": N, "suggested_labels": [...], "severity": "Px", "reasoning": "..."}, ...]. '
            f'Issues:\n{issues_text}'
        )
        try:
            triage_result = ai_client.generate(
                triage_prompt,
                system='You are a bug triage specialist. Be concise and accurate.',
                charge_quota=False,
                chain_timeout=15.0,
            )
            # Parse the JSON result
            import json
            parsed = json.loads(triage_result['content'])
            for item in parsed:
                number = item.get('issue_number')
                if number is not None:
                    # Find the original issue and enrich the summary
                    original = next((i for i in batch if i['number'] == number), None)
                    if original is None:
                        logger.warning(
                            '[RepoHealthAgent] Triaged issue #%d not found in batch', number
                        )
                        continue
                    summary_entry = {
                        'number': original['number'],
                        'title': original.get('title', ''),
                        'url': original.get('html_url', ''),
                        'labels': item.get(
                            'suggested_labels',
                            [lbl.get('name', '') for lbl in original.get('labels', [])],
                        ),
                        'state': original.get('state', 'open'),
                        'created_at': original.get('created_at', ''),
                        'ai_triage_severity': item.get('severity', 'P3'),
                        'ai_triage_reasoning': item.get('reasoning', ''),
                    }
                    issue_summaries.append(summary_entry)
        except Exception as exc:
            if _is_pause_exception(exc):
                paused = True
                pause_reason = _PAUSE_MESSAGE
                logger.warning(
                    '[RepoHealthAgent] Pausing issue triage at batch_start=%d (%s)',
                    batch_start, type(exc).__name__,
                )
                break
            logger.warning(
                '[RepoHealthAgent] Issue triage batch failed (batch_start=%d): %s',
                batch_start,
                type(exc).__name__,
            )
            # Fall back to metadata-only summaries for this batch
            for issue in batch:
                issue_summaries.append({
                    'number': issue['number'],
                    'title': issue.get('title', ''),
                    'url': issue.get('html_url', ''),
                    'labels': [lbl.get('name', '') for lbl in issue.get('labels', [])],
                    'state': issue.get('state', 'open'),
                    'created_at': issue.get('created_at', ''),
                })
    unreviewed_pr_count = max(0, total_open_prs - len(pr_reviews) - len(failed_prs))

    _report_progress(repo_id, job_id, progress_cb, 'calling_ai', 75, 'Generating health summary...', uid=uid)

    summary_prompt = build_compact_summary_prompt(
        repo_full,
        pr_reviews,
        failed_prs,
        issue_summaries,
        max_chars=_get_max_summary_prompt_chars(),
        total_open_prs=total_open_prs,
        unreviewed_pr_count=unreviewed_pr_count,
        total_open_issues=total_open_issues,
        selection_note=pr_selection_note,
        prs_truncated=prs_truncated,
        issues_truncated=issues_truncated,
    )

    try:
        remaining_summary = deadline - time.monotonic()
        if remaining_summary < 1.0:
            raise ai_client.AIAllProvidersFailedError(
                'Health check time budget exhausted before summary generation.',
                code='AI_TIME_BUDGET_EXCEEDED',
                status_code=504,
            )
        summary_timeout = max(1.0, min(25.0, remaining_summary))
        health_result = ai_client.generate(
            summary_prompt,
            system=_SUMMARY_SYSTEM_PROMPT,
            uid=uid,
            charge_quota=False,
            chain_timeout=summary_timeout,
        )
        health_summary = health_result['content']
        summary_provider = health_result['provider']
        summary_fallback = False
        summary_error = None
        summary_error_code = None
    except Exception as exc:
        summary_error, summary_error_code = _map_summary_error(exc)
        logger.warning(
            '[RepoHealthAgent] Summary generation failed (code=%s, type=%s); using fallback summary',
            summary_error_code,
            type(exc).__name__,
        )
        health_summary = build_fallback_summary(
            repo_full,
            pr_reviews,
            failed_prs,
            issue_summaries,
            reason=summary_error,
            total_open_prs=total_open_prs,
            unreviewed_pr_count=unreviewed_pr_count,
            total_open_issues=total_open_issues,
            prs_truncated=prs_truncated,
            issues_truncated=issues_truncated,
        )
        summary_provider = FALLBACK_PROVIDER_NAME
        summary_fallback = True
        if ai_pr_success_count == 0:
            _safe_refund_daily_budget(reservation_key, 1)

    if not summary_fallback or ai_pr_success_count > 0:
        record_ai_call(uid=uid)

    _report_progress(repo_id, job_id, progress_cb, 'saving', 90, 'Saving health report...', uid=uid)

    now = datetime.now(timezone.utc)
    report_id = f"health_{now.strftime('%Y%m%d_%H%M%S')}"
    report = {
        'repoFullName': repo_full,
        'healthSummary': health_summary,
        'prReviews': pr_reviews,
        'failedPRs': failed_prs,
        'issueSummaries': issue_summaries,
        'openPRCount': len(pr_reviews),
        'totalOpenPRs': total_open_prs,
        'unreviewedPRCount': unreviewed_pr_count,
        'prsTruncated': bool(prs_truncated),
        'prSelectionMethod': 'most_recently_updated',
        'prSelectionNote': pr_selection_note,
        'failedPRCount': len(failed_prs),
        'cachedPRCount': cached_pr_count,
        'openIssueCount': total_open_issues,
        'totalOpenIssues': total_open_issues,
        'issuesTruncated': bool(issues_truncated),
        'aiProvider': summary_provider,
        'summaryFallback': summary_fallback,
        'summaryError': summary_error,
        'summaryErrorCode': summary_error_code,
        'paused': paused,
        'pauseReason': pause_reason,
        'generatedAt': now.isoformat(),
    }

    db.save_health_report(repo_id, report_id, report, uid=uid)

    if paused:
        _report_progress(repo_id, job_id, progress_cb, 'paused', 100, pause_reason, uid=uid)
    else:
        _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Health report complete!', uid=uid)
    if job_id:
        db.clear_job_status(repo_id, job_id, uid=uid)

    return {**report, 'id': report_id}


def _triage_issue_batch(batch: list[dict]) -> list[dict]:
    """Run one grouped AI triage call for up to ISSUE_BATCH_SIZE issues.

    Raises pause exceptions (AIRateLimitError / AIServiceUnavailableError) so
    the caller can pause without losing or marking the batch as completed.
    Falls back to metadata-only summaries for non-quota errors.
    """
    import json

    issue_descriptions = []
    for issue in batch:
        lbls = ', '.join(
            lbl.get('name', '') for lbl in issue.get('labels', []) if lbl.get('name')
        ) or 'unlabeled'
        issue_descriptions.append(
            f"Issue #{issue['number']}: {issue.get('title', '')} [labels: {lbls}]"
        )
    issues_text = '\n'.join(issue_descriptions)
    triage_prompt = (
        f'Triage these {len(batch)} GitHub issues. For each issue, provide '
        'suggested labels (array), severity P0-P3, and a one-sentence reasoning. '
        'Respond in JSON array format: [{'
        '"issue_number": N, "suggested_labels": [...], "severity": "Px", "reasoning": "..."}, ...]. '
        f'Issues:\n{issues_text}'
    )
    try:
        triage_result = ai_client.generate(
            triage_prompt,
            system='You are a bug triage specialist. Be concise and accurate.',
            charge_quota=False,
            chain_timeout=15.0,
        )
        parsed = json.loads(triage_result['content'])
        by_num = {}
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict) and item.get('issue_number') is not None:
                    by_num[item['issue_number']] = item
        summaries = []
        for original in batch:
            item = by_num.get(original['number'])
            if item is not None:
                summaries.append({
                    'number': original['number'],
                    'title': original.get('title', ''),
                    'url': original.get('html_url', ''),
                    'labels': item.get(
                        'suggested_labels',
                        [lbl.get('name', '') for lbl in original.get('labels', [])],
                    ),
                    'state': original.get('state', 'open'),
                    'created_at': original.get('created_at', ''),
                    'ai_triage_severity': item.get('severity', 'P3'),
                    'ai_triage_reasoning': item.get('reasoning', ''),
                })
            else:
                summaries.append({
                    'number': original['number'],
                    'title': original.get('title', ''),
                    'url': original.get('html_url', ''),
                    'labels': [lbl.get('name', '') for lbl in original.get('labels', [])],
                    'state': original.get('state', 'open'),
                    'created_at': original.get('created_at', ''),
                })
        return summaries
    except Exception as exc:
        if _is_pause_exception(exc):
            raise
        logger.warning(
            '[RepoHealthAgent] Issue triage batch failed: %s',
            type(exc).__name__,
        )
        return [
            {
                'number': issue['number'],
                'title': issue.get('title', ''),
                'url': issue.get('html_url', ''),
                'labels': [lbl.get('name', '') for lbl in issue.get('labels', [])],
                'state': issue.get('state', 'open'),
                'created_at': issue.get('created_at', ''),
            }
            for issue in batch
        ]


def _compute_batch_totals(pr_count: int, issue_count: int) -> int:
    pr_batches = (pr_count + PR_BATCH_SIZE - 1) // PR_BATCH_SIZE if pr_count else 0
    issue_batches = (issue_count + ISSUE_BATCH_SIZE - 1) // ISSUE_BATCH_SIZE if issue_count else 0
    return pr_batches + issue_batches + 1  # +1 for the final summary step


def _compute_progress_percent(
    processed_prs: int,
    total_prs: int,
    processed_issues: int,
    total_issues: int,
    summary_done: bool,
) -> int:
    units_total = max(1, total_prs + total_issues + 1)
    units_done = min(total_prs, processed_prs) + min(total_issues, processed_issues) + (1 if summary_done else 0)
    return min(100, int((units_done / units_total) * 100))


def run_batch_step(
    repo_full: str,
    uid: str,
    run_id: str,
    run_state: dict,
    *,
    is_cancelled_fn=None,
    progress_cb=None,
    retry_failed_only: bool = False,
) -> dict:
    """Execute at most ONE resumable batch step for a single repository.

    Order of steps:
      1. Snapshot open PRs and issues once (saved in state so items are never skipped/repeated).
      2. Process up to PR_BATCH_SIZE uncached PRs (reusing Redis cache + already-saved reviews).
      3. Once all PRs are processed, triage up to ISSUE_BATCH_SIZE untriaged issues in 1 AI call.
      4. Once all PRs & issues are processed, run 1 AI summary call and save the final report.
    """
    parts = repo_full.split('/')
    if len(parts) != 2:
        raise ValueError("repo must be in 'owner/name' format")
    owner, repo_name = parts
    repo_id = f'{owner}_{repo_name}'

    token = db.get_github_token(uid)
    if not token:
        raise PermissionError('GitHub token not found for user')

    state = dict(run_state or {})
    results = dict(state.get('results') or {})
    pr_queue = state.get('prQueue')
    issue_queue = state.get('issueQueue')
    pr_reviews = list(results.get('prReviews') or [])
    failed_prs = [] if (retry_failed_only and pr_queue is not None) else list(results.get('failedPrs') or [])
    issue_summaries = list(results.get('issueSummaries') or [])
    prs_truncated = bool(state.get('prsTruncated', False))
    issues_truncated = bool(state.get('issuesTruncated', False))
    ai_calls_total = int(state.get('aiCallsTotal') or 0)
    cached_pr_count = int(state.get('cachedPrs') or 0)
    current_batch = int(state.get('currentBatch') or 0)
    ai_calls_this_batch = 0

    def _cancelled() -> bool:
        return bool(is_cancelled_fn and is_cancelled_fn())

    def _emit(pct: int, status: str, msg: str, *, p_prs: int, t_prs: int, p_issues: int, t_issues: int):
        if progress_cb:
            progress_cb({
                'runId': run_id,
                'status': status,
                'percent': pct,
                'message': msg,
                'processedPrs': p_prs,
                'totalPrs': t_prs,
                'processedIssues': p_issues,
                'totalIssues': t_issues,
            })

    # 1. Snapshot PRs and issues once per run.
    if pr_queue is None or issue_queue is None:
        fetch_deadline = time.monotonic() + 20.0
        raw_prs, prs_truncated = gh.list_all_pull_requests(
            token, owner, repo_name, state='open', sort='updated', direction='desc', deadline=fetch_deadline,
        )
        raw_issues, issues_truncated = gh.list_all_issues(
            token, owner, repo_name, state='open', deadline=fetch_deadline,
        )
        ordered_prs = sorted(
            [p for p in (raw_prs or []) if isinstance(p, dict) and p.get('number') is not None],
            key=lambda p: str(p.get('updated_at') or p.get('created_at') or ''),
            reverse=True,
        )
        pr_queue = [
            {
                'number': int(p['number']),
                'title': sanitize_inline_metadata(p.get('title', ''), max_len=200),
                'html_url': str(p.get('html_url', '') or ''),
                'user': {'login': sanitize_inline_metadata((p.get('user') or {}).get('login', 'unknown'), max_len=100)},
                'head': {'sha': _extract_head_sha(p)},
                'updated_at': str(p.get('updated_at') or ''),
                'created_at': str(p.get('created_at') or ''),
            }
            for p in ordered_prs
        ]
        filtered_issues = [
            i for i in (raw_issues or [])
            if isinstance(i, dict) and 'pull_request' not in i and i.get('number') is not None
        ]
        issue_queue = [
            {
                'number': int(i['number']),
                'title': sanitize_inline_metadata(i.get('title', ''), max_len=200),
                'html_url': str(i.get('html_url', '') or ''),
                'labels': [
                    {'name': sanitize_inline_metadata(lbl.get('name', ''), max_len=40)}
                    for lbl in (i.get('labels') or [])
                    if isinstance(lbl, dict) and lbl.get('name')
                ],
                'state': str(i.get('state', 'open')),
                'created_at': str(i.get('created_at', '')),
            }
            for i in filtered_issues
        ]
        state['snapshotAt'] = datetime.now(timezone.utc).isoformat()

    total_prs = len(pr_queue)
    total_issues = len(issue_queue)
    total_batches = _compute_batch_totals(total_prs, total_issues)

    done_pr_numbers = {int(r['number']) for r in pr_reviews if isinstance(r, dict) and r.get('number') is not None}
    failed_pr_numbers = {int(r['number']) for r in failed_prs if isinstance(r, dict) and r.get('number') is not None}
    processed_pr_numbers = done_pr_numbers | failed_pr_numbers
    pending_prs = [p for p in pr_queue if int(p['number']) not in processed_pr_numbers]

    done_issue_numbers = {
        int(i['number']) for i in issue_summaries if isinstance(i, dict) and i.get('number') is not None
    }
    pending_issues = [i for i in issue_queue if int(i['number']) not in done_issue_numbers]

    def _build_return(
        status: str,
        message: str,
        *,
        paused: bool = False,
        pause_reason: str | None = None,
        report: dict | None = None,
        summary_done: bool = False,
    ) -> dict:
        p_prs = len(pr_reviews) + len(failed_prs)
        p_issues = len(issue_summaries)
        pct = 100 if status == 'completed' else _compute_progress_percent(
            p_prs, total_prs, p_issues, total_issues, summary_done,
        )
        has_more = status in ('running', 'paused')
        return {
            'runId': run_id,
            'repoFullName': repo_full,
            'repoId': repo_id,
            'status': status,
            'paused': paused,
            'pauseReason': pause_reason,
            'canContinue': status in ('running', 'paused'),
            'hasMore': has_more,
            'percent': pct,
            'message': message,
            'currentBatch': current_batch,
            'totalBatches': total_batches,
            'processedPrs': p_prs,
            'totalPrs': total_prs,
            'processedIssues': p_issues,
            'totalIssues': total_issues,
            'cachedPrs': cached_pr_count,
            'failedPrs': len(failed_prs),
            'failedPrDetails': [
                {
                    'number': int(item['number']) if item.get('number') is not None else None,
                    'title': str(item.get('title') or ''),
                    'code': str(item.get('code') or 'PR_REVIEW_FAILED'),
                    'error': str(item.get('error') or 'Review failed.'),
                }
                for item in failed_prs[:20]
                if isinstance(item, dict)
            ],
            'aiCallsThisBatch': ai_calls_this_batch,
            'aiCallsTotal': ai_calls_total,
            'report': report,
            'error': None,
            'stateUpdates': {
                'snapshotAt': state.get('snapshotAt') or datetime.now(timezone.utc).isoformat(),
                'status': status,
                'prQueue': pr_queue,
                'issueQueue': issue_queue,
                'prsTruncated': prs_truncated,
                'issuesTruncated': issues_truncated,
                'totalPrs': total_prs,
                'totalIssues': total_issues,
                'processedPrs': p_prs,
                'processedIssues': p_issues,
                'cachedPrs': cached_pr_count,
                'currentBatch': current_batch,
                'totalBatches': total_batches,
                'aiCallsTotal': ai_calls_total,
                'paused': paused,
                'pauseReason': pause_reason,
                'results': {
                    'prReviews': pr_reviews,
                    'failedPrs': failed_prs,
                    'issueSummaries': issue_summaries,
                },
                **({'report': report} if report is not None else {}),
            },
        }

    if _cancelled():
        return _build_return('cancelled', 'Batch cancelled by user.')

    # 2. Next PR batch (up to PR_BATCH_SIZE uncached AI reviews, concurrency MAX_PR_CONCURRENCY).
    if pending_prs:
        uncached_batch: list[dict] = []
        for pr in pending_prs:
            if len(uncached_batch) >= PR_BATCH_SIZE:
                break
            if _cancelled():
                return _build_return('cancelled', 'Batch cancelled by user.')

            pr_number = int(pr['number'])
            head_sha = _extract_head_sha(pr)
            cached = get_cached_pr_review(repo_full, pr_number, head_sha) if head_sha else None
            if cached is not None:
                pr_reviews.append(cached)
                cached_pr_count += 1
                p_done = len(pr_reviews) + len(failed_prs)
                _emit(
                    _compute_progress_percent(p_done, total_prs, len(issue_summaries), total_issues, False),
                    'running',
                    f'Reused cached review for PR #{pr_number} ({p_done}/{total_prs}).',
                    p_prs=p_done,
                    t_prs=total_prs,
                    p_issues=len(issue_summaries),
                    t_issues=total_issues,
                )
                continue
            uncached_batch.append(pr)

        paused_hit = False
        if uncached_batch:
            start_done = len(pr_reviews) + len(failed_prs)
            _emit(
                _compute_progress_percent(start_done, total_prs, len(issue_summaries), total_issues, False),
                'running',
                f'Reviewing {len(uncached_batch)} PR(s) ({start_done}/{total_prs} done)...',
                p_prs=start_done,
                t_prs=total_prs,
                p_issues=len(issue_summaries),
                t_issues=total_issues,
            )

            with ThreadPoolExecutor(max_workers=MAX_PR_CONCURRENCY) as executor:
                future_to_pr = {
                    executor.submit(_review_single_pr, token, owner, repo_name, pr, chain_timeout=15.0): pr
                    for pr in uncached_batch
                }
                for future in as_completed(future_to_pr):
                    pr = future_to_pr[future]
                    pr_number = int(pr['number'])
                    if _cancelled():
                        for other in future_to_pr:
                            if not other.done():
                                other.cancel()
                        return _build_return('cancelled', 'Batch cancelled by user.')
                    try:
                        ok, entry = future.result()
                    except Exception as exc:
                        if _is_pause_exception(exc):
                            paused_hit = True
                            for other in future_to_pr:
                                if not other.done():
                                    other.cancel()
                            continue
                        logger.warning(
                            '[RepoHealthAgent] PR #%s failed in batch (%s)',
                            pr_number, type(exc).__name__,
                        )
                        failed_prs.append({
                            'number': pr_number,
                            'title': sanitize_inline_metadata(pr.get('title', ''), max_len=200),
                            'url': str(pr.get('html_url', '') or ''),
                            'author': sanitize_inline_metadata(
                                (pr.get('user') or {}).get('login', 'unknown'),
                                max_len=100,
                            ) or 'unknown',
                            'error': 'PR review failed due to an unexpected error.',
                            'code': 'PR_REVIEW_FAILED',
                        })
                        ai_calls_this_batch += 1
                        ai_calls_total += 1
                        continue

                    if ok:
                        pr_reviews.append(entry)
                        ai_calls_this_batch += 1
                        ai_calls_total += 1
                    elif entry.get('code') in _PAUSE_ERROR_CODES:
                        paused_hit = True
                        for other in future_to_pr:
                            if not other.done():
                                other.cancel()
                        continue
                    else:
                        failed_prs.append(entry)
                        ai_calls_this_batch += 1
                        ai_calls_total += 1

                    p_done = len(pr_reviews) + len(failed_prs)
                    _emit(
                        _compute_progress_percent(p_done, total_prs, len(issue_summaries), total_issues, False),
                        'running',
                        f'Reviewed PR #{pr_number} ({p_done}/{total_prs} done).',
                        p_prs=p_done,
                        t_prs=total_prs,
                        p_issues=len(issue_summaries),
                        t_issues=total_issues,
                    )

        if paused_hit:
            return _build_return(
                'paused',
                _PAUSE_MESSAGE,
                paused=True,
                pause_reason=_PAUSE_MESSAGE,
            )

        current_batch += 1
        p_prs = len(pr_reviews) + len(failed_prs)
        msg = f'Reviewed {p_prs} of {total_prs} PRs (batch {current_batch}/{total_batches}).'
        _emit(
            _compute_progress_percent(p_prs, total_prs, len(issue_summaries), total_issues, False),
            'running', msg, p_prs=p_prs, t_prs=total_prs, p_issues=len(issue_summaries), t_issues=total_issues,
        )
        return _build_return('running', msg)

    # 3. Next Issue batch (up to ISSUE_BATCH_SIZE in 1 grouped AI call).
    if pending_issues:
        if _cancelled():
            return _build_return('cancelled', 'Batch cancelled by user.')
        batch = pending_issues[:ISSUE_BATCH_SIZE]
        _emit(
            _compute_progress_percent(
                len(pr_reviews) + len(failed_prs),
                total_prs,
                len(issue_summaries),
                total_issues,
                False,
            ),
            'running',
            f'Triaging issues {len(issue_summaries) + 1}-{len(issue_summaries) + len(batch)} of {total_issues}...',
            p_prs=len(pr_reviews) + len(failed_prs),
            t_prs=total_prs,
            p_issues=len(issue_summaries),
            t_issues=total_issues,
        )
        try:
            batch_summaries = _triage_issue_batch(batch)
        except Exception as exc:
            if _is_pause_exception(exc):
                return _build_return(
                    'paused',
                    _PAUSE_MESSAGE,
                    paused=True,
                    pause_reason=_PAUSE_MESSAGE,
                )
            raise
        issue_summaries.extend(batch_summaries)
        ai_calls_this_batch += 1
        ai_calls_total += 1
        current_batch += 1
        p_issues = len(issue_summaries)
        msg = f'Triaged {p_issues} of {total_issues} issues (batch {current_batch}/{total_batches}).'
        _emit(
            _compute_progress_percent(
                len(pr_reviews) + len(failed_prs),
                total_prs,
                p_issues,
                total_issues,
                False,
            ),
            'running',
            msg,
            p_prs=len(pr_reviews) + len(failed_prs),
            t_prs=total_prs,
            p_issues=p_issues,
            t_issues=total_issues,
        )
        return _build_return('running', msg)

    # 4. Final summary batch (1 AI call).
    if _cancelled():
        return _build_return('cancelled', 'Batch cancelled by user.')

    unreviewed_pr_count = max(0, total_prs - len(pr_reviews) - len(failed_prs))
    selection_note = (
        f'Reviewed all {total_prs} open PR(s) in batches of {PR_BATCH_SIZE}.'
        if total_prs > 0
        else 'No open PRs found.'
    )
    summary_prompt = build_compact_summary_prompt(
        repo_full,
        pr_reviews,
        failed_prs,
        issue_summaries,
        max_chars=_get_max_summary_prompt_chars(),
        total_open_prs=total_prs,
        unreviewed_pr_count=unreviewed_pr_count,
        total_open_issues=total_issues,
        selection_note=selection_note,
        prs_truncated=prs_truncated,
        issues_truncated=issues_truncated,
    )
    try:
        health_result = ai_client.generate(
            summary_prompt,
            system=_SUMMARY_SYSTEM_PROMPT,
            uid=uid,
            charge_quota=False,
            chain_timeout=25.0,
        )
        ai_calls_this_batch += 1
        ai_calls_total += 1
        health_summary = health_result['content']
        summary_provider = health_result['provider']
        summary_fallback = False
        summary_error = None
        summary_error_code = None
    except Exception as exc:
        if _is_pause_exception(exc):
            return _build_return(
                'paused',
                _PAUSE_MESSAGE,
                paused=True,
                pause_reason=_PAUSE_MESSAGE,
            )
        summary_error, summary_error_code = _map_summary_error(exc)
        health_summary = build_fallback_summary(
            repo_full,
            pr_reviews,
            failed_prs,
            issue_summaries,
            reason=summary_error,
            total_open_prs=total_prs,
            unreviewed_pr_count=unreviewed_pr_count,
            total_open_issues=total_issues,
            prs_truncated=prs_truncated,
            issues_truncated=issues_truncated,
        )
        summary_provider = FALLBACK_PROVIDER_NAME
        summary_fallback = True

    record_ai_call(uid=uid)
    now = datetime.now(timezone.utc)
    report_id = f"health_{now.strftime('%Y%m%d_%H%M%S')}"
    report = {
        'id': report_id,
        'repoFullName': repo_full,
        'healthSummary': health_summary,
        'prReviews': pr_reviews,
        'failedPRs': failed_prs,
        'issueSummaries': issue_summaries,
        'openPRCount': len(pr_reviews),
        'totalOpenPRs': total_prs,
        'unreviewedPRCount': unreviewed_pr_count,
        'prsTruncated': bool(prs_truncated),
        'prSelectionMethod': 'all_open_batched',
        'prSelectionNote': selection_note,
        'failedPRCount': len(failed_prs),
        'cachedPRCount': cached_pr_count,
        'openIssueCount': total_issues,
        'totalOpenIssues': total_issues,
        'issuesTruncated': bool(issues_truncated),
        'aiProvider': summary_provider,
        'summaryFallback': summary_fallback,
        'summaryError': summary_error,
        'summaryErrorCode': summary_error_code,
        'paused': False,
        'pauseReason': None,
        'generatedAt': now.isoformat(),
    }
    db.save_health_report(repo_id, report_id, report, uid=uid)
    current_batch = max(current_batch + 1, total_batches)
    msg = (
        f'Complete! Reviewed {len(pr_reviews)}/{total_prs} PRs '
        f'and triaged {len(issue_summaries)}/{total_issues} issues.'
    )
    _emit(
        100, 'completed', msg,
        p_prs=len(pr_reviews) + len(failed_prs), t_prs=total_prs,
        p_issues=len(issue_summaries), t_issues=total_issues,
    )
    return _build_return('completed', msg, report=report, summary_done=True)
