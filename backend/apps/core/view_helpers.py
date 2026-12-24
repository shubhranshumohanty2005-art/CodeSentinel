# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Shared error translation for GitHub, validation, and AI service exceptions."""
import logging
import re
import uuid
from rest_framework.response import Response
from apps.core import firestore_client as db
from apps.core.exceptions import sanitize_error_payload
from apps.core.validation import InputValidationError

logger = logging.getLogger(__name__)

_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')

_SAFE_ERROR_MESSAGES = {
    'INVALID_INPUT': 'Invalid request payload.',
    'CONSENT_REQUIRED': 'Explicit AI processing consent is required.',
    'INTERNAL_ERROR': 'An internal server error occurred.',
    'GITHUB_TOKEN_EXPIRED': 'Your GitHub token has expired or been revoked. Please reconnect GitHub.',
    'GITHUB_ORG_APPROVAL_REQUIRED': (
        'Access to one or more repositories is restricted by GitHub organization OAuth app policy. '
        'Request or grant organization approval and refresh.'
    ),
    'GITHUB_PERMISSION_ERROR': 'Insufficient GitHub permissions for this repository.',
    'GITHUB_API_ERROR': 'GitHub API request failed.',
    'GITHUB_UNPROCESSABLE': 'GitHub rejected the request parameters.',
    'GITHUB_RESPONSE_TOO_LARGE': 'GitHub response exceeded the maximum allowed size.',
    'AI_RATE_LIMITED': 'AI analysis capacity is temporarily exhausted. Please try again shortly.',
    'AI_ALL_PROVIDERS_CAPPED': 'All AI provider daily caps have been reached. Please try again after UTC midnight.',
    'AI_DAILY_BUDGET_EXCEEDED': 'Daily AI analysis budget reached. Please try again after UTC midnight.',
    'AI_CONCURRENCY_LIMIT': 'Too many AI analyses are running right now. Please try again shortly.',
    'AI_SERVICE_UNAVAILABLE': 'AI analysis is temporarily paused. Please try again later.',
}

_GITHUB_API_CODES = frozenset({
    'GITHUB_API_ERROR',
    'GITHUB_UNPROCESSABLE',
    'GITHUB_RESPONSE_TOO_LARGE',
})

_AI_RATE_LIMIT_CODES = frozenset({
    'AI_RATE_LIMITED',
    'AI_DAILY_BUDGET_EXCEEDED',
    'AI_CONCURRENCY_LIMIT',
})


def _sanitize_request_id(raw) -> str | None:
    if isinstance(raw, str):
        candidate = raw.strip()
        if _REQUEST_ID_RE.match(candidate):
            return candidate
    return None


def get_request_id(request=None) -> str:
    """Return a validated request ID from request metadata/attributes, or generate a short hex ID."""
    if request is not None:
        attr_id = _sanitize_request_id(getattr(request, 'request_id', None))
        if attr_id:
            return attr_id
        meta = getattr(request, 'META', None)
        if isinstance(meta, dict):
            header_id = _sanitize_request_id(meta.get('HTTP_X_REQUEST_ID'))
            if header_id:
                return header_id
    return uuid.uuid4().hex[:12]


def _safe_positive_int(value, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def get_safe_validation_message(exc, fallback: str = 'Invalid request payload.') -> str:
    """Return a whitelisted static validation message (never echoes raw input or stack traces)."""
    from apps.github_integration.url_safety import SAFE_REPO_VALIDATION_MESSAGES

    msg = exc.args[0] if getattr(exc, 'args', None) else None
    if isinstance(msg, str) and msg in SAFE_REPO_VALIDATION_MESSAGES:
        return msg
    return fallback


def safe_error_response(
    exc,
    *,
    request=None,
    code='INVALID_INPUT',
    default_message='Invalid request payload.',
    status_code=400,
    context='request',
):
    """Log exception type server-side and return a static, safe DRF Response with request_id."""
    req_id = get_request_id(request)
    fallback_msg = default_message if isinstance(default_message, str) and default_message else (
        _SAFE_ERROR_MESSAGES.get(code, _SAFE_ERROR_MESSAGES['INVALID_INPUT'])
    )
    safe_msg = get_safe_validation_message(exc, fallback_msg) if code == 'INVALID_INPUT' else fallback_msg
    logger.warning(
        'Request rejected in %s (status=%s, code=%s, type=%s, request_id=%s)',
        context,
        status_code,
        code,
        type(exc).__name__,
        req_id,
    )
    resp = Response({'error': safe_msg, 'code': code, 'request_id': req_id}, status=status_code)
    resp['X-Request-ID'] = req_id
    return resp


def error_payload_from_exception(exc, uid=None):
    """Translate known domain exceptions into static safe `(payload_dict, http_status, headers)`."""
    from apps.github_integration.github_client import (
        GitHubAPIError,
        GitHubTokenExpiredError,
        GitHubRateLimitError,
        GitHubOrgRestrictionError,
        GitHubPermissionError,
    )
    from apps.ai.ai_client import AIRateLimitError, AIServiceUnavailableError

    if isinstance(exc, InputValidationError):
        return {'error': 'Invalid request input.', 'code': 'INVALID_INPUT'}, 400, {}

    if isinstance(exc, GitHubTokenExpiredError):
        if uid:
            db.clear_github_token(uid)
            from apps.github_integration.services import invalidate_user_repos_cache
            invalidate_user_repos_cache(uid)
        return {
            'error': _SAFE_ERROR_MESSAGES['GITHUB_TOKEN_EXPIRED'],
            'code': 'GITHUB_TOKEN_EXPIRED',
            'reconnect': True,
        }, 401, {}

    if isinstance(exc, GitHubOrgRestrictionError):
        raw_url = getattr(exc, 'approval_url', '')
        safe_url = raw_url if isinstance(raw_url, str) and raw_url.startswith('https://') else ''
        return {
            'error': _SAFE_ERROR_MESSAGES['GITHUB_ORG_APPROVAL_REQUIRED'],
            'code': 'GITHUB_ORG_APPROVAL_REQUIRED',
            'approval_url': safe_url,
        }, 403, {}

    if isinstance(exc, GitHubPermissionError):
        raw_status = getattr(exc, 'status_code', 403)
        status_code = 404 if raw_status == 404 else 403
        msg = (
            'The requested GitHub resource was not found or is not accessible.'
            if status_code == 404
            else _SAFE_ERROR_MESSAGES['GITHUB_PERMISSION_ERROR']
        )
        return {'error': msg, 'code': 'GITHUB_PERMISSION_ERROR'}, status_code, {}

    if isinstance(exc, GitHubRateLimitError):
        retry_after = _safe_positive_int(getattr(exc, 'retry_after', 60), 60)
        reset_at = getattr(exc, 'reset_at', None)
        if not isinstance(reset_at, (int, float, str, type(None))):
            reset_at = None
        headers = {'Retry-After': str(retry_after)}
        return {
            'error': f'GitHub API rate limit exceeded. Retry in {retry_after}s.',
            'code': 'GITHUB_RATE_LIMIT',
            'retry_after': retry_after,
            'reset_at': reset_at,
        }, 429, headers

    if isinstance(exc, GitHubAPIError):
        raw_status = getattr(exc, 'status_code', 502)
        try:
            status_code = int(raw_status)
        except (TypeError, ValueError):
            status_code = 502
        if status_code < 400 or status_code > 599:
            status_code = 502
        raw_code = getattr(exc, 'code', 'GITHUB_API_ERROR')
        code = raw_code if raw_code in _GITHUB_API_CODES else 'GITHUB_API_ERROR'
        if code in ('GITHUB_UNPROCESSABLE', 'GITHUB_RESPONSE_TOO_LARGE'):
            msg = _SAFE_ERROR_MESSAGES[code]
        elif status_code == 404:
            msg = 'The requested GitHub resource was not found.'
        elif status_code == 403:
            msg = 'GitHub API access was denied.'
        elif status_code == 422:
            msg = _SAFE_ERROR_MESSAGES['GITHUB_UNPROCESSABLE']
        elif status_code >= 500:
            msg = 'GitHub API is temporarily unavailable. Please try again later.'
        else:
            msg = _SAFE_ERROR_MESSAGES['GITHUB_API_ERROR']
        return {'error': msg, 'code': code}, status_code, {}

    if isinstance(exc, AIRateLimitError):
        retry_after = _safe_positive_int(getattr(exc, 'retry_after', 60), 60)
        raw_code = getattr(exc, 'code', 'AI_RATE_LIMITED')
        headers = {'Retry-After': str(retry_after)}
        if raw_code == 'AI_ALL_PROVIDERS_CAPPED' or type(exc).__name__ == 'AllProvidersCappedError':
            return {
                'error': _SAFE_ERROR_MESSAGES['AI_ALL_PROVIDERS_CAPPED'],
                'code': 'AI_ALL_PROVIDERS_CAPPED',
                'retry_after': retry_after,
            }, 503, headers
        code = raw_code if raw_code in _AI_RATE_LIMIT_CODES else 'AI_RATE_LIMITED'
        return {
            'error': _SAFE_ERROR_MESSAGES[code],
            'code': code,
            'retry_after': retry_after,
        }, 429, headers

    if isinstance(exc, AIServiceUnavailableError):
        retry_after = _safe_positive_int(getattr(exc, 'retry_after', 300), 300)
        headers = {'Retry-After': str(retry_after)}
        return {
            'error': _SAFE_ERROR_MESSAGES['AI_SERVICE_UNAVAILABLE'],
            'code': 'AI_SERVICE_UNAVAILABLE',
            'retry_after': retry_after,
        }, 503, headers

    return sanitize_error_payload(
        {'error': _SAFE_ERROR_MESSAGES['INTERNAL_ERROR'], 'code': 'INTERNAL_ERROR'},
        500,
    ), 500, {}


def handle_domain_exception(exc, uid=None, context='request', request=None):
    """Log exception type only and return a safe DRF Response with request_id."""
    req_id = get_request_id(request)
    payload, status_code, headers = error_payload_from_exception(exc, uid=uid)
    exc_type = type(exc).__name__
    if status_code >= 500:
        logger.error(
            'Unhandled error in %s (status=%s, type=%s, request_id=%s)',
            context,
            status_code,
            exc_type,
            req_id,
        )
    else:
        logger.warning(
            'Handled domain error in %s (status=%s, type=%s, request_id=%s)',
            context,
            status_code,
            exc_type,
            req_id,
        )
    response_payload = {**payload, 'request_id': req_id}
    resp = Response(response_payload, status=status_code)
    resp['X-Request-ID'] = req_id
    for k, v in headers.items():
        resp[k] = v
    return resp
