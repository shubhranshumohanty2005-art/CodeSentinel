# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Invisible per-user output watermarking and daily AI output character caps.

Watermarks encode a short HMAC-signed per-user trace ID (`uid_hash + UTC day`) using
zero-width Unicode characters (`\u200b`, `\u200c`, `\u200d`, `\u2060`) with a magic
prefix and checksum byte. Watermarking is skipped for JSON payloads and pure code blocks
so structured outputs and copy-pasted source code are never corrupted.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import logging
import os
import re
import time

from django.conf import settings

from apps.core import redis_client

logger = logging.getLogger(__name__)

_DEFAULT_DAILY_OUTPUT_CHARS = 200000
_KEY_DERIVATION_DOMAIN = b'codesentinel:output-watermark:v1'
_WATERMARK_MAGIC = 0xA7
_TRACE_BYTES = 8  # 16 hex characters
_FRAME_BYTES = 1 + _TRACE_BYTES + 1  # magic + trace + checksum
_FRAME_ZW_LEN = _FRAME_BYTES * 4  # 2 bits per zero-width character

# 2-bit mapping using only the allowed zero-width characters
_BITS_TO_ZW = ('\u200b', '\u200c', '\u200d', '\u2060')
_ZW_TO_BITS = {ch: idx for idx, ch in enumerate(_BITS_TO_ZW)}
_ZW_RUN_RE = re.compile(r'[\u200b\u200c\u200d\u2060]{' + str(_FRAME_ZW_LEN) + r',}')
_FENCED_CODE_SPLIT_RE = re.compile(r'(```[\s\S]*?```)')


def _hash_value(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]


def _utc_day(now: float | None = None) -> str:
    ts = time.time() if now is None else now
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d')


def _get_watermark_key() -> bytes:
    base_secret = str(getattr(settings, 'SECRET_KEY', '') or '')
    return hmac.new(base_secret.encode('utf-8'), _KEY_DERIVATION_DOMAIN, hashlib.sha256).digest()


def _checksum_byte(trace_bytes: bytes) -> int:
    digest = hashlib.sha256(bytes([_WATERMARK_MAGIC]) + trace_bytes).digest()
    return digest[0]


def _encode_bytes_to_zw(raw: bytes) -> str:
    chars: list[str] = []
    for byte in raw:
        chars.append(_BITS_TO_ZW[(byte >> 6) & 0x03])
        chars.append(_BITS_TO_ZW[(byte >> 4) & 0x03])
        chars.append(_BITS_TO_ZW[(byte >> 2) & 0x03])
        chars.append(_BITS_TO_ZW[byte & 0x03])
    return ''.join(chars)


def _decode_zw_to_bytes(zw: str) -> bytes:
    out = bytearray()
    for idx in range(0, len(zw), 4):
        b = (
            (_ZW_TO_BITS[zw[idx]] << 6)
            | (_ZW_TO_BITS[zw[idx + 1]] << 4)
            | (_ZW_TO_BITS[zw[idx + 2]] << 2)
            | _ZW_TO_BITS[zw[idx + 3]]
        )
        out.append(b)
    return bytes(out)


def is_watermark_enabled() -> bool:
    """Return True when output watermarking is enabled via settings/env."""
    configured = getattr(settings, 'ENABLE_OUTPUT_WATERMARK', None)
    if configured is not None:
        return bool(configured)
    raw = os.getenv('ENABLE_OUTPUT_WATERMARK', 'true')
    return raw.strip().lower() in ('true', '1', 'yes')


def get_daily_output_char_limit() -> int:
    """Return per-user daily AI output character cap (0 disables)."""
    raw = os.getenv('AI_OUTPUT_DAILY_CHARS_PER_USER')
    if raw is not None and str(raw).strip():
        try:
            parsed = int(str(raw).strip())
            return max(0, parsed)
        except (TypeError, ValueError):
            pass
    configured = getattr(settings, 'AI_OUTPUT_DAILY_CHARS_PER_USER', _DEFAULT_DAILY_OUTPUT_CHARS)
    try:
        return max(0, int(configured))
    except (TypeError, ValueError):
        return _DEFAULT_DAILY_OUTPUT_CHARS


def build_trace_id(uid: str, *, day: str | None = None, now: float | None = None) -> str:
    """Return a deterministic 16-hex-char HMAC trace ID derived from hashed UID and UTC day."""
    uid_hash = _hash_value(str(uid))
    utc_day = day or _utc_day(now)
    msg = f'{uid_hash}:{utc_day}'.encode('utf-8')
    digest = hmac.new(_get_watermark_key(), msg, hashlib.sha256).hexdigest()
    return digest[: _TRACE_BYTES * 2]


def _looks_like_json(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < 2:
        return False
    return (stripped[0] == '{' and stripped[-1] == '}') or (
        stripped[0] == '[' and stripped[-1] == ']'
    )


def embed_zero_width_watermark(
    text: str,
    uid: str | None,
    *,
    day: str | None = None,
    now: float | None = None,
) -> str:
    """
    Embed an invisible zero-width trace watermark into prose text.

    Safely returns `text` unchanged when:
    - watermarking is disabled,
    - `uid` is missing or `text` is empty,
    - `text` appears to be JSON (`{...}` or `[...]`), or
    - `text` contains only fenced code blocks (or an unclosed code fence).
    """
    if not is_watermark_enabled() or not uid or not isinstance(text, str) or not text.strip():
        return text
    if _looks_like_json(text):
        return text

    # Avoid mutating text with an unclosed fenced code block
    if text.count('```') % 2 != 0:
        return text

    trace_id = build_trace_id(uid, day=day, now=now)
    trace_bytes = bytes.fromhex(trace_id)
    frame = bytes([_WATERMARK_MAGIC]) + trace_bytes + bytes([_checksum_byte(trace_bytes)])
    zw_tag = _encode_bytes_to_zw(frame)

    parts = _FENCED_CODE_SPLIT_RE.split(text)
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Fenced code block — never touch
            continue
        # Only embed into a non-empty prose segment without leaving it inside inline backticks
        if part.strip() and part.count('`') % 2 == 0:
            parts[idx] = f'{part}{zw_tag}'
            return ''.join(parts)

    return text


def extract_zero_width_watermark(text: str) -> str | None:
    """Extract and checksum-verify a zero-width trace ID from text, returning None if absent."""
    if not isinstance(text, str) or not text:
        return None
    for match in _ZW_RUN_RE.finditer(text):
        run = match.group(0)
        limit = len(run) - _FRAME_ZW_LEN + 1
        for offset in range(limit):
            candidate = run[offset : offset + _FRAME_ZW_LEN]
            decoded = _decode_zw_to_bytes(candidate)
            if decoded[0] != _WATERMARK_MAGIC:
                continue
            trace_bytes = decoded[1 : 1 + _TRACE_BYTES]
            expected_chk = _checksum_byte(trace_bytes)
            if decoded[-1] == expected_chk:
                return trace_bytes.hex()
    return None


def strip_zero_width_watermark(text: str) -> str:
    """Remove any embedded zero-width watermark sequence from text."""
    if not isinstance(text, str) or not text:
        return text

    def _replace(match: re.Match[str]) -> str:
        run = match.group(0)
        limit = len(run) - _FRAME_ZW_LEN + 1
        for offset in range(limit):
            candidate = run[offset : offset + _FRAME_ZW_LEN]
            decoded = _decode_zw_to_bytes(candidate)
            if decoded[0] == _WATERMARK_MAGIC:
                trace_bytes = decoded[1 : 1 + _TRACE_BYTES]
                if decoded[-1] == _checksum_byte(trace_bytes):
                    return run[:offset] + run[offset + _FRAME_ZW_LEN :]
        return run

    return _ZW_RUN_RE.sub(_replace, text)


def check_daily_output_cap(uid: str | None, *, now: float | None = None) -> tuple[bool, int, int]:
    """
    Check whether the hashed user ID is still under `AI_OUTPUT_DAILY_CHARS_PER_USER`.

    Returns `(allowed, used_chars, limit)`. Always fails open on Redis errors.
    """
    limit = get_daily_output_char_limit()
    if not uid or limit <= 0:
        return True, 0, limit

    key = f'rl:ai_chars:{_hash_value(str(uid))}:{_utc_day(now)}'
    try:
        client = redis_client.get_redis()
        if client is None:
            return True, 0, limit
        raw = client.get(key)
        used = int(raw) if raw is not None else 0
        return used < limit, used, limit
    except Exception as exc:
        logger.warning('AI output cap check failed open: %s', type(exc).__name__)
        return True, 0, limit


def record_output_chars(uid: str | None, char_count: int, *, now: float | None = None) -> int:
    """
    Increment the daily output character counter for the hashed user ID.

    Always fails open on Redis errors and returns the new total (or 0 on skip/failure).
    """
    count = max(0, int(char_count or 0))
    if not uid or count == 0:
        return 0

    key = f'rl:ai_chars:{_hash_value(str(uid))}:{_utc_day(now)}'
    try:
        client = redis_client.get_redis()
        if client is None:
            return 0
        new_total = int(client.incrby(key, count))
        if new_total == count:
            client.expire(key, 48 * 3600)
        return new_total
    except Exception as exc:
        logger.warning('AI output char counter failed open: %s', type(exc).__name__)
        return 0


__all__ = [
    'is_watermark_enabled',
    'get_daily_output_char_limit',
    'build_trace_id',
    'embed_zero_width_watermark',
    'extract_zero_width_watermark',
    'strip_zero_width_watermark',
    'check_daily_output_cap',
    'record_output_chars',
]
