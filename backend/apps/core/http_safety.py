# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""HTTP payload, outbound timeout, and bounded response safety helpers."""
import math
import os
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse

DEFAULT_MAX_BODY_BYTES = 1048576  # 1 MiB
MIN_BODY_BYTES = 1024
MIN_OUTBOUND_TIMEOUT = 1.0
MAX_OUTBOUND_TIMEOUT = 60.0
DEFAULT_MAX_JSON_BYTES = 5 * 1024 * 1024  # 5 MiB


class ResponseTooLargeError(ValueError):
    """Raised when an upstream HTTP response exceeds the configured byte limit."""


def get_max_body_bytes(default_override=None) -> int:
    """Return the configured maximum request body size in bytes (bounded >= 1024)."""
    fallback = DEFAULT_MAX_BODY_BYTES
    if default_override is not None:
        try:
            fallback = int(default_override)
        except (TypeError, ValueError):
            fallback = DEFAULT_MAX_BODY_BYTES

    raw = os.getenv('MAX_BODY_BYTES')
    if raw is not None and raw.strip() != '':
        try:
            value = int(raw.strip())
        except ValueError:
            value = fallback
    else:
        value = fallback

    return max(MIN_BODY_BYTES, value)


BODY_LIMITS = {
    'default': get_max_body_bytes(),
    'auth': 65536,
    'webhook': 1048576,
    'csp_report': 16384,
    'metadata': 65536,
    'connect_repo': 16384,
}


def _payload_too_large_response(limit: int) -> JsonResponse:
    return JsonResponse(
        {
            'error': 'Request payload too large',
            'code': 'PAYLOAD_TOO_LARGE',
            'maxBytes': limit,
        },
        status=413,
    )


def enforce_body_size(request, max_bytes=None) -> JsonResponse | None:
    """Return a 413 JsonResponse if request Content-Length or readable body exceeds limit."""
    if max_bytes is None:
        limit = get_max_body_bytes()
    else:
        try:
            parsed_limit = int(max_bytes)
            limit = max(1, parsed_limit) if parsed_limit > 0 else get_max_body_bytes()
        except (TypeError, ValueError):
            limit = get_max_body_bytes()

    meta = getattr(request, 'META', None) or {}
    raw_cl = meta.get('CONTENT_LENGTH')
    if raw_cl in (None, ''):
        headers = getattr(request, 'headers', None)
        if headers is not None:
            raw_cl = headers.get('Content-Length')

    if raw_cl not in (None, ''):
        try:
            content_length = int(str(raw_cl).strip())
        except (TypeError, ValueError):
            content_length = None
        if content_length is not None and content_length > limit:
            return _payload_too_large_response(limit)

    try:
        body = request.body
    except RequestDataTooBig:
        return _payload_too_large_response(limit)
    except Exception:
        # Body stream may already be consumed or unavailable on synthetic requests.
        return None

    if isinstance(body, (bytes, bytearray)) and len(body) > limit:
        return _payload_too_large_response(limit)

    return None


def get_outbound_timeout(env_name: str, default_seconds: float) -> float:
    """Read a float timeout env var clamped strictly to [1.0, 60.0] seconds."""
    raw = os.getenv(env_name)
    value = None
    if raw is not None and raw.strip() != '':
        try:
            value = float(raw.strip())
        except ValueError:
            value = None

    if value is None or not math.isfinite(value):
        try:
            value = float(default_seconds)
        except (TypeError, ValueError):
            value = 10.0
        if not math.isfinite(value):
            value = 10.0

    return min(MAX_OUTBOUND_TIMEOUT, max(MIN_OUTBOUND_TIMEOUT, value))


def _close_response_quietly(response) -> None:
    close_fn = getattr(response, 'close', None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _check_response_content_length(response, max_bytes: int) -> None:
    headers = getattr(response, 'headers', None)
    if not headers or not hasattr(headers, 'get'):
        return
    raw_cl = headers.get('Content-Length')
    if raw_cl in (None, ''):
        raw_cl = headers.get('content-length')
    if not isinstance(raw_cl, (str, int, bytes)):
        return
    try:
        cl_text = raw_cl.decode('ascii', errors='ignore').strip() if isinstance(raw_cl, bytes) else str(raw_cl).strip()
        if not cl_text or not cl_text.isdigit():
            return
        content_length = int(cl_text)
    except (TypeError, ValueError):
        return
    if content_length > max_bytes:
        _close_response_quietly(response)
        raise ResponseTooLargeError(
            f'Upstream response exceeded maximum allowed size of {max_bytes} bytes'
        )


def read_bounded_json(response, max_bytes: int = DEFAULT_MAX_JSON_BYTES):
    """Safely parse a JSON HTTP response while enforcing a maximum body size in bytes."""
    import json

    limit = max(1, int(max_bytes))
    _check_response_content_length(response, limit)

    iter_fn = getattr(response, 'iter_content', None)
    if callable(iter_fn):
        chunks = []
        total = 0
        saw_bytes = False
        try:
            for chunk in iter_fn(chunk_size=65536):
                if not isinstance(chunk, (bytes, bytearray)):
                    return response.json()
                saw_bytes = True
                if not chunk:
                    continue
                total += len(chunk)
                if total > limit:
                    _close_response_quietly(response)
                    raise ResponseTooLargeError(
                        f'Upstream response exceeded maximum allowed size of {limit} bytes'
                    )
                chunks.append(bytes(chunk))
        except ResponseTooLargeError:
            raise
        except Exception:
            return response.json()

        if saw_bytes:
            return json.loads(b''.join(chunks).decode('utf-8'))

    return response.json()
