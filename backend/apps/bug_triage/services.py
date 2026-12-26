# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Bug Triage Assistant service with parallel GitHub reads, Redis caching,
and SSE progress callbacks.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import re
from apps.ai.ai_client import generate_json
from apps.ai.diff_utils import truncate_text
from apps.ai.prompts.templates import bug_triage_prompt
from apps.github_integration import github_client as gh
from apps.github_integration.url_safety import sanitize_cache_segment
from apps.core import firestore_client as db
from apps.core.redis_client import cache_get_json, cache_set_json

logger = logging.getLogger(__name__)
TRIAGE_CACHE_TTL = 3600


def _report_progress(repo_id, job_id, progress_cb, status, percent, message, uid=None):
    if job_id:
        db.update_job_status(repo_id, job_id, status, percent, message, uid=uid)
    if progress_cb:
        progress_cb(percent, status, message)


def _extract_file_paths(issue_body):
    """Extract file paths and stack traces from issue body."""
    patterns = [
        r'(?:File\s+["\']?)([a-zA-Z0-9_/\\.-]+\.\w+)',
        r'(?:at\s+)([a-zA-Z0-9_/\\.-]+\.\w+)',
        r'(?:in\s+)([a-zA-Z0-9_/\\.-]+\.\w+)',
    ]
    files = set()
    for pattern in patterns:
        files.update(re.findall(pattern, issue_body or ''))
    return list(files)


def _find_file_authors(token, owner, repo, file_paths):
    """Find recent commit authors for mentioned files in parallel."""
    targets = file_paths[:5]
    if not targets:
        return {}

    authors = Counter()
    with ThreadPoolExecutor(max_workers=min(5, len(targets))) as executor:
        futures = {
            executor.submit(gh.list_commits, token, owner, repo, path=path, per_page=10): path
            for path in targets
        }
        for future in as_completed(futures):
            path = futures[future]
            try:
                commits = future.result()
                for commit in commits:
                    author = commit.get('author', {})
                    if author and author.get('login'):
                        authors[author['login']] += 1
            except Exception as e:
                logger.warning(f"Failed to get commits for {path}: {e}")

    return dict(authors.most_common(5))


def _simple_duplicate_check(issue_title, existing_issues):
    """Keyword-based duplicate check using Jaccard similarity."""
    if not existing_issues:
        return []

    stop = {'the', 'a', 'an', 'is', 'are', 'was', 'were', 'in', 'on', 'at', 'to', 'for', 'of', 'and', 'or'}
    title_words = set(re.findall(r'\w+', issue_title.lower())) - stop

    duplicates = []
    for issue in existing_issues:
        other_title = issue.get('title', '')
        other_words = set(re.findall(r'\w+', other_title.lower())) - stop
        if not title_words or not other_words:
            continue

        intersection = title_words & other_words
        union = title_words | other_words
        similarity = len(intersection) / len(union) if union else 0
        if similarity > 0.4:
            duplicates.append({
                'number': issue.get('number'),
                'title': other_title,
                'similarity': round(similarity, 2),
            })

    return sorted(duplicates, key=lambda x: x['similarity'], reverse=True)[:3]


def analyze_issue(token, owner, repo, issue_number, repo_id, job_id=None, progress_cb=None, uid='anonymous'):
    """Analyze a GitHub issue end-to-end with per-user Redis caching by updated_at."""
    _report_progress(repo_id, job_id, progress_cb, 'fetching_diff', 10, 'Fetching issue & open issues...', uid=uid)

    # Fetch target issue and existing open issues in parallel
    with ThreadPoolExecutor(max_workers=2) as executor:
        issue_future = executor.submit(gh.get_issue, token, owner, repo, issue_number)
        list_future = executor.submit(gh.list_issues, token, owner, repo, state='open')
        issue = issue_future.result()
        existing_issues = list_future.result()

    updated_at = issue.get('updated_at', '')
    safe_uid = sanitize_cache_segment(uid)
    safe_owner = sanitize_cache_segment(owner)
    safe_repo = sanitize_cache_segment(repo)
    safe_updated = sanitize_cache_segment(updated_at)
    cache_key = f"ai_cache:triage:{safe_uid}:{safe_owner}/{safe_repo}:{int(issue_number)}:{safe_updated}"
    cached = cache_get_json(cache_key)
    if cached is not None:
        _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Triage loaded from cache!', uid=uid)
        if job_id:
            db.clear_job_status(repo_id, job_id, uid=uid)
        return cached

    issue_title = issue.get('title', '')
    issue_body = truncate_text(issue.get('body', ''), 8000)

    _report_progress(
        repo_id, job_id, progress_cb, 'fetching_diff', 35,
        'Analyzing file references & duplicates...', uid=uid,
    )

    file_paths = _extract_file_paths(issue_body)
    file_authors = _find_file_authors(token, owner, repo, file_paths) if file_paths else {}

    existing_issues = [i for i in existing_issues if i.get('number') != issue_number]
    potential_duplicates = _simple_duplicate_check(issue_title, existing_issues)

    existing_issues_text = '\n'.join([
        f"- #{i.get('number')}: {i.get('title', '')}"
        for i in existing_issues[:20]
    ])
    file_authors_text = '\n'.join([
        f"- {author}: {count} recent commits on relevant files"
        for author, count in file_authors.items()
    ])

    _report_progress(repo_id, job_id, progress_cb, 'calling_ai', 60, 'AI analyzing issue...', uid=uid)

    system, user_prompt = bug_triage_prompt(
        issue_title, issue_body, existing_issues_text, file_authors_text
    )
    result = generate_json(user_prompt, system=system)
    triage_data = result['data']

    _report_progress(repo_id, job_id, progress_cb, 'saving', 90, 'Saving triage results...', uid=uid)

    report = {
        'labels': triage_data.get('labels', []),
        'severity': triage_data.get('severity', 'P2'),
        'likelyOwner': triage_data.get('likely_owner', ''),
        'duplicateOf': triage_data.get('duplicate_of'),
        'reasoning': triage_data.get('reasoning', ''),
        'potentialDuplicates': potential_duplicates,
        'fileAuthors': file_authors,
        'aiProvider': result['provider'],
        'issueTitle': issue_title,
        'issueUrl': issue.get('html_url', ''),
    }

    db.save_triage(repo_id, issue_number, report, uid=uid)
    cache_set_json(cache_key, report, TRIAGE_CACHE_TTL)

    _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Triage complete!', uid=uid)
    if job_id:
        db.clear_job_status(repo_id, job_id, uid=uid)

    return report


def apply_labels_to_github(token, owner, repo, issue_number, labels):
    """Apply the suggested labels to the GitHub issue."""
    try:
        gh.add_issue_labels(token, owner, repo, issue_number, labels)
        return True
    except Exception as e:
        logger.error(f"Failed to apply labels: {e}")
        raise
