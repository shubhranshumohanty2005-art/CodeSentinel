# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
AI Client — Unified interface with automatic fallback chain, short timeouts,
circuit breaker, lazy SDK imports, and optional streaming.

Tries providers in order: NVIDIA NIM -> Gemini -> Groq
Catches timeouts, 429 rate limits, and 5xx errors, trips a short-lived circuit
breaker for failing providers, and fails fast to the next healthy provider.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import functools
import inspect
import json
import logging
import math
import os
import random
import re
import sys
import threading
import time
import uuid
from django.conf import settings
from apps.ai.guardrails import (
    AIInvalidOutputError,
    MAX_PROMPT_CHARS,
    MAX_SYSTEM_CHARS,
    clamp_max_tokens,
    redact_text_secrets,
    sanitize_ai_json_strings,
    sanitize_prompt_text,
)
from apps.ai.provider_quota import (
    check_provider_available,
    invalidate_health_cache,
    record_provider_usage,
    seconds_until_utc_midnight,
)
from apps.core.http_safety import get_outbound_timeout
from apps.core.in_flight import build_safe_call_key, deduped_cached_call
from apps.core.logging_utils import hash_uid
from apps.core.redis_client import get_redis
from apps.core.timing import timed
from apps.core.usage import get_protective_max_tokens, is_protective_mode, record_ai_call
from apps.core.watermark import (
    build_trace_id,
    check_daily_output_cap,
    embed_zero_width_watermark,
    is_watermark_enabled,
    record_output_chars,
)
from apps.github_integration.url_safety import (
    ALLOWED_AI_HOSTS,
    ensure_no_redirect_response,
    validate_outbound_url,
)

logger = logging.getLogger(__name__)

# Short per-provider timeout so slow/hung providers fail fast to fallback
PROVIDER_TIMEOUT = get_outbound_timeout("AI_PROVIDER_TIMEOUT", 10.0)
CIRCUIT_OPEN_SECONDS = int(os.getenv("AI_CIRCUIT_OPEN_SECONDS", "60"))


def get_chain_timeout() -> float:
    """Return the overall AI fallback chain deadline in seconds (bounded [1.0, 60.0])."""
    return get_outbound_timeout("AI_CHAIN_TIMEOUT", 25.0)


def get_max_retries_per_provider() -> int:
    """Return max retry attempts per retryable AI provider failure (clamped [0, 2])."""
    raw = os.getenv("AI_MAX_RETRIES_PER_PROVIDER", "1")
    try:
        retries = int(str(raw).strip())
    except (TypeError, ValueError):
        retries = 1
    return max(0, min(2, retries))


def _get_bounded_int_env(name: str, default: int, *, min_value: int, max_value: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(min_value, min(max_value, value))


def get_max_attempts_per_call() -> int:
    """Return max upstream provider attempts permitted in a single generate() call."""
    return _get_bounded_int_env("AI_MAX_ATTEMPTS_PER_CALL", 6, min_value=1, max_value=12)


def get_max_attempts_per_user_daily() -> int:
    """Return max upstream provider attempts per user per UTC day (includes failures/retries)."""
    return _get_bounded_int_env("AI_MAX_PROVIDER_ATTEMPTS_PER_USER_DAILY", 120, min_value=1, max_value=2000)


def get_max_attempts_global_daily() -> int:
    """Return max total upstream provider attempts per UTC day (includes failures/retries)."""
    return _get_bounded_int_env("AI_MAX_PROVIDER_ATTEMPTS_GLOBAL_DAILY", 1200, min_value=1, max_value=20000)


def _get_fallback_worker_budget(total_budget: int) -> int:
    """Split an integer budget across Gunicorn workers for safe in-memory fallback."""
    if total_budget <= 1:
        return max(1, total_budget)
    raw_workers = os.getenv("GUNICORN_WORKERS", "2")
    try:
        workers = max(1, int(str(raw_workers).strip()))
    except (TypeError, ValueError):
        workers = 2
    return max(1, total_budget // workers)


def get_ai_cache_ttl() -> int:
    """Return short-TTL Redis cache duration in seconds for opt-in cached AI calls (0 disables)."""
    raw = os.getenv("AI_CACHE_TTL", "45")
    try:
        ttl = int(str(raw).strip())
    except ValueError:
        ttl = 45
    return min(300, max(0, ttl))


class AIRateLimitError(RuntimeError):
    """Raised when AI capacity, daily budget, or all upstream provider quotas are exhausted."""
    def __init__(self, message, retry_after=60, code='AI_RATE_LIMITED'):
        super().__init__(message)
        self.retry_after = int(retry_after)
        self.code = code


class AllProvidersCappedError(AIRateLimitError):
    """Raised when all AI providers have reached their configured daily quota caps."""
    status_code = 503

    def __init__(
        self,
        message='All AI providers have reached their daily quota. Please try again after UTC midnight.',
        retry_after=None,
        code='AI_ALL_PROVIDERS_CAPPED',
    ):
        if retry_after is None:
            retry_after = seconds_until_utc_midnight()
        super().__init__(message, retry_after=retry_after, code=code)
        self.status_code = 503


class AIServiceUnavailableError(RuntimeError):
    """Raised when AI generation is disabled via kill switch."""
    def __init__(self, message='AI analysis is temporarily paused. Please try again later.', retry_after=300):
        super().__init__(message)
        self.retry_after = int(retry_after)
        self.code = 'AI_SERVICE_UNAVAILABLE'


class AIAllProvidersFailedError(RuntimeError):
    """Raised when the AI fallback chain fails due to non-quota or mixed provider errors."""

    def __init__(
        self,
        message,
        *,
        attempts=None,
        code='AI_ALL_PROVIDERS_FAILED',
        status_code=503,
        retry_after=None,
    ):
        super().__init__(message)
        self.attempts = list(attempts or [])
        self.code = code
        self.status_code = int(status_code)
        self.retry_after = int(retry_after) if retry_after is not None else None


_concurrency_lock = threading.Lock()
_concurrency_cap = None
_concurrency_sem = None
_budget_lock = threading.Lock()
_local_daily_budget = {}
_refunded_reservations = set()
_MAX_REFUNDED_CACHE = 4096
_attempts_lock = threading.Lock()
_local_attempt_counts = {}


def reset_local_attempt_counters() -> None:
    """Clear in-memory provider-attempt counters and reservation refund set (intended for tests)."""
    with _attempts_lock:
        _local_attempt_counts.clear()
    with _budget_lock:
        _refunded_reservations.clear()


def _increment_attempt_counter(key: str, limit: int) -> bool:
    """
    Atomically increment a non-refundable provider-attempt counter (48h TTL).

    Falls back to a bounded per-worker in-memory counter if Redis is unavailable
    so outages never allow unlimited upstream provider attempts.
    """
    r = get_redis()
    if r is not None:
        try:
            count = int(r.incr(key))
            if count == 1:
                r.expire(key, 48 * 3600)
            return count <= limit
        except Exception as exc:
            logger.warning(
                "AI attempt counter Redis fallback (%s); using bounded local cap",
                type(exc).__name__,
            )

    local_limit = _get_fallback_worker_budget(limit)
    with _attempts_lock:
        cur = int(_local_attempt_counts.get(key, 0)) + 1
        _local_attempt_counts[key] = cur
        return cur <= local_limit


def _consume_provider_attempt(uid: str | None) -> None:
    """
    Enforce separate global and per-user daily caps on raw upstream provider attempts.

    These counters are NEVER refunded on failure, so retries, failing PR reviews,
    and Retry summary loops remain strictly bounded.
    """
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    global_limit = get_max_attempts_global_daily()
    global_key = f"ai_attempts:global:{day}"
    if not _increment_attempt_counter(global_key, global_limit):
        raise AIRateLimitError(
            "Daily AI provider attempt capacity reached. Please try again after UTC midnight.",
            retry_after=seconds_until_utc_midnight(),
            code="AI_ATTEMPT_LIMIT_EXCEEDED",
        )

    uid_hash = hash_uid(uid) if uid else None
    if uid_hash:
        user_limit = get_max_attempts_per_user_daily()
        user_key = f"ai_attempts:u:{uid_hash}:{day}"
        if not _increment_attempt_counter(user_key, user_limit):
            raise AIRateLimitError(
                "You have reached your daily AI attempt limit. Please try again after UTC midnight.",
                retry_after=seconds_until_utc_midnight(),
                code="AI_ATTEMPT_LIMIT_EXCEEDED",
            )


def _get_ai_semaphore():
    global _concurrency_cap, _concurrency_sem
    cap = max(1, int(os.getenv("AI_MAX_CONCURRENT", "8")))
    with _concurrency_lock:
        if _concurrency_sem is None or _concurrency_cap != cap:
            _concurrency_cap = cap
            _concurrency_sem = threading.BoundedSemaphore(cap)
        return _concurrency_sem


def _check_kill_switch():
    if os.getenv("AI_KILL_SWITCH", "false").lower() in ("true", "1", "yes"):
        raise AIServiceUnavailableError()


def reserve_daily_budget(amount: int = 1) -> str | None:
    """
    Atomically reserve `amount` slots from the global UTC daily AI budget.

    Rolls back the increment when the budget is exceeded. Falls back to a
    bounded per-worker in-memory counter when Redis is unavailable or errors
    (never allowing unlimited unbudgeted use). Returns an opaque idempotent
    reservation token encoding the backing store (`key|backend|uuid`).
    """
    delta = max(0, int(amount))
    budget = int(os.getenv("AI_DAILY_GLOBAL_BUDGET", "400"))
    if budget <= 0 or delta == 0:
        return None
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    key = f"ai_usage:daily:{day}"
    resv_id = uuid.uuid4().hex
    r = get_redis()
    if r is not None:
        try:
            count = int(r.incrby(key, delta)) if delta != 1 else int(r.incr(key))
            if count == delta:
                r.expire(key, 48 * 3600)
            if count > budget:
                try:
                    rolled = int(r.decrby(key, delta))
                    if rolled < 0:
                        r.setex(key, 48 * 3600, "0")
                except Exception as rollback_exc:
                    logger.warning("Daily AI budget rollback failed: %s", type(rollback_exc).__name__)
                raise AIRateLimitError(
                    "High demand right now — daily free AI quota reached. Please try again in ~60 minutes.",
                    retry_after=3600,
                    code="AI_DAILY_BUDGET_EXCEEDED",
                )
            return f"{key}|redis|{resv_id}"
        except AIRateLimitError:
            raise
        except Exception as exc:
            logger.warning(
                "Daily AI budget Redis reserve failed (%s); using bounded local fallback",
                type(exc).__name__,
            )

    local_budget = _get_fallback_worker_budget(budget) if r is not None else budget
    with _budget_lock:
        cur = _local_daily_budget.get(key, 0) + delta
        if cur > local_budget:
            raise AIRateLimitError(
                "Daily AI processing budget reached. Please try again tomorrow.",
                retry_after=3600,
                code="AI_DAILY_BUDGET_EXCEEDED",
            )
        _local_daily_budget[key] = cur
        return f"{key}|local|{resv_id}"


def _mark_reservation_refunded_local(resv_id: str) -> bool:
    with _budget_lock:
        if resv_id in _refunded_reservations:
            return False
        if len(_refunded_reservations) >= _MAX_REFUNDED_CACHE:
            _refunded_reservations.clear()
        _refunded_reservations.add(resv_id)
        return True


def refund_daily_budget(reservation_key: str | None, amount: int = 1) -> bool:
    """
    Refund a previously reserved daily global AI budget slot at most once.

    Clamped at >= 0. Returns True if a refund was applied, False if skipped
    (e.g., already refunded, invalid token, or zero amount).
    """
    if not reservation_key or not isinstance(reservation_key, str):
        return False
    delta = max(0, int(amount))
    if delta == 0:
        return False

    parts = reservation_key.split("|")
    if len(parts) == 3:
        base_key, backend, resv_id = parts
    elif len(parts) == 2:
        base_key, resv_id = parts
        backend = "redis" if get_redis() is not None else "local"
    else:
        base_key, backend, resv_id = reservation_key, ("redis" if get_redis() is not None else "local"), None

    if resv_id and not _mark_reservation_refunded_local(resv_id):
        return False

    if backend == "redis":
        r = get_redis()
        if r is not None:
            try:
                if resv_id:
                    claimed = r.set(f"ai_usage:refunded:{resv_id}", "1", nx=True, ex=48 * 3600)
                    if not claimed:
                        return False
                new_val = int(r.decrby(base_key, delta))
                if new_val < 0:
                    r.setex(base_key, 48 * 3600, "0")
                return True
            except Exception as exc:
                logger.warning("Daily AI budget Redis refund failed: %s", type(exc).__name__)
                return False
        return False

    with _budget_lock:
        cur = int(_local_daily_budget.get(base_key, 0))
        _local_daily_budget[base_key] = max(0, cur - delta)
        return True


def _consume_daily_budget() -> str | None:
    """Backward-compatible wrapper reserving 1 daily global AI budget slot."""
    return reserve_daily_budget(1)


@contextmanager
def _ai_concurrency_guard():
    sem = _get_ai_semaphore()
    acquired = sem.acquire(timeout=2.0)
    if not acquired:
        raise AIRateLimitError(
            "AI servers are currently busy handling concurrent requests. Please retry shortly.",
            retry_after=15,
            code="AI_CONCURRENCY_LIMIT",
        )
    try:
        yield
    finally:
        sem.release()


def get_ai_guard_status():
    """Return non-secret operational state of AI budgets & circuits for /api/status."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    budget = int(os.getenv("AI_DAILY_GLOBAL_BUDGET", "400"))
    kill = os.getenv("AI_KILL_SWITCH", "false").lower() in ("true", "1", "yes")
    used = 0
    r = get_redis()
    if r:
        try:
            val = r.get(f"ai_usage:daily:{day}")
            used = int(val) if val else 0
        except Exception:
            pass
    else:
        with _budget_lock:
            used = int(_local_daily_budget.get(f"ai_usage:daily:{day}", 0))
    return {
        "enabled": not kill,
        "daily_budget": budget,
        "daily_used": used,
        "quota_exhausted": bool(
            kill
            or (budget > 0 and used >= budget)
            or (_ai_mock_enabled() and _mock_quota_exhausted())
        ),
        "open_circuits": [name for name, _ in PROVIDER_NAMES if _is_circuit_open(name)],
    }

_cb_lock = threading.Lock()
_circuit_open_until = {}  # provider_name -> unix timestamp
_circuit_open_info = {}  # provider_name -> {'category': str, 'status_code': int | None, 'until': float}

_client_lock = threading.Lock()
_sdk_clients = {}


def _get_circuit_open_info(provider_name):
    """Return open circuit metadata dict (category, status_code, remaining_seconds), or None if closed."""
    now = time.time()
    with _cb_lock:
        until = _circuit_open_until.get(provider_name, 0.0)
        if until > now:
            meta = _circuit_open_info.get(provider_name) or {}
            return {
                'category': meta.get('category') or 'unknown',
                'status_code': meta.get('status_code'),
                'remaining_seconds': max(1, int(math.ceil(until - now))),
            }
        if provider_name in _circuit_open_until and until <= now:
            _circuit_open_until.pop(provider_name, None)
            _circuit_open_info.pop(provider_name, None)

    r = get_redis()
    if r:
        try:
            raw = r.get(f"ai_cb:{provider_name}")
            if raw:
                category = 'unknown'
                status_code = None
                if isinstance(raw, str) and ':' in raw:
                    cat_part, status_part = raw.split(':', 1)
                    if cat_part:
                        category = cat_part
                    if status_part.isdigit():
                        status_code = int(status_part)
                ttl = None
                try:
                    raw_ttl = r.ttl(f"ai_cb:{provider_name}")
                    if isinstance(raw_ttl, int) and raw_ttl > 0:
                        ttl = raw_ttl
                except Exception:
                    ttl = None
                return {
                    'category': category,
                    'status_code': status_code,
                    'remaining_seconds': ttl,
                }
        except Exception:
            pass
    return None


def _is_circuit_open(provider_name):
    """Return True if the provider's circuit breaker is currently open."""
    return _get_circuit_open_info(provider_name) is not None


def _open_circuit(provider_name, seconds=CIRCUIT_OPEN_SECONDS, *, category=None, status_code=None):
    """Trip the circuit breaker for a failing provider and record its safe reason."""
    until = time.time() + seconds
    safe_category = str(category or 'unknown')
    safe_status = int(status_code) if isinstance(status_code, int) else None
    with _cb_lock:
        _circuit_open_until[provider_name] = until
        _circuit_open_info[provider_name] = {
            'category': safe_category,
            'status_code': safe_status,
            'until': until,
        }
    r = get_redis()
    if r:
        try:
            r.setex(f"ai_cb:{provider_name}", seconds, f"{safe_category}:{safe_status or 'none'}")
        except Exception:
            pass


def _reset_circuit(provider_name):
    """Close/reset the circuit breaker for a provider."""
    with _cb_lock:
        _circuit_open_until.pop(provider_name, None)
        _circuit_open_info.pop(provider_name, None)
    r = get_redis()
    if r:
        try:
            r.delete(f"ai_cb:{provider_name}")
        except Exception:
            pass


def reset_all_circuits():
    """Reset all provider circuit breakers (useful in tests or recovery)."""
    with _cb_lock:
        _circuit_open_until.clear()
        _circuit_open_info.clear()
    for name, _ in PROVIDER_NAMES:
        _reset_circuit(name)
    invalidate_health_cache()


@functools.lru_cache(maxsize=1)
def get_nvidia_model():
    """Return the preferred NVIDIA NIM model (override via NVIDIA_MODEL or AI_DISCOVER_MODELS=true)."""
    default_model = os.getenv("NVIDIA_MODEL", "").strip() or "nvidia/nemotron-3.5-bolt-e4b"
    api_key = settings.NVIDIA_API_KEY
    if not api_key or os.getenv("AI_DISCOVER_MODELS", "false").lower() != "true":
        return default_model
    try:
        import requests
        url = "https://integrate.api.nvidia.com/v1/models"
        validate_outbound_url(url, allowed_hosts=ALLOWED_AI_HOSTS)
        res = requests.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=3,
            allow_redirects=False,
        )
        ensure_no_redirect_response(res)
        if res.status_code == 200:
            models = [m['id'] for m in res.json().get('data', [])]
            prefs = [
                "nvidia/nemotron-3.5-bolt-e4b",
                "nvidia/nemotron-3.5-lightning-30b-a3b",
                "mistralai/mistral-large-4-1t-a52b",
            ]
            for p in prefs:
                if p in models:
                    return p
    except Exception:
        pass
    return default_model


@functools.lru_cache(maxsize=1)
def get_groq_model():
    """Return the preferred Groq model (override via GROQ_MODEL or AI_DISCOVER_MODELS=true)."""
    default_model = os.getenv("GROQ_MODEL", "").strip() or "qwen/qwen3.8-27b"
    api_key = settings.GROQ_API_KEY
    if not api_key or os.getenv("AI_DISCOVER_MODELS", "false").lower() != "true":
        return default_model
    try:
        import requests
        url = "https://api.groq.com/openai/v1/models"
        validate_outbound_url(url, allowed_hosts=ALLOWED_AI_HOSTS)
        res = requests.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=3,
            allow_redirects=False,
        )
        ensure_no_redirect_response(res)
        if res.status_code == 200:
            models = [m['id'] for m in res.json().get('data', [])]
            prefs = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]
            for p in prefs:
                if p in models:
                    return p
    except Exception:
        pass
    return default_model


@functools.lru_cache(maxsize=4)
def get_gemini_model(api_key):
    """Return the preferred Gemini Flash model (override via GEMINI_MODEL or AI_DISCOVER_MODELS=true)."""
    default_model = os.getenv("GEMINI_MODEL", "").strip() or "gemini-2.5-flash"
    if not api_key or os.getenv("AI_DISCOVER_MODELS", "false").lower() != "true":
        return default_model
    try:
        import requests
        url = "https://generativelanguage.googleapis.com/v1beta/models"
        validate_outbound_url(url, allowed_hosts=ALLOWED_AI_HOSTS)
        res = requests.get(
            url,
            headers={"x-goog-api-key": api_key},
            timeout=3,
            allow_redirects=False,
        )
        ensure_no_redirect_response(res)
        if res.status_code == 200:
            models = [m['name'].replace('models/', '') for m in res.json().get('models', [])]
            prefs = ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.5-flash-lite"]
            for p in prefs:
                if p in models:
                    return p
    except Exception:
        pass
    return default_model


def _get_nvidia_client(api_key):
    cache_key = ("nvidia", api_key, PROVIDER_TIMEOUT)
    base_url = "https://integrate.api.nvidia.com/v1"
    validate_outbound_url(base_url, allowed_hosts=ALLOWED_AI_HOSTS)
    with _client_lock:
        if cache_key not in _sdk_clients:
            from openai import OpenAI
            _sdk_clients[cache_key] = OpenAI(
                base_url=base_url,
                api_key=api_key,
                timeout=PROVIDER_TIMEOUT,
                max_retries=0,
            )
        return _sdk_clients[cache_key]


def _get_gemini_client(api_key):
    timeout_ms = max(1000, int(round(PROVIDER_TIMEOUT * 1000)))
    cache_key = ("gemini", api_key, timeout_ms)
    with _client_lock:
        if cache_key not in _sdk_clients:
            from google import genai
            _sdk_clients[cache_key] = genai.Client(
                api_key=api_key,
                http_options={'timeout': timeout_ms},
            )
        return _sdk_clients[cache_key]


def _get_groq_client(api_key):
    cache_key = ("groq", api_key, PROVIDER_TIMEOUT)
    with _client_lock:
        if cache_key not in _sdk_clients:
            from groq import Groq  # type: ignore
            _sdk_clients[cache_key] = Groq(
                api_key=api_key,
                timeout=PROVIDER_TIMEOUT,
                max_retries=0,
            )
        return _sdk_clients[cache_key]


def _effective_max_tokens(default_limit, max_tokens=None):
    """Enforce output token ceiling and protective-mode cap when free-tier usage is >= 95%."""
    capped = clamp_max_tokens(default_limit, max_tokens)
    if is_protective_mode():
        return min(capped, clamp_max_tokens(get_protective_max_tokens()))
    return capped


def _call_nvidia(prompt, system=None, json_mode=False, max_tokens=None):
    """Call NVIDIA NIM API (OpenAI-compatible endpoint)."""
    api_key = settings.NVIDIA_API_KEY
    if not api_key:
        raise ValueError("NVIDIA_API_KEY not configured")

    client = _get_nvidia_client(api_key)
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    kwargs = {
        "model": get_nvidia_model(),
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": _effective_max_tokens(4096, max_tokens),
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    response = client.chat.completions.create(**kwargs)
    content = response.choices[0].message.content
    if not content:
        raise RuntimeError("NVIDIA NIM returned empty content")
    return content


def _call_gemini(prompt, system=None, json_mode=False, max_tokens=None):
    """Call Google Gemini API."""
    api_key = settings.GEMINI_API_KEY
    if not api_key:
        raise ValueError("GEMINI_API_KEY not configured")

    from google.genai import types
    client = _get_gemini_client(api_key)

    config_kwargs = {
        "temperature": 0.3,
        "max_output_tokens": _effective_max_tokens(4096, max_tokens),
    }
    if system:
        config_kwargs["system_instruction"] = system
    if json_mode:
        config_kwargs["response_mime_type"] = "application/json"

    response = client.models.generate_content(
        model=get_gemini_model(api_key),
        contents=prompt,
        config=types.GenerateContentConfig(**config_kwargs),
    )
    if not response.text:
        raise RuntimeError("Gemini returned empty content")
    return response.text


def _call_groq(prompt, system=None, json_mode=False, max_tokens=None):
    """Call Groq API."""
    api_key = settings.GROQ_API_KEY
    if not api_key:
        raise ValueError("GROQ_API_KEY not configured")

    client = _get_groq_client(api_key)
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    kwargs = {
        "model": get_groq_model(),
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": _effective_max_tokens(2048, max_tokens),
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    response = client.chat.completions.create(**kwargs)
    content = response.choices[0].message.content
    if not content:
        raise RuntimeError("Groq returned empty content")
    return content


# Ordered fallback chain — late-bound so unittest.mock.patch works seamlessly.
PROVIDER_NAMES = [
    ("nvidia", "_call_nvidia"),
    ("gemini", "_call_gemini"),
    ("groq", "_call_groq"),
]


# Strict error classification patterns (avoid bare substrings like "rate" in "deprecated").
_RATE_LIMIT_RE = re.compile(
    r'\brate[\s_-]?limit(ed|ing)?\b|\btoo many requests\b|\bquota exceeded\b|\bresource exhausted\b',
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(r'\btimed out\b|\bdeadline exceeded\b', re.IGNORECASE)
_MODEL_ERROR_RE = re.compile(
    r'\b(?:deprecated|deprecating|retired|decommissioned|model not found'
    r'|does not exist|no such model|unknown model|invalid model)\b',
    re.IGNORECASE,
)
_STATUS_PREFIX_RE = re.compile(
    r'(?:\b(?:status(?:[_\s]+code)?|http|error(?:\s+code)?)\s*[:=]?\s*|^\s*)'
    r'(400|401|403|404|413|422|429|500|502|503|504)\b',
    re.IGNORECASE,
)
_STRONG_STATUS_RE = re.compile(r'\b(429|502|503|504)\b')
_RETRY_AFTER_TEXT_RE = re.compile(r'\bretry[\s_-]?after[:=\s]+(\d+(?:\.\d+)?)\s*s?\b', re.IGNORECASE)

_SERVER_ERROR_CLASSES = (
    'internalservererror',
    'serviceunavailable',
    'badgateway',
    'gatewaytimeout',
)
_AUTH_ERROR_CLASSES = ('authenticationerror', 'permissiondeniederror')
_RATE_LIMIT_CLASSES = ('ratelimit', 'resourceexhausted')
_DEFAULT_MODEL_NAMES = {
    'nvidia': 'nvidia/nemotron-3.5-bolt-e4b',
    'gemini': 'gemini-2.5-flash',
    'groq': 'qwen/qwen3.8-27b',
}
_MODEL_ENV_VARS = {
    'nvidia': 'NVIDIA_MODEL',
    'gemini': 'GEMINI_MODEL',
    'groq': 'GROQ_MODEL',
}


def _get_provider_model_name(provider_name: str) -> str:
    """Return configured model name safely without triggering network discovery or requiring API keys."""
    env_var = _MODEL_ENV_VARS.get(provider_name)
    default_model = _DEFAULT_MODEL_NAMES.get(provider_name, 'unknown')
    if not env_var:
        return default_model
    return os.getenv(env_var, '').strip() or default_model


def _estimate_prompt_tokens(safe_prompt: str, safe_system: str | None = None) -> int:
    total_chars = len(safe_prompt or '') + len(safe_system or '')
    return max(1, (total_chars + 3) // 4) if total_chars > 0 else 0


def _redact_error_text(raw_text: object, max_len: int = 240) -> str:
    """Redact secrets (and configured provider keys) and truncate single-line error text."""
    text = str(raw_text or '')
    for setting_name in ('NVIDIA_API_KEY', 'GEMINI_API_KEY', 'GROQ_API_KEY'):
        key_val = getattr(settings, setting_name, None)
        if isinstance(key_val, str) and len(key_val) >= 6 and key_val in text:
            text = text.replace(key_val, '[REDACTED]')
    redacted = redact_text_secrets(text)
    collapsed = re.sub(r'[\r\n\t]+', ' ', redacted).strip()
    if max_len > 0 and len(collapsed) > max_len:
        return f'{collapsed[:max_len - 3]}...'
    return collapsed


def _extract_status_code(exc: BaseException) -> int | None:
    """Extract an HTTP status code (100-599) from an exception or its response object."""
    candidates = [
        getattr(exc, 'status_code', None),
        getattr(exc, 'code', None),
        getattr(getattr(exc, 'response', None), 'status_code', None),
    ]
    for val in candidates:
        if isinstance(val, int) and not isinstance(val, bool) and 100 <= val <= 599:
            return val
    msg = str(exc or '')
    match = _STATUS_PREFIX_RE.search(msg)
    if match:
        return int(match.group(1))
    strong = _STRONG_STATUS_RE.search(msg)
    if strong:
        return int(strong.group(1))
    return None


def _parse_retry_after_value(raw: object) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return max(0, min(86400, int(math.ceil(raw))))
    text = str(raw).strip()
    if not text:
        return None
    try:
        return max(0, min(86400, int(math.ceil(float(text)))))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0, min(86400, int(math.ceil(delta))))
    except (TypeError, ValueError, OverflowError):
        return None


def _extract_retry_after(exc: BaseException) -> int | None:
    """Extract Retry-After delay in seconds from exception attributes or HTTP headers."""
    direct = _parse_retry_after_value(getattr(exc, 'retry_after', None))
    if direct is not None:
        return direct
    for headers in (getattr(getattr(exc, 'response', None), 'headers', None), getattr(exc, 'headers', None)):
        if isinstance(headers, dict):
            for k, v in headers.items():
                if str(k).lower() == 'retry-after':
                    parsed = _parse_retry_after_value(v)
                    if parsed is not None:
                        return parsed
        elif headers is not None and hasattr(headers, 'get'):
            for header_name in ('Retry-After', 'retry-after'):
                val = headers.get(header_name)
                if val is not None:
                    parsed = _parse_retry_after_value(val)
                    if parsed is not None:
                        return parsed
    match = _RETRY_AFTER_TEXT_RE.search(str(exc or ''))
    if match:
        return _parse_retry_after_value(match.group(1))
    return None


def _classify_provider_error(exc: BaseException) -> dict:
    """
    Strictly classify a provider exception without false-positive substring matches.

    Returns dict with keys:
      category, status_code, retry_after, retryable, trip_circuit, summary
    """
    msg = str(exc or '')
    low = msg.lower()
    etype = type(exc).__name__.lower()
    status_code = _extract_status_code(exc)
    retry_after = _extract_retry_after(exc)
    summary = _redact_error_text(msg, max_len=240)

    def _result(category: str, *, retryable: bool, trip_circuit: bool) -> dict:
        return {
            'category': category,
            'status_code': status_code,
            'retry_after': retry_after,
            'retryable': retryable,
            'trip_circuit': trip_circuit,
            'summary': summary,
        }

    if isinstance(exc, ValueError) and 'not configured' in low:
        return _result('config_error', retryable=False, trip_circuit=False)
    if 'returned empty content' in low:
        return _result('empty_response', retryable=False, trip_circuit=False)
    if (
        status_code == 429
        or any(cls in etype for cls in _RATE_LIMIT_CLASSES)
        or _RATE_LIMIT_RE.search(msg)
    ):
        return _result('rate_limit', retryable=True, trip_circuit=True)
    if status_code in (401, 403) or any(cls in etype for cls in _AUTH_ERROR_CLASSES):
        return _result('auth_error', retryable=False, trip_circuit=True)
    if status_code in (500, 502, 503, 504) or any(cls in etype for cls in _SERVER_ERROR_CLASSES):
        return _result('server_error', retryable=True, trip_circuit=True)
    if isinstance(exc, TimeoutError) or 'timeout' in etype or _TIMEOUT_RE.search(msg):
        return _result('timeout', retryable=False, trip_circuit=True)
    if status_code == 404 or _MODEL_ERROR_RE.search(msg):
        return _result('model_error', retryable=False, trip_circuit=True)
    if status_code in (400, 413, 422):
        return _result('bad_request', retryable=False, trip_circuit=False)
    return _result('unknown', retryable=False, trip_circuit=False)


def _should_trip_circuit(exc):
    return bool(_classify_provider_error(exc)['trip_circuit'])


def _safe_log_error_body(error_category: str | None, status_code: int | None) -> str:
    """Return a fixed, non-sensitive error label safe for structured logs (never raw upstream text)."""
    if not error_category:
        return ''
    safe_cat = error_category if error_category in (
        'rate_limit', 'timeout', 'server_error', 'model_error',
        'auth_error', 'bad_request', 'empty_response', 'config_error', 'unknown',
    ) else 'unknown'
    if isinstance(status_code, int) and not isinstance(status_code, bool) and 100 <= status_code <= 599:
        return f'{safe_cat} (HTTP {status_code})'
    return safe_cat


def _log_provider_attempt(
    *,
    provider_name: str,
    model_name: str,
    status_code: int | None,
    error_category: str | None,
    error_body: str,  # kept in signature for caller compatibility; never logged raw
    latency_ms: int,
    estimated_prompt_tokens: int,
    attempt: int,
    retry_after: int | None,
    level: int = logging.INFO,
) -> None:
    """Emit structured per-attempt telemetry without secrets, prompts, or source code."""
    del error_body
    safe_error_body = _safe_log_error_body(error_category, status_code)
    message = (
        f"AI provider attempt provider={provider_name} model={model_name} "
        f"attempt={attempt} status={status_code} category={error_category or 'ok'} "
        f"latency_ms={latency_ms}"
    )
    logger.log(
        level,
        message,
        extra={
            'event': 'ai_provider_attempt',
            'provider': provider_name,
            'model': model_name,
            'status_code': status_code,
            'error_category': error_category,
            'error_body': safe_error_body,
            'latency_ms': latency_ms,
            'estimated_prompt_tokens': estimated_prompt_tokens,
            'attempt': attempt,
            'retry_after': retry_after,
        },
    )


def _compute_retry_delay(attempt: int, retry_after: int | None, remaining_seconds: float) -> float | None:
    """
    Compute backoff sleep duration within remaining chain deadline.

    Returns None when remaining time is insufficient to sleep and retry safely.
    """
    min_call_buffer = 0.1
    max_sleep = remaining_seconds - min_call_buffer
    if max_sleep <= 0.0:
        return None
    if retry_after is not None:
        delay = float(max(0, retry_after))
        if delay > max_sleep:
            return None
        return delay
    base_delay = 0.5 * (2 ** (attempt - 1))
    jitter = random.uniform(0.0, 0.25)
    delay = base_delay + jitter
    if delay >= max_sleep:
        return None
    return delay


def _supports_max_tokens(fn):
    try:
        params = inspect.signature(fn).parameters
        return 'max_tokens' in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        return False


def _prepare_ai_request(prompt, system=None, max_tokens=None):
    """Validate, redact secrets, cap input length, and compute effective output token cap."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Prompt must be a non-empty string")
    if system is not None and not isinstance(system, str):
        raise ValueError("System prompt must be a string")

    safe_prompt = sanitize_prompt_text(prompt, max_chars=MAX_PROMPT_CHARS, redact_secrets=True)
    safe_system = (
        sanitize_prompt_text(system, max_chars=MAX_SYSTEM_CHARS, redact_secrets=True)
        if system is not None
        else None
    )

    protective = is_protective_mode()
    protective_cap = get_protective_max_tokens() if protective else None
    requested_cap = clamp_max_tokens(max_tokens, max_tokens) if max_tokens is not None else None
    if protective_cap is not None and requested_cap is not None:
        effective_cap = min(clamp_max_tokens(protective_cap), requested_cap)
    elif protective_cap is not None:
        effective_cap = clamp_max_tokens(protective_cap)
    else:
        effective_cap = requested_cap

    if protective:
        logger.info("AI protective mode active (>=95% daily quota); capping max_tokens=%d", effective_cap)

    return safe_prompt, safe_system, effective_cap


def _run_provider_chain(
    safe_prompt,
    safe_system,
    json_mode,
    uid,
    effective_cap,
    charge_quota=True,
    chain_timeout_override=None,
):
    """Execute the AI fallback chain with budget reserve/refund, retries, concurrency limit, and deadline."""
    reservation_key = _consume_daily_budget() if charge_quota else None
    succeeded = False
    try:
        if uid:
            cap_allowed, _used_chars, _char_limit = check_daily_output_cap(uid)
            if not cap_allowed:
                raise AIRateLimitError(
                    "Daily AI output quota reached. Please try again tomorrow.",
                    retry_after=3600,
                    code="AI_OUTPUT_CAP_EXCEEDED",
                )

        errors = []
        attempts_log = []
        provider_final_category = {}
        provider_retry_after = {}
        capped_providers = []
        attempted_providers = 0
        total_attempts = 0
        deadline_aborted = False
        estimated_prompt_tokens = _estimate_prompt_tokens(safe_prompt, safe_system)
        max_retries = get_max_retries_per_provider()

        _this_module = sys.modules[__name__]
        all_providers = [(name, getattr(_this_module, fn_name)) for name, fn_name in PROVIDER_NAMES]

        healthy = []
        skipped_circuits = []
        for n, fn in all_providers:
            cb_info = _get_circuit_open_info(n)
            if cb_info is not None:
                skipped_circuits.append((n, cb_info))
            else:
                healthy.append((n, fn))

        if healthy:
            for skipped_name, cb_info in skipped_circuits:
                cat_label = cb_info.get('category') or 'unknown'
                status_val = cb_info.get('status_code')
                rem = cb_info.get('remaining_seconds')
                logger.warning(
                    "Skipping AI provider %s: circuit open (reason=%s, status=%s, remaining=%ss)",
                    skipped_name,
                    cat_label,
                    status_val,
                    rem,
                    extra={
                        'event': 'ai_provider_skipped',
                        'provider': skipped_name,
                        'reason': 'circuit_open',
                        'circuit_category': cat_label,
                        'status_code': status_val,
                        'remaining_seconds': rem,
                    },
                )
                errors.append(f"{skipped_name}: skipped (circuit open: {cat_label})")
            providers = healthy
        else:
            logger.warning(
                "All AI provider circuits are open (%s); probing all providers for recovery",
                ", ".join(n for n, _ in skipped_circuits),
                extra={
                    'event': 'ai_provider_circuit_probe',
                    'providers': [n for n, _ in skipped_circuits],
                },
            )
            providers = all_providers

        max_attempts_per_call = get_max_attempts_per_call()
        default_chain_timeout = get_chain_timeout()
        if chain_timeout_override is not None:
            chain_timeout = max(1.0, min(default_chain_timeout, float(chain_timeout_override)))
        else:
            chain_timeout = default_chain_timeout
        chain_deadline = time.monotonic() + chain_timeout

        with _ai_concurrency_guard():
            for provider_name, provider_fn in providers:
                if total_attempts >= max_attempts_per_call:
                    msg = (
                        f"AI max attempts per call exceeded ({max_attempts_per_call}); "
                        f"aborting before {provider_name}"
                    )
                    logger.warning(msg)
                    errors.append(msg)
                    break
                allowed, used, cap, retry_after = check_provider_available(provider_name)
                if not allowed:
                    logger.info(
                        "Skipping %s: daily quota cap reached (%d/%d, retry_after=%ds)",
                        provider_name,
                        used,
                        cap,
                        retry_after,
                    )
                    capped_providers.append(provider_name)
                    errors.append(f"{provider_name}: daily cap reached ({used}/{cap})")
                    continue
                if attempted_providers > 0 and time.monotonic() >= chain_deadline:
                    msg = f"AI chain deadline exceeded ({chain_timeout:.1f}s); aborting fallback before {provider_name}"
                    logger.warning(msg)
                    errors.append(msg)
                    deadline_aborted = True
                    break

                attempted_providers += 1
                model_name = _get_provider_model_name(provider_name)

                for attempt in range(1, max_retries + 2):
                    if total_attempts >= max_attempts_per_call:
                        msg = (
                            f"AI max attempts per call exceeded ({max_attempts_per_call}); "
                            f"stopping retries for {provider_name}"
                        )
                        logger.warning(msg)
                        errors.append(msg)
                        break
                    _consume_provider_attempt(uid)
                    total_attempts += 1
                    start_mono = time.monotonic()
                    try:
                        logger.info("Trying AI provider: %s (attempt %d)", provider_name, attempt)
                        with timed(f'ai_{provider_name}'):
                            if effective_cap is not None and _supports_max_tokens(provider_fn):
                                content = provider_fn(
                                    safe_prompt,
                                    system=safe_system,
                                    json_mode=json_mode,
                                    max_tokens=effective_cap,
                                )
                            else:
                                content = provider_fn(safe_prompt, system=safe_system, json_mode=json_mode)
                        latency_ms = max(0, int(round((time.monotonic() - start_mono) * 1000)))
                        _log_provider_attempt(
                            provider_name=provider_name,
                            model_name=model_name,
                            status_code=200,
                            error_category=None,
                            error_body='',
                            latency_ms=latency_ms,
                            estimated_prompt_tokens=estimated_prompt_tokens,
                            attempt=attempt,
                            retry_after=None,
                            level=logging.INFO,
                        )
                        _reset_circuit(provider_name)
                        if charge_quota:
                            record_ai_call(uid=uid)
                        record_provider_usage(provider_name)
                        record_output_chars(uid, len(content))
                        succeeded = True
                        result = {
                            "content": content,
                            "provider": provider_name,
                            "model": model_name,
                            "attempts": total_attempts,
                        }
                        if uid and is_watermark_enabled():
                            if not json_mode:
                                result["content"] = embed_zero_width_watermark(content, uid)
                            result["traceId"] = build_trace_id(uid)
                        return result
                    except Exception as e:
                        latency_ms = max(0, int(round((time.monotonic() - start_mono) * 1000)))
                        info = _classify_provider_error(e)
                        error_body = _redact_error_text(e, max_len=300)
                        _log_provider_attempt(
                            provider_name=provider_name,
                            model_name=model_name,
                            status_code=info['status_code'],
                            error_category=info['category'],
                            error_body=error_body,
                            latency_ms=latency_ms,
                            estimated_prompt_tokens=estimated_prompt_tokens,
                            attempt=attempt,
                            retry_after=info['retry_after'],
                            level=logging.INFO if info['category'] == 'config_error' else logging.WARNING,
                        )
                        attempts_log.append({
                            'provider': provider_name,
                            'model': model_name,
                            'attempt': attempt,
                            'category': info['category'],
                            'status_code': info['status_code'],
                            'latency_ms': latency_ms,
                            'retry_after': info['retry_after'],
                        })

                        if info['category'] == 'config_error':
                            provider_final_category[provider_name] = 'config_error'
                            errors.append(f"{provider_name}: not configured")
                            break

                        can_retry = info['retryable'] and attempt <= max_retries
                        if can_retry:
                            remaining = chain_deadline - time.monotonic()
                            sleep_seconds = _compute_retry_delay(attempt, info['retry_after'], remaining)
                            if sleep_seconds is not None:
                                if sleep_seconds > 0:
                                    logger.info(
                                        "Retrying %s after %.2fs (category=%s, status=%s, attempt=%d/%d)",
                                        provider_name,
                                        sleep_seconds,
                                        info['category'],
                                        info['status_code'],
                                        attempt,
                                        max_retries + 1,
                                    )
                                    time.sleep(sleep_seconds)
                                continue
                            logger.warning(
                                "Skipping retry for %s: insufficient chain deadline remaining (%.2fs)",
                                provider_name,
                                max(0.0, remaining),
                            )

                        if info['trip_circuit']:
                            _open_circuit(
                                provider_name,
                                category=info['category'],
                                status_code=info['status_code'],
                            )
                            invalidate_health_cache()
                            logger.warning(
                                "Circuit breaker opened for %s (%ds, category=%s)",
                                provider_name,
                                CIRCUIT_OPEN_SECONDS,
                                info['category'],
                            )
                        provider_final_category[provider_name] = info['category']
                        if info['retry_after'] is not None:
                            provider_retry_after[provider_name] = info['retry_after']
                        status_label = f"HTTP {info['status_code']}" if info['status_code'] is not None else "no status"
                        errors.append(f"{provider_name}: {info['category']} ({status_label})")
                        break

        if providers and len(capped_providers) == len(providers):
            retry_after = seconds_until_utc_midnight()
            logger.warning(
                "All AI providers skipped due to daily quota caps (%s; retry_after=%ds)",
                ", ".join(capped_providers),
                retry_after,
            )
            raise AllProvidersCappedError(retry_after=retry_after)

        error_summary = "; ".join(errors)
        logger.error("All AI providers failed: %s", error_summary)

        # Only claim high demand when EVERY non-capped provider in all_providers (not a
        # shrunk circuit-breaker subset) was attempted and genuinely rate-limited.
        non_capped_all = [name for name, _ in all_providers if name not in capped_providers]
        all_genuinely_rate_limited = (
            bool(non_capped_all)
            and all(provider_final_category.get(name) == 'rate_limit' for name in non_capped_all)
        )
        if all_genuinely_rate_limited:
            valid_retry_afters = [v for v in provider_retry_after.values() if isinstance(v, int) and v > 0]
            retry_after = min(valid_retry_afters) if valid_retry_afters else 300
            retry_after = max(60, min(3600, retry_after))
            minutes = max(1, math.ceil(retry_after / 60))
            minute_word = 'minute' if minutes == 1 else 'minutes'
            raise AIRateLimitError(
                f"High demand right now — please try again in {minutes} {minute_word}.",
                retry_after=retry_after,
            )

        final_categories = set(provider_final_category.values())
        if final_categories == {'timeout'}:
            code = 'AI_TIMEOUT'
            status_code = 504
        elif final_categories == {'model_error'}:
            code = 'AI_MODEL_ERROR'
            status_code = 503
        else:
            code = 'AI_ALL_PROVIDERS_FAILED'
            status_code = 503

        if deadline_aborted and final_categories == {'timeout'}:
            status_code = 504

        raise AIAllProvidersFailedError(
            f"All AI providers failed: {error_summary}",
            attempts=attempts_log,
            code=code,
            status_code=status_code,
        )
    finally:
        if charge_quota and not succeeded:
            refund_daily_budget(reservation_key, 1)


def _parse_json_result(result):
    """Strictly parse and secret-redact a JSON object from an AI provider response dict."""
    content = result.get("content") or ""
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError) as exc:
        start = content.find('{')
        end = content.rfind('}') + 1
        if start >= 0 and end > start:
            try:
                data = json.loads(content[start:end])
            except (json.JSONDecodeError, TypeError) as inner_exc:
                raise AIInvalidOutputError("AI provider returned malformed JSON") from inner_exc
        else:
            raise AIInvalidOutputError("AI provider did not return a valid JSON object") from exc

    if not isinstance(data, dict):
        raise AIInvalidOutputError("AI provider JSON response must be an object")

    parsed_result = {
        "data": sanitize_ai_json_strings(data),
        "provider": result["provider"],
    }
    if result.get("traceId"):
        parsed_result["traceId"] = result["traceId"]
    return parsed_result


def _execute_generate(
    prompt,
    system=None,
    json_mode=False,
    uid=None,
    max_tokens=None,
    use_cache=False,
    cache_ttl=None,
    charge_quota=True,
    chain_timeout=None,
):
    safe_prompt, safe_system, effective_cap = _prepare_ai_request(prompt, system=system, max_tokens=max_tokens)
    _check_kill_switch()

    ttl = get_ai_cache_ttl() if cache_ttl is None else max(0, int(cache_ttl))
    if use_cache and ttl > 0:
        cache_key = build_safe_call_key(
            'ai_resp',
            uid or 'anon',
            bool(json_mode),
            effective_cap,
            safe_system or '',
            safe_prompt,
        )
        return deduped_cached_call(
            cache_key,
            ttl,
            lambda: _run_provider_chain(
                safe_prompt,
                safe_system,
                json_mode,
                uid,
                effective_cap,
                charge_quota=charge_quota,
                chain_timeout_override=chain_timeout,
            ),
        )

    return _run_provider_chain(
        safe_prompt,
        safe_system,
        json_mode,
        uid,
        effective_cap,
        charge_quota=charge_quota,
        chain_timeout_override=chain_timeout,
    )


AI_MOCK_MODE_ENV = 'AI_MOCK_MODE'

# Env vars set only by real hosting platforms. Their presence hard-disables mock mode
# so it can never be enabled in production, even if AI_MOCK_MODE is exported by mistake.
_PRODUCTION_ENV_MARKERS = ('RENDER', 'RENDER_EXTERNAL_URL', 'K_SERVICE', 'WEBSITE_SITE_NAME')


def _is_production_environment() -> bool:
    return any(os.getenv(marker) for marker in _PRODUCTION_ENV_MARKERS)


def _ai_mock_enabled() -> bool:
    """True only for a local/dev/test process with AI_MOCK_MODE set.

    Refuses to enable in production (hosting-platform markers) or when DEBUG/TESTING
    is off, so the mocked AI path cannot be turned on in a real deployment.
    """
    raw = (os.getenv(AI_MOCK_MODE_ENV) or '').strip().lower()
    if raw not in ('1', 'true', 'yes', 'on'):
        return False
    if _is_production_environment():
        logger.error('AI_MOCK_MODE is set but refused: production environment detected.')
        return False
    if not (getattr(settings, 'DEBUG', False) or getattr(settings, 'TESTING', False)):
        logger.error('AI_MOCK_MODE is set but refused: DEBUG/TESTING is off.')
        return False
    return True


AI_MOCK_FAIL_AFTER_ENV = 'AI_MOCK_FAIL_AFTER'
_AI_MOCK_CALLS_KEY = 'ai_mock:calls'
_AI_MOCK_FAIL_AFTER_KEY = 'ai_mock:fail_after'
_mock_call_count = 0


def _mock_bump_call() -> int:
    """Increment the mock AI call counter (Redis so it spans processes, else in-memory)."""
    global _mock_call_count
    r = get_redis()
    if r is not None:
        try:
            return int(r.incr(_AI_MOCK_CALLS_KEY))
        except Exception:
            pass
    _mock_call_count += 1
    return _mock_call_count


def get_ai_mock_call_count() -> int:
    """Return the current mock AI call count (Redis-backed when available)."""
    r = get_redis()
    if r is not None:
        try:
            raw = r.get(_AI_MOCK_CALLS_KEY)
            if raw is not None:
                return int(raw)
        except Exception:
            pass
    return _mock_call_count


def _mock_quota_exhausted() -> bool:
    """True when the local AI mock fail-after threshold has been reached."""
    limit = _mock_fail_after()
    return bool(limit and get_ai_mock_call_count() >= limit)


def _mock_fail_after() -> int:
    """Number of mock AI calls allowed before a simulated quota pause (0 = never)."""
    r = get_redis()
    if r is not None:
        try:
            raw = r.get(_AI_MOCK_FAIL_AFTER_KEY)
            if raw:
                return int(raw)
        except Exception:
            pass
    try:
        return int(os.getenv(AI_MOCK_FAIL_AFTER_ENV, '0') or 0)
    except (TypeError, ValueError):
        return 0


def reset_ai_mock_state(fail_after: int | None = None) -> None:
    """Reset the mock call counter and (optionally) set the pause threshold. Local-only."""
    global _mock_call_count
    _mock_call_count = 0
    r = get_redis()
    if r is not None:
        try:
            r.delete(_AI_MOCK_CALLS_KEY)
            if fail_after is None:
                r.delete(_AI_MOCK_FAIL_AFTER_KEY)
            else:
                r.set(_AI_MOCK_FAIL_AFTER_KEY, int(fail_after))
        except Exception:
            pass


def _mock_ai_response(prompt, system, json_mode):
    """Deterministic canned AI response for local UI walkthroughs (never in production)."""
    count = _mock_bump_call()
    limit = _mock_fail_after()
    if limit and count > limit:
        raise AllProvidersCappedError('Mock quota exhausted (local AI mock mode).')
    text = prompt or ''
    if text.startswith('Triage these'):
        content = '[]'
    elif json_mode or 'json' in (system or '').lower():
        content = json.dumps({
            'summary': 'Mock review: no significant issues found.',
            'risk_level': 'low',
            'change_type': 'other',
            'key_changes': [],
            'severity': 'P3',
            'reasoning': 'mocked',
            'suggested_labels': [],
            'health_score': 100,
        })
    else:
        content = '### Health Score: 100/100\n\nMock summary (local AI mock mode).'
    return {'content': content, 'provider': 'mock', 'model': 'mock', 'attempts': 0}


def generate(
    prompt,
    system=None,
    json_mode=False,
    uid=None,
    max_tokens=None,
    use_cache=False,
    charge_quota=True,
    chain_timeout=None,
):  # NOSONAR
    """
    Generate AI response with kill-switch, global daily budget, bounded concurrency,
    secret redaction, input/output caps, automatic fallback chain, short timeout,
    overall chain deadline, circuit breaker, and protective token caps.

    Tries NVIDIA NIM -> Gemini -> Groq in order.
    Returns a dict: { "content": str, "provider": str, "model": str, "attempts": int }
    """
    if _ai_mock_enabled():
        return _mock_ai_response(prompt, system, json_mode)
    return _execute_generate(
        prompt,
        system=system,
        json_mode=json_mode,
        uid=uid,
        max_tokens=max_tokens,
        use_cache=use_cache,
        charge_quota=charge_quota,
        chain_timeout=chain_timeout,
    )


def generate_cached(
    prompt,
    system=None,
    json_mode=False,
    uid=None,
    max_tokens=None,
    ttl_seconds=None,
    charge_quota=True,
):
    """Opt-in cached & singleflight-deduplicated wrapper around ``generate()``."""
    return _execute_generate(
        prompt,
        system=system,
        json_mode=json_mode,
        uid=uid,
        max_tokens=max_tokens,
        use_cache=True,
        cache_ttl=ttl_seconds,
        charge_quota=charge_quota,
    )


def generate_json(prompt, system=None, uid=None, max_tokens=None, charge_quota=True, chain_timeout=None):
    """
    Convenience wrapper that requests JSON output, strictly parses a JSON object,
    and redacts any secrets before returning.

    Returns: dict with 'data' (parsed JSON dict), 'provider' (str)
    """
    gen_kwargs = {"system": system, "json_mode": True}
    if uid is not None:
        gen_kwargs["uid"] = uid
    if max_tokens is not None:
        gen_kwargs["max_tokens"] = max_tokens
    if not charge_quota:
        gen_kwargs["charge_quota"] = False
    if chain_timeout is not None:
        gen_kwargs["chain_timeout"] = chain_timeout
    result = generate(prompt, **gen_kwargs)
    return _parse_json_result(result)


def generate_json_cached(prompt, system=None, uid=None, max_tokens=None, ttl_seconds=None, charge_quota=True):
    """
    Opt-in cached & singleflight-deduplicated wrapper for structured JSON AI responses.

    Caches only after secret redaction and strict JSON object validation, so malformed
    outputs and upstream errors are never cached.
    """
    safe_prompt, safe_system, effective_cap = _prepare_ai_request(prompt, system=system, max_tokens=max_tokens)
    _check_kill_switch()

    ttl = get_ai_cache_ttl() if ttl_seconds is None else max(0, int(ttl_seconds))
    cache_key = build_safe_call_key(
        'ai_json',
        uid or 'anon',
        effective_cap,
        safe_system or '',
        safe_prompt,
    )

    def _invoke():
        raw_result = _run_provider_chain(
            safe_prompt, safe_system, True, uid, effective_cap, charge_quota=charge_quota
        )
        return _parse_json_result(raw_result)

    return deduped_cached_call(cache_key, ttl, _invoke)
