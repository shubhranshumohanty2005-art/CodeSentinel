# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Structured JSON logging formatter and PII-scrubbing Sentry initialization."""
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import re

_TOKEN_RE = re.compile(r'(Bearer\s+|token\s+|gh[pousr]_)[A-Za-z0-9._-]+', re.IGNORECASE)


def hash_uid(uid):
    """Return a short non-reversible hash of a user UID for safe log correlation."""
    if not uid:
        return None
    return hashlib.sha256(str(uid).encode('utf-8')).hexdigest()[:12]


def scrub_text(text):
    if not text:
        return text
    return _TOKEN_RE.sub(r'\1[REDACTED]', str(text))


class JsonLogFormatter(logging.Formatter):
    """Emit structured JSON log lines with optional request/timing fields."""

    def format(self, record):
        payload = {
            'ts': datetime.now(timezone.utc).isoformat(),
            'level': record.levelname,
            'logger': record.name,
            'message': scrub_text(record.getMessage()),
        }
        for attr in (
            'request_id', 'uid_hash', 'method', 'path', 'status',
            'latency_ms', 'fs_reads', 'fs_writes', 'breakdown',
            'event', 'provider', 'used', 'cap', 'percent',
        ):
            val = getattr(record, attr, None)
            if val is not None:
                payload[attr] = val
        if record.exc_info:
            payload['exc_type'] = record.exc_info[0].__name__ if record.exc_info[0] else 'Exception'
        return json.dumps(payload, default=str)


def scrub_sentry_event(event, hint):
    """Remove PII, tokens, and Authorization headers before sending Sentry events."""
    req = event.get('request')
    if isinstance(req, dict):
        headers = req.get('headers')
        if isinstance(headers, dict):
            for key in list(headers.keys()):
                if key.lower() in ('authorization', 'cookie', 'x-firebase-token', 'x-github-token'):
                    headers[key] = '[REDACTED]'
        data = req.get('data')
        if isinstance(data, dict):
            for key in ('firebase_token', 'github_token', 'token', 'password', 'secret'):
                if key in data:
                    data[key] = '[REDACTED]'

    user = event.get('user')
    if isinstance(user, dict):
        uid = user.get('id')
        event['user'] = {'id': hash_uid(uid)} if uid else {}

    return event


def init_sentry():
    """Initialize Sentry SDK when SENTRY_DSN is set, with PII scrubbing enabled."""
    dsn = os.getenv('SENTRY_DSN', '').strip()
    if not dsn:
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration

        sentry_sdk.init(
            dsn=dsn,
            integrations=[DjangoIntegration()],
            traces_sample_rate=float(os.getenv('SENTRY_TRACES_SAMPLE_RATE', '0.05')),
            send_default_pii=False,
            before_send=scrub_sentry_event,
            environment=os.getenv('ENVIRONMENT', 'production'),
        )
        logging.getLogger('apps.core').info('Sentry error tracking initialized (PII scrubbing active)')
        return True
    except Exception as exc:
        logging.getLogger('apps.core').warning(f'Sentry initialization skipped: {exc}')
        return False
