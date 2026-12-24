# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Soft bot & automation heuristics for the EXPENSIVE rate-limit tier.

Never hard-bans legitimate users on heuristics alone. When a request scores at or above
the heuristic threshold, emits a structured `bot_heuristic_triggered` warning log with
hashed actor identifiers and recommends lowering the per-minute EXPENSIVE limit to
`RL_BOT_EXPENSIVE_PER_MIN` (default 2/min).
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import os
import threading
import time

from django.conf import settings

from apps.core.throttling import get_client_ip

logger = logging.getLogger(__name__)

_DEFAULT_BOT_EXPENSIVE_PER_MIN = 2
_BOT_SCORE_THRESHOLD = 2
_RAPID_CADENCE_MS = 300
_CADENCE_TTL_SECONDS = 10

_AUTOMATION_UA_TOKENS: tuple[str, ...] = (
    'python-requests',
    'curl',
    'wget',
    'scrapy',
    'headlesschrome',
    'puppeteer',
    'playwright',
    'selenium',
    'axios/',
    'node-fetch',
    'go-http-client',
)

_HEADLESS_META_HEADERS: tuple[str, ...] = (
    'HTTP_X_PLAYWRIGHT',
    'HTTP_X_PUPPETEER',
    'HTTP_X_SELENIUM',
    'HTTP_X_AUTOMATION',
    'HTTP_X_HEADLESS',
)


@dataclass(frozen=True)
class BotHeuristicResult:
    """Outcome of evaluating soft bot/automation heuristics for a request."""

    flagged: bool
    score: int
    reasons: tuple[str, ...]


def _hash_value(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]


def get_bot_expensive_limit() -> int:
    """Return the lowered per-minute EXPENSIVE limit applied to heuristic-flagged actors."""
    raw = os.getenv('RL_BOT_EXPENSIVE_PER_MIN')
    if raw is not None and str(raw).strip():
        try:
            parsed = int(str(raw).strip())
            if parsed > 0:
                return parsed
        except (TypeError, ValueError):
            pass
    configured = getattr(settings, 'RL_BOT_EXPENSIVE_PER_MIN', _DEFAULT_BOT_EXPENSIVE_PER_MIN)
    try:
        parsed = int(configured)
        return parsed if parsed > 0 else _DEFAULT_BOT_EXPENSIVE_PER_MIN
    except (TypeError, ValueError):
        return _DEFAULT_BOT_EXPENSIVE_PER_MIN


_cadence_lock = threading.Lock()
_cadence_state: dict[str, int] = {}


def reset_cadence_state() -> None:
    """Clear in-process cadence tracking (for tests)."""
    with _cadence_lock:
        _cadence_state.clear()


def _check_rapid_cadence(actor_hash: str, now: float) -> bool:
    """
    Check whether the actor sent another EXPENSIVE request within 300ms in-process.
    Uses zero Redis commands and fails open on unexpected errors.
    """
    now_ms = int(now * 1000)
    ttl_ms = _CADENCE_TTL_SECONDS * 1000
    try:
        with _cadence_lock:
            if len(_cadence_state) > 4096:
                cutoff = now_ms - ttl_ms
                for k in [key for key, ts in _cadence_state.items() if ts < cutoff]:
                    _cadence_state.pop(k, None)
            prev_ms = _cadence_state.get(actor_hash)
            _cadence_state[actor_hash] = now_ms
        if prev_ms is None:
            return False
        gap_ms = now_ms - prev_ms
        return 0 <= gap_ms < _RAPID_CADENCE_MS
    except Exception as exc:
        logger.debug('Bot cadence check failed open: %s', type(exc).__name__)
        return False


def evaluate_bot_heuristics(
    request,
    user_id: str | None = None,
    *,
    now: float | None = None,
    check_cadence: bool = True,
) -> BotHeuristicResult:
    """
    Score a request against soft automation signals without blocking or hard-banning.

    Signals:
    - Missing User-Agent (+2)
    - Automation/CLI User-Agent token (+3)
    - Headless browser headers / Sec-CH-UA HeadlessChrome (+3)
    - Missing both Origin and Referer on POST/PUT/PATCH (+1)
    - Rapid cadence < 300ms between EXPENSIVE requests in Redis (+2, fail-open)
    """
    score = 0
    reasons: list[str] = []

    meta = getattr(request, 'META', {}) or {}
    ua = (meta.get('HTTP_USER_AGENT') or '').strip()
    ua_lower = ua.lower()

    if not ua:
        score += 2
        reasons.append('missing_user_agent')
    elif any(token in ua_lower for token in _AUTOMATION_UA_TOKENS):
        score += 3
        reasons.append('automation_user_agent')

    sec_ch_ua = (meta.get('HTTP_SEC_CH_UA') or '').lower()
    if (
        'headlesschrome' in sec_ch_ua
        or any(bool((meta.get(hdr) or '').strip()) for hdr in _HEADLESS_META_HEADERS)
    ):
        score += 3
        reasons.append('headless_header')

    method = (getattr(request, 'method', '') or '').upper()
    if method in ('POST', 'PUT', 'PATCH'):
        origin = (meta.get('HTTP_ORIGIN') or '').strip()
        referer = (meta.get('HTTP_REFERER') or '').strip()
        if not origin and not referer:
            score += 1
            reasons.append('missing_origin_and_referer')

    client_ip = get_client_ip(request)
    ip_hash = _hash_value(client_ip)
    uid_hash = _hash_value(str(user_id)) if user_id else 'none'
    actor_hash = uid_hash if user_id else ip_hash

    # Cheap local pre-check: header signals alone already flag this actor, so the
    # Redis cadence round trip cannot change the outcome. Skip it to save commands.
    if check_cadence and score < _BOT_SCORE_THRESHOLD:
        current = time.time() if now is None else now
        if _check_rapid_cadence(actor_hash, current):
            score += 2
            reasons.append('rapid_cadence')

    flagged = score >= _BOT_SCORE_THRESHOLD
    result = BotHeuristicResult(flagged=flagged, score=score, reasons=tuple(reasons))

    if flagged:
        logger.warning(
            'Bot heuristic triggered (score=%d reasons=%s ip_hash=%s uid_hash=%s)',
            score,
            ','.join(reasons),
            ip_hash,
            uid_hash,
            extra={
                'event': 'bot_heuristic_triggered',
                'ip_hash': ip_hash,
                'uid_hash': uid_hash,
                'reasons': reasons,
                'score': score,
            },
        )

    return result


__all__ = [
    'BotHeuristicResult',
    'evaluate_bot_heuristics',
    'get_bot_expensive_limit',
]
