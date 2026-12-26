# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Prompt templates for CodeSentinel AI features.

Each template is a function that returns a (system_prompt, user_prompt) tuple.
All untrusted repository/user text is redacted, capped, and wrapped in
`<untrusted_data>` delimiters to prevent prompt injection and secret leakage.
"""
import json
from apps.ai.guardrails import (
    ANTI_INJECTION_SYSTEM_NOTICE,
    sanitize_inline_metadata,
    wrap_untrusted_data,
)


def pr_review_prompt(file_path, diff_content):
    """Generate prompts for PR review analysis."""
    system = f"""You are an expert code reviewer. Analyze the provided code diff and identify:
1. Bugs and logic errors
2. Security vulnerabilities
3. Performance issues
4. Style and best practice violations
5. Missing edge cases
6. Documentation gaps

For each issue found, provide:
- file: the filename
- line: the approximate line number in the diff
- severity: "critical", "warning", or "info"
- comment: a specific, actionable review comment

Also provide:
- risk_score: 0-100 (0 = no risk, 100 = critical issues)
- summary: a one-paragraph overall assessment

{ANTI_INJECTION_SYSTEM_NOTICE}

Respond in valid JSON format:
{{
  "comments": [{{"file": "...", "line": 0, "severity": "...", "comment": "..."}}],
  "risk_score": 0,
  "summary": "..."
}}"""

    safe_path = sanitize_inline_metadata(file_path, max_len=300)
    wrapped_diff = wrap_untrusted_data('pr_diff', diff_content, max_chars=24000)
    user = f"""Review this code diff for file `{safe_path}`:

{wrapped_diff}

Provide your analysis as JSON."""

    return system, user


def docs_readme_prompt(repo_name, file_tree, key_files_content):
    """Generate prompts for README generation."""
    system = f"""You are a technical writer. Generate a comprehensive, well-structured
README.md for the given repository. Include:
- Project title and description
- Features list
- Prerequisites and installation instructions
- Usage examples
- Configuration details
- Contributing guidelines
- License section

{ANTI_INJECTION_SYSTEM_NOTICE}

Use Markdown formatting. Make it professional and developer-friendly."""

    safe_repo = sanitize_inline_metadata(repo_name, max_len=150)
    wrapped_tree = wrap_untrusted_data('file_tree', file_tree, max_chars=8000)
    wrapped_files = wrap_untrusted_data('key_files', key_files_content, max_chars=30000)
    user = f"""Generate a README.md for the repository: {safe_repo}

File structure:
{wrapped_tree}

Key file contents:
{wrapped_files}"""

    return system, user


def docs_changelog_prompt(repo_name, commits):
    """Generate prompts for changelog generation."""
    system = f"""You are a technical writer. Generate a changelog entry in
Keep-a-Changelog format (https://keepachangelog.com/). Categorize changes as:
- Added (new features)
- Changed (changes in existing functionality)
- Deprecated (soon-to-be removed features)
- Removed (removed features)
- Fixed (bug fixes)
- Security (vulnerability fixes)

{ANTI_INJECTION_SYSTEM_NOTICE}

Use Markdown formatting. Be concise but informative."""

    safe_repo = sanitize_inline_metadata(repo_name, max_len=150)
    wrapped_commits = wrap_untrusted_data('commits', commits, max_chars=24000)
    user = f"""Generate a changelog entry for {safe_repo} based on these commits:

{wrapped_commits}"""

    return system, user


def bug_triage_prompt(issue_title, issue_body, existing_issues, file_authors):
    """Generate prompts for bug triage analysis."""
    system = f"""You are a bug triage specialist. Analyze the GitHub issue and provide:
1. labels: array of suggested labels (e.g., "bug", "enhancement", "documentation")
2. severity: P0 (critical), P1 (high), P2 (medium), or P3 (low)
3. likely_owner: suggested assignee based on the file authors provided
4. duplicate_of: issue number if this looks like a duplicate, null otherwise
5. reasoning: brief explanation of your triage decisions

{ANTI_INJECTION_SYSTEM_NOTICE}

Respond in valid JSON format:
{{
  "labels": ["bug", "..."],
  "severity": "P2",
  "likely_owner": "username",
  "duplicate_of": null,
  "reasoning": "..."
}}"""

    wrapped_title = wrap_untrusted_data('issue_title', issue_title, max_chars=500)
    wrapped_body = wrap_untrusted_data('issue_body', issue_body, max_chars=12000)
    wrapped_issues = wrap_untrusted_data('existing_issues', existing_issues, max_chars=6000)
    wrapped_authors = wrap_untrusted_data('file_authors', file_authors, max_chars=2000)
    user = f"""Triage this GitHub issue:

Title:
{wrapped_title}

Body:
{wrapped_body}

Existing open issues (for duplicate detection):
{wrapped_issues}

Recent file authors (for owner suggestion):
{wrapped_authors}"""

    return system, user


def test_scaffolding_prompt(file_content, file_path, language, test_framework, function_name=None):
    """Generate prompts for test scaffolding."""
    safe_lang = sanitize_inline_metadata(language, max_len=40)
    safe_fw = sanitize_inline_metadata(test_framework, max_len=40)
    safe_path = sanitize_inline_metadata(file_path, max_len=300)
    safe_fn = sanitize_inline_metadata(function_name, max_len=120) if function_name else None

    system = f"""You are a test engineer. Generate comprehensive unit tests for the given code.
- Language: {safe_lang}
- Test framework: {safe_fw}
- Generate working test bodies, not just stubs
- Include edge cases, error handling, and boundary conditions
- Use descriptive test names
- Include setup/teardown if needed
- Add appropriate assertions

{ANTI_INJECTION_SYSTEM_NOTICE}

Return a complete, runnable test file."""

    target = f"function `{safe_fn}`" if safe_fn else "all exported functions"
    wrapped_code = wrap_untrusted_data('source_code', file_content, max_chars=24000)
    user = f"""Generate unit tests for {target} in `{safe_path}`:

{wrapped_code}

Generate a complete test file using {safe_fw}."""

    return system, user


def security_scan_summary_prompt(repo_name, pr_number, pr_title, sanitized_findings):
    """Generate prompts for summarizing sanitized PR security scan findings."""
    system = f"""You are an application security engineer reviewing automated pull request scan results.
You are given ONLY sanitized findings (masked secret previews, redacted code snippets, and dependency CVEs).
Never ask for or assume unmasked secret values.

{ANTI_INJECTION_SYSTEM_NOTICE}

Analyze the findings and respond in valid JSON format:
{{
  "summary": "2-3 sentence executive summary of the PR security posture",
  "riskHighlights": ["short prioritized risk bullet points"],
  "remediationSteps": ["concrete, actionable remediation steps before merge"],
  "mergeRecommendation": "block | review | approve"
}}"""

    safe_repo = sanitize_inline_metadata(repo_name, max_len=150)
    safe_title = sanitize_inline_metadata(pr_title, max_len=250)
    findings_json = json.dumps(sanitized_findings, indent=2)
    wrapped_findings = wrap_untrusted_data('security_findings_json', findings_json, max_chars=24000)
    user = f"""Summarize the security scan findings for `{safe_repo}` PR #{int(pr_number)} ({safe_title}):

{wrapped_findings}

Respond with valid JSON only."""

    return system, user


def dep_health_summary_prompt(repo_name, branch, sanitized_summary):
    """Generate prompts for summarizing sanitized dependency health findings."""
    system = f"""You are a dependency and supply-chain security engineer reviewing automated manifest audits.
You are given ONLY sanitized summary counts and redacted package/advisory metadata.
Never ask for or assume raw credentials or private tokens.

{ANTI_INJECTION_SYSTEM_NOTICE}

Analyze the findings and respond in valid JSON format:
{{
  "overview": "2-3 sentence executive summary of repository dependency health and risk exposure",
  "topActions": ["up to 5 concrete, prioritized upgrade or remediation actions"]
}}"""

    safe_repo = sanitize_inline_metadata(repo_name, max_len=150)
    safe_branch = sanitize_inline_metadata(branch, max_len=120)
    summary_json = json.dumps(sanitized_summary, indent=2)
    wrapped_summary = wrap_untrusted_data('dep_health_json', summary_json, max_chars=24000)
    user = f"""Summarize the dependency health findings for `{safe_repo}` (branch `{safe_branch}`):

{wrapped_summary}

Respond with valid JSON only."""

    return system, user


def coverage_gap_summary_prompt(repo_name, pr_number, pr_title, sanitized_gaps):
    """Generate prompts for summarizing sanitized PR test coverage gaps."""
    system = f"""You are a software quality engineer reviewing automated pull request test coverage gap results.
You are given ONLY redacted code snippets and metadata for top uncovered functions.
Never ask for or assume raw secrets or credentials.

{ANTI_INJECTION_SYSTEM_NOTICE}

Analyze the gaps and respond in valid JSON format:
{{
  "overview": "2-3 sentence summary of PR test coverage posture and highest-risk untested paths",
  "suggestedTests": [
    {{
      "file": "path/to/test_file",
      "function": "target_function_name",
      "outline": "Concise test scenario outline covering happy path and edge cases"
    }}
  ]
}}"""

    safe_repo = sanitize_inline_metadata(repo_name, max_len=150)
    safe_title = sanitize_inline_metadata(pr_title, max_len=250)
    gaps_json = json.dumps(sanitized_gaps, indent=2)
    wrapped_gaps = wrap_untrusted_data('coverage_gaps_json', gaps_json, max_chars=24000)
    user = f"""Summarize the test coverage gaps for `{safe_repo}` PR #{int(pr_number)} ({safe_title}):

{wrapped_gaps}

Respond with valid JSON only."""

    return system, user


def breaking_change_summary_prompt(repo_name, pr_number, pr_title, sanitized_findings):
    """Generate prompts for summarizing sanitized PR breaking-change findings."""
    system = f"""You are a senior API and release engineer reviewing automated breaking-change detection results.
You are given ONLY redacted findings summaries and masked before/after signatures.
Never ask for or assume raw secrets or credentials.

{ANTI_INJECTION_SYSTEM_NOTICE}

Analyze the changes and respond in valid JSON format:
{{
  "migrationNotes": "Concise developer migration guidance for any breaking or risky changes",
  "recommendedBump": "patch | minor | major",
  "rationale": "1-2 sentence justification for the recommended semantic version bump"
}}"""

    safe_repo = sanitize_inline_metadata(repo_name, max_len=150)
    safe_title = sanitize_inline_metadata(pr_title, max_len=250)
    findings_json = json.dumps(sanitized_findings, indent=2)
    wrapped_findings = wrap_untrusted_data('breaking_changes_json', findings_json, max_chars=24000)
    user = f"""Summarize the breaking change findings for `{safe_repo}` PR #{int(pr_number)} ({safe_title}):

{wrapped_findings}

Respond with valid JSON only."""

    return system, user


def queued_ai_summary_prompt(repo_name, target_type='repo', target_id=None, focus=None):
    """Generate prompts for compact background AI summary jobs (metadata-only references)."""
    system = f"""You are a senior software engineering assistant generating a concise status summary.
Only reference metadata supplied in the prompt; never fabricate source code or request secrets.

{ANTI_INJECTION_SYSTEM_NOTICE}

Respond in valid JSON format:
{{
  "summary": "2-4 sentence concise engineering summary",
  "highlights": ["short bullet item"],
  "nextSteps": ["short actionable recommendation"]
}}"""

    safe_repo = sanitize_inline_metadata(repo_name, max_len=150)
    safe_target_type = sanitize_inline_metadata(target_type or 'repo', max_len=32)
    safe_target_id = sanitize_inline_metadata(str(target_id), max_len=64) if target_id is not None else ''
    safe_focus = wrap_untrusted_data('summary_focus', focus or 'general health', max_chars=500)
    target_line = f'Target: {safe_target_type}' + (f' #{safe_target_id}' if safe_target_id else '')
    user = f"""Prepare a brief engineering summary for repository `{safe_repo}`.
{target_line}

{safe_focus}

Respond with valid JSON only."""

    return system, user
