# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Repo Health Agent — Custom Autonomous Agent with parallel PR/issue processing
and diff filtering.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
from datetime import datetime
from apps.ai.ai_client import generate
from apps.ai.diff_utils import filter_and_cap_diff
from apps.ai.skills.github_diff_summarizer import summarize_diff
from apps.github_integration import github_client as gh
from apps.core import firestore_client as db

logger = logging.getLogger(__name__)

MAX_PRS_TO_REVIEW = 5
MAX_ISSUES_TO_TRIAGE = 10


def _report_progress(repo_id, job_id, progress_cb, status, percent, message, uid=None):
    if job_id:
        db.update_job_status(repo_id, job_id, status, percent, message, uid=uid)
    if progress_cb:
        progress_cb(percent, status, message)


def _review_single_pr(token, owner, repo_name, pr):
    pr_number = pr['number']
    pr_title = pr.get('title', '')
    try:
        diff = gh.get_pr_diff(token, owner, repo_name, pr_number)
        capped_diff, _, _ = filter_and_cap_diff(diff, max_total_chars=12000, max_file_chars=6000)
        summary_result = summarize_diff(
            capped_diff,
            context=f"PR #{pr_number}: {pr_title}",
        )
        return {
            'number': pr_number,
            'title': pr_title,
            'url': pr.get('html_url', ''),
            'author': pr.get('user', {}).get('login', 'unknown'),
            'summary': summary_result['data'].get('summary', 'N/A'),
            'risk_level': summary_result['data'].get('risk_level', 'unknown'),
            'change_type': summary_result['data'].get('change_type', 'unknown'),
            'provider': summary_result['provider'],
        }
    except Exception as e:
        logger.warning(f"[RepoHealthAgent] Failed to review PR #{pr_number}: {e}")
        return {
            'number': pr_number,
            'title': pr_title,
            'error': str(e),
        }


def run(repo_full, uid, job_id=None, progress_cb=None):
    """Run the Repo Health Agent autonomously."""
    parts = repo_full.split('/')
    if len(parts) != 2:
        raise ValueError("repo must be in 'owner/name' format")

    owner, repo_name = parts
    repo_id = repo_full.replace('/', '_')

    token = db.get_github_token(uid)
    if not token:
        raise ValueError("GitHub token not found for user")

    logger.info(f"[RepoHealthAgent] Starting health check for {repo_full}")
    _report_progress(repo_id, job_id, progress_cb, 'fetching_diff', 10, 'Fetching open PRs and issues...', uid=uid)

    # Fetch open PRs and issues in parallel
    prs = []
    issues = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        pr_future = executor.submit(gh.list_pull_requests, token, owner, repo_name, state='open')
        issue_future = executor.submit(gh.list_issues, token, owner, repo_name, state='open')
        try:
            prs = pr_future.result()
        except gh.GitHubTokenExpiredError:
            raise
        except Exception as e:
            logger.error(f"[RepoHealthAgent] Failed to fetch PRs: {e}")
        try:
            issues = [i for i in issue_future.result() if 'pull_request' not in i]
        except gh.GitHubTokenExpiredError:
            raise
        except Exception as e:
            logger.error(f"[RepoHealthAgent] Failed to fetch issues: {e}")

    # Review open PRs in parallel
    pr_targets = prs[:MAX_PRS_TO_REVIEW]
    pr_summaries = []
    if pr_targets:
        _report_progress(
            repo_id, job_id, progress_cb, 'calling_ai', 25,
            f'Reviewing {len(pr_targets)} open PRs...', uid=uid,
        )
        with ThreadPoolExecutor(max_workers=min(4, len(pr_targets))) as executor:
            futures = [executor.submit(_review_single_pr, token, owner, repo_name, pr) for pr in pr_targets]
            for idx, future in enumerate(as_completed(futures), start=1):
                pr_summaries.append(future.result())
                pct = 25 + int((idx / len(pr_targets)) * 35)
                _report_progress(
                    repo_id, job_id, progress_cb, 'calling_ai', pct,
                    f'Reviewed {idx}/{len(pr_targets)} PRs...', uid=uid,
                )

    issue_summaries = [
        {
            'number': issue['number'],
            'title': issue.get('title', ''),
            'url': issue.get('html_url', ''),
            'labels': [lbl.get('name', '') for lbl in issue.get('labels', [])],
            'state': issue.get('state', 'open'),
            'created_at': issue.get('created_at', ''),
        }
        for issue in issues[:MAX_ISSUES_TO_TRIAGE]
    ]

    _report_progress(repo_id, job_id, progress_cb, 'calling_ai', 75, 'Generating health summary...', uid=uid)

    summary_prompt = f"""Analyze this repository health data and provide a comprehensive health report.

Repository: {repo_full}
Open PRs reviewed: {len(pr_summaries)}
Open issues: {len(issue_summaries)}

PR Summaries:
{_format_pr_summaries(pr_summaries)}

Issue Summaries:
{_format_issue_summaries(issue_summaries)}

Provide:
1. An overall health score (0-100, where 100 is perfectly healthy)
2. A 2-3 paragraph executive summary
3. Top 3 action items (most urgent things to address)
4. Risk assessment (low/medium/high)
"""

    try:
        health_result = generate(
            summary_prompt,
            system="You are a software engineering manager analyzing repository health. Be specific and actionable."
        )
        health_summary = health_result['content']
        summary_provider = health_result['provider']
    except Exception as e:
        logger.error(f"[RepoHealthAgent] Failed to generate summary: {e}")
        health_summary = f"Health summary generation failed: {e}"
        summary_provider = 'none'

    _report_progress(repo_id, job_id, progress_cb, 'saving', 90, 'Saving health report...', uid=uid)

    report_id = f"health_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}"
    report = {
        'repoFullName': repo_full,
        'healthSummary': health_summary,
        'prReviews': pr_summaries,
        'issueSummaries': issue_summaries,
        'openPRCount': len(pr_summaries),
        'openIssueCount': len(issue_summaries),
        'aiProvider': summary_provider,
        'generatedAt': datetime.utcnow().isoformat(),
    }

    db.save_health_report(repo_id, report_id, report, uid=uid)

    _report_progress(repo_id, job_id, progress_cb, 'done', 100, 'Health report complete!', uid=uid)
    if job_id:
        db.clear_job_status(repo_id, job_id, uid=uid)

    return {**report, 'id': report_id}


def _format_pr_summaries(summaries):
    lines = []
    for s in summaries:
        if 'error' in s:
            lines.append(f"- PR #{s['number']} ({s['title']}): Error - {s['error']}")
        else:
            lines.append(
                f"- PR #{s['number']} ({s['title']}): "
                f"Risk={s.get('risk_level', '?')}, "
                f"Type={s.get('change_type', '?')}, "
                f"by {s.get('author', '?')}"
            )
    return '\n'.join(lines) if lines else '(No open PRs)'


def _format_issue_summaries(summaries):
    lines = []
    for s in summaries:
        labels = ', '.join(s.get('labels', [])) or 'unlabeled'
        lines.append(f"- Issue #{s['number']} ({s['title']}): [{labels}]")
    return '\n'.join(lines) if lines else '(No open issues)'
