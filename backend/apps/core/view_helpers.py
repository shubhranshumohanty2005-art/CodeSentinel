"""Shared error translation for GitHub, validation, and AI service exceptions."""
import logging
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.exceptions import sanitize_error_payload
from apps.core.validation import InputValidationError

logger = logging.getLogger(__name__)


def error_payload_from_exception(exc, uid=None):
    """Translate known domain exceptions into `(payload_dict, http_status, headers)`."""
    from apps.github_integration.github_client import (
        GitHubAPIError,
        GitHubTokenExpiredError,
        GitHubRateLimitError,
        GitHubOrgRestrictionError,
        GitHubPermissionError,
    )
    from apps.ai.ai_client import AIRateLimitError, AIServiceUnavailableError

    if isinstance(exc, InputValidationError):
        return {'error': str(exc), 'code': 'INVALID_INPUT'}, 400, {}

    if isinstance(exc, GitHubTokenExpiredError):
        if uid:
            db.clear_github_token(uid)
            from apps.github_integration.services import invalidate_user_repos_cache
            invalidate_user_repos_cache(uid)
        return {
            'error': str(exc),
            'code': exc.code,
            'reconnect': True,
        }, 401, {}

    if isinstance(exc, GitHubOrgRestrictionError):
        return {
            'error': str(exc),
            'code': exc.code,
            'approval_url': exc.approval_url,
        }, 403, {}

    if isinstance(exc, GitHubPermissionError):
        return {'error': str(exc), 'code': exc.code}, exc.status_code, {}

    if isinstance(exc, GitHubRateLimitError):
        headers = {'Retry-After': str(exc.retry_after)}
        return {
            'error': str(exc),
            'code': exc.code,
            'retry_after': exc.retry_after,
            'reset_at': exc.reset_at,
        }, 429, headers

    if isinstance(exc, GitHubAPIError):
        return {'error': str(exc), 'code': exc.code}, exc.status_code, {}

    if isinstance(exc, AIRateLimitError):
        headers = {'Retry-After': str(exc.retry_after)}
        return {
            'error': str(exc),
            'code': exc.code,
            'retry_after': exc.retry_after,
        }, 429, headers

    if isinstance(exc, AIServiceUnavailableError):
        headers = {'Retry-After': str(exc.retry_after)}
        return {
            'error': str(exc),
            'code': exc.code,
            'retry_after': exc.retry_after,
        }, 503, headers

    return sanitize_error_payload(
        {'error': str(exc) or 'Internal server error', 'code': 'INTERNAL_ERROR'},
        500,
    ), 500, {}


def handle_domain_exception(exc, uid=None, context='request'):
    """Log and return a DRF Response for any view-level exception."""
    payload, status_code, headers = error_payload_from_exception(exc, uid=uid)
    if status_code >= 500:
        logger.error(f"Unhandled error in {context}: {exc}")
    else:
        logger.warning(f"Handled domain error in {context} (status={status_code}): {exc}")
    resp = Response(payload, status=status_code)
    for k, v in headers.items():
        resp[k] = v
    return resp
