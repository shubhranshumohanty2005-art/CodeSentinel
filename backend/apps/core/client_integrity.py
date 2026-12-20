# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Short-lived HMAC-signed client integrity token minting, verification, and silent refresh.

Tokens bind a hashed user ID (`uid_hash`), hashed client IP (`ip_hash`), issued-at (`iat`),
and expiry (`exp`) and are signed with HMAC-SHA256 using either `CLIENT_INTEGRITY_SECRET`
or a domain-separated key derived from `settings.SECRET_KEY`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any

from django.conf import settings
from django.http import JsonResponse

from apps.core.throttling import get_client_ip

logger = logging.getLogger(__name__)

INTEGRITY_HEADER = 'X-Integrity-Token'
_INTEGRITY_META_KEY = 'HTTP_X_INTEGRITY_TOKEN'
_KEY_DERIVATION_DOMAIN = b'codesentinel:client-integrity:v1'
_MAX_TOKEN_LENGTH = 2048
_DEFAULT_TTL_SECONDS = 15 * 60
_DEFAULT_REFRESH_WINDOW_SECONDS = 5 * 60


def _hash_value(value: str) -> str:
    """Return a truncated SHA-256 hex digest so raw UIDs/IPs never enter tokens or logs."""
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _b64url_decode(encoded: str) -> bytes:
    padding = '=' * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode('ascii'))


def _get_signing_key() -> bytes:
    explicit = (
        getattr(settings, 'CLIENT_INTEGRITY_SECRET', None)
        or os.getenv('CLIENT_INTEGRITY_SECRET', '')
    )
    explicit = str(explicit).strip()
    if explicit:
        return explicit.encode('utf-8')
    base_secret = str(getattr(settings, 'SECRET_KEY', '') or '')
    if not base_secret:
        raise RuntimeError('DJANGO_SECRET_KEY or CLIENT_INTEGRITY_SECRET must be configured')
    return hmac.new(base_secret.encode('utf-8'), _KEY_DERIVATION_DOMAIN, hashlib.sha256).digest()


def _get_ttl_seconds(override: int | None = None) -> int:
    if override is not None:
        return max(1, int(override))
    val = getattr(settings, 'CLIENT_INTEGRITY_TTL_SECONDS', None)
    try:
        parsed = int(val) if val is not None else _DEFAULT_TTL_SECONDS
        return parsed if parsed > 0 else _DEFAULT_TTL_SECONDS
    except (TypeError, ValueError):
        return _DEFAULT_TTL_SECONDS


def _get_refresh_window_seconds() -> int:
    val = getattr(settings, 'CLIENT_INTEGRITY_REFRESH_WINDOW_SECONDS', None)
    try:
        parsed = int(val) if val is not None else _DEFAULT_REFRESH_WINDOW_SECONDS
        return parsed if parsed > 0 else _DEFAULT_REFRESH_WINDOW_SECONDS
    except (TypeError, ValueError):
        return _DEFAULT_REFRESH_WINDOW_SECONDS


def _sign_segment(payload_b64: str) -> str:
    sig = hmac.new(_get_signing_key(), payload_b64.encode('ascii'), hashlib.sha256).digest()
    return _b64url_encode(sig)


def extract_integrity_token(request) -> str:
    """Read the integrity token strictly from the `X-Integrity-Token` header (never query params)."""
    raw = request.META.get(_INTEGRITY_META_KEY)
    if not isinstance(raw, str) or not raw.strip():
        headers = getattr(request, 'headers', None)
        if headers is not None:
            raw = headers.get(INTEGRITY_HEADER, '')
    return raw.strip() if isinstance(raw, str) else ''


def mint_integrity_token(
    request,
    uid: str,
    *,
    ttl_seconds: int | None = None,
    now: float | None = None,
) -> str:
    """Mint a short-lived HMAC-SHA256 token bound to hashed `uid` and client IP."""
    if not uid or not str(uid).strip():
        raise ValueError('uid is required to mint an integrity token')

    issued_at = int(time.time() if now is None else now)
    ttl = _get_ttl_seconds(ttl_seconds)
    client_ip = get_client_ip(request)

    payload = {
        'v': 1,
        'uid_hash': _hash_value(str(uid)),
        'ip_hash': _hash_value(client_ip),
        'iat': issued_at,
        'exp': issued_at + ttl,
    }
    payload_bytes = json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8')
    payload_b64 = _b64url_encode(payload_bytes)
    sig_b64 = _sign_segment(payload_b64)
    return f'{payload_b64}.{sig_b64}'


def verify_integrity_token(
    token: str,
    request,
    uid: str | None,
    *,
    now: float | None = None,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    """
    Verify HMAC signature, structure, expiry, `uid_hash`, and `ip_hash` in constant time.

    Returns `(valid, reason_code, payload_or_none)`.
    """
    if not token or not isinstance(token, str):
        return False, 'missing', None
    cleaned = token.strip()
    if not cleaned:
        return False, 'missing', None
    if len(cleaned) > _MAX_TOKEN_LENGTH or cleaned.count('.') != 1:
        return False, 'malformed', None

    payload_b64, sig_b64 = cleaned.split('.', 1)
    if not payload_b64 or not sig_b64:
        return False, 'malformed', None

    try:
        expected_sig = _sign_segment(payload_b64)
    except Exception:
        return False, 'signing_unavailable', None

    if not hmac.compare_digest(sig_b64, expected_sig):
        return False, 'bad_signature', None

    try:
        raw_json = _b64url_decode(payload_b64).decode('utf-8')
        payload = json.loads(raw_json)
    except Exception:
        return False, 'malformed_payload', None

    if not isinstance(payload, dict):
        return False, 'malformed_payload', None

    exp = payload.get('exp')
    token_uid_hash = payload.get('uid_hash')
    token_ip_hash = payload.get('ip_hash')
    if (
        not isinstance(exp, int)
        or not isinstance(token_uid_hash, str)
        or not isinstance(token_ip_hash, str)
    ):
        return False, 'missing_claims', None

    current = time.time() if now is None else now
    if exp <= current:
        return False, 'expired', None

    if not uid or not hmac.compare_digest(token_uid_hash, _hash_value(str(uid))):
        return False, 'uid_mismatch', None

    client_ip = get_client_ip(request)
    if not hmac.compare_digest(token_ip_hash, _hash_value(client_ip)):
        return False, 'ip_mismatch', None

    return True, None, payload


def should_refresh_token(payload: dict[str, Any] | None, *, now: float | None = None) -> bool:
    """Return True when a valid token has less than the refresh window (default 5 min) remaining."""
    if not isinstance(payload, dict):
        return False
    exp = payload.get('exp')
    if not isinstance(exp, int):
        return False
    current = time.time() if now is None else now
    return (exp - current) < _get_refresh_window_seconds()


def is_integrity_required() -> bool:
    """Return whether client integrity token enforcement is active."""
    configured = getattr(settings, 'REQUIRE_CLIENT_INTEGRITY', None)
    if configured is not None:
        return bool(configured)
    raw = os.getenv('REQUIRE_CLIENT_INTEGRITY')
    if raw is not None and raw.strip():
        return raw.strip().lower() in ('true', '1', 'yes')
    return not getattr(settings, 'TESTING', False)


def enforce_client_integrity(request, uid: str | None, *, now: float | None = None) -> JsonResponse | None:
    """
    Validate `X-Integrity-Token` for expensive endpoints when `REQUIRE_CLIENT_INTEGRITY` is enabled.

    Returns a 403 `JsonResponse` on failure, or `None` when allowed.
    If the token is valid with `< 5 min` remaining, stores a fresh replacement token on
    `request._integrity_refresh_token` for silent header refresh.
    """
    token = extract_integrity_token(request)
    required = is_integrity_required()
    request._integrity_refresh_token = None

    if not required:
        if token and uid:
            valid, _reason, payload = verify_integrity_token(token, request, uid, now=now)
            if valid and should_refresh_token(payload, now=now):
                try:
                    request._integrity_refresh_token = mint_integrity_token(request, uid, now=now)
                except Exception:
                    pass
        return None

    if not token:
        client_ip = get_client_ip(request)
        logger.warning(
            'Client integrity token missing (uid_hash=%s ip_hash=%s)',
            _hash_value(str(uid)) if uid else 'none',
            _hash_value(client_ip),
            extra={
                'event': 'client_integrity_failed',
                'reason': 'missing',
                'uid_hash': _hash_value(str(uid)) if uid else 'none',
                'ip_hash': _hash_value(client_ip),
            },
        )
        return JsonResponse(
            {
                'error': 'Client integrity token is required.',
                'code': 'INTEGRITY_TOKEN_REQUIRED',
            },
            status=403,
        )

    valid, reason, payload = verify_integrity_token(token, request, uid, now=now)
    if not valid:
        client_ip = get_client_ip(request)
        logger.warning(
            'Client integrity token rejected (reason=%s uid_hash=%s ip_hash=%s)',
            reason,
            _hash_value(str(uid)) if uid else 'none',
            _hash_value(client_ip),
            extra={
                'event': 'client_integrity_failed',
                'reason': reason,
                'uid_hash': _hash_value(str(uid)) if uid else 'none',
                'ip_hash': _hash_value(client_ip),
            },
        )
        return JsonResponse(
            {
                'error': 'Invalid or expired client integrity token.',
                'code': 'INTEGRITY_TOKEN_INVALID',
            },
            status=403,
        )

    if should_refresh_token(payload, now=now) and uid:
        try:
            request._integrity_refresh_token = mint_integrity_token(request, uid, now=now)
        except Exception as exc:
            logger.warning('Failed to mint refreshed integrity token: %s', type(exc).__name__)

    return None


def attach_integrity_token_header(response, token: str | None):
    """Attach `X-Integrity-Token` onto an HttpResponse or DRF Response when present."""
    if response is not None and token:
        response[INTEGRITY_HEADER] = token
    return response


__all__ = [
    'INTEGRITY_HEADER',
    'extract_integrity_token',
    'mint_integrity_token',
    'verify_integrity_token',
    'should_refresh_token',
    'is_integrity_required',
    'enforce_client_integrity',
    'attach_integrity_token_header',
]
