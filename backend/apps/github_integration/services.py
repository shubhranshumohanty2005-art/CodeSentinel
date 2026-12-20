# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
GitHub repository listing service with Redis SWR caching, ETag 304 support,
stampede locking, and background pagination.
"""
from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time
from apps.core import firestore_client as db
from apps.core.redis_client import (
    acquire_lock,
    cache_delete,
    cache_get_json,
    cache_set_json,
    release_lock,
)
from . import github_client as gh
from .url_safety import validate_safe_uid

logger = logging.getLogger(__name__)

REPOS_FRESH_TTL = 300   # 5 minutes fresh window
REPOS_STALE_TTL = 1800  # 30 minutes total Redis retention for SWR
MAX_EXTRA_PAGES = 10    # Cap background pagination at 1000 repos

# In-process fallback store when Redis is unavailable (e.g. local dev/tests)
_local_lock = threading.Lock()
_local_repo_cache = {}


def _cache_key(uid):
    safe_uid = validate_safe_uid(uid)
    return f"repos_swr:{safe_uid}"


def _lock_key(uid):
    safe_uid = validate_safe_uid(uid)
    return f"repos_lock:{safe_uid}"


def _read_cache(uid):
    data = cache_get_json(_cache_key(uid))
    if data is not None:
        return data
    with _local_lock:
        entry = _local_repo_cache.get(uid)
        if entry and entry.get('expires_at', 0) > time.time():
            return entry
    return None


def _write_cache(uid, repos, etag, fresh_until):
    payload = {
        'repos': repos,
        'etag': etag,
        'fresh_until': fresh_until,
        'expires_at': time.time() + REPOS_STALE_TTL,
    }
    cache_set_json(_cache_key(uid), payload, REPOS_STALE_TTL)
    with _local_lock:
        _local_repo_cache[uid] = payload


def invalidate_user_repos_cache(uid):
    """Delete cached repos for a user (used on disconnect/account deletion)."""
    cache_delete(_cache_key(uid))
    with _local_lock:
        _local_repo_cache.pop(uid, None)


def update_repo_connection_in_cache(uid, repo_id, connected):
    """Update the `connected` flag in-place in the cached repo list."""
    cached = _read_cache(uid)
    if not cached:
        return
    repo_id_str = str(repo_id)
    updated_repos = [
        {**r, 'connected': connected} if str(r.get('id')) == repo_id_str else r
        for r in cached.get('repos', [])
    ]
    _write_cache(uid, updated_repos, cached.get('etag'), cached.get('fresh_until', time.time() + REPOS_FRESH_TTL))


def _slim_repo(repo, connected_ids):
    """Project a GitHub repo payload to the minimal fields required by the UI."""
    repo_id = str(repo['id'])
    return {
        'id': repo_id,
        'full_name': repo['full_name'],
        'private': bool(repo.get('private', False)),
        'default_branch': repo.get('default_branch', 'main'),
        'updated_at': repo.get('updated_at', ''),
        'connected': repo_id in connected_ids,
    }


def _fetch_connected_ids(uid):
    connected = db.get_user_repos(uid)
    return {str(r['id']) for r in connected}


def _fetch_remaining_pages_and_merge(uid, token, initial_repos, etag, connected_ids):
    """Fetch pages 2..N in the background and merge into the cached list."""
    try:
        all_repos = list(initial_repos)
        seen_ids = {r['id'] for r in all_repos}
        page = 2
        has_next = True

        while has_next and page <= MAX_EXTRA_PAGES:
            page_repos, _, has_next, status = gh.list_user_repos_page(
                token, page=page, per_page=100
            )
            if status == 304 or not page_repos:
                break
            for raw in page_repos:
                slim = _slim_repo(raw, connected_ids)
                if slim['id'] not in seen_ids:
                    seen_ids.add(slim['id'])
                    all_repos.append(slim)
            if len(page_repos) < 100:
                break
            page += 1

        if len(all_repos) > len(initial_repos):
            _write_cache(uid, all_repos, etag, time.time() + REPOS_FRESH_TTL)
            logger.info(f"Background pagination merged {len(all_repos)} repos for uid={uid}")
    except gh.GitHubTokenExpiredError:
        db.clear_github_token(uid)
        invalidate_user_repos_cache(uid)
        logger.warning(f"Background pagination stopped: expired GitHub token cleared for uid={uid}")
    except gh.GitHubRateLimitError as e:
        logger.warning(
            f"Background pagination stopped cleanly on GitHub rate limit for uid={uid}: "
            f"retry_after={e.retry_after}s"
        )
    except Exception as e:
        logger.warning(f"Background repo pagination failed for uid={uid}: {e}")


def _fetch_and_cache(uid, token, cached_etag=None, prev_repos=None):
    """
    Fetch page 1 from GitHub (with ETag if available) + connected IDs in parallel,
    write fresh entry to cache, and kick off background pagination if needed.
    """
    with ThreadPoolExecutor(max_workers=2) as executor:
        gh_future = executor.submit(
            gh.list_user_repos_page, token, page=1, per_page=100, etag=cached_etag
        )
        conn_future = executor.submit(_fetch_connected_ids, uid)
        repos_raw, new_etag, has_next, status = gh_future.result()
        connected_ids = conn_future.result()

    now = time.time()
    if status == 304 and prev_repos is not None:
        # Conditional hit: refresh TTL and connection flags without counting against rate limit
        refreshed = [
            {**r, 'connected': str(r['id']) in connected_ids}
            for r in prev_repos
        ]
        _write_cache(uid, refreshed, cached_etag or new_etag, now + REPOS_FRESH_TTL)
        return refreshed, True

    slim_repos = [_slim_repo(r, connected_ids) for r in (repos_raw or [])]
    _write_cache(uid, slim_repos, new_etag, now + REPOS_FRESH_TTL)

    if has_next and len(slim_repos) >= 100:
        t = threading.Thread(
            target=_fetch_remaining_pages_and_merge,
            args=(uid, token, slim_repos, new_etag, connected_ids),
            daemon=True,
        )
        t.start()

    return slim_repos, False


def _refresh_in_background(uid, token, cached_etag, prev_repos, lock_token):
    try:
        _fetch_and_cache(uid, token, cached_etag=cached_etag, prev_repos=prev_repos)
    except Exception as e:
        logger.warning(f"Background SWR refresh failed for uid={uid}: {e}")
    finally:
        release_lock(_lock_key(uid), lock_token)


def get_repos_for_user(uid, token):
    """
    Return the user's GitHub repositories using stale-while-revalidate caching.

    Returns:
        dict: { 'repos': list, 'cache_status': 'hit'|'stale'|'miss'|'not_modified' }
    """
    now = time.time()
    cached = _read_cache(uid)

    if cached is not None:
        fresh_until = float(cached.get('fresh_until', 0))
        if now < fresh_until:
            return {'repos': cached['repos'], 'cache_status': 'hit'}

        # Stale-while-revalidate: serve stale immediately, refresh once under lock
        lock_token = acquire_lock(_lock_key(uid), ttl_seconds=30)
        if lock_token:
            t = threading.Thread(
                target=_refresh_in_background,
                args=(uid, token, cached.get('etag'), cached.get('repos'), lock_token),
                daemon=True,
            )
            t.start()
        return {'repos': cached['repos'], 'cache_status': 'stale'}

    # Cold cache miss: acquire stampede lock
    lock_token = acquire_lock(_lock_key(uid), ttl_seconds=30)
    if not lock_token:
        # Another worker/request is currently populating the cache; wait briefly
        for _ in range(20):
            time.sleep(0.1)
            populated = _read_cache(uid)
            if populated is not None:
                return {'repos': populated['repos'], 'cache_status': 'hit'}
        lock_token = acquire_lock(_lock_key(uid), ttl_seconds=30)

    try:
        repos, not_modified = _fetch_and_cache(uid, token)
        return {
            'repos': repos,
            'cache_status': 'not_modified' if not_modified else 'miss',
        }
    except gh.GitHubTokenExpiredError:
        db.clear_github_token(uid)
        invalidate_user_repos_cache(uid)
        raise
    finally:
        if lock_token:
            release_lock(_lock_key(uid), lock_token)


def warm_repos_cache_async(uid, token=None):
    """Prefetch and warm the repo cache in a background thread right after login."""
    def _warm():
        try:
            tok = token or db.get_github_token(uid)
            if tok:
                get_repos_for_user(uid, tok)
        except Exception as e:
            logger.debug(f"Repo cache warm failed for uid={uid}: {e}")

    t = threading.Thread(target=_warm, daemon=True)
    t.start()
