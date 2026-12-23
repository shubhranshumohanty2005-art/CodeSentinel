# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Batch processing orchestration for the Repo Health Agent.

Processes multiple repositories sequentially with per-repo rate limiting,
distributed locking via Redis + Firestore run state, limited retries, and
progress tracking. Each repo health check delegates to the existing
repo_health_agent.run() which handles PR batches (5 per batch) and issue
batches (15 per AI call) internally.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import time
import uuid
from typing import Any

from django.test import RequestFactory

from apps.ai.guardrails import sanitize_inline_metadata
from apps.core.rate_limit import enforce_rate_limit

from . import repo_health_agent
from .batch_state import (
    STATUS_COMPLETED,
    STATUS_RUNNING,
    DEFAULT_ISSUE_BATCH_SIZE,
    DEFAULT_MAX_RETRIES,
    DEFAULT_PR_BATCH_SIZE,
    acquire_run_lock,
    get_run_state,
    is_lock_stale,
    release_run_lock,
    update_run_state,
)

logger = logging.getLogger(__name__)

# Batch processing constants
PR_BATCH_SIZE = DEFAULT_PR_BATCH_SIZE   # 5 PRs per batch (per repo)
ISSUE_BATCH_SIZE = DEFAULT_ISSUE_BATCH_SIZE  # 15 issues per AI call (per repo)
MAX_RETRIES_PER_ITEM = DEFAULT_MAX_RETRIES  # 3 retries per failed item

# Route-throttle safety: minimum seconds between repo health checks
MIN_SECONDS_BETWEEN_REPOS = 2.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _rate_limit_allowed(uid: str, key_prefix: str) -> bool:
    """Check the EXPENSIVE sliding-window limiter. Returns True if allowed."""
    rf = RequestFactory()
    req = rf.post('/api/agents/repo-health/batch/run/', REMOTE_ADDR='127.0.0.1')
    req.user_id = uid
    req.META['REMOTE_ADDR'] = '127.0.0.1'

    try:
        result = enforce_rate_limit(req, 'EXPENSIVE', key_prefix, user_id=uid)
        return result.allowed
    except Exception as exc:
        logger.warning('Batch agent: rate-limit check failed: %s', type(exc).__name__)
        return False


def _review_repo(
    uid: str,
    repo_full: str,
    run_id: str,
    progress_cb=None,
) -> dict[str, Any]:
    """Run a single repo health check via the existing agent.

    Returns the report dict. Raises on failure.
    """
    return repo_health_agent.run(
        repo_full,
        uid,
        job_id=f'{run_id}_{repo_full.replace("/", "_")}',
        progress_cb=lambda pct, st, msg: progress_cb(
            run_id, uid, pct, st, msg
        ) if progress_cb else None,
    )


def _report_progress(
    run_id: str,
    uid: str,
    percent: int,
    status: str,
    message: str,
) -> None:
    """Emit a progress event (logged for observability; SSE handled by caller)."""
    logger.info(
        '[BatchAgent] run=%s uid=%s percent=%d status=%s message=%s',
        run_id, uid, percent, status, message,
    )


def run_batch_health(
    uid: str,
    repo_fulls: list[str],
    run_id: str,
    progress_cb=None,
) -> dict[str, Any]:
    """Run batched Repo Health Agent checks for multiple repositories.

    Processes repos sequentially with per-repo rate limiting and distributed
    locking. Updates Firestore run state after each repo.

    Args:
        uid: Authenticated user ID.
        repo_fulls: List of "owner/name" repo strings.
        run_id: Run identifier (from run state).
        progress_cb: Optional callback(run_id, uid, percent, status, message).

    Returns:
        Final run state dict with results aggregated across all repos.
    """
    if not repo_fulls:
        raise ValueError('At least one repository is required')

    # Check rate limit before starting
    if not _rate_limit_allowed(uid, f'batch_health_{uid}'):
        raise ValueError('Rate limit exceeded for batch health check')

    # Acquire distributed lock using the first repo as the lock scope
    first_repo_id = repo_fulls[0].replace('/', '_')
    holder_id = f'{_now_dt().isoformat()}:{uuid.uuid4().hex[:8]}'

    if not acquire_run_lock(uid, first_repo_id, run_id, holder_id):
        raise ValueError('Batch run is already in progress')

    try:
        return _run_batch_health_locked(
            uid, repo_fulls, run_id, first_repo_id, holder_id, progress_cb
        )
    finally:
        release_run_lock(uid, first_repo_id, run_id, holder_id)


def _run_batch_health_locked(
    uid: str,
    repo_fulls: list[str],
    run_id: str,
    first_repo_id: str,
    holder_id: str,
    progress_cb=None,
) -> dict[str, Any]:
    """Execute the batch health check while holding the distributed lock."""
    all_pr_reviews: list[dict] = []
    all_failed_prs: list[dict] = []
    all_issue_summaries: list[dict] = []
    total_open_prs = 0
    total_open_issues = 0
    repo_results: list[dict] = []

    total_repos = len(repo_fulls)

    for idx, repo_full in enumerate(repo_fulls):
        repo_id = repo_full.replace('/', '_')

        # Check if lock is still held (stale lock recovery)
        run_state = get_run_state(uid, repo_id, run_id)
        if run_state and is_lock_stale(run_state.get('lockExpiresAt')):
            logger.warning(
                '[BatchAgent] Lock stale for run %s, re-acquiring', run_id
            )
            if not acquire_run_lock(uid, first_repo_id, run_id, holder_id):
                raise ValueError('Lost distributed lock during batch run')

        # Rate limit check before each repo
        if not _rate_limit_allowed(uid, f'batch_health_{uid}_{idx}'):
            logger.warning(
                '[BatchAgent] Rate limit hit before repo %s, stopping batch', repo_full
            )
            break

        pct = int((idx / total_repos) * 90)
        _report_progress(
            run_id, uid, pct, 'fetching',
            f'Processing {repo_full} ({idx + 1}/{total_repos})...', uid=uid,
        )

        try:
            report = _review_repo(uid, repo_full, run_id, progress_cb)
        except Exception as exc:
            logger.warning(
                '[BatchAgent] Repo %s failed: %s', repo_full, type(exc).__name__
            )
            repo_results.append({
                'repoFullName': repo_full,
                'repoId': repo_id,
                'status': 'failed',
                'error': sanitize_inline_metadata(str(exc), max_len=200),
                'code': getattr(exc, 'code', 'REPO_FAILED'),
            })
            continue

        repo_results.append({
            'repoFullName': repo_full,
            'repoId': repo_id,
            'status': 'completed',
            'reportId': report.get('id'),
            'openPRCount': report.get('openPRCount', 0),
            'openIssueCount': report.get('openIssueCount', 0),
            'aiProvider': report.get('aiProvider', 'unknown'),
        })

        all_pr_reviews.extend(report.get('prReviews', []))
        all_failed_prs.extend(report.get('failedPRs', []))
        all_issue_summaries.extend(report.get('issueSummaries', []))
        total_open_prs += report.get('totalOpenPRs', 0)
        total_open_issues += report.get('totalOpenIssues', 0)

        # Update run state after each repo (crash recovery)
        update_run_state(uid, repo_id, run_id, {
            'status': STATUS_RUNNING,
            'processedRepos': idx + 1,
            'totalRepos': total_repos,
            'totalPrs': total_open_prs,
            'totalIssues': total_open_issues,
            'results': {
                'prReviews': all_pr_reviews,
                'failedPrs': all_failed_prs,
                'issueSummaries': all_issue_summaries,
            },
            'repoResults': repo_results,
        })

        # Route-throttle safety: minimum delay between repos
        if idx < total_repos - 1:
            time.sleep(MIN_SECONDS_BETWEEN_REPOS)

    # Finalize
    final_status = STATUS_COMPLETED
    final_error = None

    _report_progress(
        run_id, uid, 100, 'done',
        f'Batch health check complete ({total_repos} repos)', uid=uid,
    )

    update_run_state(uid, first_repo_id, run_id, {
        'status': final_status,
        'error': final_error,
        'processedRepos': total_repos,
        'totalRepos': total_repos,
        'totalPrs': total_open_prs,
        'totalIssues': total_open_issues,
        'results': {
            'prReviews': all_pr_reviews,
            'failedPrs': all_failed_prs,
            'issueSummaries': all_issue_summaries,
        },
        'repoResults': repo_results,
    })

    return {
        'runId': run_id,
        'status': final_status,
        'totalRepos': total_repos,
        'completedRepos': total_repos,
        'totalPrs': total_open_prs,
        'totalIssues': total_open_issues,
        'results': {
            'prReviews': all_pr_reviews,
            'failedPrs': all_failed_prs,
            'issueSummaries': all_issue_summaries,
        },
        'repoResults': repo_results,
    }


__all__ = [
    'PR_BATCH_SIZE',
    'ISSUE_BATCH_SIZE',
    'MAX_RETRIES_PER_ITEM',
    'run_batch_health',
]

