# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Lightweight Redis-backed background job queue tuned for Redis Cloud Free
(30 MB memory cap / 100 ops/sec).

Design highlights:
- Small reference-only JSON payloads (no raw diffs, source code, or tokens in Redis).
- Every key has a bounded TTL so memory stays well under 30 MB.
- Atomic Lua scripts for capped enqueue and claim/reclaim/delayed-promotion so
  idle polling costs < 1 op/sec per Gunicorn worker and crashed-worker leases
  are automatically reclaimed.
- Exponential backoff retries up to ``JOB_QUEUE_MAX_RETRIES``, then capped
  dead-letter queue (``jq:dlq``) with ``dead_letter`` status persistence.
- Minimal uid-scoped Firestore state writes (``users/{uid}/queued_jobs/{job_id}``)
  only on enqueue and status transitions — never per poll tick.
- Per-process daemon consumer thread guarded by module lock + PID check.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import sys
import threading
import time
from typing import Any, Callable
import uuid

from apps.core.redis_client import get_redis

logger = logging.getLogger(__name__)

# ── Redis key names ──────────────────────────────────────────────────────────
PENDING_KEY = 'jq:pending'
DELAYED_KEY = 'jq:delayed'
INFLIGHT_KEY = 'jq:inflight'
DLQ_KEY = 'jq:dlq'
JOB_KEY_PREFIX = 'jq:job:'
IDEM_KEY_PREFIX = 'jq:idem:'

# ── Task allowlist ───────────────────────────────────────────────────────────
ALLOWED_TASK_TYPES = frozenset({
    'batch_repo_health',
    'security_scan',
    'dep_health',
    'ai_summary',
})

# Keys forbidden inside Redis job params (prevents storing secrets or large raw bodies)
_FORBIDDEN_PARAM_KEYS = frozenset({
    'token',
    'github_token',
    'githubtoken',
    'access_token',
    'firebase_token',
    'authorization',
    'api_key',
    'apikey',
    'password',
    'secret',
    'diff',
    'raw_diff',
    'rawdiff',
    'code',
    'patch',
    'source',
    'raw_content',
    'rawcontent',
})

_SKIP_WORKER_COMMANDS = frozenset({
    'test',
    'migrate',
    'makemigrations',
    'check',
    'collectstatic',
    'shell',
    'createsuperuser',
    'showmigrations',
    'dbshell',
    'diffsettings',
})

_JOB_STATUSES = frozenset({
    'queued',
    'running',
    'retrying',
    'completed',
    'dead_letter',
    'failed',
})

# ── Atomic Lua scripts (single round-trip on Redis Cloud) ────────────────────
_ENQUEUE_SCRIPT = """
local cur_len = redis.call('LLEN', KEYS[1])
if cur_len >= tonumber(ARGV[1]) then
    return 0
end
redis.call('SET', KEYS[2], ARGV[2], 'EX', tonumber(ARGV[3]))
redis.call('RPUSH', KEYS[1], ARGV[5])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[4]))
return 1
"""

_CLAIM_SCRIPT = """
local now = tonumber(ARGV[1])
local lease_expiry = tonumber(ARGV[2])
local col_ttl = tonumber(ARGV[3])

local expired = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', now, 'LIMIT', 0, 10)
for _, job_id in ipairs(expired) do
    redis.call('ZREM', KEYS[3], job_id)
    redis.call('RPUSH', KEYS[1], job_id)
end

local due = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', now, 'LIMIT', 0, 10)
for _, job_id in ipairs(due) do
    redis.call('ZREM', KEYS[2], job_id)
    redis.call('RPUSH', KEYS[1], job_id)
end

local job_id = redis.call('LPOP', KEYS[1])
if not job_id then
    return nil
end

redis.call('ZADD', KEYS[3], lease_expiry, job_id)
redis.call('EXPIRE', KEYS[3], col_ttl)
if redis.call('LLEN', KEYS[1]) > 0 then
    redis.call('EXPIRE', KEYS[1], col_ttl)
end
return job_id
"""

# ── Exceptions ───────────────────────────────────────────────────────────────


class QueueError(RuntimeError):
    """Base error for background job queue operations."""


class QueueUnavailableError(QueueError):
    """Raised when the Redis store is unreachable."""


class QueueFullError(QueueError):
    """Raised when ``jq:pending`` has reached ``JOB_QUEUE_MAX_LEN``."""


class QueueValidationError(QueueError):
    """Raised when job payload/task parameters violate queue rules."""


# ── Dynamic configuration helpers ────────────────────────────────────────────


def _env_int(name: str, default: int, *, min_value: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
        return max(min_value, value)
    except (TypeError, ValueError):
        logger.warning('Invalid integer env %s; using default %d', name, default)
        return default


def _env_float(name: str, default: float, *, min_value: float = 0.01) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
        return max(min_value, value)
    except (TypeError, ValueError):
        logger.warning('Invalid float env %s; using default %.2f', name, default)
        return default


def get_queue_config() -> dict[str, Any]:
    """Return active queue limits and TTLs (reads env dynamically)."""
    return {
        'max_len': _env_int('JOB_QUEUE_MAX_LEN', 100, min_value=1),
        'job_ttl_seconds': _env_int('JOB_QUEUE_TTL_SECONDS', 3600, min_value=30),
        'idempotency_ttl_seconds': _env_int('JOB_QUEUE_IDEMPOTENCY_TTL', 300, min_value=10),
        'dlq_max_len': _env_int('JOB_QUEUE_DLQ_MAX_LEN', 100, min_value=1),
        'collection_ttl_seconds': _env_int('JOB_QUEUE_COLLECTION_TTL_SECONDS', 86400, min_value=60),
        'max_retries': _env_int('JOB_QUEUE_MAX_RETRIES', 3, min_value=1),
        'retry_base_seconds': _env_float('JOB_QUEUE_RETRY_BASE_SECONDS', 5.0, min_value=0.01),
        'retry_max_backoff_seconds': _env_float('JOB_QUEUE_RETRY_MAX_BACKOFF_SECONDS', 60.0, min_value=0.05),
        'lease_seconds': _env_float('JOB_QUEUE_LEASE_SECONDS', 120.0, min_value=0.05),
        'poll_seconds': _env_float('JOB_QUEUE_POLL_SECONDS', 2.0, min_value=0.05),
        'max_payload_bytes': _env_int('JOB_QUEUE_MAX_PAYLOAD_BYTES', 2048, min_value=128),
    }


def _utc_iso(ts: float | None = None) -> str:
    value = time.time() if ts is None else ts
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def _job_key(job_id: str) -> str:
    return f'{JOB_KEY_PREFIX}{job_id}'


def _idem_key(uid: str, raw_key: str) -> tuple[str, str]:
    digest = hashlib.sha256(f'{uid}:{raw_key}'.encode('utf-8')).hexdigest()[:24]
    return f'{IDEM_KEY_PREFIX}{digest}', digest


def compute_backoff_seconds(
    attempt: int,
    *,
    base: float | None = None,
    max_backoff: float | None = None,
) -> float:
    """Return exponential backoff delay: ``min(base * 2**(attempt-1), max_backoff)``."""
    cfg = get_queue_config()
    b = cfg['retry_base_seconds'] if base is None else float(base)
    cap = cfg['retry_max_backoff_seconds'] if max_backoff is None else float(max_backoff)
    safe_attempt = max(1, int(attempt))
    return min(b * (2 ** (safe_attempt - 1)), cap)


def _sanitize_error(exc: Exception) -> str:
    name = type(exc).__name__
    msg = str(exc).replace('\r', ' ').replace('\n', ' ').strip()
    if len(msg) > 160:
        msg = msg[:157] + '...'
    return f'{name}: {msg}' if msg else name


def _validate_params_recursive(value: Any, *, depth: int = 0) -> None:
    if depth > 4:
        raise QueueValidationError('params nesting exceeds maximum depth')
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise QueueValidationError('params keys must be strings')
            if k.strip().lower() in _FORBIDDEN_PARAM_KEYS:
                raise QueueValidationError(f'Forbidden key in params: {k}')
            _validate_params_recursive(v, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > 25:
            raise QueueValidationError('params list exceeds maximum length')
        for item in value:
            _validate_params_recursive(item, depth=depth + 1)
    elif value is None or isinstance(value, (bool, int, float)):
        return
    elif isinstance(value, str):
        if len(value) > 512:
            raise QueueValidationError('params string value exceeds maximum length')
        if any(ord(ch) < 32 and ch not in ('\t',) for ch in value):
            raise QueueValidationError('params string contains control characters')
    else:
        raise QueueValidationError('params contains unsupported value type')


def validate_job_params(task_type: str, params: Any, *, max_payload_bytes: int | None = None) -> dict[str, Any]:
    """Validate task_type and ensure params are small, reference-only, and secret-free."""
    if not isinstance(task_type, str) or task_type not in ALLOWED_TASK_TYPES:
        raise QueueValidationError(f'Unsupported task_type: {task_type!r}')
    if params is None:
        cleaned: dict[str, Any] = {}
    elif isinstance(params, dict):
        cleaned = dict(params)
    else:
        raise QueueValidationError('params must be a JSON object')

    _validate_params_recursive(cleaned)
    cfg = get_queue_config()
    cap = cfg['max_payload_bytes'] if max_payload_bytes is None else int(max_payload_bytes)
    try:
        encoded = json.dumps(cleaned, separators=(',', ':'), sort_keys=True).encode('utf-8')
    except (TypeError, ValueError) as exc:
        raise QueueValidationError('params must be JSON-serializable') from exc
    if len(encoded) > cap:
        raise QueueValidationError(f'params payload exceeds {cap} bytes limit')
    return cleaned


def _public_job_view(job: dict[str, Any]) -> dict[str, Any]:
    """Return a sanitized status representation suitable for API responses."""
    return {
        'job_id': job.get('job_id'),
        'task_type': job.get('task_type'),
        'repo_id': job.get('repo_id') or '',
        'status': job.get('status') or 'queued',
        'attempt': int(job.get('attempt') or 0),
        'max_retries': int(job.get('max_retries') or 3),
        'progress': int(job.get('progress') or 0),
        'created_at': job.get('created_at'),
        'updated_at': job.get('updated_at'),
        'next_retry_at': job.get('next_retry_at'),
        'result_ref': job.get('result_ref'),
        'error': job.get('error'),
    }


# ── Firestore persistence (uid-scoped, minimal transition writes, fail-open) ─


def _persist_job_to_firestore(job: dict[str, Any]) -> bool:
    """Persist a job state transition under ``users/{uid}/queued_jobs/{job_id}``."""
    uid = job.get('uid')
    job_id = job.get('job_id')
    if not uid or not job_id:
        return False
    try:
        from apps.core import firestore_client as fs

        db = fs._get_firestore_client()
        if not db:
            return False
        record = {
            'job_id': job_id,
            'task_type': job.get('task_type'),
            'uid': uid,
            'repo_id': job.get('repo_id') or '',
            'status': job.get('status') or 'queued',
            'attempt': int(job.get('attempt') or 0),
            'max_retries': int(job.get('max_retries') or 3),
            'progress': int(job.get('progress') or 0),
            'created_at': job.get('created_at'),
            'updated_at': job.get('updated_at'),
            'next_retry_at': job.get('next_retry_at'),
            'dead_lettered_at': job.get('dead_lettered_at'),
            'result_ref': job.get('result_ref'),
            'error': job.get('error'),
        }
        if job.get('aiProvider'):
            record['aiProvider'] = job['aiProvider']
        (
            db.collection('users')
            .document(str(uid))
            .collection('queued_jobs')
            .document(str(job_id))
            .set(record, merge=True)
        )
        fs._record_fs_io(writes=1, uid=uid)
        return True
    except Exception as exc:
        logger.warning('Failed to persist queued job %s to Firestore: %s', job_id, type(exc).__name__)
        return False


def _load_job_from_firestore(uid: str, job_id: str) -> dict[str, Any] | None:
    """Read a queued job document from Firestore strictly under ``users/{uid}/queued_jobs``."""
    if not uid or not job_id:
        return None
    try:
        from apps.core import firestore_client as fs

        db = fs._get_firestore_client()
        if not db:
            return None
        doc = (
            db.collection('users')
            .document(str(uid))
            .collection('queued_jobs')
            .document(str(job_id))
            .get()
        )
        fs._record_fs_io(reads=1, uid=uid)
        if not doc.exists:
            return None
        data = doc.to_dict()
        if isinstance(data, dict) and data.get('uid') == uid:
            return data
        return None
    except Exception as exc:
        logger.warning('Failed to load queued job %s from Firestore: %s', job_id, type(exc).__name__)
        return None


# ── Redis client helpers ─────────────────────────────────────────────────────


def _require_redis(client=None):
    r = client if client is not None else get_redis()
    if r is None:
        raise QueueUnavailableError('Background queue store is unavailable')
    return r


def _save_job_in_redis(client, job: dict[str, Any], *, ttl_seconds: int | None = None) -> None:
    cfg = get_queue_config()
    ttl = cfg['job_ttl_seconds'] if ttl_seconds is None else int(ttl_seconds)
    payload = json.dumps(job, separators=(',', ':'))
    client.set(_job_key(job['job_id']), payload, ex=ttl)


def _load_job_from_redis(client, job_id: str) -> dict[str, Any] | None:
    raw = client.get(_job_key(job_id))
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, ValueError):
        return None


def _save_job_state(client, job: dict[str, Any], *, persist_firestore: bool = True, now: float | None = None) -> None:
    job['updated_at'] = _utc_iso(now)
    _save_job_in_redis(client, job)
    if persist_firestore:
        _persist_job_to_firestore(job)


def _atomic_enqueue(client, job_id: str, payload_json: str, max_len: int, job_ttl: int, col_ttl: int) -> bool:
    if hasattr(client, 'eval'):
        try:
            res = client.eval(
                _ENQUEUE_SCRIPT,
                2,
                PENDING_KEY,
                _job_key(job_id),
                int(max_len),
                payload_json,
                int(job_ttl),
                int(col_ttl),
                job_id,
            )
            return bool(res)
        except NotImplementedError:
            pass
    # Fallback for minimal in-memory fake Redis implementations without Lua support
    if int(client.llen(PENDING_KEY)) >= int(max_len):
        return False
    client.set(_job_key(job_id), payload_json, ex=int(job_ttl))
    client.rpush(PENDING_KEY, job_id)
    client.expire(PENDING_KEY, int(col_ttl))
    return True


def _atomic_claim(client, now: float, lease_seconds: float, col_ttl: int) -> str | None:
    lease_expiry = now + lease_seconds
    if hasattr(client, 'eval'):
        try:
            job_id = client.eval(
                _CLAIM_SCRIPT,
                3,
                PENDING_KEY,
                DELAYED_KEY,
                INFLIGHT_KEY,
                float(now),
                float(lease_expiry),
                int(col_ttl),
            )
            return str(job_id) if job_id else None
        except NotImplementedError:
            pass
    # Fallback for minimal in-memory fake Redis implementations without Lua support
    expired = client.zrangebyscore(INFLIGHT_KEY, '-inf', now, start=0, num=10) or []
    for eid in expired:
        client.zrem(INFLIGHT_KEY, eid)
        client.rpush(PENDING_KEY, eid)

    due = client.zrangebyscore(DELAYED_KEY, '-inf', now, start=0, num=10) or []
    for did in due:
        client.zrem(DELAYED_KEY, did)
        client.rpush(PENDING_KEY, did)

    job_id = client.lpop(PENDING_KEY)
    if not job_id:
        return None
    client.zadd(INFLIGHT_KEY, {job_id: lease_expiry})
    client.expire(INFLIGHT_KEY, int(col_ttl))
    if int(client.llen(PENDING_KEY)) > 0:
        client.expire(PENDING_KEY, int(col_ttl))
    return str(job_id)


# ── Public queue operations ──────────────────────────────────────────────────


def enqueue_job(
    task_type: str,
    uid: str,
    *,
    repo_id: str = '',
    params: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    max_retries: int | None = None,
    client=None,
    now: float | None = None,
) -> dict[str, Any]:
    """
    Validate and enqueue a small reference-only background job.

    Returns ``{'job_id', 'status', 'deduplicated', 'poll_url'}``.
    Raises ``QueueValidationError``, ``QueueFullError``, or ``QueueUnavailableError``.
    """
    if not uid or not isinstance(uid, str):
        raise QueueValidationError('Authenticated uid is required')

    cfg = get_queue_config()
    safe_params = validate_job_params(task_type, params, max_payload_bytes=cfg['max_payload_bytes'])
    safe_repo_id = str(repo_id or '').strip()[:205]
    retries = cfg['max_retries'] if max_retries is None else max(1, min(int(max_retries), 10))
    ts = time.time() if now is None else float(now)

    clean_idem: str | None = None
    if idempotency_key is not None and str(idempotency_key).strip():
        candidate = str(idempotency_key).strip()
        if len(candidate) > 128 or any(ord(ch) < 32 for ch in candidate):
            raise QueueValidationError('Invalid idempotency_key')
        clean_idem = candidate

    r = _require_redis(client)
    job_id = f'jq_{uuid.uuid4().hex[:16]}'
    idem_redis_key: str | None = None
    idem_digest: str | None = None

    if clean_idem:
        idem_redis_key, idem_digest = _idem_key(uid, clean_idem)
        acquired = r.set(idem_redis_key, job_id, nx=True, ex=cfg['idempotency_ttl_seconds'])
        if not acquired:
            existing_id = r.get(idem_redis_key)
            if existing_id:
                existing_job = _load_job_from_redis(r, existing_id) or _load_job_from_firestore(uid, existing_id)
                existing_status = (existing_job or {}).get('status', 'queued')
                return {
                    'job_id': str(existing_id),
                    'status': existing_status if existing_status in _JOB_STATUSES else 'queued',
                    'deduplicated': True,
                    'poll_url': f'/api/queue/jobs/{existing_id}/',
                }
            # Key vanished between NX check and GET — retry once cleanly
            r.set(idem_redis_key, job_id, nx=True, ex=cfg['idempotency_ttl_seconds'])

    created_iso = _utc_iso(ts)
    job = {
        'job_id': job_id,
        'task_type': task_type,
        'uid': uid,
        'repo_id': safe_repo_id,
        'params': safe_params,
        'status': 'queued',
        'attempt': 0,
        'max_retries': retries,
        'progress': 0,
        'idempotency_key': idem_digest,
        'created_at': created_iso,
        'updated_at': created_iso,
        'next_retry_at': None,
        'dead_lettered_at': None,
        'result_ref': None,
        'error': None,
    }
    payload_json = json.dumps(job, separators=(',', ':'))
    if len(payload_json.encode('utf-8')) > max(cfg['max_payload_bytes'] + 1024, 3072):
        if idem_redis_key:
            try:
                r.delete(idem_redis_key)
            except Exception:
                pass
        raise QueueValidationError('Serialized job payload exceeds allowed size')

    try:
        enqueued = _atomic_enqueue(
            r,
            job_id,
            payload_json,
            cfg['max_len'],
            cfg['job_ttl_seconds'],
            cfg['collection_ttl_seconds'],
        )
    except Exception as exc:
        if idem_redis_key:
            try:
                r.delete(idem_redis_key)
            except Exception:
                pass
        logger.warning('Redis enqueue failed: %s', type(exc).__name__)
        raise QueueUnavailableError('Failed to enqueue job') from exc

    if not enqueued:
        if idem_redis_key:
            try:
                r.delete(idem_redis_key)
            except Exception:
                pass
        raise QueueFullError('Background job queue is full. Please retry shortly.')

    _persist_job_to_firestore(job)
    return {
        'job_id': job_id,
        'status': 'queued',
        'deduplicated': False,
        'poll_url': f'/api/queue/jobs/{job_id}/',
    }


def get_job(job_id: str, *, uid: str | None = None, client=None) -> dict[str, Any] | None:
    """
    Fetch sanitized job state by ``job_id``.

    When ``uid`` is supplied, enforces strict ownership isolation (returns ``None``
    if the job belongs to another user or does not exist).
    """
    if not job_id:
        return None

    job: dict[str, Any] | None = None
    try:
        r = client if client is not None else get_redis()
        if r is not None:
            job = _load_job_from_redis(r, job_id)
    except Exception as exc:
        logger.warning('Redis get_job failed for %s: %s', job_id, type(exc).__name__)

    if job is None and uid:
        job = _load_job_from_firestore(uid, job_id)

    if not isinstance(job, dict):
        return None
    if uid is not None and job.get('uid') != uid:
        return None
    return _public_job_view(job)


def get_queue_stats(*, client=None) -> dict[str, int]:
    """Return lightweight queue depth counters (for diagnostics/tests)."""
    r = _require_redis(client)
    return {
        'pending': int(r.llen(PENDING_KEY)),
        'delayed': int(r.zcard(DELAYED_KEY)),
        'inflight': int(r.zcard(INFLIGHT_KEY)),
        'dlq': int(r.llen(DLQ_KEY)),
    }


# ── Handler registry & built-in handlers ─────────────────────────────────────

_handlers_lock = threading.Lock()
_handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}


def register_handler(task_type: str, fn: Callable[[dict[str, Any]], Any]) -> None:
    """Register (or replace) the handler function for a task_type."""
    if not isinstance(task_type, str) or not task_type.strip():
        raise ValueError('task_type must be a non-empty string')
    if not callable(fn):
        raise ValueError('handler must be callable')
    with _handlers_lock:
        _handlers[task_type.strip()] = fn


def get_handler(task_type: str) -> Callable[[dict[str, Any]], Any] | None:
    """Return the registered handler for ``task_type``, or ``None``."""
    with _handlers_lock:
        return _handlers.get(task_type)


def _handle_batch_repo_health(job: dict[str, Any]) -> dict[str, Any]:
    from apps.agents import batch_agent
    from apps.core.validation import parse_repo_full_name

    uid = job['uid']
    params = job.get('params') or {}
    owner, repo_name, repo_id = parse_repo_full_name(params.get('repo', ''))
    run_id = params.get('run_id') or None
    retry_failed_only = bool(params.get('retry_failed_only', False))
    result = batch_agent.run_batch_step(
        uid=uid,
        repo_full=f'{owner}/{repo_name}',
        run_id=run_id,
        retry_failed_only=retry_failed_only,
    )
    return {
        'repoId': repo_id,
        'runId': result.get('runId') if isinstance(result, dict) else run_id,
        'status': result.get('status') if isinstance(result, dict) else 'completed',
    }


def _handle_security_scan(job: dict[str, Any]) -> dict[str, Any]:
    from apps.core import firestore_client as fs
    from apps.core.validation import parse_positive_int, parse_repo_full_name
    from apps.security_scan import services

    uid = job['uid']
    params = job.get('params') or {}
    owner, repo_name, repo_id = parse_repo_full_name(params.get('repo', ''))
    pr_number = parse_positive_int(params.get('pr_number'), 'pr_number')
    include_ai = bool(params.get('include_ai', True))
    skip_dep_check = bool(params.get('skip_dependency_check', False))
    token = fs.get_github_token(uid)
    if not token:
        raise PermissionError('GitHub token not found for user')
    services.scan_pr(
        token=token,
        owner=owner,
        repo=repo_name,
        pr_number=pr_number,
        repo_id=repo_id,
        job_id=job['job_id'],
        uid=uid,
        include_ai=include_ai,
        skip_dependency_check=skip_dep_check,
    )
    return {
        'repoId': repo_id,
        'prNumber': pr_number,
        'reportUrl': f'/api/security-scan/report/{repo_id}/{pr_number}/',
    }


def _handle_dep_health(job: dict[str, Any]) -> dict[str, Any]:
    from apps.core import firestore_client as fs
    from apps.core.validation import parse_repo_full_name
    from apps.dep_health import services

    uid = job['uid']
    params = job.get('params') or {}
    owner, repo_name, repo_id = parse_repo_full_name(params.get('repo', ''))
    branch = params.get('branch') or None
    include_ai = bool(params.get('include_ai', True))
    token = fs.get_github_token(uid)
    if not token:
        raise PermissionError('GitHub token not found for user')
    services.analyze_repo(
        token=token,
        owner=owner,
        repo=repo_name,
        repo_id=repo_id,
        branch=branch,
        job_id=job['job_id'],
        uid=uid,
        include_ai=include_ai,
    )
    return {
        'repoId': repo_id,
        'branch': branch,
        'reportUrl': f'/api/dep-health/report/{repo_id}/',
    }


def _handle_ai_summary(job: dict[str, Any]) -> dict[str, Any]:
    from apps.ai import ai_client
    from apps.ai.prompts.templates import queued_ai_summary_prompt
    from apps.core.validation import parse_repo_full_name

    uid = job['uid']
    params = job.get('params') or {}
    owner, repo_name, repo_id = parse_repo_full_name(params.get('repo', ''))
    system_prompt, user_prompt = queued_ai_summary_prompt(
        f'{owner}/{repo_name}',
        target_type=params.get('target_type', 'repo'),
        target_id=params.get('target_id'),
        focus=params.get('focus'),
    )
    ai_res = ai_client.generate_json(user_prompt, system=system_prompt, uid=uid)
    provider = (ai_res.get('provider') if isinstance(ai_res, dict) else None) or 'unknown'
    job['aiProvider'] = provider
    return {
        'repoId': repo_id,
        'aiProvider': provider,
        'summaryAvailable': bool(isinstance(ai_res, dict) and ai_res.get('data') is not None),
    }


def _register_builtin_handlers() -> None:
    register_handler('batch_repo_health', _handle_batch_repo_health)
    register_handler('security_scan', _handle_security_scan)
    register_handler('dep_health', _handle_dep_health)
    register_handler('ai_summary', _handle_ai_summary)


_register_builtin_handlers()


# ── Worker processing logic ──────────────────────────────────────────────────


def _move_to_dlq(client, job: dict[str, Any], error_msg: str, *, now: float) -> None:
    cfg = get_queue_config()
    job_id = job['job_id']
    job['status'] = 'dead_letter'
    job['error'] = error_msg
    job['next_retry_at'] = None
    job['dead_lettered_at'] = _utc_iso(now)
    client.zrem(INFLIGHT_KEY, job_id)
    client.rpush(DLQ_KEY, job_id)
    client.ltrim(DLQ_KEY, -int(cfg['dlq_max_len']), -1)
    client.expire(DLQ_KEY, int(cfg['collection_ttl_seconds']))
    _save_job_state(client, job, persist_firestore=True, now=now)
    logger.warning(
        'Queued job %s (task=%s) moved to DLQ after %d attempt(s)',
        job_id,
        job.get('task_type'),
        int(job.get('attempt') or 0),
    )


def _schedule_retry(client, job: dict[str, Any], error_msg: str, *, now: float) -> float:
    cfg = get_queue_config()
    job_id = job['job_id']
    attempt = int(job.get('attempt') or 1)
    delay = compute_backoff_seconds(attempt)
    next_run = now + delay
    job['status'] = 'retrying'
    job['error'] = error_msg
    job['next_retry_at'] = _utc_iso(next_run)
    client.zrem(INFLIGHT_KEY, job_id)
    client.zadd(DELAYED_KEY, {job_id: next_run})
    client.expire(DELAYED_KEY, int(cfg['collection_ttl_seconds']))
    _save_job_state(client, job, persist_firestore=True, now=now)
    return delay


def process_one_job(*, client=None, now: float | None = None) -> dict[str, Any] | None:
    """
    Reclaim expired inflight leases, promote due delayed jobs, claim at most one
    pending job, and execute its registered handler.

    Returns the updated public job dict if a job was processed, or ``None`` if idle.
    """
    r = client if client is not None else get_redis()
    if r is None:
        return None

    cfg = get_queue_config()
    ts = time.time() if now is None else float(now)
    try:
        job_id = _atomic_claim(r, ts, cfg['lease_seconds'], cfg['collection_ttl_seconds'])
    except Exception as exc:
        logger.warning('Queue claim failed: %s', type(exc).__name__)
        return None

    if not job_id:
        return None

    job = _load_job_from_redis(r, job_id)
    if not job:
        # Payload expired before execution — clean up inflight entry.
        r.zrem(INFLIGHT_KEY, job_id)
        return None

    attempt = int(job.get('attempt') or 0) + 1
    max_retries = int(job.get('max_retries') or cfg['max_retries'])
    job['attempt'] = attempt

    if attempt > max_retries:
        _move_to_dlq(r, job, job.get('error') or 'Max retries exceeded (lease expired)', now=ts)
        return _public_job_view(job)

    job['status'] = 'running'
    job['next_retry_at'] = None
    job['progress'] = 10
    _save_job_state(r, job, persist_firestore=True, now=ts)

    handler = get_handler(str(job.get('task_type') or ''))
    if handler is None:
        _move_to_dlq(r, job, f"No handler registered for task_type '{job.get('task_type')}'", now=ts)
        return _public_job_view(job)

    try:
        result_ref = handler(job)
        done_ts = time.time() if now is None else float(now)
        job['status'] = 'completed'
        job['progress'] = 100
        job['error'] = None
        job['result_ref'] = _compact_result_ref(result_ref)
        r.zrem(INFLIGHT_KEY, job_id)
        _save_job_state(r, job, persist_firestore=True, now=done_ts)
        return _public_job_view(job)
    except Exception as exc:
        fail_ts = time.time() if now is None else float(now)
        err_msg = _sanitize_error(exc)
        if attempt < max_retries:
            _schedule_retry(r, job, err_msg, now=fail_ts)
        else:
            _move_to_dlq(r, job, err_msg, now=fail_ts)
        return _public_job_view(job)


def _compact_result_ref(value: Any) -> Any:
    """Keep result references small so Redis job payloads never bloat."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:256]
    if isinstance(value, dict):
        compact: dict[str, Any] = {}
        for k, v in list(value.items())[:12]:
            if isinstance(k, str) and k.strip().lower() not in _FORBIDDEN_PARAM_KEYS:
                if isinstance(v, (bool, int, float, type(None))):
                    compact[k] = v
                elif isinstance(v, str):
                    compact[k] = v[:256]
        return compact
    return {'status': 'completed'}


# ── Per-worker daemon consumer thread ────────────────────────────────────────

_worker_lock = threading.Lock()
_worker_pid: int | None = None
_worker_thread: threading.Thread | None = None
_stop_event = threading.Event()


def _is_worker_enabled() -> bool:
    raw = (os.getenv('ENABLE_JOB_QUEUE_WORKER') or 'true').strip().lower()
    if raw in ('false', '0', 'no', 'off'):
        return False
    argv = [str(arg).lower() for arg in sys.argv[1:3]]
    if any(arg in _SKIP_WORKER_COMMANDS for arg in argv):
        return False
    return True


def _worker_loop() -> None:
    logger.info('Background job queue consumer started (pid=%d)', os.getpid())
    # Wait one poll interval on startup so worker boots don't contend on Redis
    _stop_event.wait(get_queue_config()['poll_seconds'])
    while not _stop_event.is_set():
        cfg = get_queue_config()
        processed = None
        try:
            processed = process_one_job()
        except Exception as exc:
            logger.warning('Unexpected error in queue worker loop: %s', type(exc).__name__)
        wait_seconds = 0.05 if processed is not None else cfg['poll_seconds']
        _stop_event.wait(wait_seconds)
    logger.info('Background job queue consumer stopped (pid=%d)', os.getpid())


def _reset_worker_after_fork() -> None:
    """Reset worker thread guards and lock inside forked child processes."""
    global _worker_lock, _worker_pid, _worker_thread, _stop_event
    _worker_lock = threading.Lock()
    _worker_pid = None
    _worker_thread = None
    _stop_event = threading.Event()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_worker_after_fork)


def start_queue_worker_once() -> bool:
    """
    Start exactly one daemon consumer thread per OS process (Gunicorn worker).

    Returns ``True`` if a new thread was started, ``False`` if skipped or already running.
    """
    global _worker_pid, _worker_thread
    if not _is_worker_enabled():
        return False

    current_pid = os.getpid()
    with _worker_lock:
        if _worker_pid == current_pid and _worker_thread is not None and _worker_thread.is_alive():
            return False
        _stop_event.clear()
        thread = threading.Thread(
            target=_worker_loop,
            name=f'codesentinel-jq-{current_pid}',
            daemon=True,
        )
        _worker_pid = current_pid
        _worker_thread = thread
        thread.start()
        return True


def stop_queue_worker(timeout: float = 2.0) -> None:
    """Signal the daemon consumer thread to stop and wait briefly for exit."""
    global _worker_pid, _worker_thread
    _stop_event.set()
    with _worker_lock:
        thread = _worker_thread
        _worker_thread = None
        _worker_pid = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)


def reset_worker_state() -> None:
    """Stop any running worker thread and clear module guards (for tests)."""
    stop_queue_worker(timeout=1.0)
    _stop_event.clear()
