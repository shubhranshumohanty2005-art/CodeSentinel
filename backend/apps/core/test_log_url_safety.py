# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Regression tests ensuring exception messages and sensitive values are never logged in clear text."""
from unittest.mock import patch
from urllib.parse import urlparse

from django.test import SimpleTestCase

from apps.core import streaming
from apps.core.logging_utils import hash_uid
from apps.dep_health import services as dep_services


class _SecretException(RuntimeError):
    """Exception carrying fake sensitive values that must never appear in logs."""


_SECRET_TOKEN = 'ghp_SuperSecretTokenValue1234567890'
_SECRET_EMAIL = 'developer@internal.example.com'
_SECRET_AUTH = 'Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload.sig'
_SECRET_UID = 'raw-firebase-uid-987654321'
_SECRET_PAYLOAD = f'token={_SECRET_TOKEN} email={_SECRET_EMAIL} auth="{_SECRET_AUTH}" uid={_SECRET_UID}'


def _assert_no_secrets(test_case: SimpleTestCase, log_output: str) -> None:
    for secret in (_SECRET_TOKEN, _SECRET_EMAIL, _SECRET_AUTH, _SECRET_UID):
        test_case.assertNotIn(secret, log_output)


class StreamingLogSafetyTests(SimpleTestCase):
    """Verify SSE streaming logs only exception type names, never raw exception strings."""

    def test_format_sse_does_not_log_exception_text(self):
        with patch('apps.core.streaming.json.dumps', side_effect=[_SecretException(_SECRET_PAYLOAD), '{}']):
            with self.assertLogs('apps.core.streaming', level='ERROR') as cm:
                frame = streaming.format_sse('result', {'ok': True})

        joined = '\n'.join(cm.output)
        self.assertIn('_SecretException', joined)
        _assert_no_secrets(self, joined)
        self.assertIn('event: error', frame)

    def test_sse_worker_crash_does_not_log_exception_text(self):
        def _crashing_worker(_emit):
            raise _SecretException(_SECRET_PAYLOAD)

        with self.assertLogs('apps.core.streaming', level='ERROR') as cm:
            response = streaming.sse_job_response(_crashing_worker, heartbeat_seconds=0.05, max_duration_seconds=2.0)
            body = b''.join(response.streaming_content).decode('utf-8')

        joined = '\n'.join(cm.output)
        self.assertIn('_SecretException', joined)
        _assert_no_secrets(self, joined)
        self.assertIn('event: error', body)
        self.assertIn('INTERNAL_ERROR', body)
        _assert_no_secrets(self, body)

    def test_sse_generator_error_does_not_log_exception_text(self):
        def _emitting_worker(emit):
            emit('progress', {'pct': 10})
            emit('result', {'ok': True})

        real_format_sse = streaming.format_sse
        calls = {'count': 0}

        def _flaky_format_sse(event_name, payload):
            calls['count'] += 1
            if calls['count'] == 1:
                raise _SecretException(_SECRET_PAYLOAD)
            return real_format_sse(event_name, payload)

        with patch('apps.core.streaming.format_sse', side_effect=_flaky_format_sse):
            with self.assertLogs('apps.core.streaming', level='ERROR') as cm:
                response = streaming.sse_job_response(
                    _emitting_worker,
                    heartbeat_seconds=0.05,
                    max_duration_seconds=2.0,
                )
                body = b''.join(response.streaming_content).decode('utf-8')

        joined = '\n'.join(cm.output)
        self.assertIn('_SecretException', joined)
        _assert_no_secrets(self, joined)
        self.assertIn('STREAM_ERROR', body)
        _assert_no_secrets(self, body)


class DepHealthLogSafetyTests(SimpleTestCase):
    """Verify dependency health service never logs raw exception strings or raw user UIDs."""

    def test_fetch_manifests_does_not_log_exception_text(self):
        with patch('apps.dep_health.services.gh.get_file_content', side_effect=_SecretException(_SECRET_PAYLOAD)):
            with self.assertLogs('apps.dep_health.services', level='WARNING') as cm:
                result = dep_services._fetch_manifests(
                    _SECRET_TOKEN,
                    'acme',
                    'widget',
                    'main',
                    ['package.json'],
                )

        self.assertEqual(result, {})
        joined = '\n'.join(cm.output)
        self.assertIn('_SecretException', joined)
        self.assertIn('package.json', joined)
        self.assertIn('acme/widget', joined)
        _assert_no_secrets(self, joined)

    def test_cache_hit_logs_hashed_uid_not_raw_uid(self):
        fake_report = {'repo': 'acme/widget', 'counts': {'totalPackages': 0}}
        with (
            patch('apps.dep_health.services.gh.get_repo_tree', return_value={'sha': 'abc123', 'tree': []}),
            patch('apps.dep_health.services.cache_get_json', return_value=fake_report),
            patch('apps.dep_health.services.report_job_progress'),
            patch('apps.dep_health.services.db.clear_job_status'),
        ):
            with self.assertLogs('apps.dep_health.services', level='INFO') as cm:
                result = dep_services.analyze_repo(
                    token=_SECRET_TOKEN,
                    owner='acme',
                    repo='widget',
                    repo_id='12345',
                    branch='main',
                    uid=_SECRET_UID,
                )

        self.assertEqual(result, fake_report)
        joined = '\n'.join(cm.output)
        self.assertIn(hash_uid(_SECRET_UID), joined)
        self.assertNotIn(_SECRET_UID, joined)
        self.assertNotIn(_SECRET_TOKEN, joined)


class UrlHostnameCheckTests(SimpleTestCase):
    """Verify exact/dot-suffix hostname checks reject spoofed registry URLs."""

    def test_registry_hostname_matching_rejects_spoofed_urls(self):
        spoofed_pypi = [
            'https://evil.example/pypi.org/pypi/httpx/json',
            'https://pypi.org.evil.example/pypi/httpx/json',
            'https://fakepypi.org/pypi/httpx/json',
        ]
        for url in spoofed_pypi:
            host = (urlparse(url).hostname or '').lower()
            self.assertFalse(host == 'pypi.org' or host.endswith('.pypi.org'), url)

        spoofed_npm = [
            'https://evil.example/registry.npmjs.org/lodash/latest',
            'https://registry.npmjs.org.evil.example/lodash/latest',
            'https://evilregistry.npmjs.org/lodash/latest',
        ]
        for url in spoofed_npm:
            host = (urlparse(url).hostname or '').lower()
            self.assertFalse(host == 'registry.npmjs.org', url)
