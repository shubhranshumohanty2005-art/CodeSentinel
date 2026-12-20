# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
PR Breaking Change Detector service — fetches PR metadata, diff, and repo context,
runs deterministic breaking-change analysis, optionally generates migration notes via AI,
caches per-user by head_sha, enforces daily scan caps, and persists reports to Firestore.
"""
import logging
import threading
from apps.ai.ai_client import generate_json
from apps.ai.guardrails import normalize_breaking_change_ai_summary
from apps.ai.prompts.templates import breaking_change_summary_prompt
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

BREAKING_CHANGE_CACHE_TTL = 3600  # 1 hour
MAX_DIFF_CHARS = 1_000_000
MAX_CALLER_FILE_CHARS = 250_000

_AI_UNAVAILABLE_MESSAGE = (
    'AI summary is temporarily unavailable (rate limit or quota reached). '
    'Rule-based breaking change results are shown below.'
)

_daily_lock = threading.Lock()
_local_daily_counts: dict[str, int] = {}

BreakingChangeRateLimitError = DailyScanRateLimitError


def reset_local_daily_counts() -> None:
    """Clear the in-memory daily breaking change counter map (intended for tests)."""
    with _daily_lock:
        _local_daily_counts.clear()


def consume_daily_breaking_change_quota(uid: str) -> None:
    """Enforce per-user daily breaking change scan cap (default 20/day)."""
    safe_uid = validate_safe_uid(uid)
    consume_daily_quota(
        safe_uid,
        redis_prefix='breaking_change',
        setting_name='BREAKING_CHANGE_DAILY_LIMIT',
        default_limit=20,
        error_code='BREAKING_CHANGE_DAILY_LIMIT_EXCEEDED',
        label='breaking change scan',
        local_counts=_local_daily_counts,
        local_lock=_daily_lock,
        get_redis_fn=get_redis,
    )


def analyze_pr_breaking_changes(diff_text: str, **kwargs) -> dict:
    """Delegate to analyzer.analyze_pr_breaking_changes (resolved dynamically for clean testability)."""
    from apps.breaking_change.analyzer import analyze_pr_breaking_changes as _analyzer_fn
    return call_pr_analyzer(
        _analyzer_fn,
        diff_text,
        kwargs.get('tree_entries') or kwargs.get('repo_tree') or [],
        kwargs.get('fetch_file_fn'),
    )


def _sanitize_breaking_changes_for_ai(analysis: dict) -> dict:
    """Extract ONLY redacted breaking-change findings and summary metadata for AI."""
    if not isinstance(analysis, dict):
        return {'summary': {}, 'findings': []}

    summary = {}
    summary_raw = analysis.get('summary') if isinstance(analysis.get('summary'), dict) else {}
    for key in (
        'breakingCount', 'riskyCount', 'warningCount', 'infoCount', 'riskScore',
        'recommendedBump', 'suggestedBump', 'semverBump', 'verdict',
        'filesScanned', 'filesAnalyzed',
    ):
        if key in analysis and not isinstance(analysis[key], (list, dict)):
            summary[key] = analysis[key]
        elif key in summary_raw and not isinstance(summary_raw[key], (list, dict)):
            summary[key] = summary_raw[key]

    raw_findings = (
        analysis.get('breakingChanges')
        or analysis.get('findings')
        or analysis.get('changes')
        or []
    )
    sanitized_findings = []
    for item in raw_findings[:20]:
        if not isinstance(item, dict):
            continue
        before = item.get('beforeSnippet') or item.get('before') or ''
        after = item.get('afterSnippet') or item.get('after') or ''
        sanitized_findings.append({
            'ruleId': str(item.get('ruleId', '')),
            'category': str(item.get('category') or item.get('kind') or ''),
            'severity': str(item.get('severity', '')),
            'title': redact_line_secrets(str(item.get('title', ''))[:200]),
            'symbol': redact_line_secrets(str(item.get('symbol') or item.get('name') or '')),
            'file': str(item.get('file', '')),
            'line': item.get('line', 0),
            'affected': redact_line_secrets(str(item.get('affected', ''))[:200]),
            'migrationNote': redact_line_secrets(
                str(item.get('migrationNote') or item.get('message') or item.get('description') or '')[:300]
            ),
            'stillReferenced': bool(item.get('stillReferenced', False)),
            'beforeSnippet': redact_line_secrets(str(before)[:400]),
            'afterSnippet': redact_line_secrets(str(after)[:400]),
        })

    return sanitize_report_secrets({
        'summary': summary,
        'findings': sanitized_findings,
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
    Run PR breaking change detection with per-user Redis caching by
    (uid, repo, pr_number, head_sha, ai), daily quota on cache misses,
    optional AI migration notes, and uid-scoped Firestore persistence.
    """
    safe_uid = validate_safe_uid(uid)
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    clean_repo_id = validate_repo_id(repo_id)

    report_job_progress(clean_repo_id, job_id, progress_cb, 'fetching_pr', 10, 'Fetching PR metadata...', uid=safe_uid)
    pr_info = gh.get_pull_request(token, clean_owner, clean_repo, pr_number)
    head_sha = sanitize_cache_segment((pr_info.get('head') or {}).get('sha') or 'unknown', max_len=64)
    base_sha = sanitize_cache_segment((pr_info.get('base') or {}).get('sha') or head_sha, max_len=64)

    ai_flag = 1 if include_ai else 0
    cache_key = (
        f'ai_cache:breaking_change:{safe_uid}:{clean_owner}/{clean_repo}:{pr_number}:{head_sha}:ai={ai_flag}'
    )
    cached_report = cache_get_json(cache_key)
    if cached_report is not None:
        logger.info(f"Breaking change cache hit: {cache_key}")
        report_job_progress(
            clean_repo_id, job_id, progress_cb, 'done', 100, 'Breaking change analysis loaded from cache!',
            uid=safe_uid,
        )
        if job_id:
            db.clear_job_status(clean_repo_id, job_id, uid=safe_uid)
        return cached_report

    consume_daily_breaking_change_quota(safe_uid)

    report_job_progress(clean_repo_id, job_id, progress_cb, 'fetching_diff', 25, 'Fetching PR diff...', uid=safe_uid)
    diff_text, diff_capped = fetch_pr_diff_capped(gh, token, clean_owner, clean_repo, pr_number, MAX_DIFF_CHARS)

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'fetching_tree', 35,
        'Inspecting repository structure...',
        uid=safe_uid,
    )
    tree_entries = fetch_pr_tree_fail_open(gh, token, clean_owner, clean_repo, pr_info, head_sha)

    def _fetch_file(path: str, ref: str | None = None) -> str:
        target_ref = base_sha if ref == 'base' else (ref or head_sha)
        try:
            data = gh.get_file_content(token, clean_owner, clean_repo, path, ref=target_ref)
            content = (data or {}).get('decoded_content') or ''
            return content[:MAX_CALLER_FILE_CHARS] if len(content) > MAX_CALLER_FILE_CHARS else content
        except (gh.GitHubTokenExpiredError, gh.GitHubRateLimitError):
            raise
        except Exception as exc:
            logger.warning(
                f"Failed to fetch file {path} for {clean_owner}/{clean_repo}#{pr_number}: {type(exc).__name__}"
            )
            return ''

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'analyzing', 50,
        'Scanning PR for API, schema, and contract breaking changes...',
        uid=safe_uid,
    )
    analysis = analyze_pr_breaking_changes(diff_text, tree_entries=tree_entries, fetch_file_fn=_fetch_file)
    if not isinstance(analysis, dict):
        analysis = {}

    pr_title = pr_info.get('title', '')
    if include_ai:
        report_job_progress(
            clean_repo_id, job_id, progress_cb, 'calling_ai', 75,
            'Generating AI migration notes and semver guidance...',
            uid=safe_uid,
        )
        sanitized = _sanitize_breaking_changes_for_ai(analysis)
        system, user_prompt = breaking_change_summary_prompt(
            f'{clean_owner}/{clean_repo}', pr_number, pr_title, sanitized
        )
        ai_meta = run_optional_ai_summary(
            True,
            system=system,
            user_prompt=user_prompt,
            context_label=f'Breaking change ({clean_owner}/{clean_repo}#{pr_number})',
            unavailable_message=_AI_UNAVAILABLE_MESSAGE,
            generate_json_fn=generate_json,
            normalizer=normalize_breaking_change_ai_summary,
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
            'Breaking change scan truncated to stay within free-tier time and file limits.'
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
        clean_repo_id, job_id, progress_cb, 'saving', 90, 'Saving breaking change report...', uid=safe_uid
    )
    db.save_breaking_change_report(clean_repo_id, pr_number, report, uid=safe_uid)

    if ai_meta['aiStatus'] != 'unavailable':
        cache_set_json(cache_key, report, BREAKING_CHANGE_CACHE_TTL)

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'done', 100, 'Breaking change analysis complete!', uid=safe_uid
    )
    if job_id:
        db.clear_job_status(clean_repo_id, job_id, uid=safe_uid)

    return report
