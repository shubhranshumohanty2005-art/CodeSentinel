"""Input validation helpers to prevent IDOR, path traversal, and malformed identifiers."""
import re

_OWNER_OR_REPO_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$')
_REPO_ID_RE = re.compile(r'^[A-Za-z0-9._-]{3,205}$')
_REF_RE = re.compile(r'^[A-Za-z0-9._~^/-]{1,120}$')
_JOB_ID_RE = re.compile(r'^[A-Za-z0-9_-]{4,80}$')


class InputValidationError(ValueError):
    """Raised when user-supplied request fields fail validation."""


class ConsentRequiredError(InputValidationError):
    """Raised when explicit user AI processing consent is missing or false."""


AI_CONSENT_VERSION = '2026-12-04'


def require_ai_consent(data):
    """Ensure request payload carries explicit `ai_consent: true` before invoking AI."""
    if not isinstance(data, dict) or data.get('ai_consent') is not True:
        raise ConsentRequiredError(
            'Explicit consent is required before sending code or metadata to third-party AI providers.'
        )
    version = data.get('ai_consent_version') or AI_CONSENT_VERSION
    consented_at = data.get('ai_consent_at') or ''
    return {
        'version': str(version)[:32],
        'consented_at': str(consented_at)[:64],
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
    """Parse a positive integer request parameter within bounds."""
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise InputValidationError(f'{field_name} must be a positive integer') from exc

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
