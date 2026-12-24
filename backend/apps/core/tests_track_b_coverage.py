# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Focused Track B coverage tests for core validation, HTTP safety, and Firebase auth."""
from __future__ import annotations

import json
import os
import sys
import time
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.exceptions import RequestDataTooBig
from django.test import RequestFactory, SimpleTestCase

from apps.core import firebase_auth, http_safety, validation


class ValidationCoverageTests(SimpleTestCase):
    """Cover high-risk uncovered validation helpers and boundary conditions."""

    def test_payload_too_large_error_and_validate_payload_size(self):
        err = validation.PayloadTooLargeError('too big', max_bytes=2048)
        self.assertEqual(str(err), 'too big')
        self.assertEqual(err.max_bytes, 2048)

        rf = RequestFactory()
        req = rf.post('/api/x/', data=b'a' * 20, content_type='application/json')
        with patch('apps.core.http_safety.enforce_body_size', return_value='resp') as mock_enf:
            self.assertEqual(validation.validate_payload_size(req, max_bytes=10), 'resp')
            mock_enf.assert_called_once_with(req, max_bytes=10)

        with patch('apps.core.http_safety.enforce_body_size', return_value=None) as mock_enf:
            self.assertIsNone(validation.validate_payload_size(req, category='auth'))
            mock_enf.assert_called_once_with(req, max_bytes=http_safety.BODY_LIMITS['auth'])

    def test_validate_schema_rules_and_non_strict(self):
        schema = {
            'count': {'type': int, 'min_val': 1, 'max_val': 5},
            'ratio': {'type': (int, float), 'min_val': 0.0, 'max_val': 1.0},
            'mode': {'type': str, 'choices': ('fast', 'deep')},
            'tag': {'type': str, 'min_len': 2, 'max_len': 4, 'default': 'ok'},
            'opt': {'type': str, 'allow_none': True},
            'custom': {
                'type': str,
                'validator': lambda v: v.upper() if v != 'bad' else (_ for _ in ()).throw(ValueError('nope')),
            },
        }
        out = validation.validate_schema(
            {'count': 3, 'ratio': 0.5, 'mode': 'fast', 'opt': None, 'custom': 'abc', 'extra': 99},
            schema,
            strict=False,
        )
        self.assertEqual(out['tag'], 'ok')
        self.assertIsNone(out['opt'])
        self.assertEqual(out['custom'], 'ABC')
        self.assertEqual(out['extra'], 99)

        # bool is not int/float
        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'count': True}, schema)
        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'ratio': False}, schema)
        # invalid rule definition
        with self.assertRaises(ValueError):
            validation.validate_schema({}, {'x': 'not-a-dict'})
        # null when not allowed & no default
        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'count': None}, schema)
        # length & numeric bounds
        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'tag': 'a'}, schema)
        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'tag': 'toolong'}, schema)
        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'count': 0}, schema)
        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'count': 9}, schema)
        # validator ValueError converted to InputValidationError
        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'custom': 'bad'}, schema)

        def _raise_input(_v):
            raise validation.InputValidationError('boom')

        with self.assertRaises(validation.InputValidationError):
            validation.validate_schema({'x': '1'}, {'x': {'validator': _raise_input}})

    def test_require_object_body_and_primitives(self):
        with self.assertRaises(validation.InputValidationError):
            validation.require_object_body(None, allow_empty=False)
        with self.assertRaises(validation.InputValidationError):
            validation.require_object_body({}, allow_empty=False)
        self.assertEqual(validation.require_object_body(None, allow_empty=True), {})

        self.assertTrue(validation.parse_bool(None, 'flag', default=True))
        with self.assertRaises(validation.InputValidationError):
            validation.parse_bool('true', 'flag')

        self.assertEqual(validation.parse_string(None, 's', allow_none=True, default='d'), 'd')
        with self.assertRaises(validation.InputValidationError):
            validation.parse_string(123, 's')
        with self.assertRaises(validation.InputValidationError):
            validation.parse_string('a\x00b', 's')
        with self.assertRaises(validation.InputValidationError):
            validation.parse_string('a\nb', 's', allow_newlines=False)
        with self.assertRaises(validation.InputValidationError):
            validation.parse_string('abcdef', 's', min_len=0, max_len=3)

        self.assertEqual(validation.parse_enum(None, 'e', ('a', 'b'), default='a'), 'a')
        with self.assertRaises(validation.InputValidationError):
            validation.parse_enum(None, 'e', ('a', 'b'))
        with self.assertRaises(validation.InputValidationError):
            validation.parse_enum('c', 'e', ('a', 'b'))

        self.assertEqual(validation.parse_string_list(None, 'l', default=['x']), ['x'])
        with self.assertRaises(validation.InputValidationError):
            validation.parse_string_list(None, 'l')
        with self.assertRaises(validation.InputValidationError):
            validation.parse_string_list('not-a-list', 'l')
        with self.assertRaises(validation.InputValidationError):
            validation.parse_string_list(['a', 'b'], 'l', max_items=1)

    def test_url_timestamp_repo_and_path_validators(self):
        self.assertIsNone(validation.validate_url(None, allow_none=True))
        with self.assertRaises(validation.InputValidationError):
            validation.validate_url(None, allow_none=False)
        with self.assertRaises(validation.InputValidationError):
            validation.validate_url('https://example.com/a b')
        with self.assertRaises(validation.InputValidationError):
            validation.validate_url('http://example.com')

        self.assertEqual(validation.validate_iso_timestamp(None, default='2026-01-01'), '2026-01-01')
        with self.assertRaises(validation.InputValidationError):
            validation.validate_iso_timestamp(None)
        with self.assertRaises(validation.InputValidationError):
            validation.validate_iso_timestamp('2026..01')

        self.assertIsNone(validation.validate_function_name(None))
        self.assertIsNone(validation.validate_function_name('   '))

        with self.assertRaises(validation.InputValidationError):
            validation.require_ai_consent({'ai_consent': True, 'ai_consent_version': '1999-01-01'})

        with self.assertRaises(validation.InputValidationError):
            validation.parse_repo_full_name(123)
        with self.assertRaises(validation.InputValidationError):
            validation.parse_repo_full_name('only-one')
        with self.assertRaises(validation.InputValidationError):
            validation.parse_repo_full_name('-bad-owner/repo')

        with self.assertRaises(validation.InputValidationError):
            validation.parse_positive_int(True)
        with self.assertRaises(validation.InputValidationError):
            validation.parse_positive_int(1.5)
        with self.assertRaises(validation.InputValidationError):
            validation.parse_positive_int('abc')
        with self.assertRaises(validation.InputValidationError):
            validation.parse_positive_int([])
        with self.assertRaises(validation.InputValidationError):
            validation.parse_positive_int(0)
        self.assertEqual(validation.parse_positive_int('42'), 42)

        for bad_path in (123, '', 'a\nb', '/etc/passwd', 'a\\b', '../secret', 'a//b'):
            with self.assertRaises(validation.InputValidationError):
                validation.sanitize_repo_path(bad_path)

        with self.assertRaises(validation.InputValidationError):
            validation.validate_repo_id('a..b')
        with self.assertRaises(validation.InputValidationError):
            validation.validate_git_ref('main..dev')
        with self.assertRaises(validation.InputValidationError):
            validation.validate_job_id('bad id!')


class HttpSafetyCoverageTests(SimpleTestCase):
    """Cover body size limits, outbound timeout clamping, and bounded JSON parsing."""

    def test_get_max_body_bytes_and_outbound_timeout(self):
        with patch.dict(os.environ, {'MAX_BODY_BYTES': 'not-an-int'}, clear=False):
            self.assertEqual(
                http_safety.get_max_body_bytes(default_override='bad'),
                http_safety.DEFAULT_MAX_BODY_BYTES,
            )
        with patch.dict(os.environ, {'MAX_BODY_BYTES': '10'}, clear=False):
            self.assertEqual(http_safety.get_max_body_bytes(), http_safety.MIN_BODY_BYTES)

        with patch.dict(os.environ, {'TEST_TO': 'nan'}, clear=False):
            self.assertEqual(http_safety.get_outbound_timeout('TEST_TO', 'bad'), 10.0)
        with patch.dict(os.environ, {'TEST_TO': 'inf'}, clear=False):
            self.assertEqual(http_safety.get_outbound_timeout('TEST_TO', float('inf')), 10.0)
        with patch.dict(os.environ, {'TEST_TO': '0.1'}, clear=False):
            self.assertEqual(http_safety.get_outbound_timeout('TEST_TO', 10.0), 1.0)
        with patch.dict(os.environ, {'TEST_TO': '999'}, clear=False):
            self.assertEqual(http_safety.get_outbound_timeout('TEST_TO', 10.0), 60.0)
        with patch.dict(os.environ, {'TEST_TO': 'bad'}, clear=False):
            self.assertEqual(http_safety.get_outbound_timeout('TEST_TO', 15.0), 15.0)

    def test_enforce_body_size_edge_cases(self):
        rf = RequestFactory()
        req = rf.post('/api/test/', data=b'hello', content_type='application/octet-stream')
        with patch.object(http_safety, 'get_max_body_bytes', return_value=1024):
            self.assertIsNone(http_safety.enforce_body_size(req, max_bytes=None))
            self.assertIsNone(http_safety.enforce_body_size(req, max_bytes='invalid'))

        # Content-Length via headers mapping fallback
        fake_headers_req = SimpleNamespace(META={}, headers={'Content-Length': '500'}, body=b'x')
        resp = http_safety.enforce_body_size(fake_headers_req, max_bytes=100)
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, 413)

        # Unparseable CONTENT_LENGTH falls through to body check
        fake_bad_cl = SimpleNamespace(META={'CONTENT_LENGTH': 'abc'}, headers={}, body=b'x' * 20)
        resp = http_safety.enforce_body_size(fake_bad_cl, max_bytes=10)
        self.assertEqual(resp.status_code, 413)

        # RequestDataTooBig triggers 413
        class _TooBigReq:
            META = {}
            headers = {}

            @property
            def body(self):
                raise RequestDataTooBig('too big')

        self.assertEqual(http_safety.enforce_body_size(_TooBigReq(), max_bytes=10).status_code, 413)

        # Generic body stream error returns None safely
        class _BrokenBodyReq:
            META = {}
            headers = {}

            @property
            def body(self):
                raise RuntimeError('already read')

        self.assertIsNone(http_safety.enforce_body_size(_BrokenBodyReq(), max_bytes=10))

    def test_read_bounded_json_content_length_and_streaming(self):
        closed = {'count': 0}

        def _failing_close():
            closed['count'] += 1
            raise RuntimeError('close err')

        # Lowercase bytes Content-Length oversized -> raises and closes quietly
        resp_big_cl = SimpleNamespace(
            headers={'content-length': b'200'},
            close=_failing_close,
            json=lambda: {'ok': True},
        )
        with self.assertRaises(http_safety.ResponseTooLargeError):
            http_safety.read_bounded_json(resp_big_cl, max_bytes=50)
        self.assertEqual(closed['count'], 1)

        # Non-digit and non-scalar Content-Length ignored
        resp_weird_cl = SimpleNamespace(
            headers={'Content-Length': 'unknown'},
            json=lambda: {'ok': 1},
        )
        self.assertEqual(http_safety.read_bounded_json(resp_weird_cl, max_bytes=50), {'ok': 1})

        resp_obj_cl = SimpleNamespace(
            headers={'Content-Length': ['999']},
            json=lambda: {'ok': 2},
        )
        self.assertEqual(http_safety.read_bounded_json(resp_obj_cl, max_bytes=50), {'ok': 2})

        # Streaming chunks exceeding limit -> closes and raises
        resp_stream_big = SimpleNamespace(
            headers={},
            close=_failing_close,
            iter_content=lambda chunk_size=65536: iter([b'', b'1234', b'5678']),
            json=lambda: {},
        )
        with self.assertRaises(http_safety.ResponseTooLargeError):
            http_safety.read_bounded_json(resp_stream_big, max_bytes=6)
        self.assertEqual(closed['count'], 2)

        # Non-bytes chunk falls back to response.json()
        resp_non_bytes = SimpleNamespace(
            headers={},
            iter_content=lambda chunk_size=65536: iter(['text']),
            json=lambda: {'fallback': 'non_bytes'},
        )
        self.assertEqual(http_safety.read_bounded_json(resp_non_bytes, max_bytes=50), {'fallback': 'non_bytes'})

        # Iterator exception falls back to response.json()
        def _boom(chunk_size=65536):
            raise RuntimeError('stream fail')

        resp_err = SimpleNamespace(headers={}, iter_content=_boom, json=lambda: {'fallback': 'err'})
        self.assertEqual(http_safety.read_bounded_json(resp_err, max_bytes=50), {'fallback': 'err'})

        # Empty byte chunk produces JSONDecodeError; completely empty iterator falls back to response.json()
        resp_empty_bytes = SimpleNamespace(
            headers={},
            iter_content=lambda chunk_size=65536: iter([b'']),
            json=lambda: {'fallback': 'empty'},
        )
        with self.assertRaises(json.JSONDecodeError):
            http_safety.read_bounded_json(resp_empty_bytes, max_bytes=50)

        resp_empty_iter = SimpleNamespace(
            headers={},
            iter_content=lambda chunk_size=65536: iter([]),
            json=lambda: {'fallback': 'empty'},
        )
        self.assertEqual(http_safety.read_bounded_json(resp_empty_iter, max_bytes=50), {'fallback': 'empty'})

        # No iter_content falls back directly to response.json()
        resp_no_iter = SimpleNamespace(headers={}, json=lambda: {'fallback': 'no_iter'})
        self.assertEqual(http_safety.read_bounded_json(resp_no_iter, max_bytes=50), {'fallback': 'no_iter'})

        # Valid bounded stream parses JSON cleanly
        payload = json.dumps({'hello': 'world'}).encode('utf-8')
        resp_ok = SimpleNamespace(
            headers={},
            iter_content=lambda chunk_size=65536: iter([payload[:5], payload[5:]]),
            json=lambda: {},
        )
        self.assertEqual(http_safety.read_bounded_json(resp_ok, max_bytes=100), {'hello': 'world'})


class FirebaseAuthCoverageTests(SimpleTestCase):
    """Cover token caching, revocation bypass, error classification, and middleware paths."""

    def setUp(self):
        firebase_auth.clear_token_cache()

    def tearDown(self):
        firebase_auth.clear_token_cache()

    def test_get_firebase_app_inline_json_and_fallbacks(self):
        fake_fb = types.ModuleType('firebase_admin')
        fake_creds = types.ModuleType('firebase_admin.credentials')
        fake_auth = types.ModuleType('firebase_admin.auth')
        fake_app = SimpleNamespace(project_id='proj-a')
        fake_creds.Certificate = MagicMock(return_value='cert')
        fake_creds.ApplicationDefault = MagicMock(return_value='adc')
        fake_fb.credentials = fake_creds
        fake_fb.auth = fake_auth
        fake_fb.get_app = MagicMock(side_effect=ValueError('no app'))
        fake_fb.initialize_app = MagicMock(return_value=fake_app)

        inline_json = json.dumps({
            'project_id': 'other-proj',
            'private_key_id': 'abcdef123456',
            'private_key': 'line1\\nline2',
        })
        orig_app = firebase_auth._firebase_app
        try:
            firebase_auth._firebase_app = None
            with patch.dict(
                sys.modules,
                {
                    'firebase_admin': fake_fb,
                    'firebase_admin.credentials': fake_creds,
                    'firebase_admin.auth': fake_auth,
                },
            ):
                with patch.object(firebase_auth.settings, 'FIREBASE_ADMIN_SDK_JSON_PATH', ''):
                    with patch.object(firebase_auth.settings, 'FIREBASE_ADMIN_SDK_JSON', inline_json):
                        with patch.object(firebase_auth.settings, 'FIREBASE_PROJECT_ID', 'proj-a'):
                            app = firebase_auth._get_firebase_app()
            self.assertIs(app, fake_app)
            passed_cred = fake_creds.Certificate.call_args[0][0]
            self.assertIn('\n', passed_cred['private_key'])
            self.assertEqual(firebase_auth.get_firebase_diagnostics()['private_key_id'], 'abcdef12')

            # Inline JSON mistakenly put in PATH + empty project_id -> ADC fallback
            firebase_auth._firebase_app = None
            with patch.dict(
                sys.modules,
                {
                    'firebase_admin': fake_fb,
                    'firebase_admin.credentials': fake_creds,
                    'firebase_admin.auth': fake_auth,
                },
            ):
                with patch.object(firebase_auth.settings, 'FIREBASE_ADMIN_SDK_JSON_PATH', '{"inline": true}'):
                    with patch.object(firebase_auth.settings, 'FIREBASE_ADMIN_SDK_JSON', ''):
                        with patch.object(firebase_auth.settings, 'FIREBASE_PROJECT_ID', ''):
                            app = firebase_auth._get_firebase_app()
            self.assertIs(app, fake_app)
            fake_creds.ApplicationDefault.assert_called_once()

            # Init error returns None safely
            firebase_auth._firebase_app = None
            fake_fb.initialize_app = MagicMock(side_effect=RuntimeError('init boom'))
            with patch.dict(
                sys.modules,
                {
                    'firebase_admin': fake_fb,
                    'firebase_admin.credentials': fake_creds,
                    'firebase_admin.auth': fake_auth,
                },
            ):
                with patch.object(firebase_auth.settings, 'FIREBASE_ADMIN_SDK_JSON_PATH', '/missing/sa.json'):
                    with patch.object(firebase_auth.settings, 'FIREBASE_ADMIN_SDK_JSON', ''):
                        with patch.object(firebase_auth.settings, 'FIREBASE_PROJECT_ID', 'proj-a'):
                            self.assertIsNone(firebase_auth._get_firebase_app())
        finally:
            firebase_auth._firebase_app = orig_app

    def test_token_cache_expiry_l2_and_lru_eviction(self):
        future = time.time() + 300
        with patch.object(firebase_auth, 'cache_set_json'), patch.object(firebase_auth, 'cache_get_json') as mock_get:
            # Expired L1 entry falls through to Redis L2 hit
            firebase_auth._token_cache['tok1'] = (time.time() - 5, {'uid': 'old', 'exp': future})
            mock_get.return_value = {'uid': 'from-l2', 'exp': future}
            decoded = firebase_auth._get_cached_claims('tok1')
            self.assertEqual(decoded['uid'], 'from-l2')

            # LRU eviction on store and L2 promote
            with patch.object(firebase_auth, '_TOKEN_CACHE_MAX', 2):
                firebase_auth.clear_token_cache()
                firebase_auth._store_cached_claims('a', {'uid': 'a', 'exp': future})
                firebase_auth._store_cached_claims('b', {'uid': 'b', 'exp': future})
                firebase_auth._store_cached_claims('c', {'uid': 'c', 'exp': future})
                self.assertNotIn('a', firebase_auth._token_cache)
                mock_get.return_value = {'uid': 'd', 'exp': future}
                firebase_auth._get_cached_claims('d')
                self.assertEqual(len(firebase_auth._token_cache), 2)

    def test_verify_firebase_token_paths(self):
        with patch.object(firebase_auth, '_get_firebase_app', return_value=None):
            self.assertIsNone(firebase_auth.verify_firebase_token('tok'))

        fake_fb = types.ModuleType('firebase_admin')
        fake_auth = types.ModuleType('firebase_admin.auth')
        calls = []

        def _legacy_verify(token, check_revoked=False):
            calls.append((token, check_revoked))
            return {'uid': 'u1', 'exp': time.time() + 120}

        fake_auth.verify_id_token = _legacy_verify
        fake_fb.auth = fake_auth

        with patch.dict(sys.modules, {'firebase_admin': fake_fb, 'firebase_admin.auth': fake_auth}):
            with patch.object(firebase_auth, '_get_firebase_app', return_value=object()):
                with patch.object(firebase_auth, 'cache_set_json'), patch.object(firebase_auth, 'cache_delete'):
                    res = firebase_auth.verify_firebase_token('tok-rev', check_revoked=True)
                    self.assertEqual(res['uid'], 'u1')
                    self.assertEqual(calls[-1], ('tok-rev', True))

                    # Failure evicts cache entry
                    fake_auth.verify_id_token = MagicMock(side_effect=RuntimeError('bad tok'))
                    with self.assertRaises(RuntimeError):
                        firebase_auth.verify_firebase_token('tok-rev', check_revoked=True)

    def test_classify_token_error_and_middleware_edge_cases(self):
        class CertificateFetchError(Exception):
            pass

        class ExpiredIdTokenError(Exception):
            pass

        class RevokedIdTokenError(Exception):
            pass

        self.assertEqual(firebase_auth._classify_token_error(CertificateFetchError('net'))[0], 503)
        self.assertEqual(firebase_auth._classify_token_error(ExpiredIdTokenError('exp'))[1], 'AUTH_TOKEN_EXPIRED')
        self.assertEqual(firebase_auth._classify_token_error(RevokedIdTokenError('rev'))[1], 'AUTH_TOKEN_REVOKED')
        self.assertEqual(firebase_auth._classify_token_error(Exception('wrong audience'))[1], 'AUTH_WRONG_PROJECT')
        self.assertEqual(firebase_auth._classify_token_error(Exception('token too early'))[1], 'AUTH_CLOCK_SKEW')
        self.assertEqual(firebase_auth._classify_token_error(ValueError('bad seg'))[1], 'AUTH_TOKEN_MALFORMED')
        self.assertEqual(firebase_auth._classify_token_error(Exception('mystery'))[1], 'AUTH_TOKEN_INVALID')

        rf = RequestFactory()
        mw = firebase_auth.FirebaseAuthMiddleware(lambda req: SimpleNamespace(status_code=200, uid=req.user_id))

        # Empty Bearer token
        req = rf.get('/api/repos/', HTTP_AUTHORIZATION='Bearer   ')
        resp = mw(req)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.uid)

        # Auth unavailable (503) when verifier returns None
        req = rf.get('/api/repos/', HTTP_AUTHORIZATION='Bearer tok')
        with patch.object(firebase_auth, 'local_dev_enabled', return_value=False):
            with patch.object(firebase_auth, 'verify_firebase_token', return_value=None):
                self.assertEqual(mw(req).status_code, 503)

        # Missing uid -> 401
        req = rf.get('/api/repos/', HTTP_AUTHORIZATION='Bearer tok')
        with patch.object(firebase_auth, 'local_dev_enabled', return_value=False):
            with patch.object(firebase_auth, 'verify_firebase_token', return_value={'uid': '  '}):
                self.assertEqual(mw(req).status_code, 401)

        # Local dev bypass when verifier raises
        req = rf.get('/api/repos/', HTTP_AUTHORIZATION='Bearer tok')
        with patch.object(firebase_auth, 'local_dev_enabled', return_value=True):
            with patch.object(firebase_auth, 'verify_firebase_token', side_effect=RuntimeError('offline')):
                resp = mw(req)
                self.assertEqual(resp.uid, 'dev-user')

        # Sensitive path enforces check_revoked=True
        req = rf.post('/api/auth/data/delete/', HTTP_AUTHORIZATION='Bearer tok')
        with patch.object(firebase_auth, 'local_dev_enabled', return_value=False):
            with patch.object(
                firebase_auth,
                'verify_firebase_token',
                return_value={'uid': 'real-user'},
            ) as mock_verify:
                resp = mw(req)
                self.assertEqual(resp.uid, 'real-user')
                mock_verify.assert_called_once_with('tok', check_revoked=True)
