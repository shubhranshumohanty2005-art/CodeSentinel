# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
PR Review service — fetches diff, filters/caps payloads, analyzes in parallel
with AI, caches by (repo, pr_number, head_sha) in Redis, and saves report.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
from apps.ai.ai_client import generate_json
from apps.ai.diff_utils import filter_and_cap_diff
from apps.ai.skills.github_diff_summarizer import summarize_diff
from apps.ai.prompts.templates import pr_review_prompt
from apps.github_integration import github_client as gh
from apps.github_integration.url_safety import sanitize_cache_segment
from apps.core import firestore_client as db
from apps.core.redis_client import cache_get_json, cache_set_json

logger = logging.getLogger(__name__)

# Max diff size per chunk (chars) to stay within token limits
MAX_CHUNK_SIZE = 10000
MAX_TOTAL_DIFF_SIZE = 30000
PR_CACHE_TTL = 3600  # 1 hour


def _report_progress(repo_id, job_id, progress_cb, status, percent, message, uid=None):
    if job_id:
        db.update_job_status(repo_id, job_id, status, percent, message, uid=uid)
    if progress_cb:
        progress_cb(percent, status, message)


def _chunk_diff(file_path, diff_content):
    """Split a large diff into chunks that fit within token limits."""
    if len(diff_content) <= MAX_CHUNK_SIZE:
        return [(file_path, diff_content)]

    chunks = []
    lines = diff_content.split('\n')
    current_chunk = []
    current_size = 0

    for line in lines:
        if current_size + len(line) > MAX_CHUNK_SIZE and current_chunk:
            chunks.append((file_path, '\n'.join(current_chunk)))
            current_chunk = []
            current_size = 0
        current_chunk.append(line)
        current_size += len(line)

    if current_chunk:
        chunks.append((file_path, '\n'.join(current_chunk)))

    return chunks


def _analyze_chunk(chunk_path, chunk_content):
    try:
        system, user_prompt = pr_review_prompt(chunk_path, chunk_content)
        result = generate_json(user_prompt, system=system)
        data = result['data']
        comments = data.get('comments', [])
        for comment in comments:
            comment['provider'] = result['provider']
        return comments
    except Exception as e:
        logger.warning(f"Failed to analyze chunk {chunk_path}: {e}")
        return [{
            'file': chunk_path,
            'line': 0,
            'severity': 'info',
            'comment': f'Analysis failed for this file: {e}',
        }]


def analyze_pr(token, owner, repo, pr_number, repo_id, job_id=None, progress_cb=None, uid='anonymous'):
    """
    Analyze a pull request end-to-end with per-user Redis caching by (uid, repo, pr_number, head_sha).
    """
    _report_progress(repo_id, job_id, progress_cb, 'fetching_diff', 10, 'Fetching PR metadata & diff...', uid=uid)

    # Fetch PR info and diff in parallel
    with ThreadPoolExecutor(max_workers=2) as executor:
        pr_future = executor.submit(gh.get_pull_request, token, owner, repo, pr_number)
        diff_future = executor.submit(gh.get_pr_diff, token, owner, repo, pr_number)
        pr_info = pr_future.result()
        try:
            diff_text = diff_future.result()
        except Exception as e:
            logger.error(f"Failed to fetch PR diff: {e}")
            _report_progress(repo_id, job_id, progress_cb, 'error', 0, f'Failed to fetch diff: {e}', uid=uid)
            raise

    head_sha = (pr_info.get('head') or {}).get('sha', 'unknown')
    safe_uid = sanitize_cache_segment(uid)
    safe_owner = sanitize_cache_segment(owner)
    safe_repo = sanitize_cache_segment(repo)
    safe_sha = sanitize_cache_segment(head_sha)
    cache_key = f"ai_cache:pr_review:{safe_uid}:{safe_owner}/{safe_repo}:{int(pr_number)}:{safe_sha}"
    cached_report = cache_get_json(cache_key)
    if cached_report is not None:
        logger.info(f"PR review cache hit: {cache_key}")
        _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Review loaded from cache!', uid=uid)
        if job_id:
            db.clear_job_status(repo_id, job_id, uid=uid)
        return cached_report

    context = f"PR #{pr_number}: {pr_info.get('title', '')}"
    capped_diff, file_diffs, skipped_files = filter_and_cap_diff(
        diff_text,
        max_total_chars=MAX_TOTAL_DIFF_SIZE,
        max_file_chars=MAX_CHUNK_SIZE,
    )
    if skipped_files:
        logger.info(f"Skipped {len(skipped_files)} lock/binary/minified/overflow files in PR #{pr_number}")

    _report_progress(repo_id, job_id, progress_cb, 'calling_ai', 30, 'Analyzing diff with AI...', uid=uid)

    all_chunks = []
    for file_path, file_diff in file_diffs:
        all_chunks.extend(_chunk_diff(file_path, file_diff))

    total_chunks = len(all_chunks)
    all_comments = []
    diff_summary = {'summary': 'Summary unavailable', 'risk_level': 'medium'}

    # Run summary + per-file chunk reviews in parallel
    with ThreadPoolExecutor(max_workers=4) as executor:
        summary_future = executor.submit(summarize_diff, capped_diff[:MAX_CHUNK_SIZE], context=context)
        chunk_futures = [
            executor.submit(_analyze_chunk, chunk_path, chunk_content)
            for chunk_path, chunk_content in all_chunks
        ]

        processed = 0
        for future in as_completed(chunk_futures):
            all_comments.extend(future.result())
            processed += 1
            percent = 30 + int((processed / max(total_chunks, 1)) * 55)
            _report_progress(
                repo_id, job_id, progress_cb, 'calling_ai', percent,
                f'Analyzed {processed}/{total_chunks} chunks...',
                uid=uid,
            )

        try:
            diff_summary = summary_future.result()['data']
        except Exception as e:
            logger.warning(f"Diff summarizer skill failed: {e}")

    severity_weights = {'critical': 25, 'warning': 10, 'info': 2}
    risk_score = min(100, sum(
        severity_weights.get(c.get('severity', 'info'), 2)
        for c in all_comments
    ))

    _report_progress(repo_id, job_id, progress_cb, 'saving', 90, 'Saving review report...', uid=uid)

    report = {
        'summary': diff_summary.get('summary', 'Review complete'),
        'riskScore': risk_score,
        'comments': all_comments,
        'filesAnalyzed': len(file_diffs),
        'filesSkipped': len(skipped_files),
        'diffSummary': diff_summary,
        'aiProvider': all_comments[0].get('provider', 'unknown') if all_comments else 'none',
        'prTitle': pr_info.get('title', ''),
        'prUrl': pr_info.get('html_url', ''),
        'headSha': head_sha,
    }

    db.save_pr_review(repo_id, pr_number, report, uid=uid)
    cache_set_json(cache_key, report, PR_CACHE_TTL)

    _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Review complete!', uid=uid)
    if job_id:
        db.clear_job_status(repo_id, job_id, uid=uid)

    return report


def post_review_to_github(token, owner, repo, pr_number, report):
    """Post the review comments back to GitHub."""
    body = "## 🛡️ CodeSentinel Review\n\n"
    body += f"**Risk Score:** {report['riskScore']}/100\n\n"
    body += f"**Summary:** {report['summary']}\n\n"
    body += f"### Issues Found: {len(report['comments'])}\n\n"

    for comment in report['comments']:
        icon = {'critical': '🔴', 'warning': '🟡', 'info': '🔵'}.get(comment.get('severity', 'info'), '⚪')
        file_name = comment.get('file', 'unknown')
        line_num = comment.get('line', '?')
        body += f"- {icon} **{file_name}** (line {line_num}): {comment.get('comment', '')}\n"

    try:
        gh.post_pr_review(token, owner, repo, pr_number, body, event="COMMENT")
        return True
    except Exception as e:
        logger.error(f"Failed to post review to GitHub: {e}")
        raise
