# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Strict input validation and schema helpers to prevent IDOR, mass assignment, and injection."""
import re
from urllib.parse import urlparse
from apps.github_integration.url_safety import (
    MSG_REPO_FORMAT,
    SAFE_REPO_VALIDATION_MESSAGES,
    validate_github_owner,
    validate_github_repo,
)

_REPO_ID_RE = re.compile(r'^[A-Za-z0-9._-]{3,205}$')
_REF_RE = re.compile(r'^[A-Za-z0-9._~^/-]{1,120}$')
_JOB_ID_RE = re.compile(r'^[A-Za-z0-9_-]{4,80}$')
_TIMESTAMP_ID_RE = re.compile(r'^[A-Za-z0-9:._+-]{1,64}$')
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_CONTROL_OR_NEWLINE_RE = re.compile(r'[\x00-\x1f\x7f]')


class InputValidationError(ValueError):
    """Raised when user-supplied request fields fail validation."""


class ConsentRequiredError(InputValidationError):
    """Raised when explicit user AI processing consent is missing or false."""


class PayloadTooLargeError(InputValidationError):
    """Raised when a request payload exceeds the allowed byte limit."""

    def __init__(self, message='Request payload too large', max_bytes=None):
        super().__init__(message)
        self.max_bytes = max_bytes


_MISSING = object()


def validate_payload_size(request, *, category='default', max_bytes=None):
    """Enforce per-route request payload size limits; returns 413 JsonResponse or None."""
    from apps.core.http_safety import BODY_LIMITS, enforce_body_size, get_max_body_bytes

    if max_bytes is not None:
        limit = max_bytes
    elif category == 'default':
        limit = get_max_body_bytes()
    else:
        limit = BODY_LIMITS.get(category, get_max_body_bytes())
    return enforce_body_size(request, max_bytes=limit)


def _matches_expected_type(value, expected_type):
    if isinstance(expected_type, tuple):
        return any(_matches_expected_type(value, t) for t in expected_type)
    if expected_type is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, expected_type)


def _format_type_name(expected_type):
    if isinstance(expected_type, tuple):
        return ' or '.join(t.__name__ for t in expected_type)
    return expected_type.__name__


def validate_schema(data, schema, *, allow_empty=False, strict=True):
    """
    Lightweight Zod-equivalent dict schema validator.

    Each schema entry maps ``field_name`` to a rule dict supporting:
    ``type``, ``required``, ``allow_none``, ``default``, ``min_len``, ``max_len``,
    ``min_val``, ``max_val``, ``choices``, and ``validator``.
    When ``strict=True``, unknown fields are rejected with ``InputValidationError``.
    """
    if strict:
        obj = reject_unknown_fields(data, schema.keys(), allow_empty=allow_empty)
    else:
        obj = require_object_body(data, allow_empty=allow_empty)

    validated = {}
    for field, rules in schema.items():
        if not isinstance(rules, dict):
            raise ValueError(f'Schema rule for "{field}" must be a dict')
        required = bool(rules.get('required', False))
        allow_none = bool(rules.get('allow_none', False))
        default = rules.get('default', _MISSING)

        if field not in obj:
            if required:
                raise InputValidationError(f'{field} is required')
            if default is not _MISSING:
                validated[field] = default
            continue

        val = obj[field]
        if val is None:
            if allow_none:
                validated[field] = None
                continue
            if default is not _MISSING and not required:
                validated[field] = default
                continue
            raise InputValidationError(f'{field} cannot be null')

        expected_type = rules.get('type')
        if expected_type is not None and not _matches_expected_type(val, expected_type):
            raise InputValidationError(f'{field} must be of type {_format_type_name(expected_type)}')

        if 'choices' in rules and val not in rules['choices']:
            opts = ', '.join(repr(c) for c in rules['choices'])
            raise InputValidationError(f'{field} must be one of: {opts}')

        if ('min_len' in rules or 'max_len' in rules) and hasattr(val, '__len__'):
            min_len = rules.get('min_len')
            max_len = rules.get('max_len')
            length = len(val)
            if min_len is not None and length < min_len:
                raise InputValidationError(f'{field} length must be at least {min_len}')
            if max_len is not None and length > max_len:
                raise InputValidationError(f'{field} length must be at most {max_len}')

        if ('min_val' in rules or 'max_val' in rules) and isinstance(val, (int, float)) and not isinstance(val, bool):
            min_val = rules.get('min_val')
            max_val = rules.get('max_val')
            if min_val is not None and val < min_val:
                raise InputValidationError(f'{field} must be at least {min_val}')
            if max_val is not None and val > max_val:
                raise InputValidationError(f'{field} must be at most {max_val}')

        validator = rules.get('validator')
        if callable(validator):
            try:
                val = validator(val)
            except InputValidationError:
                raise
            except ValueError as exc:
                raise InputValidationError(str(exc)) from exc

        validated[field] = val

    if not strict:
        for key, val in obj.items():
            if key not in validated:
                validated[key] = val

    return validated


AI_CONSENT_VERSION = '2026-12-23'

VALID_CONSENT_VERSIONS = frozenset({'2026-12-04', '2026-12-23'})


def require_object_body(data, *, allow_empty=True):
    """Ensure parsed request payload is a JSON object (dict) rather than list/scalar."""
    if data is None:
        if allow_empty:
            return {}
        raise InputValidationError('Request body must be a JSON object')
    if not isinstance(data, dict):
        raise InputValidationError('Request body must be a JSON object')
    if not allow_empty and not data:
        raise InputValidationError('Request body cannot be empty')
    return data


def reject_unknown_fields(data, allowed_fields, *, allow_empty=True):
    """Strict schema guard (Zod `.strict()` equivalent): reject any unexpected request fields."""
    obj = require_object_body(data, allow_empty=allow_empty)
    allowed = set(allowed_fields)
    unknown = sorted(str(k) for k in obj.keys() if k not in allowed)
    if unknown:
        raise InputValidationError(f"Unexpected field(s): {', '.join(unknown)}")
    return obj


def parse_bool(value, field_name, *, default=None):
    """Strictly parse a boolean field (rejects strings, ints, and other non-bool types)."""
    if value is None:
        if default is not None:
            return default
        raise InputValidationError(f'{field_name} must be a boolean')
    if not isinstance(value, bool):
        raise InputValidationError(f'{field_name} must be a boolean')
    return value


def parse_string(
    value,
    field_name,
    *,
    min_len=1,
    max_len=500,
    strip=True,
    allow_none=False,
    default=None,
    allow_newlines=False,
):
    """Validate string type, length bounds, and absence of control characters."""
    if value is None:
        if allow_none:
            return default
        raise InputValidationError(f'{field_name} must be a string')
    if not isinstance(value, str):
        raise InputValidationError(f'{field_name} must be a string')

    bad_re = _CONTROL_CHARS_RE if allow_newlines else _CONTROL_OR_NEWLINE_RE
    if bad_re.search(value):
        raise InputValidationError(f'{field_name} contains invalid control characters')

    cleaned = value.strip() if strip else value
    if len(cleaned) < min_len or len(cleaned) > max_len:
        if min_len == 0:
            raise InputValidationError(f'{field_name} must be at most {max_len} characters')
        raise InputValidationError(
            f'{field_name} must be between {min_len} and {max_len} characters'
        )
    return cleaned


def parse_enum(value, field_name, allowed_values, *, default=None):
    """Validate a string field against a fixed allowlist of values."""
    if value is None:
        if default is not None:
            return default
        raise InputValidationError(f'{field_name} is required')
    if not isinstance(value, str) or value not in allowed_values:
        opts = ', '.join(f'"{v}"' for v in allowed_values)
        raise InputValidationError(f'{field_name} must be one of: {opts}')
    return value


def parse_string_list(
    value,
    field_name,
    *,
    max_items=20,
    min_items=0,
    item_min_len=1,
    item_max_len=100,
    default=None,
):
    """Validate a bounded list of non-empty safe strings."""
    if value is None:
        if default is not None:
            return list(default)
        raise InputValidationError(f'{field_name} must be a list')
    if not isinstance(value, list):
        raise InputValidationError(f'{field_name} must be a list of at most {max_items} items')
    if len(value) < min_items or len(value) > max_items:
        raise InputValidationError(
            f'{field_name} must contain between {min_items} and {max_items} items'
        )
    cleaned_items = []
    for idx, item in enumerate(value):
        cleaned = parse_string(
            item,
            f'{field_name}[{idx}]',
            min_len=item_min_len,
            max_len=item_max_len,
            strip=True,
            allow_newlines=False,
        )
        cleaned_items.append(cleaned)
    return cleaned_items


def validate_url(value, field_name='url', *, allowed_schemes=('https',), max_len=2048, allow_none=False):
    """Validate a URL string against scheme, host, length, and whitespace rules."""
    if value is None:
        if allow_none:
            return None
        raise InputValidationError(f'{field_name} must be a URL string')
    cleaned = parse_string(value, field_name, min_len=1, max_len=max_len, strip=True, allow_newlines=False)
    if any(ch.isspace() for ch in cleaned):
        raise InputValidationError(f'{field_name} must not contain whitespace')
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in allowed_schemes or not parsed.netloc:
        raise InputValidationError(f'Invalid {field_name}')
    return cleaned


def validate_iso_timestamp(value, field_name='timestamp', *, default=None):
    """Validate an ISO-8601 timestamp string safe for Firestore document IDs."""
    if value is None:
        if default is not None:
            return default
        raise InputValidationError(f'{field_name} must be a timestamp string')
    cleaned = parse_string(value, field_name, min_len=1, max_len=64, strip=True, allow_newlines=False)
    if not _TIMESTAMP_ID_RE.match(cleaned) or '..' in cleaned:
        raise InputValidationError(f'Invalid {field_name} format')
    return cleaned


def validate_function_name(value, field_name='function_name'):
    """Validate an optional target function/symbol name."""
    if value is None:
        return None
    cleaned = parse_string(value, field_name, min_len=0, max_len=200, strip=True, allow_newlines=False)
    return cleaned or None


def require_ai_consent(data, require_current_version=False):
    """Ensure request payload carries explicit `ai_consent: true` before invoking AI.

    Args:
        data: Request payload dict.
        require_current_version: If True, only the current AI_CONSENT_VERSION
            ('2026-12-23') is accepted. This is intended for batch runs.
            Normal routes accept any valid version during rollout.

    Returns:
        dict with 'version' and 'consented_at' keys.

    Raises:
        ConsentRequiredError: If consent is missing or false.
        InputValidationError: If version is not valid or (if
            require_current_version=True) is not the current version.
    """
    if not isinstance(data, dict) or data.get('ai_consent') is not True:
        raise ConsentRequiredError(
            'Explicit consent is required before sending code or metadata to third-party AI providers.'
        )
    raw_version = data.get('ai_consent_version')
    raw_at = data.get('ai_consent_at')

    # Determine the consent version: use provided version or default to current
    # New users get AI_CONSENT_VERSION = '2026-12-23'; old users keep their version
    # during rollout, so we only apply the current version requirement when
    # require_current_version=True.
    if raw_version is not None:
        version = (
            parse_string(raw_version, 'ai_consent_version', min_len=0, max_len=32, strip=True)
            or AI_CONSENT_VERSION
        )
    else:
        version = AI_CONSENT_VERSION

    consented_at = (
        parse_string(raw_at, 'ai_consent_at', min_len=0, max_len=64, strip=True)
        if raw_at is not None
        else ''
    )

    # Always validate that the version is in the set of valid versions.
    # During rollout, old versions (2026-12-04) are accepted for
    # normal routes; batch runs require the current version.
    if version not in VALID_CONSENT_VERSIONS:
        raise InputValidationError(
            f"AI consent version '{version}' is not valid. "
            f"Valid versions: {sorted(VALID_CONSENT_VERSIONS)}. "
            f"Please re-consent to continue."
        )

    # If require_current_version is True (batch runs), only the current version
    # '2026-12-23' is accepted. Old valid versions are rejected, forcing re-consent.
    if require_current_version and version != AI_CONSENT_VERSION:
        raise InputValidationError(
            f"AI consent version '{version}' is not the current version. "
            f"Valid versions: {sorted(VALID_CONSENT_VERSIONS)}. "
            f"Batch runs require the current version ('{AI_CONSENT_VERSION}'). "
            f"Please re-consent to continue."
        )

    return {
        'version': version,
        'consented_at': consented_at,
    }


def parse_repo_full_name(repo_full):
    """Validate and split `owner/repo` into `(owner, repo_name, repo_id)` using GitHub's rules."""
    if not isinstance(repo_full, str):
        raise InputValidationError(MSG_REPO_FORMAT)

    cleaned = repo_full.strip()
    parts = cleaned.split('/')
    if len(parts) != 2:
        raise InputValidationError(MSG_REPO_FORMAT)

    raw_owner, raw_repo = parts
    try:
        owner = validate_github_owner(raw_owner)
        repo_name = validate_github_repo(raw_repo)
    except ValueError as exc:
        msg = str(exc)
        raise InputValidationError(
            msg if msg in SAFE_REPO_VALIDATION_MESSAGES else MSG_REPO_FORMAT
        ) from exc

    return owner, repo_name, f'{owner}_{repo_name}'


def parse_positive_int(value, field_name='number', max_value=10_000_000):
    """Parse a positive integer request parameter within bounds (rejects bools and floats)."""
    if isinstance(value, bool) or isinstance(value, float):
        raise InputValidationError(f'{field_name} must be a positive integer')
    if isinstance(value, int):
        num = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped or not stripped.isdigit():
            raise InputValidationError(f'{field_name} must be a positive integer')
        num = int(stripped)
    else:
        raise InputValidationError(f'{field_name} must be a positive integer')

    if num < 1 or num > max_value:
        raise InputValidationError(f'{field_name} must be between 1 and {max_value}')
    return num


def sanitize_repo_path(path, field_name='file_path'):
    """Validate a repository-relative file path without traversal or control characters."""
    if not isinstance(path, str):
        raise InputValidationError(f'{field_name} must be a non-empty string')

    cleaned = path.strip()
    if not cleaned or len(cleaned) > 500:
        raise InputValidationError(f'{field_name} must be between 1 and 500 characters')

    if _CONTROL_OR_NEWLINE_RE.search(cleaned):
        raise InputValidationError(f'Invalid {field_name}')

    if (
        cleaned.startswith('/')
        or cleaned.startswith('\\')
        or '\\' in cleaned
        or '\x00' in cleaned
    ):
        raise InputValidationError(f'Invalid {field_name}')

    segments = cleaned.split('/')
    if any(seg in ('', '.', '..') for seg in segments):
        raise InputValidationError(f'Path traversal or empty segment is not allowed in {field_name}')

    return cleaned


def validate_repo_id(repo_id):
    """Validate an encoded `owner_repo` identifier."""
    if not isinstance(repo_id, str) or not _REPO_ID_RE.match(repo_id) or '..' in repo_id:
        raise InputValidationError('Invalid repo_id')
    return repo_id


def validate_git_ref(ref, field_name='ref'):
    """Validate a Git branch, tag, or relative ref string."""
    if not isinstance(ref, str) or not _REF_RE.match(ref.strip()) or '..' in ref:
        raise InputValidationError(f'Invalid {field_name}')
    return ref.strip()


def validate_job_id(job_id):
    """Validate a job identifier."""
    if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id):
        raise InputValidationError('Invalid job_id')
    return job_id
