# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
GitHub REST API client wrapper.

Provides connection-pooled HTTP requests via a module-level `requests.Session`,
conditional ETag/If-None-Match support, and Redis caching.
"""
import hashlib
import json
import logging
import os
import threading
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from django.conf import settings
from apps.core.http_safety import ResponseTooLargeError, get_outbound_timeout, read_bounded_json
from apps.core.local_dev import local_dev_enabled
from apps.core.redis_client import get_redis, cache_get_json, cache_set_json
from apps.core.timing import timed
from apps.github_integration.url_safety import (
    ALLOWED_GITHUB_HOSTS,
    ensure_no_redirect_response,
    validate_github_file_path,
    validate_github_owner_or_repo,
    validate_github_ref,
    validate_outbound_url,
)

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
CACHE_TTL = 60  # seconds
DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MiB


def get_github_request_timeout() -> float:
    """Return bounded GitHub outbound HTTP timeout in seconds ([1.0, 60.0])."""
    return get_outbound_timeout('GITHUB_REQUEST_TIMEOUT', 15.0)


def get_max_response_bytes() -> int:
    """Return the maximum permitted GitHub JSON response size in bytes."""
    raw = os.getenv('GITHUB_MAX_RESPONSE_BYTES')
    if raw is not None and raw.strip() != '':
        try:
            return max(1024, int(raw.strip()))
        except ValueError:
            pass
    return DEFAULT_MAX_RESPONSE_BYTES


class GitHubAPIError(Exception):
    """Base error for GitHub REST failures."""
    def __init__(self, message, status_code=500, code='GITHUB_API_ERROR'):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class GitHubTokenExpiredError(GitHubAPIError):
    """Raised when GitHub rejects the OAuth token with 401 Unauthorized."""
    def __init__(self, message='Your GitHub token has expired or been revoked. Please reconnect GitHub.'):
        super().__init__(message, status_code=401, code='GITHUB_TOKEN_EXPIRED')


class GitHubRateLimitError(GitHubAPIError):
    """Raised when GitHub returns 403/429 due to API rate limiting."""
    def __init__(self, retry_after=60, reset_at=None):
        msg = f'GitHub API rate limit exceeded. Retry in {retry_after}s.'
        super().__init__(msg, status_code=429, code='GITHUB_RATE_LIMIT')
        self.retry_after = int(retry_after)
        self.reset_at = reset_at


class GitHubOrgRestrictionError(GitHubAPIError):
    """Raised when a GitHub organization blocks third-party OAuth apps pending admin approval."""
    def __init__(self, approval_url='', message=None):
        default_msg = (
            'Access to one or more repositories is restricted by GitHub organization OAuth app policy. '
            'Request or grant organization approval and refresh.'
        )
        super().__init__(message or default_msg, status_code=403, code='GITHUB_ORG_APPROVAL_REQUIRED')
        self.approval_url = approval_url


class GitHubPermissionError(GitHubAPIError):
    """Raised on 403/404 repository scope or permission errors."""
    def __init__(self, message='Insufficient GitHub permissions for this repository.', status_code=403):
        super().__init__(message, status_code=status_code, code='GITHUB_PERMISSION_ERROR')


def _extract_sso_url(response):
    sso = response.headers.get('X-GitHub-SSO') or response.headers.get('x-github-sso') or ''
    if 'url=' in sso:
        for part in sso.split(';'):
            part = part.strip()
            if part.startswith('url='):
                return part[4:].strip()
    client_id = getattr(settings, 'GITHUB_CLIENT_ID', '') or os.getenv('GITHUB_CLIENT_ID', '')
    if client_id:
        return f'https://github.com/settings/connections/applications/{client_id}'
    return 'https://github.com/settings/applications'


def _raise_github_error(response):
    """Inspect a non-2xx GitHub HTTP response and raise a structured domain error."""
    if 200 <= response.status_code < 300:
        return

    body_text = ''
    try:
        payload = response.json()
        body_text = str(payload.get('message', ''))
    except Exception:
        body_text = (response.text or '')[:300]

    lower = body_text.lower()
    if response.status_code == 401:
        raise GitHubTokenExpiredError()

    if response.status_code in (403, 429):
        remaining = response.headers.get('X-RateLimit-Remaining') or response.headers.get('x-ratelimit-remaining')
        retry_after_hdr = response.headers.get('Retry-After') or response.headers.get('retry-after')
        reset_hdr = response.headers.get('X-RateLimit-Reset') or response.headers.get('x-ratelimit-reset')

        if response.status_code == 429 or remaining == '0' or 'rate limit' in lower:
            retry_after = 60
            reset_at = None
            if retry_after_hdr and str(retry_after_hdr).isdigit():
                retry_after = max(1, int(retry_after_hdr))
            elif reset_hdr and str(reset_hdr).isdigit():
                reset_at = int(reset_hdr)
                retry_after = max(1, reset_at - int(time.time()))
            raise GitHubRateLimitError(retry_after=retry_after, reset_at=reset_at)

        if 'oauth app access restrictions' in lower or 'x-github-sso' in {k.lower() for k in response.headers}:
            raise GitHubOrgRestrictionError(approval_url=_extract_sso_url(response))

        raise GitHubPermissionError(body_text or 'GitHub access denied for this resource.', status_code=403)

    if response.status_code == 404:
        raise GitHubPermissionError(
            'Repository or resource not found (or requires `repo` scope for private repositories).',
            status_code=404,
        )

    if response.status_code == 422:
        raise GitHubAPIError(
            body_text or 'GitHub could not process this PR diff or repository reference (too large or invalid).',
            status_code=422,
            code='GITHUB_UNPROCESSABLE',
        )

    response.raise_for_status()

_session_lock = threading.Lock()
_session = None


def get_session():
    """Return a module-level requests.Session with keep-alive connection pooling."""
    global _session
    if _session is not None:
        return _session

    with _session_lock:
        if _session is not None:
            return _session
        session = requests.Session()
        retry = Retry(
            total=2,
            backoff_factor=0.2,
            status_forcelist=[502, 503, 504],
            allowed_methods=["GET", "HEAD"],
        )
        adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=retry)
        session.adapters.pop("http://", None)
        session.mount("https://", adapter)
        _session = session
        return _session


def _validate_github_url(url):
    return validate_outbound_url(url, allowed_hosts=ALLOWED_GITHUB_HOSTS)


def _positive_int(value, field_name):
    if isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}")
    num = int(value)
    if num < 1:
        raise ValueError(f"Invalid {field_name}")
    return num


def _get_redis():
    """Return the shared Redis client singleton."""
    return get_redis()


def _cache_key(method, url, token="", params=None):
    """Generate a token-scoped cache key for a GitHub API request."""
    tok_scope = hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:16]
    raw = f"{tok_scope}:{method}:{url}:{json.dumps(params or {}, sort_keys=True)}"
    return f"gh_cache:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def _cached_get(url, token, params=None):
    """GET with Redis caching and pooled keep-alive session."""
    _validate_github_url(url)
    key = _cache_key("GET", url, token=token, params=params)
    cached = cache_get_json(key)
    if cached is not None:
        logger.debug(f"Cache hit: {url}")
        return cached

    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    session = get_session()
    timeout = get_github_request_timeout()
    with timed('github_api', desc=url.replace(GITHUB_API_BASE, '')):
        response = session.get(url, headers=headers, params=params, timeout=timeout, allow_redirects=False)
    ensure_no_redirect_response(response)
    _raise_github_error(response)
    try:
        data = read_bounded_json(response, max_bytes=get_max_response_bytes())
    except ResponseTooLargeError as exc:
        raise GitHubAPIError(str(exc), status_code=502, code='GITHUB_RESPONSE_TOO_LARGE') from exc

    cache_set_json(key, data, CACHE_TTL)
    return data


def _github_request(method, url, token, data=None, headers_extra=None):
    """Make an authenticated GitHub API request (no caching)."""
    _validate_github_url(url)
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    if headers_extra:
        headers.update(headers_extra)

    session = get_session()
    timeout = get_github_request_timeout()
    with timed('github_api', desc=f"{method} {url.replace(GITHUB_API_BASE, '')}"):
        response = session.request(
            method, url, headers=headers, json=data, timeout=timeout, allow_redirects=False
        )
    ensure_no_redirect_response(response)
    _raise_github_error(response)
    if response.status_code == 204:
        return {}
    return response.json()


# ── Repository Operations ─────────────────────────────────────

def list_user_repos_page(token, page=1, per_page=100, etag=None):
    """
    Fetch one page of user repos from GitHub with optional ETag conditional request.

    Returns:
        tuple: (repos_list_or_None, new_etag, has_next, status_code)
    """
    if local_dev_enabled('LOCAL_FAKE_GITHUB'):
        from apps.github_integration import local_fake_github as fake
        repos = fake.user_repos() if int(page) == 1 else []
        return repos, '"local-fake-etag"', False, 200
    url = f"{GITHUB_API_BASE}/user/repos"
    _validate_github_url(url)
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    if etag:
        headers["If-None-Match"] = etag

    params = {"per_page": per_page, "sort": "updated", "page": page}
    session = get_session()
    timeout = get_github_request_timeout()
    with timed('github_api', desc=f"/user/repos?page={page}"):
        response = session.get(url, headers=headers, params=params, timeout=timeout, allow_redirects=False)

    ensure_no_redirect_response(response, allow_304=True)
    if response.status_code == 304:
        return None, etag, False, 304

    _raise_github_error(response)
    new_etag = response.headers.get("ETag") or response.headers.get("etag")
    link_header = response.headers.get("Link") or response.headers.get("link") or ""
    has_next = 'rel="next"' in link_header
    return response.json(), new_etag, has_next, response.status_code


def list_user_repos(token, per_page=100):
    """List all repos accessible to the authenticated user (first page)."""
    if local_dev_enabled('LOCAL_FAKE_GITHUB'):
        from apps.github_integration import local_fake_github as fake
        return fake.user_repos()
    url = f"{GITHUB_API_BASE}/user/repos"
    return _cached_get(url, token, {"per_page": per_page, "sort": "updated"})


def get_repo(token, owner, repo):
    """Get details of a specific repository."""
    if local_dev_enabled('LOCAL_FAKE_GITHUB'):
        from apps.github_integration import local_fake_github as fake
        return fake.repo()
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}"
    return _cached_get(url, token)


def get_repo_tree(token, owner, repo, ref="main"):
    """Get the file tree of a repository."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    clean_ref = validate_github_ref(ref, 'ref')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/git/trees/{clean_ref}"
    return _cached_get(url, token, {"recursive": "1"})


def get_file_content(token, owner, repo, path, ref="main"):
    """Get the content of a specific file."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    clean_path = validate_github_file_path(path)
    clean_ref = validate_github_ref(ref, 'ref')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/contents/{clean_path}"
    data = _cached_get(url, token, {"ref": clean_ref})
    if data.get("encoding") == "base64":
        import base64
        data["decoded_content"] = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    return data


# ── Pull Request Operations ───────────────────────────────────

def list_pull_requests(token, owner, repo, state="open", per_page=30, page=1, sort=None, direction=None):
    """List pull requests for a repository."""
    if local_dev_enabled('LOCAL_FAKE_GITHUB'):
        from apps.github_integration import local_fake_github as fake
        return fake.pull_requests(page=page, per_page=per_page)
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    bounded_per_page = max(1, min(100, int(per_page)))
    bounded_page = max(1, int(page))
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/pulls"
    params = {"state": state, "per_page": bounded_per_page}
    if bounded_page > 1:
        params["page"] = bounded_page
    if sort:
        params["sort"] = str(sort)
    if direction:
        params["direction"] = str(direction)
    return _cached_get(url, token, params)


def list_all_pull_requests(
    token,
    owner,
    repo,
    state="open",
    per_page=100,
    max_pages=10,
    sort="updated",
    direction="desc",
    deadline=None,
):
    """
    Paginate through all pull requests sorted by `sort`/`direction` (default:
    most recently updated first), up to `max_pages` pages and optional `deadline`.

    Returns `(pull_requests, truncated)` where `truncated` is True when the final
    fetched page was full, the deadline elapsed, or a later page failed (e.g.
    GitHub rate limit or transient error) — so callers display partial counts.
    """
    bounded_per_page = max(1, min(100, int(per_page)))
    bounded_max_pages = max(1, int(max_pages))
    items = []
    truncated = False
    for page in range(1, bounded_max_pages + 1):
        if page > 1 and deadline is not None and time.monotonic() >= float(deadline):
            logger.warning('Stopping PR pagination for %s/%s at page %d: deadline reached', owner, repo, page)
            truncated = True
            break
        try:
            batch = list_pull_requests(
                token,
                owner,
                repo,
                state=state,
                per_page=bounded_per_page,
                page=page,
                sort=sort,
                direction=direction,
            ) or []
        except Exception as exc:
            if page == 1 or isinstance(
                exc, (GitHubTokenExpiredError, GitHubPermissionError, GitHubOrgRestrictionError)
            ):
                raise
            if isinstance(exc, GitHubAPIError) and getattr(exc, 'status_code', None) in (401, 403, 404):
                raise
            logger.warning(
                'PR pagination stopped early for %s/%s at page %d (%s); returning partial count',
                owner,
                repo,
                page,
                type(exc).__name__,
            )
            truncated = True
            break
        items.extend(batch)
        if len(batch) < bounded_per_page:
            break
        if page == bounded_max_pages:
            truncated = True
    return items, truncated


def get_pull_request(token, owner, repo, pr_number):
    """Get a specific pull request."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    num = _positive_int(pr_number, 'pr_number')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/pulls/{num}"
    return _cached_get(url, token)


def get_pr_diff(token, owner, repo, pr_number, max_bytes=2 * 1024 * 1024):
    """Get the diff of a pull request with a bounded streaming download cap."""
    if local_dev_enabled('LOCAL_FAKE_GITHUB'):
        from apps.github_integration import local_fake_github as fake
        return fake.pr_diff(pr_number)
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    num = _positive_int(pr_number, 'pr_number')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/pulls/{num}"
    _validate_github_url(url)
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3.diff",
    }
    session = get_session()
    timeout = get_github_request_timeout()
    with timed('github_api', desc=f"/repos/{clean_owner}/{clean_repo}/pulls/{num} diff"):
        response = session.get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=False)
        try:
            ensure_no_redirect_response(response)
            _raise_github_error(response)
            iter_fn = getattr(response, 'iter_content', None)
            if callable(iter_fn):
                chunks = []
                total = 0
                for chunk in iter_fn(chunk_size=65536):
                    if not isinstance(chunk, (bytes, bytearray)):
                        return response.text
                    if not chunk:
                        continue
                    remaining = max_bytes - total
                    if remaining <= 0:
                        break
                    if len(chunk) > remaining:
                        chunks.append(bytes(chunk[:remaining]))
                        break
                    chunks.append(bytes(chunk))
                    total += len(chunk)
                if chunks:
                    return b"".join(chunks).decode("utf-8", errors="replace")
            return response.text
        finally:
            close_fn = getattr(response, 'close', None)
            if callable(close_fn):
                close_fn()


def get_pr_files(token, owner, repo, pr_number):
    """Get the list of files changed in a PR."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    num = _positive_int(pr_number, 'pr_number')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/pulls/{num}/files"
    return _cached_get(url, token, {"per_page": 100})


def post_pr_review(token, owner, repo, pr_number, body, comments=None, event="COMMENT"):
    """Post a review on a pull request."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    num = _positive_int(pr_number, 'pr_number')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/pulls/{num}/reviews"
    data = {
        "body": body,
        "event": event,
    }
    if comments:
        data["comments"] = comments
    return _github_request("POST", url, token, data)


# ── Issue Operations ──────────────────────────────────────────

def list_issues(token, owner, repo, state="open", per_page=30, page=1):
    """List issues for a repository."""
    if local_dev_enabled('LOCAL_FAKE_GITHUB'):
        from apps.github_integration import local_fake_github as fake
        return fake.issues(page=page, per_page=per_page)
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    bounded_per_page = max(1, min(100, int(per_page)))
    bounded_page = max(1, int(page))
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/issues"
    params = {"state": state, "per_page": bounded_per_page}
    if bounded_page > 1:
        params["page"] = bounded_page
    return _cached_get(url, token, params)


def list_all_issues(token, owner, repo, state="open", per_page=100, max_pages=10, deadline=None):
    """
    Paginate through all non-PR issues (up to `max_pages` pages and optional `deadline`).

    Uses the unfiltered batch size to detect the final page so mixed PR entries
    on GitHub's /issues endpoint never truncate real issue counts prematurely.
    If a later page fails (e.g. rate limit or transient error) or the deadline
    elapses, returns already-fetched issues with `truncated=True`.
    """
    bounded_per_page = max(1, min(100, int(per_page)))
    bounded_max_pages = max(1, int(max_pages))
    items = []
    truncated = False
    for page in range(1, bounded_max_pages + 1):
        if page > 1 and deadline is not None and time.monotonic() >= float(deadline):
            logger.warning('Stopping issue pagination for %s/%s at page %d: deadline reached', owner, repo, page)
            truncated = True
            break
        try:
            batch = list_issues(
                token, owner, repo, state=state, per_page=bounded_per_page, page=page,
            ) or []
        except Exception as exc:
            if page == 1 or isinstance(
                exc, (GitHubTokenExpiredError, GitHubPermissionError, GitHubOrgRestrictionError)
            ):
                raise
            if isinstance(exc, GitHubAPIError) and getattr(exc, 'status_code', None) in (401, 403, 404):
                raise
            logger.warning(
                'Issue pagination stopped early for %s/%s at page %d (%s); returning partial count',
                owner,
                repo,
                page,
                type(exc).__name__,
            )
            truncated = True
            break
        items.extend(i for i in batch if isinstance(i, dict) and 'pull_request' not in i)
        if len(batch) < bounded_per_page:
            break
        if page == bounded_max_pages:
            truncated = True
    return items, truncated


def get_issue(token, owner, repo, issue_number):
    """Get a specific issue."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    num = _positive_int(issue_number, 'issue_number')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/issues/{num}"
    return _cached_get(url, token)


def add_issue_labels(token, owner, repo, issue_number, labels):
    """Add labels to an issue."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    num = _positive_int(issue_number, 'issue_number')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/issues/{num}/labels"
    return _github_request("POST", url, token, {"labels": labels})


def post_issue_comment(token, owner, repo, issue_number, body):
    """Post a comment on an issue."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    num = _positive_int(issue_number, 'issue_number')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/issues/{num}/comments"
    return _github_request("POST", url, token, {"body": body})


# ── Commit Operations ─────────────────────────────────────────

def list_commits(token, owner, repo, path=None, per_page=30, sha=None):
    """List commits for a repository, optionally filtered by path."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/commits"
    params = {"per_page": per_page}
    if path:
        params["path"] = path
    if sha:
        params["sha"] = sha
    return _cached_get(url, token, params)


def get_commits_between(token, owner, repo, base, head):
    """Get commits between two refs."""
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    clean_base = validate_github_ref(base, 'base')
    clean_head = validate_github_ref(head, 'head')
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/compare/{clean_base}...{clean_head}"
    return _cached_get(url, token)


# ── File Creation ─────────────────────────────────────────────

def create_or_update_file(token, owner, repo, path, content, message, branch="main", sha=None):
    """Create or update a file in a repository."""
    import base64
    clean_owner = validate_github_owner_or_repo(owner, 'owner')
    clean_repo = validate_github_owner_or_repo(repo, 'repo')
    clean_path = validate_github_file_path(path)
    url = f"{GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/contents/{clean_path}"
    data = {
        "message": message,
        "content": base64.b64encode(content.encode()).decode(),
        "branch": branch,
    }
    if sha:
        data["sha"] = sha
    return _github_request("PUT", url, token, data)
