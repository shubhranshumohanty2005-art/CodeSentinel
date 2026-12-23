# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Batch processing orchestration for the Repo Health Agent.

Processes ONE selected repository sequentially with per-repo rate limiting,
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


def run_batch_health(uid, repo_fulls, progress_cb=None):
    """Run batch health check for a single selected repo only.
    
    Processes repos sequentially, one at a time. No cross-repo parallelism.
    """
    if not repo_fulls:
        return {'status': 'cancelled', 'completedRepos': 0, 'totalRepos': 0,
                'totalPrs': 0, 'totalIssues': 0, 'results': {}, 'repoResults': []}
    
    # Only process the first selected repo - no cross-repo batching
    first_repo = repo_fulls[0]
    first_parts = first_repo.split('/')
    if len(first_parts) != 2:
        raise ValueError(f"Invalid repo format: {first_repo}")
    
    owner, repo_name = first_parts
    repo_id = f"{owner}_{repo_name}"
    
    # Acquire distributed lock for this single repo
    lock_held = acquire_run_lock(uid, repo_id, f'batch_{uid}', 'batch_agent')
    if not lock_held:
        return {'status': 'lock_contended', 'completedRepos': 0, 'totalRepos': 1,
                'totalPrs': 0, 'totalIssues': 0, 'results': {}, 'repoResults': []}
    
    try:
        # Get run state
        run_state = get_run_state(uid, repo_id, f'batch_{uid}')
        
        # Reset for new batch
        from . import repo_health_agent
        from apps.core.firestore_client import _get_firestore_client
        db = _get_firestore_client()
        if db:
            ref = db.collection('users').document(uid).collection('repo_data').document(repo_id)\
                .collection('run_states').document(f'batch_{uid}')
            ref.set({
                'runId': f'batch_{uid}',
                'repoId': repo_id,
                'repoFullName': first_repo,
                'status': 'running',
                'snapshotAt': '',
                'totalPrs': 0,
                'totalIssues': 0,
                'processedPrs': 0,
                'processedIssues': 0,
                'currentBatch': 0,
                'prBatchSize': PR_BATCH_SIZE,
                'issueBatchSize': ISSUE_BATCH_SIZE,
                'results': {'prReviews': [], 'failedPrs': [], 'issueSummaries': []},
                'lockExpiresAt': None,
                'lockHeldBy': 'batch_agent',
                'retryCount': 0,
                'maxRetries': MAX_RETRIES_PER_ITEM,
                'createdAt': datetime.now(timezone.utc).isoformat(),
                'updatedAt': datetime.now(timezone.utc).isoformat(),
                'expireAt': datetime.now(timezone.utc).isoformat(),
                'error': None,
            })
        
        # Run the health agent for this single repo
        result = repo_health_agent.run(
            repo_full=first_repo,
            uid=uid,
            job_id=f'batch_{uid}',
            progress_cb=progress_cb,
        )
        
        # Update run state with completion
        if db:
            ref = db.collection('users').document(uid).collection('repo_data').document(repo_id)\
                .collection('run_states').document(f'batch_{uid}')
            ref.update({
                'status': 'completed',
                'updatedAt': datetime.now(timezone.utc).isoformat(),
                'expireAt': datetime.now(timezone.utc).isoformat(),
            })
        
        return {
            'status': 'completed',
            'completedRepos': 1,
            'totalRepos': 1,
            'totalPrs': result.get('totalPrs', 0),
            'totalIssues': result.get('totalIssues', 0),
            'results': result.get('results', {}),
            'repoResults': [{'repoFullName': first_repo, 'status': 'completed', 'reportId': f'batch_{uid}'}],
        }
        
    except Exception as exc:
        # Update run state with failure
        if db:
            ref = db.collection('users').document(uid).collection('repo_data').document(repo_id)\
                .collection('run_states').document(f'batch_{uid}')
            ref.update({
                'status': 'failed',
                'error': str(exc),
                'updatedAt': datetime.now(timezone.utc).isoformat(),
                'expireAt': datetime.now(timezone.utc).isoformat(),
            })
        return {
            'status': 'failed',
            'completedRepos': 0,
            'totalRepos': 1,
            'totalPrs': 0,
            'totalIssues': 0,
            'results': {},
            'repoResults': [{'repoFullName': first_repo, 'status': 'failed', 'error': str(exc)}],
        }
    finally:
        release_run_lock(uid, repo_id, f'batch_{uid}', 'batch_agent')