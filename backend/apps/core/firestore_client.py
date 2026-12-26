# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Firestore client wrapper — singleton access to Firestore and Realtime Database.

Provides helper methods for common operations on the CodeSentinel data model.
"""
from collections import OrderedDict
import logging
import os
import re
import threading
import time
from datetime import datetime
from django.conf import settings
from apps.core.redis_client import cache_get_json, cache_set_json, cache_delete
from apps.core.timing import timed, record_fs_io
from apps.github_integration.url_safety import sanitize_cache_segment, validate_safe_uid

logger = logging.getLogger(__name__)

_FS_DOC_ID_RE = re.compile(r'^[A-Za-z0-9._+-]{1,1500}$')
_FS_TIMESTAMP_DOC_ID_RE = re.compile(r'^[A-Za-z0-9:._+-]{1,1500}$')
_RTDB_SEGMENT_RE = re.compile(r'^[A-Za-z0-9._:@+-]{1,256}$')


def validate_firestore_doc_id(value, *, allow_colon=False):
    """Validate a single Firestore document ID so untrusted input cannot traverse paths."""
    if not isinstance(value, str):
        raise ValueError('Invalid Firestore document ID')
    cleaned = value.strip()
    pattern = _FS_TIMESTAMP_DOC_ID_RE if allow_colon else _FS_DOC_ID_RE
    if not cleaned or cleaned in ('.', '..') or '..' in cleaned or not pattern.match(cleaned):
        raise ValueError('Invalid Firestore document ID')
    return cleaned


def validate_rtdb_segment(value):
    """Validate a single Firebase RTDB path segment (rejects /, .., ., #, $, [, ], control chars)."""
    if not isinstance(value, str):
        raise ValueError('Invalid RTDB path segment')
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned in ('.', '..')
        or '..' in cleaned
        or not _RTDB_SEGMENT_RE.match(cleaned)
    ):
        raise ValueError('Invalid RTDB path segment')
    return cleaned


def _record_fs_io(reads=0, writes=0, uid=None):
    """Record per-request timing I/O and daily Firestore usage counters (fail-open)."""
    record_fs_io(reads=reads, writes=writes)
    try:
        from apps.core.usage import record_firestore_reads, record_firestore_writes
        if reads:
            record_firestore_reads(reads, uid=uid)
        if writes:
            record_firestore_writes(writes, uid=uid)
    except Exception:
        pass

_client_lock = threading.Lock()
_firestore_client = None
_rtdb_ref = None
_fernet_lock = threading.Lock()
_fernet_cache = {'key': None, 'instance': None}

_GH_TOKEN_TTL = 300  # 5 minutes
_GH_TOKEN_CACHE_MAX = 512
_gh_token_cache_lock = threading.Lock()
_gh_token_cache = OrderedDict()  # uid -> (expires_at, plaintext_token)

_USER_DOC_TTL = 60
_USER_REPOS_TTL = 120
_user_doc_cache_lock = threading.Lock()
_user_doc_cache = OrderedDict()  # uid -> (expires_at, user_dict)
_user_repos_cache_lock = threading.Lock()
_user_repos_cache = OrderedDict()  # uid -> (expires_at, repos_list)


def _get_firestore_client():
    """Get or create a Firestore client singleton."""
    global _firestore_client
    if _firestore_client is not None:
        return _firestore_client

    with _client_lock:
        if _firestore_client is not None:
            return _firestore_client
        try:
            from apps.core.firebase_auth import _get_firebase_app
            from apps.core.local_dev import is_production_environment
            emulator_host = (os.getenv('FIRESTORE_EMULATOR_HOST') or '').strip()
            if emulator_host and not is_production_environment() and getattr(settings, 'DEBUG', False):
                # Local emulator only: avoid requiring real Google ADC credentials.
                from google.auth.credentials import AnonymousCredentials
                from google.cloud import firestore as gc_firestore
                project_id = getattr(settings, 'FIREBASE_PROJECT_ID', None) or 'demo-codesentinel'
                _firestore_client = gc_firestore.Client(
                    project=project_id,
                    credentials=AnonymousCredentials(),
                )
                return _firestore_client
            _get_firebase_app()  # Ensure Firebase is initialized
            from firebase_admin import firestore
            _firestore_client = firestore.client()
            return _firestore_client
        except Exception as e:
            logger.warning(f"Firestore client not available: {e}")
            return None


def _get_rtdb_ref():
    """Get or create a Realtime Database reference."""
    global _rtdb_ref
    if _rtdb_ref is not None:
        return _rtdb_ref

    with _client_lock:
        if _rtdb_ref is not None:
            return _rtdb_ref
        try:
            from apps.core.firebase_auth import _get_firebase_app
            _get_firebase_app()
            from firebase_admin import db
            _rtdb_ref = db.reference()
            return _rtdb_ref
        except Exception as e:
            logger.warning(f"RTDB reference not available: {e}")
            return None


def _get_fernet():
    """Return a cached Fernet/MultiFernet instance for comma-separated FIELD_ENCRYPTION_KEY values."""
    key = (settings.FIELD_ENCRYPTION_KEY or '').strip()
    if not key:
        return None
    with _fernet_lock:
        if _fernet_cache['key'] == key and _fernet_cache['instance'] is not None:
            return _fernet_cache['instance']
        from cryptography.fernet import Fernet, MultiFernet
        keys = [k.strip() for k in key.split(',') if k.strip()]
        if not keys:
            return None
        fernets = [Fernet(k.encode() if isinstance(k, str) else k) for k in keys]
        instance = fernets[0] if len(fernets) == 1 else MultiFernet(fernets)
        _fernet_cache['key'] = key
        _fernet_cache['instance'] = instance
        return instance


# ── Firestore Operations ──────────────────────────────────────────

def get_user(uid):
    """Get a user document from Firestore with L1 TTL caching."""
    now = time.time()
    with _user_doc_cache_lock:
        entry = _user_doc_cache.get(uid)
        if entry is not None:
            exp_at, cached_doc = entry
            if exp_at > now:
                _user_doc_cache.move_to_end(uid)
                return dict(cached_doc)
            _user_doc_cache.pop(uid, None)

    db = _get_firestore_client()
    if not db:
        return None
    with timed('firestore_get_user'):
        doc = db.collection('users').document(uid).get()
    _record_fs_io(reads=1, uid=uid)
    if not doc.exists:
        return None
    data = doc.to_dict()
    with _user_doc_cache_lock:
        _user_doc_cache[uid] = (now + _USER_DOC_TTL, dict(data))
        _user_doc_cache.move_to_end(uid)
        while len(_user_doc_cache) > _GH_TOKEN_CACHE_MAX:
            _user_doc_cache.popitem(last=False)
    return data


def create_or_update_user(uid, data):
    """Create or update a user document in Firestore."""
    db = _get_firestore_client()
    if not db:
        return False
    data['updatedAt'] = datetime.utcnow().isoformat()
    with timed('firestore_write_user'):
        db.collection('users').document(uid).set(data, merge=True)
    _record_fs_io(writes=1, uid=uid)
    with _user_doc_cache_lock:
        _user_doc_cache.pop(uid, None)
    if 'githubTokenEncrypted' in data:
        invalidate_github_token_cache(uid)
    return True


def get_documents_batch(doc_refs):
    """Batch-read multiple Firestore document references via db.get_all()."""
    db = _get_firestore_client()
    if not db or not doc_refs:
        return []
    with timed('firestore_batch_get'):
        snaps = [
            {'id': snap.id, **snap.to_dict()}
            for snap in db.get_all(doc_refs)
            if snap.exists
        ]
    record_count = len(doc_refs)
    _record_fs_io(reads=record_count)
    return snaps


def get_user_repos(uid):
    """Get all connected repos for a user with L1 TTL caching."""
    now = time.time()
    with _user_repos_cache_lock:
        entry = _user_repos_cache.get(uid)
        if entry is not None:
            exp_at, cached_repos = entry
            if exp_at > now:
                _user_repos_cache.move_to_end(uid)
                return list(cached_repos)
            _user_repos_cache.pop(uid, None)

    db = _get_firestore_client()
    if not db:
        return []
    with timed('firestore_get_repos'):
        docs = db.collection('users').document(uid).collection('repos').stream()
        repos = [{'id': doc.id, **doc.to_dict()} for doc in docs]
    _record_fs_io(reads=max(1, len(repos)), uid=uid)
    with _user_repos_cache_lock:
        _user_repos_cache[uid] = (now + _USER_REPOS_TTL, list(repos))
        _user_repos_cache.move_to_end(uid)
        while len(_user_repos_cache) > _GH_TOKEN_CACHE_MAX:
            _user_repos_cache.popitem(last=False)
    return repos


def connect_repo(uid, repo_id, repo_data):
    """Connect a repo to a user's account."""
    db = _get_firestore_client()
    if not db:
        return False
    repo_data['connectedAt'] = datetime.utcnow().isoformat()
    db.collection('users').document(uid).collection('repos').document(repo_id).set(repo_data)
    _record_fs_io(writes=1, uid=uid)
    with _user_repos_cache_lock:
        _user_repos_cache.pop(uid, None)
    return True


def disconnect_repo(uid, repo_id):
    """Disconnect a repo from a user's account."""
    db = _get_firestore_client()
    if not db:
        return False
    db.collection('users').document(uid).collection('repos').document(repo_id).delete()
    _record_fs_io(writes=1, uid=uid)
    with _user_repos_cache_lock:
        _user_repos_cache.pop(uid, None)
    return True


def delete_user_data(uid):
    """Delete a user's profile and all subcollections from Firestore using batched writes."""
    with _user_doc_cache_lock:
        _user_doc_cache.pop(uid, None)
    with _user_repos_cache_lock:
        _user_repos_cache.pop(uid, None)

    db = _get_firestore_client()
    if not db:
        return False

    batch = db.batch()
    ops_in_batch = 0
    total_reads = 0
    total_writes = 0

    def _queue_delete(ref):
        nonlocal batch, ops_in_batch, total_writes
        batch.delete(ref)
        ops_in_batch += 1
        total_writes += 1
        if ops_in_batch >= 400:
            batch.commit()
            batch = db.batch()
            ops_in_batch = 0

    def delete_collection(coll_ref):
        nonlocal total_reads
        for doc in coll_ref.stream():
            total_reads += 1
            for sub_coll in doc.reference.collections():
                delete_collection(sub_coll)
            _queue_delete(doc.reference)

    try:
        user_ref = db.collection('users').document(uid)
        for sub_coll in user_ref.collections():
            delete_collection(sub_coll)

        _queue_delete(user_ref)
        if ops_in_batch > 0:
            batch.commit()
    finally:
        _record_fs_io(reads=total_reads, writes=total_writes, uid=uid)

    # Clear ephemeral RTDB nodes for this user (job_status/{uid} and presence/*/{uid})
    clear_user_rtdb_data(uid)
    # Clear user-scoped Redis keys and local in-memory caches
    clear_user_redis_data(uid)
    return True


def save_consent_record(uid, data):
    """Save a consent record for the user."""
    db = _get_firestore_client()
    if not db:
        return False
    # Use timestamp as document ID to keep a history
    doc_id = validate_firestore_doc_id(
        data.get('timestamp', datetime.utcnow().isoformat()),
        allow_colon=True,
    )
    safe_uid = validate_firestore_doc_id(uid, allow_colon=True)
    db.collection('users').document(safe_uid).collection('consent_records').document(doc_id).set(data)
    _record_fs_io(writes=1, uid=uid)
    return True


def get_consent_records(uid):
    """Get all consent records for a user."""
    db = _get_firestore_client()
    if not db:
        return []
    docs = (
        db.collection('users')
        .document(uid)
        .collection('consent_records')
        .order_by('timestamp', direction='DESCENDING')
        .stream()
    )
    records = [{'id': doc.id, **doc.to_dict()} for doc in docs]
    _record_fs_io(reads=max(1, len(records)), uid=uid)
    return records


def _repo_doc_ref(db, repo_id, uid=None):
    """Return user-isolated repo_data ref when uid is provided."""
    safe_repo_id = validate_firestore_doc_id(str(repo_id))
    if uid:
        safe_uid = validate_firestore_doc_id(str(uid), allow_colon=True)
        return db.collection('users').document(safe_uid).collection('repo_data').document(safe_repo_id)
    return db.collection('repos').document(safe_repo_id)


def save_pr_review(repo_id, pr_number, data, uid=None):
    """Save a PR review report to Firestore (scoped under users/{uid}/repo_data)."""
    db = _get_firestore_client()
    if not db:
        return False
    data['createdAt'] = datetime.utcnow().isoformat()
    _repo_doc_ref(db, repo_id, uid=uid).collection('pr_reviews').document(str(pr_number)).set(data)
    _record_fs_io(writes=1, uid=uid)
    return True


def get_pr_review(repo_id, pr_number, uid=None):
    """Get a PR review report from Firestore (scoped under users/{uid}/repo_data)."""
    db = _get_firestore_client()
    if not db:
        return None
    doc = _repo_doc_ref(db, repo_id, uid=uid).collection('pr_reviews').document(str(pr_number)).get()
    _record_fs_io(reads=1, uid=uid)
    return doc.to_dict() if doc.exists else None


def save_security_scan(repo_id, pr_number, data, uid=None):
    """Save a PR security scan report to Firestore (scoped under users/{uid}/repo_data)."""
    db = _get_firestore_client()
    if not db:
        return False
    payload = dict(data)
    payload['createdAt'] = datetime.utcnow().isoformat()
    _repo_doc_ref(db, repo_id, uid=uid).collection('security_scans').document(str(pr_number)).set(payload)
    _record_fs_io(writes=1, uid=uid)
    return True


def get_security_scan(repo_id, pr_number, uid=None):
    """Get a PR security scan report from Firestore (scoped under users/{uid}/repo_data)."""
    db = _get_firestore_client()
    if not db:
        return None
    doc = _repo_doc_ref(db, repo_id, uid=uid).collection('security_scans').document(str(pr_number)).get()
    _record_fs_io(reads=1, uid=uid)
    return doc.to_dict() if doc.exists else None


def get_user_pr_reviews(uid):
    """List all saved PR review reports for a user across connected repo_data docs."""
    return _get_user_subcollection_docs(uid, 'pr_reviews', id_field='prNumber')


def get_user_docs(uid):
    """List all saved generated docs/changelogs for a user across connected repo_data docs."""
    return _get_user_subcollection_docs(uid, 'docs', id_field='docId')


def get_user_triage_reports(uid):
    """List all saved bug triage reports for a user across connected repo_data docs."""
    return _get_user_subcollection_docs(uid, 'triage', id_field='issueNumber')


def get_user_test_scaffolds(uid):
    """List all saved test scaffolds for a user across connected repo_data docs."""
    return _get_user_subcollection_docs(uid, 'tests', id_field='testId')


def get_user_health_reports(uid):
    """List all saved repo health reports for a user across connected repo_data docs."""
    return _get_user_subcollection_docs(uid, 'health_reports', id_field='reportId')


def get_user_security_scans(uid):
    """List all saved security scan reports for a user across connected repo_data docs."""
    db = _get_firestore_client()
    if not db or not uid:
        return []
    scans = []
    total_reads = 0
    try:
        repo_docs = db.collection('users').document(uid).collection('repo_data').stream()
        for repo_doc in repo_docs:
            total_reads += 1
            for scan_doc in repo_doc.reference.collection('security_scans').stream():
                total_reads += 1
                scans.append({'repoId': repo_doc.id, 'prNumber': scan_doc.id, **scan_doc.to_dict()})
    finally:
        if total_reads:
            _record_fs_io(reads=total_reads, uid=uid)
    return scans


def _save_repo_subdoc(repo_id, subcollection, doc_id, data, uid=None):
    """Persist a report document under `users/{uid}/repo_data/{repo_id}/{subcollection}/{doc_id}`."""
    db = _get_firestore_client()
    if not db:
        return False
    payload = dict(data)
    payload['createdAt'] = datetime.utcnow().isoformat()
    _repo_doc_ref(db, repo_id, uid=uid).collection(subcollection).document(str(doc_id)).set(payload)
    _record_fs_io(writes=1, uid=uid)
    return True


def _get_repo_subdoc(repo_id, subcollection, doc_id, uid=None):
    """Fetch a report document from `users/{uid}/repo_data/{repo_id}/{subcollection}/{doc_id}`."""
    db = _get_firestore_client()
    if not db:
        return None
    doc = _repo_doc_ref(db, repo_id, uid=uid).collection(subcollection).document(str(doc_id)).get()
    _record_fs_io(reads=1, uid=uid)
    return doc.to_dict() if doc.exists else None


def _get_user_subcollection_docs(uid, subcollection, id_field='docId'):
    """List all documents in a repo_data subcollection across a user's repositories."""
    db = _get_firestore_client()
    if not db or not uid:
        return []
    items = []
    total_reads = 0
    try:
        repo_docs = db.collection('users').document(uid).collection('repo_data').stream()
        for repo_doc in repo_docs:
            total_reads += 1
            for item_doc in repo_doc.reference.collection(subcollection).stream():
                total_reads += 1
                items.append({'repoId': repo_doc.id, id_field: item_doc.id, **item_doc.to_dict()})
    finally:
        if total_reads:
            _record_fs_io(reads=total_reads, uid=uid)
    return items


def save_dep_health_report(repo_id, data, uid=None):
    """Save a dependency health report to Firestore (scoped under users/{uid}/repo_data)."""
    return _save_repo_subdoc(repo_id, 'dep_health', 'latest', data, uid=uid)


def get_dep_health_report(repo_id, uid=None):
    """Get the latest dependency health report for a repo (scoped under users/{uid}/repo_data)."""
    return _get_repo_subdoc(repo_id, 'dep_health', 'latest', uid=uid)


def get_user_dep_health_reports(uid):
    """List all saved dependency health reports for a user across connected repo_data docs."""
    return _get_user_subcollection_docs(uid, 'dep_health', id_field='reportId')


def save_coverage_gap_report(repo_id, pr_number, data, uid=None):
    """Save a PR test coverage gap report to Firestore (scoped under users/{uid}/repo_data)."""
    return _save_repo_subdoc(repo_id, 'coverage_gaps', str(pr_number), data, uid=uid)


def get_coverage_gap_report(repo_id, pr_number, uid=None):
    """Get a PR test coverage gap report from Firestore (scoped under users/{uid}/repo_data)."""
    return _get_repo_subdoc(repo_id, 'coverage_gaps', str(pr_number), uid=uid)


def get_user_coverage_gap_reports(uid):
    """List all saved test coverage gap reports for a user across connected repo_data docs."""
    return _get_user_subcollection_docs(uid, 'coverage_gaps', id_field='prNumber')


def save_breaking_change_report(repo_id, pr_number, data, uid=None):
    """Save a PR breaking change report to Firestore (scoped under users/{uid}/repo_data)."""
    return _save_repo_subdoc(repo_id, 'breaking_changes', str(pr_number), data, uid=uid)


def get_breaking_change_report(repo_id, pr_number, uid=None):
    """Get a PR breaking change report from Firestore (scoped under users/{uid}/repo_data)."""
    return _get_repo_subdoc(repo_id, 'breaking_changes', str(pr_number), uid=uid)


def get_user_breaking_change_reports(uid):
    """List all saved breaking change reports for a user across connected repo_data docs."""
    return _get_user_subcollection_docs(uid, 'breaking_changes', id_field='prNumber')


def save_docs(repo_id, doc_id, data, uid=None):
    """Save generated docs to Firestore."""
    db = _get_firestore_client()
    if not db:
        return False
    data['createdAt'] = datetime.utcnow().isoformat()
    _repo_doc_ref(db, repo_id, uid=uid).collection('docs').document(doc_id).set(data)
    _record_fs_io(writes=1, uid=uid)
    return True


def save_triage(repo_id, issue_number, data, uid=None):
    """Save triage results to Firestore."""
    db = _get_firestore_client()
    if not db:
        return False
    data['createdAt'] = datetime.utcnow().isoformat()
    _repo_doc_ref(db, repo_id, uid=uid).collection('triage').document(str(issue_number)).set(data)
    _record_fs_io(writes=1, uid=uid)
    return True


def save_test(repo_id, test_id, data, uid=None):
    """Save generated tests to Firestore."""
    db = _get_firestore_client()
    if not db:
        return False
    data['createdAt'] = datetime.utcnow().isoformat()
    _repo_doc_ref(db, repo_id, uid=uid).collection('tests').document(test_id).set(data)
    _record_fs_io(writes=1, uid=uid)
    return True


def save_health_report(repo_id, report_id, data, uid=None):
    """Save a repo health report to Firestore."""
    db = _get_firestore_client()
    if not db:
        return False
    data['createdAt'] = datetime.utcnow().isoformat()
    _repo_doc_ref(db, repo_id, uid=uid).collection('health_reports').document(report_id).set(data)
    _record_fs_io(writes=1, uid=uid)
    return True


def get_latest_health_report(repo_id, uid=None):
    """Get the most recent health report for a repo."""
    db = _get_firestore_client()
    if not db:
        return None
    docs = (_repo_doc_ref(db, repo_id, uid=uid)
            .collection('health_reports')
            .order_by('createdAt', direction='DESCENDING')
            .limit(1)
            .stream())
    items = list(docs)
    _record_fs_io(reads=max(1, len(items)), uid=uid)
    for doc in items:
        return {'id': doc.id, **doc.to_dict()}
    return None


def clear_github_token(uid):
    """Clear a user's stored GitHub token and evict all token caches."""
    if not uid:
        return False
    invalidate_github_token_cache(uid)
    return create_or_update_user(uid, {'githubTokenEncrypted': '', 'githubLogin': ''})


def invalidate_github_token_cache(uid):
    """Evict cached decrypted/encrypted GitHub tokens and user doc for a user."""
    with _gh_token_cache_lock:
        _gh_token_cache.pop(uid, None)
    with _user_doc_cache_lock:
        _user_doc_cache.pop(uid, None)
    safe_uid = sanitize_cache_segment(uid)
    cache_delete(f"gh_enc_tok:{safe_uid}")


def decrypt_github_token(encrypted):
    """Decrypt an encrypted GitHub token using the configured Fernet/MultiFernet keyring."""
    f = _get_fernet()
    if not f or not encrypted:
        return encrypted
    with timed('fernet_decrypt'):
        return f.decrypt(encrypted.encode() if isinstance(encrypted, str) else encrypted).decode()


def _decrypt_token(encrypted):
    return decrypt_github_token(encrypted)


def get_github_token(uid):
    """
    Get the user's decrypted GitHub token with L1 (in-process LRU) +
    L2 (Redis encrypted-payload) caching so Firestore + Fernet decrypt
    do not run on every request.
    """
    from apps.core.local_dev import local_dev_enabled
    if local_dev_enabled('LOCAL_FAKE_GITHUB'):
        # Local-only: a fake token paired with the fake GitHub client.
        return 'local-fake-github-token'
    now = time.time()
    with _gh_token_cache_lock:
        entry = _gh_token_cache.get(uid)
        if entry is not None:
            exp_at, token = entry
            if exp_at > now:
                _gh_token_cache.move_to_end(uid)
                return token
            _gh_token_cache.pop(uid, None)

    encrypted = None
    safe_uid = sanitize_cache_segment(uid)
    redis_cached = cache_get_json(f"gh_enc_tok:{safe_uid}")
    if isinstance(redis_cached, dict) and redis_cached.get('enc'):
        encrypted = redis_cached['enc']
    else:
        user = get_user(uid)
        if not user or not user.get('githubTokenEncrypted'):
            return None
        encrypted = user['githubTokenEncrypted']
        cache_set_json(f"gh_enc_tok:{safe_uid}", {'enc': encrypted}, _GH_TOKEN_TTL)

    try:
        token = _decrypt_token(encrypted)
    except Exception as e:
        logger.error(f"Failed to decrypt GitHub token: {e}")
        return None

    if token:
        with _gh_token_cache_lock:
            _gh_token_cache[uid] = (now + _GH_TOKEN_TTL, token)
            _gh_token_cache.move_to_end(uid)
            while len(_gh_token_cache) > _GH_TOKEN_CACHE_MAX:
                _gh_token_cache.popitem(last=False)

    return token


def encrypt_github_token(token):
    """Encrypt a GitHub token for storage."""
    f = _get_fernet()
    if not f:
        return token  # Store in plaintext in dev mode

    try:
        return f.encrypt(token.encode()).decode()
    except Exception as e:
        logger.error(f"Failed to encrypt GitHub token: {e}")
        return token


# ── Realtime Database Operations ──────────────────────────────────

def _job_status_path(repo_id, job_id, uid=None):
    safe_repo = validate_rtdb_segment(str(repo_id))
    safe_job = validate_rtdb_segment(str(job_id))
    if uid:
        safe_uid = validate_rtdb_segment(str(uid))
        return f'job_status/{safe_uid}/{safe_repo}/{safe_job}'
    return f'job_status/{safe_repo}/{safe_job}'


def update_job_status(repo_id, job_id, status, percent=0, message=None, uid=None):
    """Update job progress in Realtime Database (scoped by uid when provided)."""
    ref = _get_rtdb_ref()
    if not ref:
        logger.warning("RTDB not available, skipping job status update")
        return

    data = {
        'status': status,
        'percent': percent,
        'updatedAt': datetime.utcnow().isoformat(),
    }
    if uid:
        data['uid'] = uid
    if message:
        data['message'] = message

    try:
        with timed('rtdb_update'):
            ref.child(_job_status_path(repo_id, job_id, uid=uid)).update(data)
    except Exception as e:
        logger.warning(f"Failed to update job status in RTDB: {e}")


def get_job_status(uid, repo_id, job_id):
    """Read a user's job progress from Realtime Database."""
    if not uid:
        return None
    ref = _get_rtdb_ref()
    if not ref:
        return None
    try:
        with timed('rtdb_get'):
            val = ref.child(_job_status_path(repo_id, job_id, uid=uid)).get()
        return val if isinstance(val, dict) else None
    except Exception as e:
        logger.warning(f"Failed to read job status from RTDB: {e}")
        return None


def clear_job_status(repo_id, job_id, uid=None):
    """Clear a job status node from Realtime Database after completion."""
    ref = _get_rtdb_ref()
    if not ref:
        return

    try:
        with timed('rtdb_clear'):
            ref.child(_job_status_path(repo_id, job_id, uid=uid)).delete()
    except Exception as e:
        logger.warning(f"Failed to clear job status from RTDB: {e}")


def clear_user_redis_data(uid):
    """Remove all user-scoped Redis keys (tokens, SWR repos, AI caches, job records) and local caches."""
    if not uid:
        return False
    with _gh_token_cache_lock:
        _gh_token_cache.pop(uid, None)
    with _user_doc_cache_lock:
        _user_doc_cache.pop(uid, None)
    with _user_repos_cache_lock:
        _user_repos_cache.pop(uid, None)
    safe_uid = sanitize_cache_segment(uid)
    cache_delete(f"gh_enc_tok:{safe_uid}")
    cache_delete(f"repos_swr:{safe_uid}")
    cache_delete(f"repos_lock:{safe_uid}")

    try:
        from apps.core import scan_utils
        uid_str = str(uid)
        with scan_utils._job_record_lock:
            to_del = [k for k in scan_utils._local_job_records if k[0] == uid_str]
            for k in to_del:
                scan_utils._local_job_records.pop(k, None)
    except Exception as exc:
        logger.warning(f"Failed to clear local job records for uid={uid}: {exc}")

    from apps.core.redis_client import get_redis, cache_delete_many
    r = get_redis()
    if not r:
        return True

    try:
        pattern_uid = validate_safe_uid(uid)
    except ValueError:
        logger.warning('Skipping Redis wildcard key cleanup for unsafe user identifier')
        return True

    keys_to_delete = []
    for pattern in (f"ai_cache:*:{pattern_uid}:*", f"job_rec:{pattern_uid}:*"):
        try:
            if hasattr(r, 'scan_iter'):
                keys_to_delete.extend(list(r.scan_iter(match=pattern, count=100) or []))
            elif hasattr(r, 'keys'):
                keys_to_delete.extend(list(r.keys(pattern) or []))
        except Exception as exc:
            logger.warning(f"Redis key scan failed for pattern={pattern}: {exc}")
    if keys_to_delete:
        cache_delete_many(keys_to_delete)
    return True


def clear_user_rtdb_data(uid):
    """Remove all RTDB job_status and presence entries belonging to uid."""
    if not uid:
        return
    ref = _get_rtdb_ref()
    if not ref:
        return
    try:
        ref.child(f'job_status/{uid}').delete()
        presence_snapshot = ref.child('presence').get() or {}
        if isinstance(presence_snapshot, dict):
            for repo_key in presence_snapshot.keys():
                ref.child(f'presence/{repo_key}/{uid}').delete()
    except Exception as e:
        logger.warning(f"Failed to clear RTDB data for uid={uid}: {e}")
