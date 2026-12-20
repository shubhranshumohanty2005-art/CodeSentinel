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
import functools
import inspect
import json
import logging
import os
import sys
import threading
import time
from django.conf import settings
from apps.ai.guardrails import (
    AIInvalidOutputError,
    MAX_PROMPT_CHARS,
    MAX_SYSTEM_CHARS,
    clamp_max_tokens,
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


_concurrency_lock = threading.Lock()
_concurrency_cap = None
_concurrency_sem = None
_budget_lock = threading.Lock()
_local_daily_budget = {}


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


def _consume_daily_budget():
    budget = int(os.getenv("AI_DAILY_GLOBAL_BUDGET", "400"))
    if budget <= 0:
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    key = f"ai_usage:daily:{day}"
    r = get_redis()
    if r:
        try:
            count = r.incr(key)
            if count == 1:
                r.expire(key, 48 * 3600)
            if count > budget:
                raise AIRateLimitError(
                    "High demand right now — daily free AI quota reached. Please try again in ~60 minutes.",
                    retry_after=3600,
                    code="AI_DAILY_BUDGET_EXCEEDED",
                )
            return
        except AIRateLimitError:
            raise
        except Exception:
            pass

    with _budget_lock:
        cur = _local_daily_budget.get(key, 0) + 1
        _local_daily_budget[key] = cur
        if cur > budget:
            raise AIRateLimitError(
                "Daily AI processing budget reached. Please try again tomorrow.",
                retry_after=3600,
                code="AI_DAILY_BUDGET_EXCEEDED",
            )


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
        "quota_exhausted": bool(kill or (budget > 0 and used >= budget)),
        "open_circuits": [name for name, _ in PROVIDER_NAMES if _is_circuit_open(name)],
    }

_cb_lock = threading.Lock()
_circuit_open_until = {}  # provider_name -> unix timestamp

_client_lock = threading.Lock()
_sdk_clients = {}


def _is_circuit_open(provider_name):
    """Return True if the provider's circuit breaker is currently open."""
    now = time.time()
    with _cb_lock:
        until = _circuit_open_until.get(provider_name, 0.0)
        if until > now:
            return True
        if provider_name in _circuit_open_until and until <= now:
            _circuit_open_until.pop(provider_name, None)

    r = get_redis()
    if r:
        try:
            if r.get(f"ai_cb:{provider_name}"):
                return True
        except Exception:
            pass
    return False


def _open_circuit(provider_name, seconds=CIRCUIT_OPEN_SECONDS):
    """Trip the circuit breaker for a failing provider."""
    until = time.time() + seconds
    with _cb_lock:
        _circuit_open_until[provider_name] = until
    r = get_redis()
    if r:
        try:
            r.setex(f"ai_cb:{provider_name}", seconds, "1")
        except Exception:
            pass


def _reset_circuit(provider_name):
    """Close/reset the circuit breaker for a provider."""
    with _cb_lock:
        _circuit_open_until.pop(provider_name, None)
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
    cache_key = ("gemini", api_key, PROVIDER_TIMEOUT)
    with _client_lock:
        if cache_key not in _sdk_clients:
            from google import genai
            _sdk_clients[cache_key] = genai.Client(
                api_key=api_key,
                http_options={'timeout': PROVIDER_TIMEOUT},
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


def _should_trip_circuit(exc):
    msg = str(exc).lower()
    etype = type(exc).__name__.lower()
    return (
        "429" in msg
        or "ratelimit" in etype
        or "resourceexhausted" in etype
        or "quota" in msg
        or "timeout" in etype
        or "timed out" in msg
        or "500" in msg
        or "502" in msg
        or "503" in msg
        or "504" in msg
        or "connection" in etype
    )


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


def _run_provider_chain(safe_prompt, safe_system, json_mode, uid, effective_cap):
    """Execute the AI fallback chain with budget guard, concurrency limit, and chain deadline."""
    _consume_daily_budget()
    if uid:
        cap_allowed, _used_chars, _char_limit = check_daily_output_cap(uid)
        if not cap_allowed:
            raise AIRateLimitError(
                "Daily AI output quota reached. Please try again tomorrow.",
                retry_after=3600,
                code="AI_OUTPUT_CAP_EXCEEDED",
            )
    record_ai_call(uid=uid)

    errors = []
    rate_limited_count = 0
    capped_providers = []
    attempted_count = 0
    _this_module = sys.modules[__name__]
    all_providers = [(name, getattr(_this_module, fn_name)) for name, fn_name in PROVIDER_NAMES]

    healthy = [(n, fn) for n, fn in all_providers if not _is_circuit_open(n)]
    # If every circuit is open, try all providers anyway to allow recovery
    providers = healthy if healthy else all_providers
    chain_timeout = get_chain_timeout()
    chain_deadline = time.monotonic() + chain_timeout

    with _ai_concurrency_guard():
        for provider_name, provider_fn in providers:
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
            if attempted_count > 0 and time.monotonic() >= chain_deadline:
                msg = f"AI chain deadline exceeded ({chain_timeout:.1f}s); aborting fallback before {provider_name}"
                logger.warning(msg)
                errors.append(msg)
                break
            attempted_count += 1
            try:
                logger.info(f"Trying AI provider: {provider_name}")
                start = time.time()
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
                elapsed = time.time() - start
                logger.info(f"AI provider {provider_name} responded in {elapsed:.2f}s")
                _reset_circuit(provider_name)
                record_provider_usage(provider_name)
                record_output_chars(uid, len(content))
                result = {
                    "content": content,
                    "provider": provider_name,
                }
                if uid and is_watermark_enabled():
                    if not json_mode:
                        result["content"] = embed_zero_width_watermark(content, uid)
                    result["traceId"] = build_trace_id(uid)
                return result
            except ValueError as e:
                logger.info(f"Skipping {provider_name}: {e}")
                errors.append(f"{provider_name}: not configured")
            except Exception as e:
                error_msg = str(e)
                error_type = type(e).__name__
                logger.error(f"[{provider_name}] Exception: {error_type} - {error_msg}")
                if _should_trip_circuit(e):
                    _open_circuit(provider_name)
                    invalidate_health_cache()
                    logger.warning(f"Circuit breaker opened for {provider_name} ({CIRCUIT_OPEN_SECONDS}s)")
                low = error_msg.lower()
                if "429" in low or "rate" in low or "quota" in low or "resourceexhausted" in error_type.lower():
                    rate_limited_count += 1
                final_error_msg = f"{provider_name} failed: {error_type}: {error_msg}"
                logger.warning(final_error_msg)
                errors.append(final_error_msg)

    if providers and len(capped_providers) == len(providers):
        retry_after = seconds_until_utc_midnight()
        logger.warning(
            "All AI providers skipped due to daily quota caps (%s; retry_after=%ds)",
            ", ".join(capped_providers),
            retry_after,
        )
        raise AllProvidersCappedError(retry_after=retry_after)

    error_summary = "; ".join(errors)
    logger.error(f"All AI providers failed: {error_summary}")
    if rate_limited_count > 0 and rate_limited_count == len(providers):
        raise AIRateLimitError(
            "High demand right now — please try again in 5 minutes.",
            retry_after=300,
        )
    raise RuntimeError(f"All AI providers failed: {error_summary}")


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


def _execute_generate(prompt, system=None, json_mode=False, uid=None, max_tokens=None, use_cache=False, cache_ttl=None):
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
            lambda: _run_provider_chain(safe_prompt, safe_system, json_mode, uid, effective_cap),
        )

    return _run_provider_chain(safe_prompt, safe_system, json_mode, uid, effective_cap)


def generate(prompt, system=None, json_mode=False, uid=None, max_tokens=None, use_cache=False):  # NOSONAR
    """
    Generate AI response with kill-switch, global daily budget, bounded concurrency,
    secret redaction, input/output caps, automatic fallback chain, short timeout,
    overall chain deadline, circuit breaker, and protective token caps.

    Tries NVIDIA NIM -> Gemini -> Groq in order.
    Returns a dict: { "content": str, "provider": str }
    """
    return _execute_generate(
        prompt,
        system=system,
        json_mode=json_mode,
        uid=uid,
        max_tokens=max_tokens,
        use_cache=use_cache,
    )


def generate_cached(prompt, system=None, json_mode=False, uid=None, max_tokens=None, ttl_seconds=None):
    """Opt-in cached & singleflight-deduplicated wrapper around ``generate()``."""
    return _execute_generate(
        prompt,
        system=system,
        json_mode=json_mode,
        uid=uid,
        max_tokens=max_tokens,
        use_cache=True,
        cache_ttl=ttl_seconds,
    )


def generate_json(prompt, system=None, uid=None, max_tokens=None):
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
    result = generate(prompt, **gen_kwargs)
    return _parse_json_result(result)


def generate_json_cached(prompt, system=None, uid=None, max_tokens=None, ttl_seconds=None):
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
        raw_result = _run_provider_chain(safe_prompt, safe_system, True, uid, effective_cap)
        return _parse_json_result(raw_result)

    return deduped_cached_call(cache_key, ttl, _invoke)
