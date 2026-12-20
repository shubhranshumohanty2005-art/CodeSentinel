# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Optional Sentry initialization and strict PII/secret event scrubbing.

Features:
- Disabled cleanly (returns False, zero network/overhead) when SENTRY_DSN is unset/empty
  or when sentry_sdk is not installed.
- send_default_pii=False, traces_sample_rate=0.1 (configurable via SENTRY_TRACES_SAMPLE_RATE),
  release from RENDER_GIT_COMMIT / GIT_SHA / APP_VERSION, environment from SENTRY_ENVIRONMENT.
- before_send scrubber removes request bodies, cookies, sensitive headers, user PII
  (keeps only sha256[:12] hashed user.id), tokens, emails, and GitHub repo URLs.
- Attaches X-Request-ID correlation tag when available via request headers, hint, or thread-local.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from typing import Any

logger = logging.getLogger('apps.core.sentry')

DEFAULT_APP_VERSION = '1.4.2'
DEFAULT_TRACES_SAMPLE_RATE = 0.1
DEFAULT_ENVIRONMENT = 'production'

_SENSITIVE_HEADERS = frozenset({
    'authorization',
    'proxy-authorization',
    'cookie',
    'set-cookie',
    'x-integrity-token',
    'x-hub-signature-256',
    'x-api-key',
    'x-firebase-token',
    'x-github-token',
    'x-csrftoken',
})

_SENSITIVE_ENV_KEYS = frozenset({
    'HTTP_AUTHORIZATION',
    'HTTP_PROXY_AUTHORIZATION',
    'HTTP_COOKIE',
    'HTTP_X_INTEGRITY_TOKEN',
    'HTTP_X_HUB_SIGNATURE_256',
    'HTTP_X_API_KEY',
    'HTTP_X_FIREBASE_TOKEN',
    'HTTP_X_GITHUB_TOKEN',
    'HTTP_X_CSRFTOKEN',
})

_SENSITIVE_DICT_KEYS = frozenset({
    'authorization',
    'cookie',
    'cookies',
    'password',
    'passwd',
    'secret',
    'client_secret',
    'api_key',
    'apikey',
    'access_token',
    'refresh_token',
    'firebase_token',
    'github_token',
    'integrity_token',
    'x-integrity-token',
    'x-hub-signature-256',
    'x-api-key',
    'private_key',
    'field_encryption_key',
    'body',
    'raw_body',
})

_URL_CREDS_RE = re.compile(r'((?:rediss?|https?|postgres(?:ql)?)://[^:\s/@]+:)([^@\s/]+)(@)', re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(r'\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{4,}', re.IGNORECASE)
_TOKEN_RE = re.compile(
    r'\b(?:'
    r'github_pat_[A-Za-z0-9_]{6,}|'
    r'gh[pousr]_[A-Za-z0-9._-]{6,}|'
    r'sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{8,}|'
    r'gsk_[A-Za-z0-9_-]{8,}|'
    r'nvapi-[A-Za-z0-9_-]{8,}|'
    r'AIza[0-9A-Za-z_-]{12,}|'
    r'rnd_[A-Za-z0-9_-]{8,}'
    r')'
)
_JWT_RE = re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b')
_GITHUB_URL_RE = re.compile(
    r'(?:https?://(?:www\.)?github\.com/[^\s\'"<>)\]}]+|git@github\.com:[^\s\'"<>)\]}]+)',
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
_SAFE_REQUEST_ID_RE = re.compile(r'[^A-Za-z0-9._:-]+')

_local = threading.local()
_init_lock = threading.Lock()
_initialized = False


def set_request_id(request_id: str | None) -> None:
    """Store the current request's X-Request-ID in thread-local storage for Sentry tagging."""
    _local.request_id = _sanitize_request_id(request_id)


def get_request_id() -> str | None:
    """Return the active thread-local X-Request-ID if set."""
    return getattr(_local, 'request_id', None)


def clear_request_id() -> None:
    """Clear the thread-local X-Request-ID."""
    _local.request_id = None


def _sanitize_request_id(value: Any) -> str | None:
    if not value:
        return None
    cleaned = _SAFE_REQUEST_ID_RE.sub('', str(value).strip())[:64]
    return cleaned or None


def _hash_uid(uid: Any) -> str | None:
    if not uid:
        return None
    return hashlib.sha256(str(uid).encode('utf-8')).hexdigest()[:12]


def get_sentry_release() -> str:
    """Resolve Sentry release from RENDER_GIT_COMMIT, GIT_SHA, or APP_VERSION."""
    for key in ('RENDER_GIT_COMMIT', 'GIT_SHA', 'APP_VERSION'):
        val = os.getenv(key, '').strip()
        if val:
            return val
    return DEFAULT_APP_VERSION


def get_sentry_traces_sample_rate() -> float:
    """Parse and clamp SENTRY_TRACES_SAMPLE_RATE in [0.0, 1.0], defaulting to 0.1."""
    raw = os.getenv('SENTRY_TRACES_SAMPLE_RATE', '').strip()
    if not raw:
        return DEFAULT_TRACES_SAMPLE_RATE
    try:
        rate = float(raw)
    except ValueError:
        return DEFAULT_TRACES_SAMPLE_RATE
    if rate < 0.0:
        return 0.0
    if rate > 1.0:
        return 1.0
    return rate


def scrub_sentry_text(text: Any) -> Any:
    """Redact credentials, API/GitHub tokens, JWTs, GitHub repo URLs, and emails from text."""
    if text is None or not isinstance(text, str) or not text:
        return text
    cleaned = _URL_CREDS_RE.sub(r'\1[REDACTED]\3', text)
    cleaned = _AUTH_SCHEME_RE.sub(r'\1 [REDACTED]', cleaned)
    cleaned = _TOKEN_RE.sub('[TOKEN_REDACTED]', cleaned)
    cleaned = _JWT_RE.sub('[JWT_REDACTED]', cleaned)
    cleaned = _GITHUB_URL_RE.sub('[GITHUB_URL_REDACTED]', cleaned)
    cleaned = _EMAIL_RE.sub('[EMAIL_REDACTED]', cleaned)
    return cleaned


def _scrub_value(value: Any, depth: int = 0) -> Any:
    """Recursively scrub strings and sensitive keys in nested dicts/lists."""
    if depth >= 8:
        return '[TRUNCATED]'
    if isinstance(value, str):
        return scrub_sentry_text(value)
    if isinstance(value, dict):
        result = {}
        for key, val in value.items():
            key_str = str(key)
            if key_str.lower() in _SENSITIVE_DICT_KEYS:
                result[key_str] = '[REDACTED]'
            else:
                result[key_str] = _scrub_value(val, depth + 1)
        return result
    if isinstance(value, list):
        return [_scrub_value(item, depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(item, depth + 1) for item in value)
    return value


def _extract_request_id(event: dict[str, Any], hint: dict[str, Any] | None) -> str | None:
    """Extract X-Request-ID from thread-local state, event headers, or hint request."""
    tags = event.get('tags')
    if isinstance(tags, dict):
        existing = _sanitize_request_id(tags.get('request_id'))
        if existing:
            return existing

    thread_req_id = get_request_id()
    if thread_req_id:
        return thread_req_id

    req = event.get('request')
    if isinstance(req, dict):
        headers = req.get('headers')
        if isinstance(headers, dict):
            for k, v in headers.items():
                if str(k).lower() == 'x-request-id':
                    rid = _sanitize_request_id(v)
                    if rid:
                        return rid
        elif isinstance(headers, list):
            for item in headers:
                if isinstance(item, (list, tuple)) and len(item) == 2 and str(item[0]).lower() == 'x-request-id':
                    rid = _sanitize_request_id(item[1])
                    if rid:
                        return rid

    if isinstance(hint, dict):
        django_req = hint.get('request')
        if django_req is not None:
            rid = _sanitize_request_id(getattr(django_req, 'request_id', None))
            if rid:
                return rid
            meta = getattr(django_req, 'META', None)
            if isinstance(meta, dict):
                rid = _sanitize_request_id(meta.get('HTTP_X_REQUEST_ID'))
                if rid:
                    return rid

    return None


def _scrub_request_headers(headers: Any) -> Any:
    if isinstance(headers, dict):
        cleaned = {}
        for k, v in headers.items():
            key_str = str(k)
            if key_str.lower() in _SENSITIVE_HEADERS:
                cleaned[key_str] = '[REDACTED]'
            else:
                cleaned[key_str] = scrub_sentry_text(v) if isinstance(v, str) else v
        return cleaned
    if isinstance(headers, list):
        cleaned_list = []
        for item in headers:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                key_str = str(item[0])
                if key_str.lower() in _SENSITIVE_HEADERS:
                    cleaned_list.append([key_str, '[REDACTED]'])
                else:
                    val = scrub_sentry_text(item[1]) if isinstance(item[1], str) else item[1]
                    cleaned_list.append([key_str, val])
            else:
                cleaned_list.append(_scrub_value(item))
        return cleaned_list
    return headers


def scrub_sentry_event(event: dict[str, Any], hint: dict[str, Any] | None = None) -> dict[str, Any]:
    """before_send hook: strip PII, bodies, cookies, secrets, and repo URLs; attach request_id."""
    if not isinstance(event, dict):
        return event

    # Resolve request_id before mutating headers/tags
    request_id = _extract_request_id(event, hint if isinstance(hint, dict) else None)
    if request_id:
        tags = event.get('tags')
        if not isinstance(tags, dict):
            tags = {}
            event['tags'] = tags
        tags.setdefault('request_id', request_id)

    # Scrub HTTP request fields
    req = event.get('request')
    if isinstance(req, dict):
        for body_key in ('data', 'cookies', 'body'):
            req.pop(body_key, None)

        if 'headers' in req:
            req['headers'] = _scrub_request_headers(req['headers'])

        if 'env' in req and isinstance(req['env'], dict):
            for env_key in list(req['env'].keys()):
                if env_key.upper() in _SENSITIVE_ENV_KEYS:
                    req['env'][env_key] = '[REDACTED]'

        if isinstance(req.get('query_string'), str):
            req['query_string'] = scrub_sentry_text(req['query_string'])
        elif isinstance(req.get('query_string'), (dict, list)):
            req['query_string'] = _scrub_value(req['query_string'])

        if isinstance(req.get('url'), str):
            base_url = req['url'].split('?', 1)[0].split('#', 1)[0]
            req['url'] = scrub_sentry_text(base_url)

    # Scrub user PII — retain only a non-reversible hashed user.id
    user = event.get('user')
    if isinstance(user, dict):
        hashed = _hash_uid(user.get('id'))
        event['user'] = {'id': hashed} if hashed else {}

    # Scrub top-level message and logentry
    if isinstance(event.get('message'), str):
        event['message'] = scrub_sentry_text(event['message'])

    if isinstance(event.get('logentry'), dict):
        event['logentry'] = _scrub_value(event['logentry'])

    # Scrub exception messages and stacktrace frame locals
    exc = event.get('exception')
    if isinstance(exc, dict) and isinstance(exc.get('values'), list):
        for exc_val in exc['values']:
            if not isinstance(exc_val, dict):
                continue
            if isinstance(exc_val.get('value'), str):
                exc_val['value'] = scrub_sentry_text(exc_val['value'])
            st = exc_val.get('stacktrace')
            if isinstance(st, dict) and isinstance(st.get('frames'), list):
                for frame in st['frames']:
                    if isinstance(frame, dict) and isinstance(frame.get('vars'), dict):
                        frame['vars'] = _scrub_value(frame['vars'])

    # Scrub breadcrumbs (supports both list and {"values": [...]} shapes)
    breadcrumbs = event.get('breadcrumbs')
    if isinstance(breadcrumbs, dict) and isinstance(breadcrumbs.get('values'), list):
        breadcrumbs['values'] = _scrub_value(breadcrumbs['values'])
    elif isinstance(breadcrumbs, list):
        event['breadcrumbs'] = _scrub_value(breadcrumbs)

    # Scrub extra dict
    if isinstance(event.get('extra'), dict):
        event['extra'] = _scrub_value(event['extra'])

    # Scrub remaining tag string values
    if isinstance(event.get('tags'), dict):
        event['tags'] = {
            str(k): (scrub_sentry_text(v) if isinstance(v, str) else v)
            for k, v in event['tags'].items()
        }

    return event


def init_sentry(*, force: bool = False) -> bool:
    """Initialize Sentry SDK when SENTRY_DSN is set, with PII scrubbing enabled.

    Returns True when Sentry was initialized by this call, False when disabled,
    already initialized (unless force=True), missing sentry_sdk, or on init error.
    """
    global _initialized

    dsn = os.getenv('SENTRY_DSN', '').strip()
    if not dsn:
        return False

    with _init_lock:
        if _initialized and not force:
            return False

        try:
            import sentry_sdk
        except ImportError:
            logger.info('Sentry initialization skipped: sentry_sdk is not installed')
            return False

        if not force:
            is_init_fn = getattr(sentry_sdk, 'is_initialized', None)
            if callable(is_init_fn) and is_init_fn():
                _initialized = True
                return False

        integrations = []
        try:
            from sentry_sdk.integrations.django import DjangoIntegration
            integrations.append(DjangoIntegration())
        except ImportError:
            pass

        try:
            sentry_sdk.init(
                dsn=dsn,
                integrations=integrations,
                traces_sample_rate=get_sentry_traces_sample_rate(),
                send_default_pii=False,
                before_send=scrub_sentry_event,
                release=get_sentry_release(),
                environment=os.getenv('SENTRY_ENVIRONMENT', DEFAULT_ENVIRONMENT).strip() or DEFAULT_ENVIRONMENT,
            )
            _initialized = True
            logger.info('Sentry error tracking initialized (PII scrubbing active)')
            return True
        except Exception as exc:
            logger.warning('Sentry initialization skipped: %s', type(exc).__name__)
            return False
