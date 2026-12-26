# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Batch run state management for the Repo Health Agent.

Run state is stored in Firestore under:
  users/{uid}/repo_data/{repo_id}/run_states/{run_id}

Each run document tracks:
  - status (queued / running / completed / failed / cancelled)
  - snapshotAt (when the snapshot of PRs/issues was taken)
  - totalPrs / totalIssues (from the snapshot)
  - processedPrs / processedIssues (counters)
  - currentBatch (0-based batch index)
  - results (accumulated PR reviews, failed PRs, issue summaries)
  - lockExpiresAt / lockHeldBy (distributed lock via Redis)
  - retryCount / maxRetries (per-item retry budget)
  - createdAt / updatedAt
  - error (top-level error message, if any)

Run state is writeable only by the server. Clients may read a run's status
but never create or mutate it directly.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
import logging
import os
import uuid
from typing import Any

from apps.core import firestore_client as db
from apps.core.redis_client import get_redis
from apps.github_integration.url_safety import make_safe_repo_key_segment, sanitize_cache_segment

logger = logging.getLogger(__name__)

# Batch configuration
DEFAULT_PR_BATCH_SIZE = 5
DEFAULT_ISSUE_BATCH_SIZE = 15
DEFAULT_MAX_RETRIES = 3

# Lock configuration
LOCK_TTL_SECONDS = 300  # 5 minutes

# Run statuses
STATUS_QUEUED = 'queued'
STATUS_RUNNING = 'running'
STATUS_PAUSED = 'paused'
STATUS_COMPLETED = 'completed'
STATUS_FAILED = 'failed'
STATUS_CANCELLED = 'cancelled'

VALID_STATUSES = frozenset({
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_PAUSED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_CANCELLED,
})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _new_run_id() -> str:
    return f'batch_{uuid.uuid4().hex[:12]}'


def _index_doc_ref(uid: str, run_id: str):
    """Uid-scoped pointer mapping run_id -> repoId/repoFullName."""
    db_client = db._get_firestore_client()
    if not db_client or not uid or not run_id:
        return None
    safe_uid = db.validate_firestore_doc_id(str(uid), allow_colon=True)
    safe_run_id = db.validate_firestore_doc_id(str(run_id))
    return db_client.collection('users').document(safe_uid).collection('batch_run_index').document(safe_run_id)


def resolve_repo_id_for_run(uid: str, run_id: str) -> str | None:
    """Resolve the repoId associated with a user's batch run_id."""
    ref = _index_doc_ref(uid, run_id)
    if ref is None:
        return None
    try:
        doc = ref.get()
        if not doc.exists:
            return None
        data = doc.to_dict() or {}
        repo_id = str(data.get('repoId') or '').strip()
        return repo_id or None
    except Exception as exc:
        logger.warning('Batch state: failed to resolve repoId for run %s: %s', run_id, type(exc).__name__)
        return None


def _run_state_ref(uid: str, repo_id: str, run_id: str | None = None):
    """Return the Firestore document reference for a run state."""
    db_client = db._get_firestore_client()
    if not db_client or not repo_id:
        return None
    repo_ref = _repo_doc_ref(db_client, repo_id, uid=uid)
    if run_id:
        safe_run_id = db.validate_firestore_doc_id(str(run_id))
        return repo_ref.collection('run_states').document(safe_run_id)
    return repo_ref.collection('run_states')


def _repo_doc_ref(db_client, repo_id: str, uid: str | None):
    """Return the user-isolated repo_data document reference."""
    safe_repo_id = db.validate_firestore_doc_id(str(repo_id))
    if uid:
        safe_uid = db.validate_firestore_doc_id(str(uid), allow_colon=True)
        return db_client.collection('users').document(safe_uid).collection('repo_data').document(safe_repo_id)
    return db_client.collection('repos').document(safe_repo_id)


def create_run_state(
    uid: str,
    repo_id: str,
    repo_full_name: str,
    total_prs: int,
    total_issues: int,
    pr_batch_size: int = DEFAULT_PR_BATCH_SIZE,
    issue_batch_size: int = DEFAULT_ISSUE_BATCH_SIZE,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> dict[str, Any] | None:
    """Create a new run state document in Firestore.

    Returns the run state dict (including runId) or None if Firestore is unavailable.
    """
    db_client = db._get_firestore_client()
    if not db_client:
        logger.warning('Batch state: Firestore unavailable, cannot create run state')
        return None

    run_id = _new_run_id()
    now = _now_dt()
    now_iso = now.isoformat()

    run_state = {
        'runId': run_id,
        'repoId': repo_id,
        'repoFullName': repo_full_name,
        'status': STATUS_QUEUED,
        'snapshotAt': now_iso,
        'totalPrs': total_prs,
        'totalIssues': total_issues,
        'processedPrs': 0,
        'processedIssues': 0,
        'currentBatch': 0,
        'prBatchSize': pr_batch_size,
        'issueBatchSize': issue_batch_size,
        'results': {
            'prReviews': [],
            'failedPrs': [],
            'issueSummaries': [],
        },
        'lockExpiresAt': None,
        'lockHeldBy': None,
        'retryCount': 0,
        'maxRetries': max_retries,
        'createdAt': now_iso,
        'updatedAt': now_iso,
        'expireAt': now_iso,  # set initially; will be updated to lastActivity + 7d for incomplete
        'error': None,
    }

    try:
        ref = _run_state_ref(uid, repo_id, run_id)
        if ref is None:
            return None
        ref.set(run_state)
        idx_ref = _index_doc_ref(uid, run_id)
        if idx_ref is not None:
            idx_ref.set({
                'runId': run_id,
                'repoId': repo_id,
                'repoFullName': repo_full_name,
                'createdAt': now_iso,
            })
        _record_fs_io(writes=2 if idx_ref is not None else 1, uid=uid)
        logger.info('Batch state: created run %s for repo %s (user %s)', run_id, repo_id, uid)
        return run_state
    except Exception as exc:
        logger.error('Batch state: failed to create run state: %s', type(exc).__name__)
        return None


def get_run_state(uid: str, repo_id: str, run_id: str) -> dict[str, Any] | None:
    """Get a run state document from Firestore. Returns None if not found."""
    db_client = db._get_firestore_client()
    if not db_client:
        return None

    try:
        ref = _run_state_ref(uid, repo_id, run_id)
        if ref is None:
            return None
        doc = ref.get()
        _record_fs_io(reads=1, uid=uid)
        if not doc.exists:
            return None
        return doc.to_dict()
    except Exception as exc:
        logger.error('Batch state: failed to get run state %s: %s', run_id, type(exc).__name__)
        return None


def update_run_state(
    uid: str,
    repo_id: str,
    run_id: str,
    updates: dict[str, Any],
) -> bool:
    """Update fields on a run state document atomically.

    Returns True if the update succeeded, False otherwise.
    """
    db_client = db._get_firestore_client()
    if not db_client:
        return False

    try:
        ref = _run_state_ref(uid, repo_id, run_id)
        if ref is None:
            return False

        # Always touch updatedAt
        updates['updatedAt'] = _now_iso()

        # Manage expireAt based on status changes
        status = updates.get('status', None)
        snap = ref.get()
        existing = (snap.to_dict() or {}) if getattr(snap, 'exists', False) else {}
        old_status = existing.get('status')

        # Compute new expireAt based on new status (preserve existing retention windows)
        now_dt = _now_dt()
        if status == STATUS_COMPLETED and old_status != STATUS_COMPLETED:
            updates['expireAt'] = (now_dt + timedelta(days=90)).isoformat().replace('+00:00', 'Z')
        elif status is not None and status != STATUS_COMPLETED and old_status != status:
            updates['expireAt'] = (now_dt + timedelta(days=7)).isoformat().replace('+00:00', 'Z')

        ref.update(updates)
        _record_fs_io(writes=1, uid=uid)
        return True
    except Exception as exc:
        logger.error('Batch state: failed to update run state %s: %s', run_id, type(exc).__name__)
        return False


def acquire_run_lock(
    uid: str,
    repo_id: str,
    run_id: str,
    holder_id: str | None = None,
    *,
    lock_scope: str | None = None,
) -> bool:
    """Acquire a distributed lock for a run using Redis SET NX EX.

    Returns True if the lock was acquired, False if already held by another holder.
    Recovers stale locks: if lockExpiresAt is in the past, the lock is considered free.
    """
    if holder_id is None:
        holder_id = f'{os.getenv("HOSTNAME", "unknown")}:{uuid.uuid4().hex[:8]}'

    redis_client = get_redis()
    if redis_client is None:
        logger.warning('Batch state: Redis unavailable, cannot acquire lock for run %s', run_id)
        return False

    safe_repo = make_safe_repo_key_segment(repo_id, max_len=100)
    safe_scope = sanitize_cache_segment(lock_scope or run_id, max_len=128)
    lock_key = f'batch_lock:{safe_repo}:{safe_scope}'
    lock_ttl = LOCK_TTL_SECONDS
    now = _now_dt()
    lock_expires_at = now + timedelta(seconds=lock_ttl)

    try:
        # Try to acquire the lock
        acquired = redis_client.set(lock_key, holder_id, nx=True, ex=lock_ttl)
        if acquired:
            # Also update Firestore lock metadata
            update_run_state(uid, repo_id, run_id, {
                'lockExpiresAt': lock_expires_at.isoformat(),
                'lockHeldBy': holder_id,
            })
            logger.info('Batch state: acquired lock for run %s (holder %s)', run_id, holder_id)
            return True

        # Lock is held - check if it's stale
        existing_holder = redis_client.get(lock_key)
        if existing_holder is None:
            # Lock expired between our check and now - try again
            acquired = redis_client.set(lock_key, holder_id, nx=True, ex=lock_ttl)
            if acquired:
                update_run_state(uid, repo_id, run_id, {
                    'lockExpiresAt': lock_expires_at.isoformat(),
                    'lockHeldBy': holder_id,
                })
                logger.info('Batch state: acquired stale lock for run %s (holder %s)', run_id, holder_id)
                return True

        # Lock is held by someone else
        logger.debug('Batch state: lock for run %s held by %s', run_id, existing_holder)
        return False
    except Exception as exc:
        logger.warning('Batch state: lock acquisition failed for run %s: %s', run_id, type(exc).__name__)
        return False


def release_run_lock(
    uid: str,
    repo_id: str,
    run_id: str,
    holder_id: str,
    *,
    lock_scope: str | None = None,
) -> bool:
    """Release a distributed lock, only if we still hold it."""
    redis_client = get_redis()
    if redis_client is None:
        return False

    safe_repo = make_safe_repo_key_segment(repo_id, max_len=100)
    safe_scope = sanitize_cache_segment(lock_scope or run_id, max_len=128)
    lock_key = f'batch_lock:{safe_repo}:{safe_scope}'

    try:
        # Use a Lua script to atomically check-and-delete
        lua_script = """
        if redis.call("get", KEYS[1]) == ARGV[1] then
            return redis.call("del", KEYS[1])
        else
            return 0
        end
        """
        result = redis_client.eval(lua_script, 1, lock_key, holder_id)
        released = bool(result)

        if released:
            # Clear Firestore lock metadata
            update_run_state(uid, repo_id, run_id, {
                'lockExpiresAt': None,
                'lockHeldBy': None,
            })
            logger.info('Batch state: released lock for run %s (holder %s)', run_id, holder_id)
            return True

        return False
    except Exception as exc:
        logger.warning('Batch state: lock release failed for run %s: %s', run_id, type(exc).__name__)
        return False


def is_lock_stale(lock_expires_at: str | None) -> bool:
    """Check if a lock's expiry timestamp is in the past."""
    if not lock_expires_at:
        return True  # No lock = not stale (free to acquire)
    try:
        expires = datetime.fromisoformat(lock_expires_at)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return expires <= _now_dt()
    except (ValueError, TypeError):
        return True  # Invalid timestamp = treat as stale


def _record_fs_io(*, reads: int = 0, writes: int = 0, uid: str | None = None) -> None:
    """Record Firestore I/O for metrics."""
    try:
        from apps.core import metrics
        if reads:
            metrics.increment('firestore_reads', uid=uid)
        if writes:
            metrics.increment('firestore_writes', uid=uid)
    except Exception:
        pass


__all__ = [
    'STATUS_QUEUED',
    'STATUS_RUNNING',
    'STATUS_PAUSED',
    'STATUS_COMPLETED',
    'STATUS_FAILED',
    'STATUS_CANCELLED',
    'VALID_STATUSES',
    'DEFAULT_ISSUE_BATCH_SIZE',
    'DEFAULT_MAX_RETRIES',
    'DEFAULT_PR_BATCH_SIZE',
    'acquire_run_lock',
    'create_run_state',
    'get_run_state',
    'is_lock_stale',
    'release_run_lock',
    'resolve_repo_id_for_run',
    'update_run_state',
    '_new_run_id',
]

