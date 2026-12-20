# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
GitHub webhook signature verification helpers.

Provides constant-time HMAC-SHA256 verification for `X-Hub-Signature-256`.
"""
import hashlib
import hmac
import re

_SHA256_HEADER_RE = re.compile(r'^sha256=[0-9a-f]{64}$')
_SAFE_HEADER_VALUE_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


def _get_header_ci(headers, name: str):
    """Perform a case-insensitive header lookup on a mapping or HttpHeaders object."""
    if headers is None:
        return None
    if hasattr(headers, 'get'):
        val = headers.get(name)
        if val is not None:
            return val
    target = name.lower()
    if hasattr(headers, 'items'):
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == target:
                return value
    return None


def _sanitize_header_value(raw: object) -> str:
    """Return a header value strictly matching `[A-Za-z0-9._-]{1,64}`, else `''`."""
    if not isinstance(raw, str):
        return ''
    if not _SAFE_HEADER_VALUE_RE.fullmatch(raw):
        return ''
    return raw


def extract_webhook_metadata(headers) -> dict[str, str]:
    """
    Extract sanitized GitHub webhook `X-GitHub-Event` and `X-GitHub-Delivery` headers.

    Values are bounded to `[A-Za-z0-9._-]{1,64}`. Missing or invalid values are
    normalized to `''`. Never reads or logs raw request bodies or secrets.
    """
    return {
        'event': _sanitize_header_value(_get_header_ci(headers, 'X-GitHub-Event')),
        'delivery': _sanitize_header_value(_get_header_ci(headers, 'X-GitHub-Delivery')),
    }


def verify_github_webhook_signature(
    payload: bytes | bytearray | str,
    header: str | None,
    secret: str | bytes | None,
) -> bool:
    """
    Verify a GitHub webhook `X-Hub-Signature-256` header in constant time.

    Args:
        payload: Raw request body bytes (or UTF-8 string).
        header: Value of the `X-Hub-Signature-256` header (`sha256=<64 hex chars>`).
        secret: Non-empty webhook secret configured on the repository/app.

    Returns:
        True if the signature is structurally valid and matches HMAC-SHA256(secret, payload).
    """
    if not secret or not isinstance(secret, (str, bytes, bytearray)):
        return False
    secret_bytes = secret.encode('utf-8') if isinstance(secret, str) else bytes(secret)
    if not secret_bytes:
        return False

    if payload is None or not isinstance(payload, (bytes, bytearray, str)):
        return False
    payload_bytes = payload.encode('utf-8') if isinstance(payload, str) else bytes(payload)

    if not isinstance(header, str):
        return False
    normalized_header = header.strip().lower()
    if not _SHA256_HEADER_RE.match(normalized_header):
        return False

    expected_digest = hmac.new(secret_bytes, payload_bytes, hashlib.sha256).hexdigest()
    expected_header = f'sha256={expected_digest}'
    return hmac.compare_digest(expected_header, normalized_header)
