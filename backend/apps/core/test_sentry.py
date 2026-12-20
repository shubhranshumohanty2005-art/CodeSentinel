# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit tests for optional Sentry initialization and strict PII/secret scrubbing."""
from __future__ import annotations

import builtins
import hashlib
import os
import types
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from codesentinel import sentry_setup


class SentryInitTests(SimpleTestCase):
    """Verify Sentry stays off without DSN, handles missing SDK, and uses expected options."""

    def tearDown(self):
        sentry_setup.clear_request_id()
        sentry_setup._initialized = False

    def test_disabled_when_dsn_unset_or_empty(self):
        for env in ({}, {'SENTRY_DSN': ''}, {'SENTRY_DSN': '   '}):
            with patch.dict(os.environ, env, clear=True):
                self.assertFalse(sentry_setup.init_sentry(force=True))

    def test_gracefully_skips_when_sentry_sdk_not_installed(self):
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == 'sentry_sdk' or name.startswith('sentry_sdk.'):
                raise ImportError('No module named sentry_sdk')
            return real_import(name, *args, **kwargs)

        with patch.dict(os.environ, {'SENTRY_DSN': 'https://abc123@o123.ingest.sentry.io/456'}, clear=True):
            with patch('builtins.__import__', side_effect=fake_import):
                self.assertFalse(sentry_setup.init_sentry(force=True))

    def test_init_uses_expected_sample_rate_release_and_pii_disabled(self):
        fake_sdk = types.SimpleNamespace(init=MagicMock(), is_initialized=lambda: False)
        fake_django_mod = types.SimpleNamespace(DjangoIntegration=lambda: 'django-integration')

        env = {
            'SENTRY_DSN': 'https://pub@o1.ingest.sentry.io/99',
            'RENDER_GIT_COMMIT': 'deadbeef123456',
            'SENTRY_ENVIRONMENT': 'staging',
        }
        with patch.dict(os.environ, env, clear=True):
            with patch.dict(
                'sys.modules',
                {
                    'sentry_sdk': fake_sdk,
                    'sentry_sdk.integrations': types.SimpleNamespace(),
                    'sentry_sdk.integrations.django': fake_django_mod,
                },
            ):
                self.assertTrue(sentry_setup.init_sentry(force=True))

        fake_sdk.init.assert_called_once()
        kwargs = fake_sdk.init.call_args.kwargs
        self.assertEqual(kwargs['dsn'], 'https://pub@o1.ingest.sentry.io/99')
        self.assertEqual(kwargs['traces_sample_rate'], 0.1)
        self.assertFalse(kwargs['send_default_pii'])
        self.assertEqual(kwargs['release'], 'deadbeef123456')
        self.assertEqual(kwargs['environment'], 'staging')
        self.assertIs(kwargs['before_send'], sentry_setup.scrub_sentry_event)

    def test_release_falls_back_to_git_sha_then_app_version_then_default(self):
        with patch.dict(os.environ, {'GIT_SHA': 'cafebabe'}, clear=True):
            self.assertEqual(sentry_setup.get_sentry_release(), 'cafebabe')
        with patch.dict(os.environ, {'APP_VERSION': '2.0.0'}, clear=True):
            self.assertEqual(sentry_setup.get_sentry_release(), '2.0.0')
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(sentry_setup.get_sentry_release(), '1.4.2')

    def test_traces_sample_rate_parsing_and_clamping(self):
        with patch.dict(os.environ, {'SENTRY_TRACES_SAMPLE_RATE': '0.25'}, clear=True):
            self.assertEqual(sentry_setup.get_sentry_traces_sample_rate(), 0.25)
        with patch.dict(os.environ, {'SENTRY_TRACES_SAMPLE_RATE': '5.0'}, clear=True):
            self.assertEqual(sentry_setup.get_sentry_traces_sample_rate(), 1.0)
        with patch.dict(os.environ, {'SENTRY_TRACES_SAMPLE_RATE': '-0.5'}, clear=True):
            self.assertEqual(sentry_setup.get_sentry_traces_sample_rate(), 0.0)
        with patch.dict(os.environ, {'SENTRY_TRACES_SAMPLE_RATE': 'not-a-float'}, clear=True):
            self.assertEqual(sentry_setup.get_sentry_traces_sample_rate(), 0.1)


class SentryScrubbingTests(SimpleTestCase):
    """Verify before_send strips PII, bodies, cookies, headers, tokens, emails, and repo URLs."""

    def tearDown(self):
        sentry_setup.clear_request_id()

    def test_strips_request_body_cookies_sensitive_headers_and_user_pii(self):
        raw_uid = 'firebase-raw-user-42'
        expected_hash = hashlib.sha256(raw_uid.encode('utf-8')).hexdigest()[:12]

        event = {
            'request': {
                'url': 'https://api.example.com/api/review?token=ghp_QueryToken123456',
                'query_string': 'email=alice@example.com&access_token=sk-proj-secretvalue123',
                'data': {'github_token': 'ghp_bodysecret12345', 'code': 'print("secret")'},
                'body': '{"secret":"nope"}',
                'cookies': {'sessionid': 'supersecretcookie'},
                'headers': {
                    'Authorization': 'Bearer supersecrettoken',
                    'Cookie': 'session=xyz',
                    'X-Integrity-Token': 'sig.payload',
                    'X-Hub-Signature-256': 'sha256=deadbeef',
                    'X-API-Key': 'nvapi-headersecret12345',
                    'X-Request-ID': 'req-abc-123',
                    'Accept': 'application/json',
                },
                'env': {
                    'HTTP_AUTHORIZATION': 'Bearer envsecret',
                    'HTTP_COOKIE': 'a=b',
                    'REQUEST_METHOD': 'POST',
                },
            },
            'user': {
                'id': raw_uid,
                'email': 'alice@example.com',
                'ip_address': '203.0.113.10',
                'username': 'alice',
            },
        }

        cleaned = sentry_setup.scrub_sentry_event(event, None)
        req = cleaned['request']
        self.assertNotIn('data', req)
        self.assertNotIn('body', req)
        self.assertNotIn('cookies', req)
        self.assertEqual(req['url'], 'https://api.example.com/api/review')
        self.assertNotIn('alice@example.com', req['query_string'])
        self.assertNotIn('sk-proj-secretvalue123', req['query_string'])

        for hdr in ('Authorization', 'Cookie', 'X-Integrity-Token', 'X-Hub-Signature-256', 'X-API-Key'):
            self.assertEqual(req['headers'][hdr], '[REDACTED]')
        self.assertEqual(req['headers']['Accept'], 'application/json')
        self.assertEqual(req['env']['HTTP_AUTHORIZATION'], '[REDACTED]')
        self.assertEqual(req['env']['HTTP_COOKIE'], '[REDACTED]')
        self.assertEqual(req['env']['REQUEST_METHOD'], 'POST')

        self.assertEqual(cleaned['user'], {'id': expected_hash})
        self.assertEqual(cleaned['tags']['request_id'], 'req-abc-123')

    def test_scrubs_all_token_prefixes_emails_and_github_urls(self):
        secrets = [
            'ghp_1234567890abcdef',
            'gho_abcdef1234567890',
            'ghs_serverToken12345',
            'github_pat_11ABCDEF_secret123',
            'sk-proj-openaiSecret123456',
            'gsk_groqSecretValue12345',
            'nvapi-nvidiaSecret123456',
            'AIzaSyDummyGoogleApiKey12345',
            'rnd_renderApiToken123456',
            'Bearer eyJhbGciOiJIUzI1NiJ9.payload12345.sig12345',
            'user@private-company.example',
            'https://github.com/acme/private-repo/pull/42',
            'git@github.com:acme/private-repo.git',
        ]
        blob = 'Failed calling ' + ' | '.join(secrets)

        event = {
            'message': blob,
            'exception': {
                'values': [{
                    'type': 'RuntimeError',
                    'value': blob,
                    'stacktrace': {
                        'frames': [{'vars': {'msg': blob, 'api_key': 'nvapi-localvar12345'}}],
                    },
                }],
            },
            'breadcrumbs': {
                'values': [{'message': blob, 'data': {'repo': 'https://github.com/acme/secret-repo'}}],
            },
            'extra': {
                'detail': blob,
                'password': 'my-password',
            },
        }

        cleaned = sentry_setup.scrub_sentry_event(event, None)
        serialized = repr(cleaned)
        for secret in secrets:
            self.assertNotIn(secret, serialized, f'Secret leaked in scrubbed event: {secret}')
        self.assertNotIn('my-password', serialized)
        self.assertEqual(cleaned['extra']['password'], '[REDACTED]')
        self.assertEqual(cleaned['exception']['values'][0]['stacktrace']['frames'][0]['vars']['api_key'], '[REDACTED]')

    def test_attaches_request_id_from_thread_local_and_hint(self):
        sentry_setup.set_request_id('req-thread-99')
        ev1 = sentry_setup.scrub_sentry_event({'message': 'boom'}, None)
        self.assertEqual(ev1['tags']['request_id'], 'req-thread-99')

        sentry_setup.clear_request_id()
        hint_req = types.SimpleNamespace(META={'HTTP_X_REQUEST_ID': 'req-hint-77'})
        ev2 = sentry_setup.scrub_sentry_event({'message': 'boom'}, {'request': hint_req})
        self.assertEqual(ev2['tags']['request_id'], 'req-hint-77')
