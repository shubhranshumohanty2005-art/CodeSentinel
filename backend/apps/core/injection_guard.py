# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Central request-inspection middleware defending against SQLi, NoSQLi, command
injection, path traversal, prototype pollution, null-byte, and CRLF header attacks.

Free-form code/text body fields (diffs, source code, patches, descriptions, etc.)
are intentionally excluded from value inspection so legitimate PR reviews, security
scans, and docs requests containing SQL/shell/NoSQL snippets never trigger false
positives. Object keys are still inspected recursively everywhere (within strict
depth and key-count bounds) to block NoSQL operator and prototype-pollution payloads.
"""
import json
import logging
import re
from urllib.parse import unquote_plus
import uuid

from django.conf import settings
from django.http import JsonResponse

logger = logging.getLogger('codesentinel.security')

MAX_JSON_DEPTH = 12
MAX_JSON_KEYS = 500
_MAX_QUERY_LEN = 8192
_MAX_HEADER_LEN = 512

_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')

# Static error response — raw user input is never echoed.
_ERROR_MESSAGE = 'Invalid characters or disallowed pattern in request.'

# Header names strictly checked for null bytes, CRLF, and control chars.
# Standard browser headers (User-Agent, Cookie, Accept, Authorization) are left
# untouched to avoid false positives.
INSPECTED_HEADERS = frozenset({
    'X-Request-ID',
    'X-Integrity-Token',
    'X-GitHub-Event',
    'X-GitHub-Delivery',
    'X-Hub-Signature-256',
})

# Identifier-like JSON body fields checked for injection patterns.
IDENTIFIER_FIELDS = frozenset({
    'repo',
    'branch',
    'owner',
    'repo_name',
    'repoName',
    'repo_id',
    'repoId',
    'run_id',
    'runId',
    'job_id',
    'jobId',
    'pr_number',
    'prNumber',
    'file_path',
    'filePath',
    'test_path',
    'testPath',
    'path',
    'ref',
    'base_ref',
    'baseRef',
    'head_ref',
    'headRef',
})

# Free-form code/text fields whose string values are NEVER rejected for
# SQL/NoSQL/shell/traversal patterns (preventing false positives on code reviews).
FREE_FORM_FIELDS = frozenset({
    'code',
    'diff',
    'content',
    'body',
    'patch',
    'description',
    'message',
    'prompt',
    'source',
    'summary',
    'test_code',
})

# Disallowed NoSQL operator and prototype-pollution keys (exact lowercase check
# plus any key beginning with '$').
DISALLOWED_JSON_KEYS = frozenset({
    '$where',
    '$ne',
    '$gt',
    '$gte',
    '$lt',
    '$lte',
    '$in',
    '$nin',
    '$regex',
    '$or',
    '$and',
    '$not',
    '$nor',
    '$expr',
    '$function',
    '$accumulator',
    '$jsonschema',
    '$mod',
    '$exists',
    '$elemmatch',
    '__proto__',
    'constructor',
    'prototype',
})

_CTRL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]')
_ENCODED_NULL_RE = re.compile(r'%00', re.IGNORECASE)
_PATH_TRAVERSAL_RE = re.compile(r'(?:^|[\\/])\.{2}(?:[\\/]|$)')
_SQLI_RE = re.compile(
    r'(?:'
    r'\bunion\s+(?:all\s+)?select\b'
    r'|[\'"]\s*(?:or|and)\s+[\'"]?\w+[\'"]?\s*=\s*[\'"]?\w+'
    r'|\b(?:or|and)\s+1\s*=\s*1\b'
    r'|;\s*(?:drop|delete|insert|update|alter|truncate|create|exec(?:ute)?)\s+'
    r'|--(?:\s|$)'
    r'|/\*[\s\S]*?\*/'
    r')',
    re.IGNORECASE,
)
_CMD_INJECTION_RE = re.compile(r'(?:[;|`]|\$\(|\$\{|&&|\|\||[\r\n])')
_QUERY_NOSQL_KEY_RE = re.compile(r'^\$|\[\$|\b__proto__\b|\bconstructor\b|\bprototype\b', re.IGNORECASE)


def _decode_variants(value: str) -> tuple[str, ...]:
    """Return raw plus up to two URL-decoded variants to catch encoded bypasses."""
    variants = [value]
    current = value
    for _ in range(2):
        decoded = unquote_plus(current)
        if decoded == current:
            break
        variants.append(decoded)
        current = decoded
    return tuple(variants)


def _has_null_or_crlf(value: str) -> bool:
    if '\x00' in value or '\r' in value or '\n' in value:
        return True
    if _ENCODED_NULL_RE.search(value):
        return True
    return bool(_CTRL_CHARS_RE.search(value))


def _check_traversal(value: str) -> bool:
    for candidate in _decode_variants(value):
        if _PATH_TRAVERSAL_RE.search(candidate) or '../' in candidate or '..\\' in candidate:
            return True
    return False


def _check_sqli(value: str) -> bool:
    for candidate in _decode_variants(value):
        if _SQLI_RE.search(candidate):
            return True
    return False


def _check_cmd_injection(value: str) -> bool:
    for candidate in _decode_variants(value):
        if _CMD_INJECTION_RE.search(candidate):
            return True
    return False


def _inspect_json_key(key: str) -> str | None:
    if '\x00' in key or _ENCODED_NULL_RE.search(key) or _CTRL_CHARS_RE.search(key):
        return 'json_key_null_or_ctrl'
    stripped = key.strip()
    lowered = stripped.lower()
    if stripped.startswith('$') or lowered in DISALLOWED_JSON_KEYS:
        return 'json_key_nosql_or_proto'
    if _check_traversal(stripped):
        return 'json_key_path_traversal'
    if _check_sqli(stripped):
        return 'json_key_sqli'
    return None


def _inspect_identifier_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if '\x00' in value or _ENCODED_NULL_RE.search(value) or _CTRL_CHARS_RE.search(value):
        return 'field_null_or_ctrl'
    if _check_traversal(value):
        return 'field_path_traversal'
    if _check_sqli(value):
        return 'field_sqli'
    if _check_cmd_injection(value):
        return 'field_cmd_injection'
    return None


def _inspect_query_param(key: str, value: str) -> str | None:
    if _has_null_or_crlf(key) or _has_null_or_crlf(value):
        return 'query_null_or_ctrl'
    for key_variant in _decode_variants(key):
        if _QUERY_NOSQL_KEY_RE.search(key_variant):
            return 'query_key_nosql_or_proto'
    if _check_traversal(key) or _check_traversal(value):
        return 'query_path_traversal'
    if _check_sqli(key) or _check_sqli(value):
        return 'query_sqli'
    if _check_cmd_injection(key) or _check_cmd_injection(value):
        return 'query_cmd_injection'
    return None


def _inspect_json_payload(payload: object) -> str | None:
    """Iteratively inspect JSON object keys and selected identifier values with hard bounds."""
    stack: list[tuple[object, int, str | None]] = [(payload, 0, None)]
    seen_keys = 0

    while stack:
        node, depth, parent_key = stack.pop()
        if depth > MAX_JSON_DEPTH:
            return 'json_max_depth'

        if isinstance(node, dict):
            for k, v in node.items():
                seen_keys += 1
                if seen_keys > MAX_JSON_KEYS:
                    return 'json_max_keys'
                if not isinstance(k, str):
                    continue
                key_issue = _inspect_json_key(k)
                if key_issue is not None:
                    return key_issue
                if isinstance(v, (dict, list)):
                    # Always recurse into dicts/lists to catch nested NoSQL keys,
                    # even when nested under a free-form field name.
                    stack.append((v, depth + 1, k))
                elif isinstance(v, str) and k in IDENTIFIER_FIELDS and k not in FREE_FORM_FIELDS:
                    val_issue = _inspect_identifier_value(v)
                    if val_issue is not None:
                        return val_issue
        elif isinstance(node, list):
            # If the list is directly under an identifier field (e.g. paths), check string items.
            check_items = parent_key in IDENTIFIER_FIELDS and parent_key not in FREE_FORM_FIELDS
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1, parent_key))
                elif check_items and isinstance(item, str):
                    val_issue = _inspect_identifier_value(item)
                    if val_issue is not None:
                        return val_issue

    return None


def _resolve_request_id(request) -> str:
    existing = getattr(request, 'request_id', None)
    if isinstance(existing, str) and _REQUEST_ID_RE.match(existing):
        return existing
    meta = getattr(request, 'META', None) or {}
    raw = meta.get('HTTP_X_REQUEST_ID', '')
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _REQUEST_ID_RE.match(cleaned):
            return cleaned
    return uuid.uuid4().hex[:16]


def _reject_response(request, reason: str) -> JsonResponse:
    req_id = _resolve_request_id(request)
    # Log only safe static metadata — never log raw payloads or offending values.
    safe_path = re.sub(r'[^A-Za-z0-9/_.-]', '_', str(getattr(request, 'path', '') or '')[:120])
    logger.warning(
        'Request blocked by RequestInspectionMiddleware (reason=%s method=%s path=%s request_id=%s)',
        reason,
        getattr(request, 'method', 'UNKNOWN'),
        safe_path,
        req_id,
    )
    response = JsonResponse(
        {
            'error': _ERROR_MESSAGE,
            'code': 'INVALID_INPUT',
            'request_id': req_id,
        },
        status=400,
    )
    response['X-Request-ID'] = req_id
    return response


class RequestInspectionMiddleware:
    """Reject malicious injection patterns in query params, JSON keys, identifier fields, and headers."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        reason = self._inspect_request(request)
        if reason is not None:
            return _reject_response(request, reason)
        return self.get_response(request)

    def _inspect_request(self, request) -> str | None:
        meta = getattr(request, 'META', None) or {}

        # 1. Inspect selected security/tracing headers for null bytes, CRLF, and control chars.
        headers = getattr(request, 'headers', None)
        for header_name in INSPECTED_HEADERS:
            value = None
            if headers is not None:
                value = headers.get(header_name)
            if value is None:
                meta_key = f"HTTP_{header_name.upper().replace('-', '_')}"
                value = meta.get(meta_key)
            if isinstance(value, str) and value:
                if len(value) > _MAX_HEADER_LEN or _has_null_or_crlf(value):
                    return 'header_null_or_ctrl'

        # 2. Inspect raw query string and parsed query parameters.
        raw_qs = meta.get('QUERY_STRING') or ''
        if isinstance(raw_qs, str) and raw_qs:
            if len(raw_qs) > _MAX_QUERY_LEN:
                return 'query_too_long'
            if _has_null_or_crlf(raw_qs):
                return 'query_null_or_ctrl'

        query_dict = getattr(request, 'GET', None)
        if query_dict is not None:
            for key, values in query_dict.lists():
                if not isinstance(key, str):
                    continue
                if not values:
                    issue = _inspect_query_param(key, '')
                    if issue is not None:
                        return issue
                for val in values:
                    issue = _inspect_query_param(key, val if isinstance(val, str) else str(val))
                    if issue is not None:
                        return issue

        # 3. Inspect JSON request bodies (keys recursively + identifier fields only).
        content_type = str(meta.get('CONTENT_TYPE') or '').lower()
        if 'application/json' not in content_type:
            return None

        max_bytes = getattr(settings, 'DATA_UPLOAD_MAX_MEMORY_SIZE', 1024 * 1024)
        raw_cl = meta.get('CONTENT_LENGTH')
        if raw_cl not in (None, ''):
            try:
                if max_bytes is not None and int(str(raw_cl).strip()) > int(max_bytes):
                    # Defer oversized bodies to JsonErrorHardeningMiddleware (413).
                    return None
            except (TypeError, ValueError):
                pass

        try:
            body = request.body
        except Exception:
            return None

        if not body:
            return None
        if max_bytes is not None and len(body) > int(max_bytes):
            return None
        if b'\x00' in body:
            return 'json_body_null_byte'

        try:
            payload = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            # Leave malformed JSON error formatting to the target view / DRF parser.
            return None

        return _inspect_json_payload(payload)
