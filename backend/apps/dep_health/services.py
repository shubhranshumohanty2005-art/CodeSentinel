# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Dependency Health service — fetches repository manifest files, runs deterministic
outdated/vulnerability/license analysis, optionally summarizes via AI, caches per-user
by (uid, repo, branch, head_sha, ai), enforces daily caps, and persists to Firestore.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
import logging
import threading
from apps.ai.ai_client import generate_json
from apps.ai.guardrails import normalize_dep_health_ai_summary
from apps.ai.prompts.templates import dep_health_summary_prompt
from apps.core import firestore_client as db
from apps.core.logging_utils import hash_uid
from apps.core.redis_client import cache_get_json, cache_set_json, get_redis
from apps.core.scan_utils import (
    DailyScanRateLimitError,
    consume_daily_quota,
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

DEP_HEALTH_CACHE_TTL = 3600  # 1 hour
MAX_MANIFESTS = 30
MANIFEST_FETCH_WORKERS = 4
MANIFEST_FETCH_TIMEOUT_SEC = 4.0

_AI_UNAVAILABLE_MESSAGE = (
    'AI summary is temporarily unavailable (rate limit or quota reached). '
    'Rule-based dependency health results are shown below.'
)

_daily_lock = threading.Lock()
_local_daily_counts: dict[str, int] = {}

DepHealthRateLimitError = DailyScanRateLimitError


def reset_local_daily_counts() -> None:
    """Clear the in-memory daily dependency health scan counter map (intended for tests)."""
    with _daily_lock:
        _local_daily_counts.clear()


def consume_daily_dep_health_quota(uid: str) -> None:
    """Enforce per-user daily dependency health scan cap (default 10/day)."""
    safe_uid = validate_safe_uid(uid)
    consume_daily_quota(
        safe_uid,
        redis_prefix='dep_health',
        setting_name='DEP_HEALTH_DAILY_LIMIT',
        default_limit=10,
        error_code='DEP_HEALTH_DAILY_LIMIT_EXCEEDED',
        label='dependency health scan',
        local_counts=_local_daily_counts,
        local_lock=_daily_lock,
        get_redis_fn=get_redis,
    )


def select_manifest_paths(tree_entries: list, max_manifests: int = MAX_MANIFESTS) -> tuple[list[str], bool]:
    """Delegate to analyzer.select_manifest_paths (resolved dynamically for clean testability)."""
    from apps.dep_health.analyzer import select_manifest_paths as _select_fn
    result = _select_fn(tree_entries, max_manifests=max_manifests)
    if isinstance(result, tuple) and len(result) == 2:
        return list(result[0] or []), bool(result[1])
    paths = list(result or [])
    return paths[:max_manifests], len(paths) > max_manifests


def analyze_repo_dependencies(
    manifests: dict[str, str],
    *,
    manifests_capped: bool = False,
    progress_cb=None,
) -> dict:
    """Delegate to analyzer.analyze_repo_dependencies (resolved dynamically for clean testability)."""
    import inspect
    from apps.dep_health.analyzer import analyze_repo_dependencies as _analyze_fn
    try:
        params = inspect.signature(_analyze_fn).parameters
    except (TypeError, ValueError):
        return _analyze_fn(manifests, manifests_capped=manifests_capped)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs = {}
    if 'manifests_capped' in params or has_var_kw:
        kwargs['manifests_capped'] = manifests_capped
    if ('progress_cb' in params or has_var_kw) and progress_cb is not None:
        kwargs['progress_cb'] = progress_cb
    return _analyze_fn(manifests, **kwargs)


def _fetch_manifests(
    token: str,
    owner: str,
    repo: str,
    branch: str,
    manifest_paths: list[str],
) -> dict[str, str]:
    """Fetch up to MAX_MANIFESTS manifest files concurrently with bounded workers and timeout."""
    if not manifest_paths:
        return {}

    paths = list(manifest_paths)[:MAX_MANIFESTS]
    manifests: dict[str, str] = {}

    def _fetch_one(path: str) -> tuple[str, str | None]:
        data = gh.get_file_content(token, owner, repo, path, ref=branch)
        if not isinstance(data, dict):
            return path, None
        content = data.get('decoded_content')
        if content is None and data.get('content'):
            content = str(data.get('content'))
        return path, content if isinstance(content, str) else None

    overall_timeout = max(MANIFEST_FETCH_TIMEOUT_SEC, len(paths) * MANIFEST_FETCH_TIMEOUT_SEC)
    with ThreadPoolExecutor(max_workers=min(MANIFEST_FETCH_WORKERS, len(paths))) as executor:
        futures = {executor.submit(_fetch_one, p): p for p in paths}
        try:
            for future in as_completed(futures, timeout=overall_timeout):
                path = futures[future]
                try:
                    _, content = future.result(timeout=MANIFEST_FETCH_TIMEOUT_SEC)
                    if content is not None:
                        manifests[path] = content
                except (gh.GitHubTokenExpiredError, gh.GitHubRateLimitError):
                    raise
                except Exception as exc:
                    logger.warning(
                        'Failed to fetch manifest %s for %s/%s (%s)',
                        path,
                        owner,
                        repo,
                        type(exc).__name__,
                    )
        except FuturesTimeoutError:
            logger.warning(
                'Manifest fetch timed out for %s/%s; proceeding with %d fetched.',
                owner,
                repo,
                len(manifests),
            )

    return manifests


def _sanitize_dep_health_for_ai(analysis: dict) -> dict:
    """Build a strictly sanitized summary + top vulnerable/outdated packages for AI."""
    if not isinstance(analysis, dict):
        return {'summary': {}, 'topPackages': []}

    packages = analysis.get('packages') or analysis.get('dependencies') or []
    counts_raw = analysis.get('counts') if isinstance(analysis.get('counts'), dict) else {}
    summary_raw = analysis.get('summary') if isinstance(analysis.get('summary'), dict) else {}

    summary = {}
    for key in (
        'healthScore', 'score', 'grade', 'verdict', 'manifestsAnalyzed', 'manifestsScanned',
        'manifestsCount', 'totalPackages', 'totalDependencies', 'outdatedCount',
        'majorOutdatedCount', 'vulnerableCount', 'criticalCount', 'highCount',
        'licenseRiskCount', 'unknownLicenseCount', 'deprecatedCount', 'unmaintainedCount',
        'unavailableCount', 'dependencyStatus',
    ):
        if key in analysis and not isinstance(analysis[key], (list, dict)):
            summary[key] = analysis[key]
        elif key in counts_raw and not isinstance(counts_raw[key], (list, dict)):
            summary[key] = counts_raw[key]
        elif key in summary_raw and not isinstance(summary_raw[key], (list, dict)):
            summary[key] = summary_raw[key]
    if 'ecosystems' in analysis and isinstance(analysis['ecosystems'], list):
        summary['ecosystems'] = [str(e) for e in analysis['ecosystems'][:10]]

    flagged = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        vulns = pkg.get('vulnerabilities') or []
        behind_type = pkg.get('behindType') or ''
        is_outdated = bool(pkg.get('outdated') or pkg.get('isOutdated') or behind_type in ('patch', 'minor', 'major'))
        is_deprecated = bool(pkg.get('deprecated'))
        is_unmaintained = bool(pkg.get('possiblyUnmaintained'))
        license_risk = pkg.get('licenseRisk') or pkg.get('license_risk')
        license_unknown = bool(pkg.get('licenseUnknown'))
        if vulns or is_outdated or is_deprecated or is_unmaintained or license_unknown or license_risk:
            safe_vulns = [
                {
                    'id': redact_line_secrets(str(v.get('id', ''))),
                    'severity': str(v.get('severity', '')),
                    'summary': redact_line_secrets(str(v.get('summary', ''))[:200]),
                    'fixedVersion': v.get('fixedVersion'),
                }
                for v in vulns[:5]
                if isinstance(v, dict)
            ]
            flagged.append({
                'package': redact_line_secrets(str(pkg.get('package') or pkg.get('name') or '')),
                'ecosystem': str(pkg.get('ecosystem', '')),
                'file': str(pkg.get('file') or pkg.get('manifest') or ''),
                'version': str(pkg.get('version') or pkg.get('currentVersion') or ''),
                'latestVersion': pkg.get('latestVersion'),
                'behindType': behind_type,
                'deprecated': is_deprecated,
                'possiblyUnmaintained': is_unmaintained,
                'license': pkg.get('license'),
                'highestSeverity': pkg.get('highestSeverity'),
                'riskRank': pkg.get('riskRank', 0),
                'vulnerabilities': safe_vulns,
            })

    flagged.sort(
        key=lambda p: (
            len(p.get('vulnerabilities') or []),
            int(p.get('riskRank') or 0),
            bool(p.get('latestVersion')),
        ),
        reverse=True,
    )
    return sanitize_report_secrets({
        'summary': summary,
        'topPackages': flagged[:15],
    })


def _normalize_dep_ai_summary(data):
    """Validate and normalize dependency health AI summary (topActions capped at 5)."""
    return normalize_dep_health_ai_summary(data)


def analyze_repo(
    token: str,
    owner: str,
    repo: str,
    repo_id: str,
    branch: str | None = None,
    job_id: str | None = None,
    progress_cb=None,
    uid: str = 'anonymous',
    include_ai: bool = True,
    consent_meta: dict | None = None,
    **_ignored,
) -> dict:
    """
    Run repository dependency health analysis with per-user Redis caching by
    (uid, repo, branch, head_sha, ai), daily quota on cache misses, concurrent manifest
    fetching, optional AI recommendations, and uid-scoped Firestore persistence.
    """
    safe_uid = validate_safe_uid(uid)
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    clean_repo_id = validate_repo_id(repo_id)

    resolved_branch = branch
    if not resolved_branch:
        report_job_progress(
            clean_repo_id, job_id, progress_cb, 'fetching_repo', 5, 'Resolving default branch...', uid=safe_uid
        )
        repo_info = gh.get_repo(token, clean_owner, clean_repo)
        resolved_branch = (repo_info or {}).get('default_branch') or 'main'

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'fetching_tree', 15, 'Fetching repository file tree...', uid=safe_uid
    )
    tree_data = gh.get_repo_tree(token, clean_owner, clean_repo, ref=resolved_branch)
    head_sha = sanitize_cache_segment((tree_data or {}).get('sha') or 'unknown', max_len=64)
    cache_branch = sanitize_cache_segment(resolved_branch, allow_slash=True, max_len=120)
    tree_entries = (tree_data or {}).get('tree') or []

    ai_flag = 1 if include_ai else 0
    cache_key = (
        f'ai_cache:dep_health:{safe_uid}:{clean_owner}/{clean_repo}:{cache_branch}:{head_sha}:ai={ai_flag}'
    )
    cached_report = cache_get_json(cache_key)
    if cached_report is not None:
        logger.info(
            'Dependency health cache hit for %s/%s:%s (%s, uid=%s)',
            clean_owner,
            clean_repo,
            cache_branch,
            head_sha,
            hash_uid(safe_uid),
        )
        report_job_progress(
            clean_repo_id, job_id, progress_cb, 'done', 100, 'Dependency health loaded from cache!', uid=safe_uid
        )
        if job_id:
            db.clear_job_status(clean_repo_id, job_id, uid=safe_uid)
        return cached_report

    consume_daily_dep_health_quota(safe_uid)

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'finding_manifests', 25,
        'Finding manifests...',
        uid=safe_uid,
    )
    selected = select_manifest_paths(tree_entries, max_manifests=MAX_MANIFESTS)
    if isinstance(selected, tuple) and len(selected) == 2:
        manifest_paths, manifests_capped = list(selected[0] or []), bool(selected[1])
    else:
        manifest_paths = list(selected or [])[:MAX_MANIFESTS]
        manifests_capped = len(selected or []) > MAX_MANIFESTS

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'fetching_manifests', 35,
        f'Fetching {len(manifest_paths)} dependency manifest(s)...',
        uid=safe_uid,
    )
    manifests = _fetch_manifests(token, clean_owner, clean_repo, resolved_branch, manifest_paths)

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'analyzing', 55,
        'Analyzing dependency versions, licenses, and advisories...',
        uid=safe_uid,
    )
    analysis = analyze_repo_dependencies(
        manifests,
        manifests_capped=manifests_capped,
        progress_cb=(
            lambda pct, st, msg: report_job_progress(clean_repo_id, job_id, progress_cb, st, pct, msg, uid=safe_uid)
        ),
    )
    if not isinstance(analysis, dict):
        analysis = {}

    if include_ai:
        report_job_progress(
            clean_repo_id, job_id, progress_cb, 'calling_ai', 75,
            'Generating AI dependency recommendations...',
            uid=safe_uid,
        )
        sanitized = _sanitize_dep_health_for_ai(analysis)
        system, user_prompt = dep_health_summary_prompt(f'{clean_owner}/{clean_repo}', resolved_branch, sanitized)
        ai_meta = run_optional_ai_summary(
            True,
            system=system,
            user_prompt=user_prompt,
            context_label=f'Dependency health ({clean_owner}/{clean_repo})',
            unavailable_message=_AI_UNAVAILABLE_MESSAGE,
            generate_json_fn=generate_json,
            normalizer=_normalize_dep_ai_summary,
        )
    else:
        ai_meta = {
            'aiSummary': None,
            'aiStatus': 'skipped',
            'aiMessage': None,
            'aiProvider': 'none',
        }

    consent = consent_meta or {}
    report = sanitize_report_secrets({
        **analysis,
        'repo': f'{clean_owner}/{clean_repo}',
        'repoId': clean_repo_id,
        'branch': resolved_branch,
        'headSha': head_sha,
        'includeAi': include_ai,
        'aiSummary': ai_meta['aiSummary'],
        'aiStatus': ai_meta['aiStatus'],
        'aiMessage': ai_meta['aiMessage'],
        'aiProvider': ai_meta['aiProvider'],
        'aiConsentAt': consent.get('consented_at', '') if include_ai else '',
        'aiConsentVersion': consent.get('version', '') if include_ai else '',
    })

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'saving', 90, 'Saving dependency health report...', uid=safe_uid
    )
    db.save_dep_health_report(clean_repo_id, report, uid=safe_uid)

    if ai_meta['aiStatus'] != 'unavailable':
        cache_set_json(cache_key, report, DEP_HEALTH_CACHE_TTL)

    report_job_progress(
        clean_repo_id, job_id, progress_cb, 'done', 100, 'Dependency health analysis complete!', uid=safe_uid
    )
    if job_id:
        db.clear_job_status(clean_repo_id, job_id, uid=safe_uid)

    return report
