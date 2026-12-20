# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Custom exception handler and error redaction helpers for DRF."""
import logging
from django.conf import settings
from rest_framework.exceptions import Throttled
from rest_framework.response import Response
from rest_framework.views import exception_handler

logger = logging.getLogger(__name__)

_SAFE_INTERNAL_MESSAGE = 'An internal server error occurred.'


def _extract_detail_message(detail):
    """Flatten DRF ErrorDetail / list / dict structures into a clean message string."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list) and detail:
        return '; '.join(_extract_detail_message(item) for item in detail)
    if isinstance(detail, dict) and detail:
        parts = [f'{k}: {_extract_detail_message(v)}' for k, v in detail.items()]
        return '; '.join(parts)
    return str(detail)


def sanitize_error_payload(payload, status_code):
    """Redact raw exception strings from 5xx error payloads when DEBUG=False."""
    if status_code >= 500 and not getattr(settings, 'DEBUG', False):
        return {
            'error': _SAFE_INTERNAL_MESSAGE,
            'code': 'INTERNAL_ERROR',
        }
    return payload


def sanitize_domain_response(response):
    """Ensure a DRF Response returned by domain error helpers never leaks 5xx internals."""
    if response.status_code >= 500 and not getattr(settings, 'DEBUG', False):
        response.data = sanitize_error_payload(response.data, response.status_code)
    return response


def custom_exception_handler(exc, context):
    """Handle exceptions and return consistent, redacted JSON responses."""
    response = exception_handler(exc, context)

    if response is not None:
        if response.status_code >= 500 and not getattr(settings, 'DEBUG', False):
            logger.exception('Server error in DRF handler (%s)', type(exc).__name__)
            response.data = {
                'error': True,
                'code': 'INTERNAL_ERROR',
                'message': _SAFE_INTERNAL_MESSAGE,
                'status_code': response.status_code,
            }
            return response

        raw_msg = _extract_detail_message(exc.detail) if hasattr(exc, 'detail') else str(exc)
        payload = {
            'error': True,
            'message': raw_msg,
            'status_code': response.status_code,
        }
        if isinstance(exc, Throttled):
            wait_sec = max(1, int(exc.wait or 60))
            payload['code'] = 'RATE_LIMITED'
            payload['retry_after'] = wait_sec
            payload['message'] = f'Rate limit exceeded. Try again in {wait_sec} seconds.'
            response['Retry-After'] = str(wait_sec)
        response.data = payload
    else:
        logger.exception('Unhandled exception (%s)', type(exc).__name__)
        response = Response(
            {
                'error': True,
                'code': 'INTERNAL_ERROR',
                'message': _SAFE_INTERNAL_MESSAGE,
                'status_code': 500,
            },
            status=500,
        )

    return response
