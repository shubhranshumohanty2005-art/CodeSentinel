# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
PR Security Scan service — fetches PR metadata & diff, runs deterministic secret/pattern/dep
scanners, optionally summarizes sanitized findings via AI, caches per-user by head_sha,
enforces daily scan caps, saves reports to Firestore, and posts markdown reports to GitHub.
"""
from datetime import datetime, timedelta, timezone
import logging
import os
import threading
from django.conf import settings
from apps.ai.ai_client import generate_json
from apps.ai.guardrails import normalize_security_scan_ai_summary
from apps.ai.prompts.templates import security_scan_summary_prompt
from apps.core import firestore_client as db
from apps.core.redis_client import cache_get_json, cache_set_json, get_redis
from apps.core.scan_utils import DailyScanRateLimitError, sanitize_report_secrets
from apps.core.validation import InputValidationError, validate_repo_id
from apps.github_integration import github_client as gh
from apps.github_integration.url_safety import (
    sanitize_cache_segment,
    validate_github_owner_or_repo,
    validate_safe_uid,
)

logger = logging.getLogger(__name__)

SECURITY_SCAN_CACHE_TTL = 3600  # 1 hour
MAX_DIFF_CHARS = 1_000_000
_DAILY_CAP_TTL_SECONDS = 48 * 3600

_AI_UNAVAILABLE_MESSAGE = (
    'AI summary is temporarily unavailable (rate limit or quota reached). '
    'Rule-based scan results are shown below.'
)
_NO_WRITE_ACCESS_MESSAGE = 'You do not have write access to post comments on this repository.'

_SECRET_SAFE_KEYS = frozenset({
    'id', 'ruleId', 'label', 'title', 'category', 'file', 'line', 'column',
    'severity', 'maskedPreview', 'maskedValue', 'snippet', 'remediation',
    'recommendation', 'cwe', 'confidence', 'entropy', 'description', 'message',
})
_PATTERN_SAFE_KEYS = frozenset({
    'id', 'ruleId', 'label', 'title', 'category', 'file', 'line', 'column',
    'severity', 'redactedSnippet', 'snippet', 'remediation', 'recommendation',
    'cwe', 'owasp', 'confidence', 'description', 'message',
})
_DEPENDENCY_SAFE_KEYS = frozenset({
    'id', 'category', 'package', 'version', 'ecosystem', 'file', 'line',
    'severity', 'summary', 'aliases', 'vulnerabilities', 'advisories',
    'fixedVersion', 'cve', 'recommendation', 'remediation',
})

_daily_lock = threading.Lock()
_local_daily_counts: dict[str, int] = {}


class SecurityScanRateLimitError(DailyScanRateLimitError):
    """Raised when a user exceeds their daily security scan quota."""

    def __init__(self, limit: int, retry_after: int):
        super().__init__(
            limit,
            retry_after,
            code='SECURITY_SCAN_DAILY_LIMIT_EXCEEDED',
            label='security scan',
        )


def scan_pr_diff(diff_text: str, **kwargs) -> dict:
    """Delegate to scanner.scan_pr_diff (resolved dynamically for clean testability)."""
    from apps.security_scan.scanner import scan_pr_diff as _scanner_fn
    return _scanner_fn(diff_text, **kwargs)


def reset_local_daily_counts() -> None:
    """Clear the in-memory daily scan counter map (intended for tests)."""
    with _daily_lock:
        _local_daily_counts.clear()


def _get_daily_limit() -> int:
    override = getattr(settings, 'SECURITY_SCAN_DAILY_LIMIT', None)
    if override is not None:
        return int(override)
    return int(os.getenv('SECURITY_SCAN_DAILY_LIMIT', '20'))


def _seconds_until_utc_midnight() -> int:
    now = datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def consume_daily_scan_quota(uid: str) -> None:
    """
    Enforce per-user daily scan limit via Redis pipeline (`incr` + `expire` 48h),
    with a thread-safe in-memory fallback and fail-open behavior on Redis errors.
    """
    limit = _get_daily_limit()
    if limit <= 0:
        return

    safe_uid = validate_safe_uid(uid)
    day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    key = f'sec_scan:daily:{safe_uid}:{day}'
    retry_after = _seconds_until_utc_midnight()

    r = get_redis()
    if r is not None:
        try:
            pipe = r.pipeline()
            pipe.incr(key)
            pipe.expire(key, _DAILY_CAP_TTL_SECONDS)
            results = pipe.execute()
            count = int(results[0])
            if count > limit:
                raise SecurityScanRateLimitError(limit=limit, retry_after=retry_after)
            return
        except SecurityScanRateLimitError:
            raise
        except Exception as exc:
            logger.warning(f"Redis error enforcing security scan daily cap (failing open): {exc}")
            return

    with _daily_lock:
        count = _local_daily_counts.get(key, 0) + 1
        _local_daily_counts[key] = count
    if count > limit:
        raise SecurityScanRateLimitError(limit=limit, retry_after=retry_after)


def _report_progress(repo_id, job_id, progress_cb, status, percent, message, uid=None):
    if job_id:
        db.update_job_status(repo_id, job_id, status, percent, message, uid=uid)
    if progress_cb:
        progress_cb(percent, status, message)


def _filter_allowed_keys(items, allowed_keys):
    cleaned = []
    for item in items or []:
        if isinstance(item, dict):
            cleaned.append({k: v for k, v in item.items() if k in allowed_keys})
    return cleaned


def _sanitize_findings_for_ai(scan_result: dict) -> dict:
    """Build the strictly sanitized findings payload passed to AI summarization."""
    deps_out = []
    for d in (scan_result.get('dependencies') or []):
        if not isinstance(d, dict):
            continue
        vulns = d.get('vulnerabilities')
        if vulns is None and d.get('id'):
            vulns = [{
                'id': d.get('id', ''),
                'severity': d.get('severity', ''),
                'summary': d.get('summary', ''),
                'fixedVersion': d.get('fixedVersion'),
            }]
        deps_out.append({
            'package': d.get('package', ''),
            'version': d.get('version', ''),
            'vulnerabilities': vulns if vulns is not None else [],
        })

    return {
        'secrets': [
            {
                'label': s.get('label') or s.get('title', ''),
                'file': s.get('file', ''),
                'line': s.get('line', 0),
                'severity': s.get('severity', ''),
                'maskedPreview': s.get('maskedPreview') or s.get('maskedValue', ''),
            }
            for s in (scan_result.get('secrets') or [])
            if isinstance(s, dict)
        ],
        'patterns': [
            {
                'label': p.get('label') or p.get('title', ''),
                'file': p.get('file', ''),
                'line': p.get('line', 0),
                'severity': p.get('severity', ''),
                'redactedSnippet': p.get('redactedSnippet') or p.get('snippet', ''),
            }
            for p in (scan_result.get('patterns') or [])
            if isinstance(p, dict)
        ],
        'dependencies': deps_out,
    }


def _generate_ai_summary(owner: str, repo: str, pr_number: int, pr_title: str, scan_result: dict) -> dict:
    """Invoke AI fallback chain on sanitized findings, degrading gracefully on any error."""
    sanitized = _sanitize_findings_for_ai(scan_result)
    system, user_prompt = security_scan_summary_prompt(
        f'{owner}/{repo}',
        pr_number,
        pr_title,
        sanitized,
    )
    try:
        result = generate_json(user_prompt, system=system)
        normalized_summary = normalize_security_scan_ai_summary(result.get('data'))
        return {
            'aiSummary': sanitize_report_secrets(normalized_summary),
            'aiStatus': 'completed',
            'aiMessage': None,
            'aiProvider': result.get('provider') or 'unknown',
        }
    except Exception as exc:
        logger.warning(
            f"Security scan AI summary unavailable for {owner}/{repo}#{pr_number}: "
            f"{type(exc).__name__}: {exc}"
        )
        return {
            'aiSummary': None,
            'aiStatus': 'unavailable',
            'aiMessage': _AI_UNAVAILABLE_MESSAGE,
            'aiProvider': 'none',
        }


def scan_pr(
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
    skip_dependency_check: bool = False,
    **_ignored,
) -> dict:
    """
    Run PR security scan with per-user Redis caching by (uid, repo, pr_number, head_sha, ai),
    daily quota enforcement on cache misses, deterministic scanning, optional AI summary,
    and uid-scoped Firestore persistence.
    """
    safe_uid = validate_safe_uid(uid)
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    clean_repo_id = validate_repo_id(repo_id)

    _report_progress(clean_repo_id, job_id, progress_cb, 'fetching_pr', 10, 'Fetching PR metadata...', uid=safe_uid)
    pr_info = gh.get_pull_request(token, clean_owner, clean_repo, pr_number)
    raw_head_sha = (pr_info.get('head') or {}).get('sha') or 'unknown'
    head_sha = sanitize_cache_segment(raw_head_sha, max_len=64)

    ai_flag = 1 if include_ai else 0
    cache_key = f'ai_cache:security_scan:{safe_uid}:{clean_owner}/{clean_repo}:{pr_number}:{head_sha}:ai={ai_flag}'
    cached_report = cache_get_json(cache_key)
    if cached_report is not None:
        logger.info(f"Security scan cache hit: {cache_key}")
        _report_progress(
            clean_repo_id, job_id, progress_cb, 'done', 100, 'Security scan loaded from cache!', uid=safe_uid
        )
        if job_id:
            db.clear_job_status(clean_repo_id, job_id, uid=safe_uid)
        return cached_report

    # Cache misses count toward the daily per-user security scan cap.
    consume_daily_scan_quota(safe_uid)

    _report_progress(clean_repo_id, job_id, progress_cb, 'fetching_diff', 25, 'Fetching PR diff...', uid=safe_uid)
    try:
        diff_text = gh.get_pr_diff(token, clean_owner, clean_repo, pr_number) or ''
    except Exception as exc:
        logger.error(f"Failed to fetch PR diff for {clean_owner}/{clean_repo}#{pr_number}: {exc}")
        _report_progress(clean_repo_id, job_id, progress_cb, 'error', 0, f'Failed to fetch diff: {exc}', uid=safe_uid)
        raise

    diff_capped = len(diff_text) > MAX_DIFF_CHARS
    if diff_capped:
        diff_text = diff_text[:MAX_DIFF_CHARS]

    _report_progress(
        clean_repo_id, job_id, progress_cb, 'scanning', 45,
        'Scanning diff for secrets, security patterns, and dependencies...',
        uid=safe_uid,
    )
    scan_result = scan_pr_diff(
        diff_text,
        time_budget_sec=2.0,
        max_findings_per_file=25,
        max_findings_total=100,
        skip_dependency_check=skip_dependency_check,
    )

    safe_secrets = _filter_allowed_keys(scan_result.get('secrets'), _SECRET_SAFE_KEYS)
    safe_patterns = _filter_allowed_keys(scan_result.get('patterns'), _PATTERN_SAFE_KEYS)
    safe_dependencies = _filter_allowed_keys(scan_result.get('dependencies'), _DEPENDENCY_SAFE_KEYS)

    pr_title = pr_info.get('title', '')
    if include_ai:
        _report_progress(
            clean_repo_id, job_id, progress_cb, 'calling_ai', 70, 'Generating AI security summary...', uid=safe_uid
        )
        ai_meta = _generate_ai_summary(clean_owner, clean_repo, pr_number, pr_title, scan_result)
    else:
        ai_meta = {
            'aiSummary': None,
            'aiStatus': 'skipped',
            'aiMessage': None,
            'aiProvider': 'none',
        }

    consent = consent_meta or {}
    truncated = bool(scan_result.get('truncated', False) or diff_capped)
    report = sanitize_report_secrets({
        'repo': f'{clean_owner}/{clean_repo}',
        'repoId': clean_repo_id,
        'prNumber': pr_number,
        'prTitle': pr_title,
        'prUrl': pr_info.get('html_url', ''),
        'headSha': head_sha,
        'riskScore': scan_result.get('riskScore', 0),
        'verdict': scan_result.get('verdict', 'pass'),
        'secretsCount': scan_result.get('secretsCount', len(safe_secrets)),
        'patternsCount': scan_result.get('patternsCount', len(safe_patterns)),
        'dependenciesCount': scan_result.get('dependenciesCount', len(safe_dependencies)),
        'filesScanned': scan_result.get('filesScanned', 0),
        'filesSkipped': scan_result.get('filesSkipped', 0),
        'scanTimeMs': scan_result.get('scanTimeMs', 0),
        'truncated': truncated,
        'partial': truncated,
        'partialMessage': (
            'Scan output truncated to stay within free-tier time and finding limits.'
            if truncated
            else None
        ),
        'dependencyStatus': scan_result.get('dependencyStatus', 'skipped'),
        'dependencyMessage': scan_result.get('dependencyMessage', ''),
        'secrets': safe_secrets,
        'patterns': safe_patterns,
        'dependencies': safe_dependencies,
        'markdownReport': scan_result.get('markdownReport', ''),
        'includeAi': include_ai,
        'aiSummary': ai_meta['aiSummary'],
        'aiStatus': ai_meta['aiStatus'],
        'aiMessage': ai_meta['aiMessage'],
        'aiProvider': ai_meta['aiProvider'],
        'aiConsentAt': consent.get('consented_at', '') if include_ai else '',
        'aiConsentVersion': consent.get('version', '') if include_ai else '',
    })

    _report_progress(clean_repo_id, job_id, progress_cb, 'saving', 90, 'Saving security scan report...', uid=safe_uid)
    db.save_security_scan(clean_repo_id, pr_number, report, uid=safe_uid)

    if ai_meta['aiStatus'] != 'unavailable':
        cache_set_json(cache_key, report, SECURITY_SCAN_CACHE_TTL)

    _report_progress(clean_repo_id, job_id, progress_cb, 'done', 100, 'Security scan complete!', uid=safe_uid)
    if job_id:
        db.clear_job_status(clean_repo_id, job_id, uid=safe_uid)

    return report


def post_scan_to_github(token: str, owner: str, repo: str, pr_number: int, report: dict) -> bool:
    """Verify repository write access and post the masked markdownReport to the GitHub PR."""
    body = (report or {}).get('markdownReport') or ''
    if not body:
        raise InputValidationError('Security scan report does not contain a markdownReport to post.')

    try:
        repo_info = gh.get_repo(token, owner, repo)
    except gh.GitHubPermissionError as exc:
        raise gh.GitHubPermissionError(_NO_WRITE_ACCESS_MESSAGE, status_code=403) from exc

    if isinstance(repo_info, dict) and isinstance(repo_info.get('permissions'), dict):
        perms = repo_info['permissions']
        has_write = bool(perms.get('push') or perms.get('admin') or perms.get('maintain'))
        if not has_write:
            raise gh.GitHubPermissionError(_NO_WRITE_ACCESS_MESSAGE, status_code=403)

    try:
        gh.post_pr_review(token, owner, repo, pr_number, body, event='COMMENT')
        return True
    except gh.GitHubPermissionError as exc:
        raise gh.GitHubPermissionError(_NO_WRITE_ACCESS_MESSAGE, status_code=403) from exc
    except Exception as exc:
        logger.error(f"Failed to post security scan report to GitHub for {owner}/{repo}#{pr_number}: {exc}")
        raise
