# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Batch processing orchestration for the Repo Health Agent.

Processes ONE selected repository in resumable single-batch steps with a
distributed Redis lock, Firestore run state persistence, cancellation checks,
and quota-pause / resume support.
"""

from __future__ import annotations

import logging
import uuid

from . import repo_health_agent
from .batch_state import (
    DEFAULT_ISSUE_BATCH_SIZE,
    DEFAULT_MAX_RETRIES,
    DEFAULT_PR_BATCH_SIZE,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_PAUSED,
    STATUS_RUNNING,
    acquire_run_lock,
    create_run_state,
    get_run_state,
    release_run_lock,
    update_run_state,
)

logger = logging.getLogger(__name__)

# Batch processing constants
PR_BATCH_SIZE = DEFAULT_PR_BATCH_SIZE        # 5 PRs per batch
ISSUE_BATCH_SIZE = DEFAULT_ISSUE_BATCH_SIZE  # 15 issues per AI call
MAX_RETRIES_PER_ITEM = DEFAULT_MAX_RETRIES   # 3 retries per transient failure

# Route-throttle safety: minimum seconds between repo health checks
MIN_SECONDS_BETWEEN_REPOS = 2.0


def _format_status_response(run_state: dict) -> dict:
    status = str(run_state.get('status') or 'queued')
    total_prs = int(run_state.get('totalPrs') or 0)
    total_issues = int(run_state.get('totalIssues') or 0)
    processed_prs = int(run_state.get('processedPrs') or 0)
    processed_issues = int(run_state.get('processedIssues') or 0)
    total_batches = int(run_state.get('totalBatches') or 0)
    current_batch = int(run_state.get('currentBatch') or 0)
    results = run_state.get('results') or {}
    failed_list = results.get('failedPrs') if isinstance(results, dict) else []
    units_total = max(1, total_prs + total_issues + 1)
    summary_done = status == STATUS_COMPLETED
    units_done = min(total_prs, processed_prs) + min(total_issues, processed_issues) + (1 if summary_done else 0)
    percent = 100 if status == STATUS_COMPLETED else min(99, int((units_done / units_total) * 100))
    return {
        'runId': run_state.get('runId'),
        'repoFullName': run_state.get('repoFullName'),
        'status': status,
        'paused': status == STATUS_PAUSED,
        'pauseReason': run_state.get('pauseReason'),
        'canContinue': status in (STATUS_RUNNING, STATUS_PAUSED, 'queued'),
        'hasMore': status in (STATUS_RUNNING, STATUS_PAUSED, 'queued'),
        'percent': percent,
        'message': run_state.get('message') or '',
        'currentBatch': current_batch,
        'totalBatches': total_batches,
        'processedPrs': processed_prs,
        'totalPrs': total_prs,
        'processedIssues': processed_issues,
        'totalIssues': total_issues,
        'cachedPrs': int(run_state.get('cachedPrs') or 0),
        'failedPrs': len(failed_list) if isinstance(failed_list, list) else 0,
        'failedPrDetails': [
            {
                'number': int(item['number']) if item.get('number') is not None else None,
                'title': str(item.get('title') or ''),
                'code': str(item.get('code') or 'PR_REVIEW_FAILED'),
                'error': str(item.get('error') or 'Review failed.'),
            }
            for item in (failed_list[:20] if isinstance(failed_list, list) else [])
            if isinstance(item, dict)
        ],
        'aiCallsThisBatch': 0,
        'aiCallsTotal': int(run_state.get('aiCallsTotal') or 0),
        'report': run_state.get('report'),
        'error': run_state.get('error'),
    }


def run_batch_step(
    uid: str,
    repo_full: str,
    run_id: str | None = None,
    progress_cb=None,
    *,
    retry_failed_only: bool = False,
) -> dict:
    """Execute a single resumable batch step for one selected repository."""
    parts = str(repo_full or '').split('/')
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f'Invalid repo format: {repo_full}')
    owner, repo_name = parts
    repo_id = f'{owner}_{repo_name}'

    if run_id:
        run_state = get_run_state(uid, repo_id, run_id)
        if not run_state:
            raise LookupError('Batch run not found.')
        status = run_state.get('status')
        existing_failed = ((run_state.get('results') or {}).get('failedPrs') or [])
        can_retry_failed = (
            retry_failed_only
            and status in (STATUS_COMPLETED, STATUS_FAILED)
            and isinstance(existing_failed, list)
            and len(existing_failed) > 0
        )
        if status in (STATUS_COMPLETED, STATUS_CANCELLED) and not can_retry_failed:
            return _format_status_response(run_state)
    else:
        run_state = create_run_state(
            uid=uid,
            repo_id=repo_id,
            repo_full_name=repo_full,
            total_prs=0,
            total_issues=0,
            pr_batch_size=PR_BATCH_SIZE,
            issue_batch_size=ISSUE_BATCH_SIZE,
            max_retries=MAX_RETRIES_PER_ITEM,
        )
        if not run_state:
            raise RuntimeError('Failed to create batch run state.')
        run_id = run_state['runId']

    # Lock key is scoped per uid + repo so two tabs cannot execute the same repo concurrently.
    holder_id = f'{uid}:{uuid.uuid4().hex[:8]}'
    lock_scope = f'active_{uid}'
    if not acquire_run_lock(uid, repo_id, run_id, holder_id, lock_scope=lock_scope):
        return {
            **_format_status_response(run_state),
            'status': 'lock_contended',
            'canContinue': True,
            'hasMore': False,
            'message': 'Another tab or request is already processing this repository.',
            'error': 'Batch run is already in progress for this repository.',
        }

    try:
        # Re-read state under the lock so a concurrent tab's updates or cancel are never lost.
        latest_state = get_run_state(uid, repo_id, run_id) or run_state
        latest_status = latest_state.get('status')
        latest_failed = ((latest_state.get('results') or {}).get('failedPrs') or [])
        allow_retry_failed = (
            retry_failed_only
            and latest_status in (STATUS_COMPLETED, STATUS_FAILED)
            and isinstance(latest_failed, list)
            and len(latest_failed) > 0
        )
        if latest_status == STATUS_CANCELLED:
            return _format_status_response(latest_state)
        if latest_status == STATUS_COMPLETED and not allow_retry_failed:
            return _format_status_response(latest_state)

        update_run_state(uid, repo_id, run_id, {'status': STATUS_RUNNING, 'lockHeldBy': holder_id})

        def _is_cancelled() -> bool:
            current = get_run_state(uid, repo_id, run_id)
            return bool(current and current.get('status') == STATUS_CANCELLED)

        step = repo_health_agent.run_batch_step(
            repo_full=repo_full,
            uid=uid,
            run_id=run_id,
            run_state=latest_state,
            is_cancelled_fn=_is_cancelled,
            progress_cb=progress_cb,
            retry_failed_only=retry_failed_only,
        )

        # Preserve cancellation if the user cancelled right as the batch finished.
        if _is_cancelled():
            final_updates = dict(step.get('stateUpdates') or {})
            final_updates['status'] = STATUS_CANCELLED
            final_updates['message'] = 'Batch cancelled by user.'
            final_updates['paused'] = False
            final_updates['lockHeldBy'] = None
            update_run_state(uid, repo_id, run_id, final_updates)
            step['status'] = STATUS_CANCELLED
            step['hasMore'] = False
            step['canContinue'] = False
            step['paused'] = False
            step['message'] = 'Batch cancelled by user.'
        else:
            final_updates = dict(step.get('stateUpdates') or {})
            final_updates['message'] = step.get('message') or ''
            final_updates['lockHeldBy'] = None
            update_run_state(uid, repo_id, run_id, final_updates)

        step.pop('stateUpdates', None)
        step.pop('repoId', None)
        return step
    except Exception as exc:
        logger.error('Batch step failed for run %s (%s)', run_id, type(exc).__name__)
        update_run_state(uid, repo_id, run_id, {
            'status': STATUS_FAILED,
            'error': 'Batch health check failed.',
            'lockHeldBy': None,
        })
        raise
    finally:
        release_run_lock(uid, repo_id, run_id, holder_id, lock_scope=lock_scope)
