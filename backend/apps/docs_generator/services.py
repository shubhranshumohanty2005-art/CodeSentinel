# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Docs & Changelog Generator service with parallel file reads, diff/file filtering,
Redis caching, and progress callbacks for SSE streaming.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import uuid
from apps.ai.ai_client import generate
from apps.ai.diff_utils import should_skip_file, truncate_text
from apps.ai.prompts.templates import docs_readme_prompt, docs_changelog_prompt
from apps.github_integration import github_client as gh
from apps.github_integration.url_safety import sanitize_cache_segment
from apps.core import firestore_client as db
from apps.core.redis_client import cache_get_json, cache_set_json

logger = logging.getLogger(__name__)

MAX_FILES_TO_READ = 10
MAX_FILE_SIZE = 5000
DOCS_CACHE_TTL = 3600


def _report_progress(repo_id, job_id, progress_cb, status, percent, message, uid=None):
    if job_id:
        db.update_job_status(repo_id, job_id, status, percent, message, uid=uid)
    if progress_cb:
        progress_cb(percent, status, message)


def _build_file_tree_string(tree_data):
    """Build a readable file tree string from GitHub API tree response."""
    tree = tree_data.get('tree', [])
    lines = []
    for item in tree[:100]:
        if should_skip_file(item.get('path', '')):
            continue
        indent = '  ' * item['path'].count('/')
        name = item['path'].split('/')[-1]
        if item['type'] == 'tree':
            lines.append(f"{indent}📁 {name}/")
        else:
            lines.append(f"{indent}📄 {name}")
    return '\n'.join(lines)


def _get_key_files_content(token, owner, repo, tree_data):
    """Read key files in parallel for README generation."""
    priority_files = [
        'README.md', 'package.json', 'requirements.txt', 'setup.py',
        'Cargo.toml', 'go.mod', 'pom.xml', 'Makefile', 'Dockerfile',
        'docker-compose.yml', '.env.example',
    ]

    tree = tree_data.get('tree', [])
    key_files = []

    for pf in priority_files:
        for item in tree:
            if item['path'].lower() == pf.lower() and item['type'] == 'blob':
                key_files.append(item['path'])
                break

    source_patterns = ['main.', 'index.', 'app.', 'server.', 'src/main.', 'src/index.', 'src/app.']
    for item in tree:
        path = item.get('path', '')
        if item.get('type') != 'blob' or should_skip_file(path):
            continue
        if any(
            path.lower().startswith(p)
            or path.lower().endswith(p.split('.')[0] + path.split('.')[-1])
            for p in source_patterns
        ):
            if path not in key_files:
                key_files.append(path)

    targets = key_files[:MAX_FILES_TO_READ]
    if not targets:
        return ''

    contents_by_path = {}
    with ThreadPoolExecutor(max_workers=min(5, len(targets))) as executor:
        future_map = {
            executor.submit(gh.get_file_content, token, owner, repo, path): path
            for path in targets
        }
        for future in as_completed(future_map):
            path = future_map[future]
            try:
                file_data = future.result()
                content = truncate_text(file_data.get('decoded_content', ''), MAX_FILE_SIZE)
                contents_by_path[path] = f"### {path}\n```\n{content}\n```\n"
            except Exception as e:
                logger.warning(f"Failed to read {path}: {e}")

    return '\n'.join(contents_by_path[p] for p in targets if p in contents_by_path)


def generate_readme(token, owner, repo, repo_id, job_id=None, progress_cb=None, uid='anonymous'):
    """Generate a README.md for a repository."""
    _report_progress(repo_id, job_id, progress_cb, 'fetching_diff', 10, 'Reading repository structure...', uid=uid)

    tree_data = {'tree': [], 'sha': 'head'}
    try:
        tree_data = gh.get_repo_tree(token, owner, repo)
        file_tree = _build_file_tree_string(tree_data)
    except gh.GitHubAPIError:
        raise
    except Exception as e:
        logger.error(f"Failed to get repo tree: {e}")
        file_tree = "(File tree unavailable)"

    tree_sha = tree_data.get('sha', 'head')
    safe_uid = sanitize_cache_segment(uid)
    safe_owner = sanitize_cache_segment(owner)
    safe_repo = sanitize_cache_segment(repo)
    safe_tree_sha = sanitize_cache_segment(tree_sha)
    cache_key = f"ai_cache:docs:readme:{safe_uid}:{safe_owner}/{safe_repo}:{safe_tree_sha}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'README loaded from cache!', uid=uid)
        if job_id:
            db.clear_job_status(repo_id, job_id, uid=uid)
        return cached

    _report_progress(repo_id, job_id, progress_cb, 'fetching_diff', 30, 'Reading key files...', uid=uid)

    try:
        key_content = _get_key_files_content(token, owner, repo, tree_data)
    except gh.GitHubAPIError:
        raise
    except Exception:
        key_content = "(Key files unavailable)"

    _report_progress(repo_id, job_id, progress_cb, 'calling_ai', 50, 'Generating README with AI...', uid=uid)

    repo_name = f"{owner}/{repo}"
    system, user_prompt = docs_readme_prompt(repo_name, file_tree, key_content)
    result = generate(user_prompt, system=system)

    doc_id = f"readme_{uuid.uuid4().hex[:8]}"
    doc_data = {
        'mode': 'readme',
        'content': result['content'],
        'aiProvider': result['provider'],
    }

    _report_progress(repo_id, job_id, progress_cb, 'saving', 90, 'Saving generated docs...', uid=uid)
    db.save_docs(repo_id, doc_id, doc_data, uid=uid)

    final = {**doc_data, 'id': doc_id}
    cache_set_json(cache_key, final, DOCS_CACHE_TTL)

    _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'README generated!', uid=uid)
    if job_id:
        db.clear_job_status(repo_id, job_id, uid=uid)

    return final


def generate_changelog(token, owner, repo, base_ref, head_ref, repo_id, job_id=None, progress_cb=None, uid='anonymous'):
    """Generate a changelog entry from commits between two refs."""
    safe_uid = sanitize_cache_segment(uid)
    safe_owner = sanitize_cache_segment(owner)
    safe_repo = sanitize_cache_segment(repo)
    safe_base = sanitize_cache_segment(base_ref, allow_slash=True)
    safe_head = sanitize_cache_segment(head_ref, allow_slash=True)
    cache_key = f"ai_cache:docs:changelog:{safe_uid}:{safe_owner}/{safe_repo}:{safe_base}:{safe_head}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Changelog loaded from cache!', uid=uid)
        if job_id:
            db.clear_job_status(repo_id, job_id, uid=uid)
        return cached

    _report_progress(repo_id, job_id, progress_cb, 'fetching_diff', 10, 'Fetching commits...', uid=uid)

    try:
        compare_data = gh.get_commits_between(token, owner, repo, base_ref, head_ref)
        commits = compare_data.get('commits', [])
        commit_text = '\n'.join([
            f"- {c['commit']['message'].split(chr(10))[0]} ({c['sha'][:7]}) by {c['commit']['author']['name']}"
            for c in commits[:100]
        ])
    except gh.GitHubAPIError:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch commits: {e}")
        commit_text = f"(Failed to fetch commits: {e})"

    _report_progress(repo_id, job_id, progress_cb, 'calling_ai', 50, 'Generating changelog with AI...', uid=uid)

    repo_name = f"{owner}/{repo}"
    system, user_prompt = docs_changelog_prompt(repo_name, commit_text)
    result = generate(user_prompt, system=system)

    doc_id = f"changelog_{uuid.uuid4().hex[:8]}"
    doc_data = {
        'mode': 'changelog',
        'content': result['content'],
        'aiProvider': result['provider'],
        'baseRef': base_ref,
        'headRef': head_ref,
    }

    _report_progress(repo_id, job_id, progress_cb, 'saving', 90, 'Saving changelog...', uid=uid)
    db.save_docs(repo_id, doc_id, doc_data, uid=uid)

    final = {**doc_data, 'id': doc_id}
    cache_set_json(cache_key, final, 1800)

    _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Changelog generated!', uid=uid)
    if job_id:
        db.clear_job_status(repo_id, job_id, uid=uid)

    return final


def commit_docs_to_github(token, owner, repo, file_path, content, message):
    """Commit generated docs to the repository via GitHub API."""
    try:
        try:
            existing = gh.get_file_content(token, owner, repo, file_path)
            sha = existing.get('sha')
        except Exception:
            sha = None

        result = gh.create_or_update_file(
            token, owner, repo, file_path, content, message, sha=sha
        )
        return result
    except Exception as e:
        logger.error(f"Failed to commit docs: {e}")
        raise
