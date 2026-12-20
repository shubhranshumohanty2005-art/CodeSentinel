# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
PR Test Coverage Gap service — fetches PR metadata, diff, and repo tree, runs deterministic
coverage gap analysis, optionally generates test outlines via AI, caches per-user by head_sha,
enforces daily scan caps, and persists reports to Firestore.
"""
import logging
import threading
from apps.ai.ai_client import generate_json
from apps.ai.guardrails import normalize_coverage_gap_ai_summary
from apps.ai.prompts.templates import coverage_gap_summary_prompt
from apps.core import firestore_client as db
from apps.core.redis_client import cache_get_json, cache_set_json, get_redis
from apps.core.scan_utils import (
    DailyScanRateLimitError,
    call_pr_analyzer,
    consume_daily_quota,
    fetch_pr_diff_capped,
    fetch_pr_tree_fail_open,
    report_job_progress,
    run_optional_ai_summary,
    sanitize_report_secrets,
)
from apps.core.validation import validate_repo_id
from apps.github_integration import github_client as gh
from apps.github_integration.url_safety import (
    sanitize_cache_segment,
    validate_github_owner_or_repo,
    validate_safe_uid,
)
from apps.security_scan.masking import redact_line_secrets

logger = logging.getLogger(__name__)

COVERAGE_GAP_CACHE_TTL = 3600  # 1 hour
MAX_DIFF_CHARS = 1_000_000
MAX_TEST_FILE_CHARS = 500_000

_AI_UNAVAILABLE_MESSAGE = (
    'AI summary is temporarily unavailable (rate limit or quota reached). '
    'Rule-based coverage gap results are shown below.'
)

_daily_lock = threading.Lock()
_local_daily_counts: dict[str, int] = {}

CoverageGapRateLimitError = DailyScanRateLimitError


def reset_local_daily_counts() -> None:
    """Clear the in-memory daily coverage gap counter map (intended for tests)."""
    with _daily_lock:
        _local_daily_counts.clear()


def consume_daily_coverage_gap_quota(uid: str) -> None:
    """Enforce per-user daily coverage gap scan cap (default 20/day)."""
    safe_uid = validate_safe_uid(uid)
    consume_daily_quota(
        safe_uid,
        redis_prefix='coverage_gap',
        setting_name='COVERAGE_GAP_DAILY_LIMIT',
        default_limit=20,
        error_code='COVERAGE_GAP_DAILY_LIMIT_EXCEEDED',
        label='coverage gap scan',
        local_counts=_local_daily_counts,
        local_lock=_daily_lock,
        get_redis_fn=get_redis,
    )


def analyze_pr_coverage_gaps(diff_text: str, **kwargs) -> dict:
    """Delegate to analyzer.analyze_pr_coverage_gaps (resolved dynamically for clean testability)."""
    from apps.coverage_gap.analyzer import analyze_pr_coverage_gaps as _analyzer_fn
    return call_pr_analyzer(
        _analyzer_fn,
        diff_text,
        kwargs.get('tree_entries') or kwargs.get('repo_tree') or [],
        kwargs.get('fetch_file_fn'),
    )


def _sanitize_coverage_gaps_for_ai(analysis: dict) -> dict:
    """Extract ONLY redacted snippets & metadata of the top 5 uncovered functions for AI."""
    if not isinstance(analysis, dict):
        return {'summary': {}, 'uncoveredFunctions': []}

    summary = {}
    summary_raw = analysis.get('summary') if isinstance(analysis.get('summary'), dict) else {}
    for key in (
        'gapScore', 'coverageVerdict', 'coveragePercent', 'coverageScore',
        'changedFunctionsCount', 'totalFunctions', 'coveredCount',
        'possiblyCoveredCount', 'uncoveredCount', 'testedCount',
        'filesScanned', 'filesAnalyzed', 'verdict',
    ):
        if key in analysis and not isinstance(analysis[key], (list, dict)):
            summary[key] = analysis[key]
        elif key in summary_raw and not isinstance(summary_raw[key], (list, dict)):
            summary[key] = summary_raw[key]

    raw_items = (
        analysis.get('uncoveredFunctions')
        or analysis.get('gaps')
        or analysis.get('findings')
        or analysis.get('uncovered')
        or analysis.get('items')
        or []
    )
    top_uncovered = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        if item.get('tested') is True or item.get('covered') is True:
            continue
        snippet = item.get('redactedSnippet') or item.get('snippet') or item.get('code') or ''
        hints = item.get('hints')
        safe_hints = [redact_line_secrets(str(h)) for h in hints[:5]] if isinstance(hints, list) else []
        top_uncovered.append({
            'file': str(item.get('file', '')),
            'function': str(
                item.get('qualifiedName') or item.get('function') or item.get('name') or item.get('symbol') or ''
            ),
            'line': item.get('line') or item.get('startLine') or 0,
            'language': str(item.get('language', '')),
            'riskHint': str(item.get('riskHint') or item.get('risk') or item.get('severity') or ''),
            'hints': safe_hints,
            'reason': redact_line_secrets(str(item.get('reason') or item.get('message') or '')[:200]),
            'snippet': redact_line_secrets(str(snippet)[:800]),
        })
        if len(top_uncovered) >= 5:
            break

    return sanitize_report_secrets({
        'summary': summary,
        'uncoveredFunctions': top_uncovered,
    })


def analyze_pr(
    token: str,
    owner: str,
    repo: str,
    pr_number: int,
    repo_id: str,
    job_id: str | None = None,
    progress_cb=None,
    uid: str = 'anonymous',
    include_ai: bool = True,
    consent_meta: dict | None = None,
    **_ignored,
) -> dict:
    """
    Run PR test coverage gap analysis with per-user Redis caching by
    (uid, repo, pr_number, head_sha, ai), daily quota on cache misses,
    optional AI test suggestions, and uid-scoped Firestore persistence.
    """
    safe_uid = validate_safe_uid(uid)
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    clean_repo_id = validate_repo_id(repo_id)

    report_job_progress(clean_repo_id, job_id, progress_cb, 'fetching_pr', 10, 'Fetching PR metadata...', uid=safe_uid)
    pr_info = gh.get_pull_request(token, clean_owner, clean_repo, pr_number)
    head_sha = sanitize_cache_segment((pr_info.get('head') or {}).get('sha') or 'unknown', max_len=64)

    ai_flag = 1 if include_ai else 0
    cache_key = (
        f'ai_cache:coverage_gap:{safe_uid}:{clean_owner}/{clean_repo}:{pr_number}:{head_sha}:ai={ai_flag}'
    )
    cached_report = cache_get_json(cache_key)
    if cached_report is not None:
        logger.info(f"Coverage gap cache hit: {cache_key}")
        report_job_progress(
            clean_repo_id, job_id, progress_cb, 'done', 100, 'Coverage gap analysis loaded from cache!', uid=safe_uid
        )
        if job_id:
            db.clear_job_status(clean_repo_id, job_id, uid=safe_uid)
        return cached_report

    consume_daily_coverage_gap_quota(safe_uid)

    report_job_progress(clean_repo_id, job_id, progress_cb, 'fetching_diff', 25, 'Fetching PR diff...', uid=safe_uid)
    diff_text, diff_capped = fetch_pr_diff_capped(gh, token, clean_owner, clean_repo, pr_number, MAX_DIFF_CHARS)

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'fetching_tree', 35, 'Inspecting test files in repo...', uid=safe_uid
    )
    tree_entries = fetch_pr_tree_fail_open(gh, token, clean_owner, clean_repo, pr_info, head_sha)

    def _fetch_file(path: str) -> str:
        try:
            data = gh.get_file_content(token, clean_owner, clean_repo, path, ref=head_sha)
            content = (data or {}).get('decoded_content') or ''
            return content[:MAX_TEST_FILE_CHARS] if len(content) > MAX_TEST_FILE_CHARS else content
        except (gh.GitHubTokenExpiredError, gh.GitHubRateLimitError):
            raise
        except Exception as exc:
            logger.warning(
                f"Failed to fetch file {path} for {clean_owner}/{clean_repo}#{pr_number}: {type(exc).__name__}"
            )
            return ''

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'analyzing', 50,
        'Detecting changed functions missing test coverage...',
        uid=safe_uid,
    )
    analysis = analyze_pr_coverage_gaps(diff_text, tree_entries=tree_entries, fetch_file_fn=_fetch_file)
    if not isinstance(analysis, dict):
        analysis = {}

    pr_title = pr_info.get('title', '')
    if include_ai:
        report_job_progress(
            clean_repo_id, job_id, progress_cb, 'calling_ai', 75,
            'Generating AI test outlines for uncovered functions...',
            uid=safe_uid,
        )
        sanitized = _sanitize_coverage_gaps_for_ai(analysis)
        system, user_prompt = coverage_gap_summary_prompt(f'{clean_owner}/{clean_repo}', pr_number, pr_title, sanitized)
        ai_meta = run_optional_ai_summary(
            True,
            system=system,
            user_prompt=user_prompt,
            context_label=f'Coverage gap ({clean_owner}/{clean_repo}#{pr_number})',
            unavailable_message=_AI_UNAVAILABLE_MESSAGE,
            generate_json_fn=generate_json,
            normalizer=normalize_coverage_gap_ai_summary,
        )
    else:
        ai_meta = {
            'aiSummary': None,
            'aiStatus': 'skipped',
            'aiMessage': None,
            'aiProvider': 'none',
        }

    is_partial = bool(analysis.get('truncated', False) or diff_capped)
    consent = consent_meta or {}
    report = sanitize_report_secrets({
        **analysis,
        'repo': f'{clean_owner}/{clean_repo}',
        'repoId': clean_repo_id,
        'prNumber': pr_number,
        'prTitle': pr_title,
        'prUrl': pr_info.get('html_url', ''),
        'headSha': head_sha,
        'truncated': is_partial,
        'partial': is_partial,
        'partialMessage': (
            'Coverage gap scan truncated to stay within free-tier time and file limits.'
            if is_partial
            else None
        ),
        'includeAi': include_ai,
        'aiSummary': ai_meta['aiSummary'],
        'aiStatus': ai_meta['aiStatus'],
        'aiMessage': ai_meta['aiMessage'],
        'aiProvider': ai_meta['aiProvider'],
        'aiConsentAt': consent.get('consented_at', '') if include_ai else '',
        'aiConsentVersion': consent.get('version', '') if include_ai else '',
    })

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'saving', 90, 'Saving coverage gap report...', uid=safe_uid
    )
    db.save_coverage_gap_report(clean_repo_id, pr_number, report, uid=safe_uid)

    if ai_meta['aiStatus'] != 'unavailable':
        cache_set_json(cache_key, report, COVERAGE_GAP_CACHE_TTL)

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'done', 100, 'Coverage gap analysis complete!', uid=safe_uid
    )
    if job_id:
        db.clear_job_status(clean_repo_id, job_id, uid=safe_uid)

    return report
