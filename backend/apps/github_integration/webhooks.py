"""
GitHub webhook signature verification helpers.

Provides constant-time HMAC-SHA256 verification for `X-Hub-Signature-256`.
"""
import hashlib
import hmac
import re

_SHA256_HEADER_RE = re.compile(r'^sha256=[0-9a-f]{64}$')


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
