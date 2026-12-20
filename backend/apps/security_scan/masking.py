# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Secret masking and snippet redaction utilities for the CodeSentinel security scanner.

Ensures raw secrets are masked immediately upon detection and never persisted in
findings, markdown reports, or logs.
"""
import re

# Patterns used to redact any secret-like substring inside a code snippet line.
# Ordered from most specific token prefixes to generic assignment forms.
_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Private key headers
    re.compile(r'-----BEGIN (?:[A-Z0-9 ]+)?PRIVATE KEY-----'),
    # AWS access key IDs
    re.compile(r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b'),
    # AWS secret access key assignments (group 1 = secret value)
    re.compile(
        r'(?i)\baws_secret_access_key\b\s*[:=]\s*[\'"]([A-Za-z0-9/+=]{32,45})[\'"]'
    ),
    # GitHub tokens
    re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9_]{30,}|github_pat_[A-Za-z0-9_]{20,})\b'),
    # Google API keys
    re.compile(r'\bAIza[0-9A-Za-z_-]{35}\b'),
    # Stripe keys
    re.compile(r'\b(?:(?:sk|pk|rk)_live_[0-9A-Za-z]{16,}|whsec_[0-9A-Za-z]{16,})\b'),
    # Slack tokens
    re.compile(r'\bxox[baprs]-[0-9A-Za-z-]{10,}\b'),
    # JWTs
    re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b'),
    # Credentials embedded in URLs (group 1 = password)
    re.compile(r'https?://[^\s:/\'"]+:([^\s@/\'"]+)@'),
    # Generic password / api_key / secret_key / auth_token assignments (group 1 = secret value)
    re.compile(
        r'(?i)\b(?:password|passwd|pwd|api_key|secret_key|auth_token)\b\s*[:=]\s*[\'"]([^\'"]{8,})[\'"]'
    ),
)


def mask_secret(value: str) -> str:
    """
    Mask a raw secret so the full value is never exposed.

    For strings longer than 6 characters, keeps the first 4 and last 2 characters
    separated by asterisks (e.g. ``abcd******yz``). For strings with length <= 6,
    returns asterisks only so short secrets are never leaked.
    """
    if not value:
        return '****'
    if '***' in value:
        return value
    length = len(value)
    if length <= 6:
        return '*' * max(length, 4)
    star_count = min(max(length - 6, 3), 12)
    return f'{value[:4]}{"*" * star_count}{value[-2:]}'


def _replace_match(match: re.Match[str]) -> str:
    """Replace either capturing group 1 (if present) or the full match with its masked form."""
    if match.lastindex and match.lastindex >= 1:
        secret = match.group(1)
        if not secret or '***' in secret:
            return match.group(0)
        start, end = match.span(1)
        rel_start = start - match.start(0)
        rel_end = end - match.start(0)
        full = match.group(0)
        return f'{full[:rel_start]}{mask_secret(secret)}{full[rel_end:]}'
    matched = match.group(0)
    if '***' in matched:
        return matched
    return mask_secret(matched)


def redact_line_secrets(line: str, extra_values: list[str] | None = None) -> str:
    """
    Scan a source line and mask any detected secret substrings.

    Replaces any explicit ``extra_values`` first (longest-first to avoid partial
    corruptions) and then runs compiled secret redaction patterns across the line.
    """
    if not line:
        return ''

    redacted = line
    if extra_values:
        candidates = sorted(
            {v for v in extra_values if isinstance(v, str) and len(v) >= 4 and '***' not in v},
            key=len,
            reverse=True,
        )
        if candidates:
            extra_regex = re.compile('|'.join(re.escape(c) for c in candidates))
            redacted = extra_regex.sub(lambda m: mask_secret(m.group(0)), redacted)

    for pattern in _REDACT_PATTERNS:
        redacted = pattern.sub(_replace_match, redacted)

    return redacted
