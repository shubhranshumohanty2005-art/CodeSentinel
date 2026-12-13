"""Strict input validation and schema helpers to prevent IDOR, mass assignment, and injection."""
import re
from urllib.parse import urlparse

_OWNER_OR_REPO_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$')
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


AI_CONSENT_VERSION = '2026-12-04'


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


def require_ai_consent(data):
    """Ensure request payload carries explicit `ai_consent: true` before invoking AI."""
    if not isinstance(data, dict) or data.get('ai_consent') is not True:
        raise ConsentRequiredError(
            'Explicit consent is required before sending code or metadata to third-party AI providers.'
        )
    raw_version = data.get('ai_consent_version')
    raw_at = data.get('ai_consent_at')
    version = (
        parse_string(raw_version, 'ai_consent_version', min_len=0, max_len=32, strip=True)
        if raw_version is not None
        else AI_CONSENT_VERSION
    ) or AI_CONSENT_VERSION
    consented_at = (
        parse_string(raw_at, 'ai_consent_at', min_len=0, max_len=64, strip=True)
        if raw_at is not None
        else ''
    )
    return {
        'version': version,
        'consented_at': consented_at,
    }


def parse_repo_full_name(repo_full):
    """Validate and split `owner/repo` into `(owner, repo_name, repo_id)`."""
    if not isinstance(repo_full, str):
        raise InputValidationError('repo must be a string in "owner/name" format')

    cleaned = repo_full.strip()
    parts = cleaned.split('/')
    if len(parts) != 2:
        raise InputValidationError('repo must be in "owner/name" format')

    owner, repo_name = parts
    if (
        not _OWNER_OR_REPO_RE.match(owner)
        or not _OWNER_OR_REPO_RE.match(repo_name)
        or '..' in owner
        or '..' in repo_name
    ):
        raise InputValidationError('Invalid repository owner or name')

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
