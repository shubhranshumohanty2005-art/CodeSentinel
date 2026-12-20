# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
GitHub webhook receiver view.

Verifies `X-Hub-Signature-256` in constant time before parsing any payload,
fails closed when `GITHUB_WEBHOOK_SECRET` is not configured, enforces body size
limits, and applies WEBHOOK-tier rate limiting when `apps.core.rate_limit` is available.
"""
import json
import logging
import os

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .webhooks import extract_webhook_metadata, verify_github_webhook_signature

logger = logging.getLogger(__name__)

DEFAULT_MAX_BODY_BYTES = 1048576  # 1 MiB


def _get_max_body_bytes() -> int:
    """Resolve the configured maximum webhook body size in bytes."""
    raw = getattr(settings, 'MAX_BODY_BYTES', None)
    if raw is None or raw == '':
        raw = os.getenv('MAX_BODY_BYTES', str(DEFAULT_MAX_BODY_BYTES))
    try:
        parsed = int(raw)
        return parsed if parsed > 0 else DEFAULT_MAX_BODY_BYTES
    except (TypeError, ValueError):
        return DEFAULT_MAX_BODY_BYTES


def _get_webhook_secret() -> str:
    """Read the configured GitHub webhook secret from settings or environment."""
    raw = getattr(settings, 'GITHUB_WEBHOOK_SECRET', '') or os.getenv('GITHUB_WEBHOOK_SECRET', '')
    return raw.strip() if isinstance(raw, str) else ''


def _check_webhook_rate_limit(request):
    """Enforce WEBHOOK-tier rate limiting when `apps.core.rate_limit` is importable."""
    try:
        from apps.core.rate_limit import apply_rate_limit_headers, enforce_rate_limit
    except ImportError:
        return None, None
    result = enforce_rate_limit(request, 'WEBHOOK', key_prefix='gh_webhook')
    return result, apply_rate_limit_headers


def _finalize_response(response: JsonResponse, rl_result, apply_headers) -> JsonResponse:
    """Attach rate-limit headers when a rate-limit result is available."""
    if rl_result is not None and apply_headers is not None:
        apply_headers(response, rl_result)
    return response


def _reject_json_constant(token: str):
    raise ValueError(f'Disallowed JSON constant: {token}')


def _payload_too_large_response() -> JsonResponse:
    return JsonResponse(
        {'error': 'Request payload exceeds maximum allowed size.', 'code': 'PAYLOAD_TOO_LARGE'},
        status=413,
    )


@csrf_exempt
def github_webhook_view(request):
    """
    POST /api/github/webhook/

    Public webhook endpoint authenticated solely via HMAC-SHA256 signature verification.
    """
    try:
        if request.method != 'POST':
            response = JsonResponse(
                {'error': 'Method not allowed.', 'code': 'METHOD_NOT_ALLOWED'},
                status=405,
            )
            response['Allow'] = 'POST'
            return response

        rl_result, apply_headers = _check_webhook_rate_limit(request)
        if rl_result is not None and not rl_result.allowed:
            return rl_result.error_response

        max_body_bytes = _get_max_body_bytes()
        content_length = request.META.get('CONTENT_LENGTH')
        if content_length:
            try:
                if int(content_length) > max_body_bytes:
                    return _finalize_response(_payload_too_large_response(), rl_result, apply_headers)
            except (TypeError, ValueError):
                pass

        try:
            raw_body = request.body
        except RequestDataTooBig:
            return _finalize_response(_payload_too_large_response(), rl_result, apply_headers)

        if len(raw_body) > max_body_bytes:
            return _finalize_response(_payload_too_large_response(), rl_result, apply_headers)

        secret = _get_webhook_secret()
        if not secret:
            logger.error('GitHub webhook rejected: GITHUB_WEBHOOK_SECRET is not configured')
            return _finalize_response(
                JsonResponse(
                    {
                        'error': 'Webhook receiver is not configured.',
                        'code': 'WEBHOOK_NOT_CONFIGURED',
                    },
                    status=503,
                ),
                rl_result,
                apply_headers,
            )

        sig_header = request.headers.get('X-Hub-Signature-256')
        if not verify_github_webhook_signature(raw_body, sig_header, secret):
            meta = extract_webhook_metadata(request.headers)
            logger.warning(
                'GitHub webhook rejected: invalid signature event=%s delivery=%s',
                meta['event'] or 'unknown',
                meta['delivery'] or 'unknown',
            )
            return _finalize_response(
                JsonResponse(
                    {
                        'error': 'Invalid or missing webhook signature.',
                        'code': 'INVALID_SIGNATURE',
                    },
                    status=401,
                ),
                rl_result,
                apply_headers,
            )

        try:
            payload = json.loads(raw_body.decode('utf-8'), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return _finalize_response(
                JsonResponse(
                    {'error': 'Invalid JSON payload.', 'code': 'INVALID_JSON'},
                    status=400,
                ),
                rl_result,
                apply_headers,
            )

        if not isinstance(payload, dict):
            return _finalize_response(
                JsonResponse(
                    {'error': 'Webhook payload must be a JSON object.', 'code': 'INVALID_PAYLOAD'},
                    status=400,
                ),
                rl_result,
                apply_headers,
            )

        meta = extract_webhook_metadata(request.headers)
        event_name = meta['event']
        delivery_id = meta['delivery']
        logger.info(
            'GitHub webhook accepted event=%s delivery=%s',
            event_name or 'unknown',
            delivery_id or 'unknown',
        )
        return _finalize_response(
            JsonResponse(
                {'received': True, 'event': event_name, 'delivery': delivery_id},
                status=202,
            ),
            rl_result,
            apply_headers,
        )
    except Exception as exc:
        logger.error('Unhandled error in GitHub webhook handler (%s)', exc.__class__.__name__)
        return JsonResponse(
            {'error': 'Internal server error.', 'code': 'INTERNAL_ERROR'},
            status=500,
        )
