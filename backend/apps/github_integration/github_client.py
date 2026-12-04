"""
GitHub REST API client wrapper.

Provides connection-pooled HTTP requests via a module-level `requests.Session`,
conditional ETag/If-None-Match support, and Redis caching.
"""
import hashlib
import json
import logging
import threading
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from django.conf import settings
from apps.core.redis_client import get_redis, cache_get_json, cache_set_json
from apps.core.timing import timed

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
CACHE_TTL = 60  # seconds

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
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _session = session
        return _session


def _get_redis():
    """Return the shared Redis client singleton."""
    return get_redis()


def _cache_key(method, url, token="", params=None):
    """Generate a token-scoped cache key for a GitHub API request."""
    tok_scope = hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:16]
    raw = f"{tok_scope}:{method}:{url}:{json.dumps(params or {}, sort_keys=True)}"
    return f"gh_cache:{hashlib.md5(raw.encode()).hexdigest()}"


def _cached_get(url, token, params=None):
    """GET with Redis caching and pooled keep-alive session."""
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
    with timed('github_api', desc=url.replace(GITHUB_API_BASE, '')):
        response = session.get(url, headers=headers, params=params, timeout=30)
    response.raise_for_status()
    data = response.json()

    cache_set_json(key, data, CACHE_TTL)
    return data


def _github_request(method, url, token, data=None, headers_extra=None):
    """Make an authenticated GitHub API request (no caching)."""
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    if headers_extra:
        headers.update(headers_extra)

    session = get_session()
    with timed('github_api', desc=f"{method} {url.replace(GITHUB_API_BASE, '')}"):
        response = session.request(
            method, url, headers=headers, json=data, timeout=30
        )
    response.raise_for_status()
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
    url = f"{GITHUB_API_BASE}/user/repos"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    if etag:
        headers["If-None-Match"] = etag

    params = {"per_page": per_page, "sort": "updated", "page": page}
    session = get_session()
    with timed('github_api', desc=f"/user/repos?page={page}"):
        response = session.get(url, headers=headers, params=params, timeout=15)

    if response.status_code == 304:
        return None, etag, False, 304

    response.raise_for_status()
    new_etag = response.headers.get("ETag") or response.headers.get("etag")
    link_header = response.headers.get("Link") or response.headers.get("link") or ""
    has_next = 'rel="next"' in link_header
    return response.json(), new_etag, has_next, response.status_code


def list_user_repos(token, per_page=100):
    """List all repos accessible to the authenticated user (first page)."""
    url = f"{GITHUB_API_BASE}/user/repos"
    return _cached_get(url, token, {"per_page": per_page, "sort": "updated"})


def get_repo(token, owner, repo):
    """Get details of a specific repository."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}"
    return _cached_get(url, token)


def get_repo_tree(token, owner, repo, ref="main"):
    """Get the file tree of a repository."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/git/trees/{ref}"
    return _cached_get(url, token, {"recursive": "1"})


def get_file_content(token, owner, repo, path, ref="main"):
    """Get the content of a specific file."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{path}"
    data = _cached_get(url, token, {"ref": ref})
    if data.get("encoding") == "base64":
        import base64
        data["decoded_content"] = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    return data


# ── Pull Request Operations ───────────────────────────────────

def list_pull_requests(token, owner, repo, state="open"):
    """List pull requests for a repository."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls"
    return _cached_get(url, token, {"state": state, "per_page": 30})


def get_pull_request(token, owner, repo, pr_number):
    """Get a specific pull request."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}"
    return _cached_get(url, token)


def get_pr_diff(token, owner, repo, pr_number):
    """Get the diff of a pull request."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3.diff",
    }
    session = get_session()
    with timed('github_api', desc=f"/repos/{owner}/{repo}/pulls/{pr_number} diff"):
        response = session.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    return response.text


def get_pr_files(token, owner, repo, pr_number):
    """Get the list of files changed in a PR."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}/files"
    return _cached_get(url, token, {"per_page": 100})


def post_pr_review(token, owner, repo, pr_number, body, comments=None, event="COMMENT"):
    """Post a review on a pull request."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{pr_number}/reviews"
    data = {
        "body": body,
        "event": event,
    }
    if comments:
        data["comments"] = comments
    return _github_request("POST", url, token, data)


# ── Issue Operations ──────────────────────────────────────────

def list_issues(token, owner, repo, state="open", per_page=30):
    """List issues for a repository."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/issues"
    return _cached_get(url, token, {"state": state, "per_page": per_page})


def get_issue(token, owner, repo, issue_number):
    """Get a specific issue."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/issues/{issue_number}"
    return _cached_get(url, token)


def add_issue_labels(token, owner, repo, issue_number, labels):
    """Add labels to an issue."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/issues/{issue_number}/labels"
    return _github_request("POST", url, token, {"labels": labels})


def post_issue_comment(token, owner, repo, issue_number, body):
    """Post a comment on an issue."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/issues/{issue_number}/comments"
    return _github_request("POST", url, token, {"body": body})


# ── Commit Operations ─────────────────────────────────────────

def list_commits(token, owner, repo, path=None, per_page=30, sha=None):
    """List commits for a repository, optionally filtered by path."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/commits"
    params = {"per_page": per_page}
    if path:
        params["path"] = path
    if sha:
        params["sha"] = sha
    return _cached_get(url, token, params)


def get_commits_between(token, owner, repo, base, head):
    """Get commits between two refs."""
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/compare/{base}...{head}"
    return _cached_get(url, token)


# ── File Creation ─────────────────────────────────────────────

def create_or_update_file(token, owner, repo, path, content, message, branch="main", sha=None):
    """Create or update a file in a repository."""
    import base64
    url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/contents/{path}"
    data = {
        "message": message,
        "content": base64.b64encode(content.encode()).decode(),
        "branch": branch,
    }
    if sha:
        data["sha"] = sha
    return _github_request("PUT", url, token, data)
