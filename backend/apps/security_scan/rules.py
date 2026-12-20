# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Compiled secret detection rules, risky code pattern rules, entropy scoring, and
false-positive allowlists for the CodeSentinel security scanner.
"""
from collections import Counter
from dataclasses import dataclass
import math
import re
from typing import Callable


@dataclass(frozen=True)
class SecretRule:
    """Definition of a compiled secret detection rule."""

    rule_id: str
    severity: str
    title: str
    description: str
    recommendation: str
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class PatternRule:
    """Definition of a compiled risky code pattern rule."""

    rule_id: str
    severity: str
    title: str
    description: str
    recommendation: str
    patterns: tuple[re.Pattern[str], ...]
    validator: Callable[[str], bool] | None = None


_INLINE_IGNORE_RE = re.compile(r'(?i)(?:#\s*nosec\b|//\s*nosec\b|codesentinel:ignore)')

_PLACEHOLDER_RE = re.compile(
    r'(?i)(?:your_api_key|your-secret|your_secret|example|changeme|placeholder|'
    r'dummy|replace_me|test_key|xxxx|0000|\*{4})'
)

_IGNORED_SECRET_FILENAMES = frozenset({
    '.env.example',
    '.env.sample',
    '.env.template',
})

_IGNORED_SECRET_PATH_SEGMENTS = (
    '/fixtures/',
    '/testdata/',
    'mock_secrets',
)

_HEX_STRING_RE = re.compile(r'^[0-9a-fA-F]{32,}$')
_URL_PREFIX_RE = re.compile(r'^(?:https?|wss?|ftp|ssh|git)://', re.IGNORECASE)
_DATA_URI_RE = re.compile(r'^data:[a-z0-9.+-]+/[a-z0-9.+-]+;base64,', re.IGNORECASE)
_FILE_PATH_RE = re.compile(r'^(?:\.{0,2}/|[A-Za-z]:\\|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)$')
_TEMPLATE_VALUE_RE = re.compile(r'^(?:\$\{[^}]+\}|\{\{[^}]+\}\}|<[^>]+>)$')
_QUOTED_STRING_RE = re.compile(r'[\'"]([A-Za-z0-9+/=_~.!@#$%^&*-]{20,})[\'"]')


def shannon_entropy(s: str) -> float:
    """Compute Shannon entropy in bits per character for ``s``."""
    if not s:
        return 0.0
    length = len(s)
    counts = Counter(s)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def has_inline_ignore(line: str) -> bool:
    """Return True if the line contains an explicit inline ignore marker."""
    return bool(line and _INLINE_IGNORE_RE.search(line))


def is_placeholder(value: str) -> bool:
    """Return True if ``value`` looks like a template, dummy, or placeholder secret."""
    if not value:
        return True
    stripped = value.strip()
    if _PLACEHOLDER_RE.search(stripped):
        return True
    if _TEMPLATE_VALUE_RE.match(stripped):
        return True
    return False


def is_ignored_secret_path(file_path: str) -> bool:
    """Return True if ``file_path`` is an example env or fixture path excluded from secret scanning."""
    if not file_path:
        return False
    normalized = file_path.replace('\\', '/').strip().lower()
    base = normalized.rsplit('/', 1)[-1]
    if base in _IGNORED_SECRET_FILENAMES or base.endswith(('.env.example', '.env.sample', '.env.template')):
        return True
    padded = f'/{normalized.lstrip("/")}'
    return any(seg in padded for seg in _IGNORED_SECRET_PATH_SEGMENTS)


def _is_non_secret_high_entropy_candidate(candidate: str) -> bool:
    """Return True if a high-entropy string candidate is a benign URL, path, hash, data URI, or placeholder."""
    if not candidate or len(candidate) < 20:
        return True
    if any(ch.isspace() for ch in candidate):
        return True
    if is_placeholder(candidate):
        return True
    if _URL_PREFIX_RE.match(candidate):
        return True
    if _DATA_URI_RE.match(candidate):
        return True
    if _HEX_STRING_RE.match(candidate):
        return True
    if _FILE_PATH_RE.match(candidate):
        return True
    return False


SECRET_RULES: tuple[SecretRule, ...] = (
    SecretRule(
        rule_id='aws_key',
        severity='critical',
        title='AWS Access Key / Secret Exposed',
        description='An AWS access key ID or secret access key literal was detected in added code.',
        recommendation='Revoke the exposed AWS key immediately in IAM and load credentials from environment '
        'variables or a secrets manager.',
        patterns=(
            re.compile(r'\b((?:AKIA|ASIA)[0-9A-Z]{16})\b'),
            re.compile(r'(?i)\baws_secret_access_key\b\s*[:=]\s*[\'"]([A-Za-z0-9/+=]{32,45})[\'"]'),
        ),
    ),
    SecretRule(
        rule_id='github_token',
        severity='critical',
        title='GitHub Personal Access Token Exposed',
        description='A GitHub API or personal access token was detected in added code.',
        recommendation='Revoke the token in GitHub Developer Settings and use a scoped secret via env/OAuth.',
        patterns=(
            re.compile(r'\b(gh[pousr]_[A-Za-z0-9_]{30,})\b'),
            re.compile(r'\b(github_pat_[A-Za-z0-9_]{20,})\b'),
        ),
    ),
    SecretRule(
        rule_id='google_api_key',
        severity='high',
        title='Google API Key Exposed',
        description='A Google Cloud / Gemini / Maps API key literal was detected.',
        recommendation='Rotate the API key in Google Cloud Console, restrict its scope, and read it via env vars.',
        patterns=(
            re.compile(r'\b(AIza[0-9A-Za-z_-]{35})\b'),
        ),
    ),
    SecretRule(
        rule_id='stripe_key',
        severity='critical',
        title='Stripe Live / Webhook Secret Exposed',
        description='A Stripe live secret, publishable, restricted, or webhook signing key was detected.',
        recommendation='Roll the Stripe key in the Stripe Dashboard and store it in server environment variables.',
        patterns=(
            re.compile(r'\b((?:sk|pk|rk)_live_[0-9A-Za-z]{16,}|whsec_[0-9A-Za-z]{16,})\b'),
        ),
    ),
    SecretRule(
        rule_id='slack_token',
        severity='critical',
        title='Slack API Token Exposed',
        description='A Slack bot, user, or app token was detected in added code.',
        recommendation='Revoke the Slack token in the Slack App dashboard and inject it via environment config.',
        patterns=(
            re.compile(r'\b(xox[baprs]-[0-9A-Za-z-]{10,})\b'),
        ),
    ),
    SecretRule(
        rule_id='private_key',
        severity='critical',
        title='Private Key Material Embedded',
        description='A PEM-encoded private key header was detected in added code.',
        recommendation='Remove private key material from source control, rotate the keypair, and mount keys securely.',
        patterns=(
            re.compile(r'(-----BEGIN (?:[A-Z0-9 ]+)?PRIVATE KEY-----)'),
        ),
    ),
    SecretRule(
        rule_id='jwt',
        severity='high',
        title='Hardcoded JSON Web Token (JWT)',
        description='A signed JWT token literal was detected in added code.',
        recommendation='Remove hardcoded tokens from code and generate or fetch tokens dynamically.',
        patterns=(
            re.compile(r'\b(eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})\b'),
        ),
    ),
    SecretRule(
        rule_id='password_assignment',
        severity='high',
        title='Hardcoded Credential Assignment',
        description='A password, API key, secret key, or auth token appears assigned as a hardcoded string literal.',
        recommendation='Move credentials out of source code and load them with os.getenv() or a secret store.',
        patterns=(
            re.compile(
                r'(?i)\b(?:password|passwd|pwd|api_key|secret_key|auth_token)\b\s*[:=]\s*[\'"]([^\'"]{8,})[\'"]'
            ),
        ),
    ),
)

HIGH_ENTROPY_RULE = SecretRule(
    rule_id='high_entropy_string',
    severity='medium',
    title='High-Entropy Secret Candidate',
    description='A quoted string literal with high Shannon entropy (>= 4.2 bits/char) may be an embedded secret.',
    recommendation='Verify whether this value is a credential; if so, rotate it and load from environment variables.',
    patterns=(_QUOTED_STRING_RE,),
)


def _validate_weak_hash(line: str) -> bool:
    """Require credential/auth context near MD5 or SHA1 usage."""
    return bool(re.search(r'(?i)\b(?:password|passwd|pwd|secret|token|auth|credential)\b', line))


def _validate_credential_url(line: str) -> bool:
    """Exclude placeholder credentials embedded in URLs."""
    match = re.search(r'https?://([^\s:/\'"]+:[^\s@/\'"]+)@', line, re.IGNORECASE)
    if not match:
        return False
    return not is_placeholder(match.group(1))


def _validate_yaml_or_pickle(line: str) -> bool:
    """Allow yaml.load when SafeLoader or CSafeLoader is explicitly passed."""
    if re.search(r'\byaml\.load\s*\(', line):
        return 'SafeLoader' not in line and 'CSafeLoader' not in line
    return True


def _validate_path_traversal(line: str) -> bool:
    """Flag file operations using literal traversal or user/request input."""
    return bool(re.search(
        r'\b(?:open|os\.path\.join|send_file|fs\.readFile(?:Sync)?)\s*\([^)]*'
        r'(?:\.\./|\.\.\\|\b(?:request|req|user_input|user_path|filename|filepath|params|query|args|GET|POST)\b)',
        line,
        re.IGNORECASE,
    ))


PATTERN_RULES: tuple[PatternRule, ...] = (
    PatternRule(
        rule_id='eval_exec',
        severity='high',
        title='Dynamic Code Execution (eval/exec/Function)',
        description='Dynamic evaluation via eval(), exec(), or new Function() can enable arbitrary code execution.',
        recommendation='Replace dynamic evaluation with safe parsers (e.g. ast.literal_eval, json.loads) or '
        'explicit dispatch maps.',
        patterns=(
            re.compile(r'(?<![.\w])(?:eval|exec)\s*\(|\bnew\s+Function\s*\('),
        ),
    ),
    PatternRule(
        rule_id='command_injection',
        severity='critical',
        title='Potential OS Command Injection',
        description='Invoking shell commands via shell=True or os.system() risks command injection.',
        recommendation='Use subprocess.run([...], shell=False) with an argument list instead of shell strings.',
        patterns=(
            re.compile(r'\bshell\s*=\s*True\b|\bos\.system\s*\('),
        ),
    ),
    PatternRule(
        rule_id='sql_injection',
        severity='critical',
        title='Potential SQL Injection via String Interpolation',
        description='SQL statement constructed via f-string, %, .format(), or + concatenation with dynamic values.',
        recommendation='Use parameterized queries / prepared statements instead of string interpolation.',
        patterns=(
            re.compile(r'(?i)\bf[\'"][^\'"]*\b(?:SELECT|INSERT|UPDATE|DELETE)\b[^\'"]*\{[^}]+\}'),
            re.compile(r'(?i)[\'"][^\'"]*\b(?:SELECT|INSERT|UPDATE|DELETE)\b[^\'"]*[\'"]\s*\.format\s*\('),
            re.compile(r'(?i)[\'"][^\'"]*\b(?:SELECT|INSERT|UPDATE|DELETE)\b[^\'"]*%[sdfr][^\'"]*[\'"]\s*%'),
            re.compile(
                r'(?i)[\'"][^\'"]*\b(?:SELECT|INSERT|UPDATE|DELETE)\b[^\'"]*[\'"]\s*\+\s*(?![\'"])[A-Za-z_(\[]'
            ),
            re.compile(
                r'(?i)\b[A-Za-z_][A-Za-z0-9_.]*\s*\+\s*[\'"][^\'"]*\b(?:FROM|WHERE|VALUES|SET|INTO|SELECT|INSERT|UPDATE|DELETE)\b'
            ),
        ),
    ),
    PatternRule(
        rule_id='xss_dom_sink',
        severity='high',
        title='DOM XSS Sink Assignment',
        description='Direct HTML injection via innerHTML, outerHTML, or dangerouslySetInnerHTML risks XSS.',
        recommendation='Use safe text rendering (textContent) or sanitize HTML with DOMPurify before rendering.',
        patterns=(
            re.compile(r'\.(?:innerHTML|outerHTML)\s*=|\bdangerouslySetInnerHTML\b'),
        ),
    ),
    PatternRule(
        rule_id='disabled_tls',
        severity='high',
        title='TLS Certificate Verification Disabled',
        description='Disabling TLS verification exposes connections to man-in-the-middle attacks.',
        recommendation='Keep TLS verification enabled and configure proper CA certificates instead.',
        patterns=(
            re.compile(
                r'(?i)\bverify\s*=\s*False\b|\brejectUnauthorized\s*:\s*false\b|'
                r'NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*[\'"]0[\'"]'
            ),
        ),
    ),
    PatternRule(
        rule_id='weak_hash',
        severity='medium',
        title='Weak Hash Algorithm in Sensitive Context',
        description='MD5 or SHA-1 is used near password/secret/token handling.',
        recommendation='Use Argon2, bcrypt, scrypt, or PBKDF2 for passwords, and SHA-256+ / HMAC for tokens.',
        patterns=(
            re.compile(r'(?i)(?:\bhashlib\.(?:md5|sha1)\b|\b(?:md5|sha1)\s*\()'),
        ),
        validator=_validate_weak_hash,
    ),
    PatternRule(
        rule_id='credential_in_url',
        severity='high',
        title='Credentials Embedded in URL',
        description='Username and password are embedded directly inside an HTTP/HTTPS URL.',
        recommendation='Pass credentials via Authorization headers or environment configuration, not URLs.',
        patterns=(
            re.compile(r'https?://[^\s:/\'"]+:[^\s@/\'"]+@', re.IGNORECASE),
        ),
        validator=_validate_credential_url,
    ),
    PatternRule(
        rule_id='wildcard_cors',
        severity='medium',
        title='Overly Permissive Wildcard CORS Policy',
        description='Wildcard CORS configuration allows any origin to make cross-origin requests.',
        recommendation='Restrict CORS origins to an explicit allowlist of trusted domains.',
        patterns=(
            re.compile(
                r'(?i)(?:CORS_ALLOW_ALL_ORIGINS\s*=\s*True|CORS_ORIGIN_ALLOW_ALL\s*=\s*True|'
                r'Access-Control-Allow-Origin[\'":\s]+\*)'
            ),
        ),
    ),
    PatternRule(
        rule_id='debug_mode',
        severity='medium',
        title='Debug Mode Enabled',
        description='Debug mode is explicitly enabled, which can leak stack traces and internal configuration.',
        recommendation='Control debug mode via an environment variable defaulting to False in production.',
        patterns=(
            re.compile(r'\b(?:DEBUG|debug)\s*=\s*True\b'),
        ),
    ),
    PatternRule(
        rule_id='insecure_deserialization',
        severity='critical',
        title='Insecure Deserialization (pickle / unsafe yaml.load)',
        description='Using pickle.load(s) or yaml.load() without SafeLoader can execute arbitrary code.',
        recommendation='Use JSON or yaml.safe_load() / yaml.load(..., Loader=yaml.SafeLoader) for untrusted data.',
        patterns=(
            re.compile(r'\bpickle\.loads?\s*\(|\byaml\.load\s*\('),
        ),
        validator=_validate_yaml_or_pickle,
    ),
    PatternRule(
        rule_id='path_traversal',
        severity='high',
        title='Potential Path Traversal in File Access',
        description='File read/join uses relative traversal (../) or unvalidated request/user input.',
        recommendation='Canonicalize paths with os.path.realpath() and verify they stay inside an allowed root.',
        patterns=(
            re.compile(r'\b(?:open|os\.path\.join|send_file|fs\.readFile(?:Sync)?)\s*\('),
        ),
        validator=_validate_path_traversal,
    ),
)


def scan_line_secrets(line: str) -> list[tuple[SecretRule, str]]:
    """
    Scan a single added line for hardcoded secrets.

    Returns a list of ``(SecretRule, raw_secret)`` matches, skipping inline ignore
    markers and placeholder values, and deduplicating identical secret values.
    """
    if not line or has_inline_ignore(line):
        return []

    matches: list[tuple[SecretRule, str]] = []
    seen_values: set[str] = set()

    for rule in SECRET_RULES:
        for pattern in rule.patterns:
            for m in pattern.finditer(line):
                raw = m.group(1) if m.lastindex and m.lastindex >= 1 else m.group(0)
                if not raw or is_placeholder(raw) or raw in seen_values:
                    continue
                seen_values.add(raw)
                matches.append((rule, raw))

    for m in _QUOTED_STRING_RE.finditer(line):
        candidate = m.group(1)
        if candidate in seen_values:
            continue
        if any(candidate in existing or existing in candidate for existing in seen_values):
            continue
        if _is_non_secret_high_entropy_candidate(candidate):
            continue
        if shannon_entropy(candidate) >= 4.2:
            seen_values.add(candidate)
            matches.append((HIGH_ENTROPY_RULE, candidate))

    return matches


def scan_line_patterns(line: str) -> list[PatternRule]:
    """Scan a single added line for risky code patterns, honoring inline ignore markers."""
    if not line or has_inline_ignore(line):
        return []

    matched: list[PatternRule] = []
    for rule in PATTERN_RULES:
        if any(p.search(line) for p in rule.patterns):
            if rule.validator is None or rule.validator(line):
                matched.append(rule)
    return matched
