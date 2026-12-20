# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Pure-Python PR diff security scanning engine.

Parses unified diffs into exact new-file line coordinates, scans added lines for
hardcoded secrets and risky code patterns within strict time/finding budgets,
checks added dependencies via OSV.dev, and generates a masked security report.
"""
from dataclasses import dataclass, field
import re
import time

from apps.ai.diff_utils import should_skip_file
from apps.security_scan.deps import (
    is_dependency_file,
    extract_dependencies_from_file_lines,
    query_osv_batch,
)
from apps.security_scan.masking import mask_secret, redact_line_secrets
from apps.security_scan.rules import (
    is_ignored_secret_path,
    scan_line_patterns,
    scan_line_secrets,
)

_HUNK_HEADER_RE = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@')

_SECRET_WEIGHTS = {
    'critical': 40,
    'high': 25,
    'medium': 15,
    'low': 5,
}

_PATTERN_WEIGHTS = {
    'critical': 30,
    'high': 20,
    'medium': 10,
    'low': 5,
}

_DEPENDENCY_WEIGHTS = {
    'critical': 30,
    'high': 20,
    'medium': 10,
    'low': 5,
}


@dataclass
class _ParsedDiffFile:
    """Container for a single file's parsed unified diff lines."""

    file_path: str
    lines: list[tuple[int | None, str, bool]] = field(default_factory=list)
    is_binary: bool = False


def _parse_unified_diff(diff_text: str) -> list[_ParsedDiffFile]:
    """Parse a unified diff into per-file hunks tracking new-file line numbers."""
    if not diff_text or not diff_text.strip():
        return []

    parsed_files: list[_ParsedDiffFile] = []
    current: _ParsedDiffFile | None = None
    new_line_no = 0
    in_hunk = False

    for raw_line in diff_text.splitlines():
        if raw_line.startswith('diff --git '):
            parts = raw_line.split(' b/', 1)
            file_path = parts[1].strip() if len(parts) > 1 else 'unknown'
            current = _ParsedDiffFile(file_path=file_path)
            parsed_files.append(current)
            new_line_no = 0
            in_hunk = False
            continue

        if raw_line.startswith('Binary files ') and ' differ' in raw_line:
            if current is not None:
                current.is_binary = True
            continue

        if raw_line.startswith('+++ '):
            target = raw_line[4:].strip()
            if target != '/dev/null':
                clean_path = target[2:] if target.startswith('b/') else target
                if current is None:
                    current = _ParsedDiffFile(file_path=clean_path)
                    parsed_files.append(current)
                else:
                    current.file_path = clean_path
            in_hunk = False
            continue

        if raw_line.startswith('--- ') or raw_line.startswith('index ') or raw_line.startswith('new file mode'):
            continue
        if raw_line.startswith('deleted file mode') or raw_line.startswith('rename '):
            continue

        hunk_match = _HUNK_HEADER_RE.match(raw_line)
        if hunk_match:
            new_line_no = int(hunk_match.group(1))
            in_hunk = True
            continue

        if current is None or not in_hunk:
            continue

        if raw_line.startswith('+'):
            current.lines.append((new_line_no, raw_line[1:], True))
            new_line_no += 1
        elif raw_line.startswith('-'):
            continue
        elif raw_line.startswith('\\ No newline'):
            continue
        else:
            content = raw_line[1:] if raw_line.startswith(' ') else raw_line
            current.lines.append((new_line_no, content, False))
            new_line_no += 1

    return parsed_files


def _compute_risk_and_verdict(
    secrets: list[dict],
    patterns: list[dict],
    dependencies: list[dict],
) -> tuple[int, str]:
    """Compute riskScore (0-100) and verdict ('Block' | 'Review' | 'Safe')."""
    score = 0
    for item in secrets:
        score += _SECRET_WEIGHTS.get(item.get('severity', 'medium'), 15)
    for item in patterns:
        score += _PATTERN_WEIGHTS.get(item.get('severity', 'medium'), 10)
    for item in dependencies:
        score += _DEPENDENCY_WEIGHTS.get(item.get('severity', 'medium'), 10)

    risk_score = min(100, score)
    has_critical_secret = any(item.get('severity') == 'critical' for item in secrets)
    has_findings = bool(secrets or patterns or dependencies)

    if risk_score >= 60 or has_critical_secret:
        verdict = 'Block'
    elif risk_score >= 20 or has_findings:
        verdict = 'Review'
    else:
        verdict = 'Safe'

    return risk_score, verdict


def _build_markdown_report(
    *,
    risk_score: int,
    verdict: str,
    secrets: list[dict],
    patterns: list[dict],
    dependencies: list[dict],
    files_scanned: int,
    files_skipped: int,
    truncated: bool,
    dependency_status: str,
    dependency_message: str | None,
) -> str:
    """Render a concise masked markdown security scan summary."""
    lines = [
        '## CodeSentinel Security Scan',
        '',
        f'**Verdict:** {verdict} | **Risk Score:** {risk_score}/100',
        f'**Files Scanned:** {files_scanned} | **Files Skipped:** {files_skipped}',
        (
            f'**Findings:** {len(secrets)} secrets, {len(patterns)} risky patterns, '
            f'{len(dependencies)} vulnerable dependencies'
        ),
    ]

    if truncated:
        lines.append('')
        lines.append('> Scan output was truncated due to time or finding limits.')

    if dependency_status == 'unavailable' and dependency_message:
        lines.append('')
        lines.append(f'> Dependency Status: {dependency_message}')

    if secrets:
        lines.extend(['', '### Secrets Detected', ''])
        for item in secrets:
            lines.append(
                f"- **[{item['severity'].upper()}]** `{item['title']}` in "
                f"`{item['file']}:{item['line']}` (`{item['maskedValue']}`)"
            )

    if patterns:
        lines.extend(['', '### Risky Code Patterns', ''])
        for item in patterns:
            lines.append(
                f"- **[{item['severity'].upper()}]** `{item['title']}` in "
                f"`{item['file']}:{item['line']}`"
            )

    if dependencies:
        lines.extend(['', '### Vulnerable Dependencies', ''])
        for item in dependencies:
            fix_note = f" (fixed in `{item['fixedVersion']}`)" if item.get('fixedVersion') else ''
            lines.append(
                f"- **[{item['severity'].upper()}]** `{item['package']}@{item['version']}` "
                f"({item['ecosystem']}) - `{item['id']}`{fix_note} in `{item['file']}:{item['line']}`"
            )

    if not (secrets or patterns or dependencies):
        lines.extend(['', 'No security issues detected in added diff lines.'])

    return '\n'.join(lines)


def scan_pr_diff(
    diff_text: str,
    *,
    time_budget_sec: float = 2.0,
    max_findings_per_file: int = 25,
    max_findings_total: int = 100,
    skip_dependency_check: bool = False,
) -> dict:
    """
    Scan a unified PR diff for secrets, risky code patterns, and vulnerable dependencies.

    Inspects only added lines (``+``) and drops raw secrets immediately after masking.
    """
    start_time = time.monotonic()
    parsed_files = _parse_unified_diff(diff_text)

    secrets: list[dict] = []
    patterns: list[dict] = []
    extracted_packages: list[dict] = []
    files_scanned = 0
    files_skipped = 0
    truncated = False

    for parsed in parsed_files:
        if parsed.is_binary or should_skip_file(parsed.file_path):
            files_skipped += 1
            if not skip_dependency_check and not parsed.is_binary and is_dependency_file(parsed.file_path):
                extracted_packages.extend(extract_dependencies_from_file_lines(parsed.file_path, parsed.lines))
            continue

        files_scanned += 1
        if not skip_dependency_check and is_dependency_file(parsed.file_path):
            extracted_packages.extend(extract_dependencies_from_file_lines(parsed.file_path, parsed.lines))

        if truncated:
            continue

        if time.monotonic() - start_time >= time_budget_sec:
            truncated = True
            continue

        ignore_secrets = is_ignored_secret_path(parsed.file_path)
        file_findings = 0

        for idx, (line_no, content, is_added) in enumerate(parsed.lines):
            if not is_added:
                continue

            if idx % 50 == 0 and (time.monotonic() - start_time >= time_budget_sec):
                truncated = True
                break

            if file_findings >= max_findings_per_file:
                truncated = True
                break

            if len(secrets) + len(patterns) >= max_findings_total:
                truncated = True
                break

            secret_matches = [] if ignore_secrets else scan_line_secrets(content)
            raw_secret_values = [raw_secret for _, raw_secret in secret_matches]

            redacted_snippet = redact_line_secrets(content, raw_secret_values or None).strip()
            if len(redacted_snippet) > 240:
                redacted_snippet = f'{redacted_snippet[:237]}...'

            for rule, raw_secret in secret_matches:
                if file_findings >= max_findings_per_file or (len(secrets) + len(patterns) >= max_findings_total):
                    truncated = True
                    break
                masked_val = mask_secret(raw_secret)
                del raw_secret
                secrets.append({
                    'ruleId': rule.rule_id,
                    'category': 'secret',
                    'severity': rule.severity,
                    'label': rule.title,
                    'title': rule.title,
                    'description': rule.description,
                    'recommendation': rule.recommendation,
                    'file': parsed.file_path,
                    'line': line_no or 1,
                    'maskedPreview': masked_val,
                    'maskedValue': masked_val,
                    'snippet': redacted_snippet,
                    'redactedSnippet': redacted_snippet,
                })
                file_findings += 1

            raw_secret_values.clear()
            if truncated or file_findings >= max_findings_per_file:
                continue

            for rule in scan_line_patterns(content):
                if file_findings >= max_findings_per_file or (len(secrets) + len(patterns) >= max_findings_total):
                    truncated = True
                    break
                patterns.append({
                    'ruleId': rule.rule_id,
                    'category': 'pattern',
                    'severity': rule.severity,
                    'label': rule.title,
                    'title': rule.title,
                    'description': rule.description,
                    'recommendation': rule.recommendation,
                    'file': parsed.file_path,
                    'line': line_no or 1,
                    'snippet': redacted_snippet,
                    'redactedSnippet': redacted_snippet,
                })
                file_findings += 1

    if skip_dependency_check:
        dependencies: list[dict] = []
        dependency_status = 'skipped'
        dependency_message: str | None = None
    elif extracted_packages:
        dependencies, dependency_status, dependency_message = query_osv_batch(extracted_packages)
    else:
        dependencies = []
        dependency_status = 'ok'
        dependency_message = None

    risk_score, verdict = _compute_risk_and_verdict(secrets, patterns, dependencies)
    scan_time_ms = round((time.monotonic() - start_time) * 1000.0, 2)

    markdown_report = _build_markdown_report(
        risk_score=risk_score,
        verdict=verdict,
        secrets=secrets,
        patterns=patterns,
        dependencies=dependencies,
        files_scanned=files_scanned,
        files_skipped=files_skipped,
        truncated=truncated,
        dependency_status=dependency_status,
        dependency_message=dependency_message,
    )

    return {
        'riskScore': risk_score,
        'verdict': verdict,
        'secretsCount': len(secrets),
        'patternsCount': len(patterns),
        'dependenciesCount': len(dependencies),
        'filesScanned': files_scanned,
        'filesSkipped': files_skipped,
        'scanTimeMs': scan_time_ms,
        'truncated': truncated,
        'dependencyStatus': dependency_status,
        'dependencyMessage': dependency_message,
        'secrets': secrets,
        'patterns': patterns,
        'dependencies': dependencies,
        'markdownReport': markdown_report,
    }
