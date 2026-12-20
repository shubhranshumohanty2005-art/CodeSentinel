# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit tests for HTTP safety, schema validation, singleflight dedupe, and AI/GitHub bounds."""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch
from django.core.exceptions import RequestDataTooBig
from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.core.http_safety import (
    BODY_LIMITS,
    DEFAULT_MAX_BODY_BYTES,
    ResponseTooLargeError,
    enforce_body_size,
    get_max_body_bytes,
    get_outbound_timeout,
    read_bounded_json,
)
from apps.core.in_flight import (
    SingleFlight,
    build_safe_call_key,
    deduped_cached_call,
)
from apps.core.validation import (
    InputValidationError,
    PayloadTooLargeError,
    validate_payload_size,
    validate_schema,
)


class HttpSafetyTests(SimpleTestCase):
    """Tests for body size limits, outbound timeouts, and bounded JSON response parsing."""

    def setUp(self):
        self.factory = RequestFactory()

    def test_get_max_body_bytes_env_and_floor(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('MAX_BODY_BYTES', None)
            self.assertEqual(get_max_body_bytes(), DEFAULT_MAX_BODY_BYTES)
            self.assertEqual(get_max_body_bytes(default_override=4096), 4096)

        with patch.dict(os.environ, {'MAX_BODY_BYTES': '100'}):
            self.assertEqual(get_max_body_bytes(), 1024)

        with patch.dict(os.environ, {'MAX_BODY_BYTES': '2097152'}):
            self.assertEqual(get_max_body_bytes(), 2097152)

        with patch.dict(os.environ, {'MAX_BODY_BYTES': 'not-a-number'}):
            self.assertEqual(get_max_body_bytes(default_override=8192), 8192)

    def test_enforce_body_size_header_and_chunked_body(self):
        # Content-Length header exceeds limit
        req_header = MagicMock()
        req_header.META = {'CONTENT_LENGTH': '5000'}
        req_header.headers = {'Content-Length': '5000'}
        req_header.body = b'small'
        resp = enforce_body_size(req_header, max_bytes=1024)
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(
            resp.content,
            b'{"error": "Request payload too large", "code": "PAYLOAD_TOO_LARGE", "maxBytes": 1024}',
        )

        # Chunked request without Content-Length header
        req_chunked = MagicMock()
        req_chunked.META = {}
        req_chunked.headers = {}
        req_chunked.body = b'x' * 2048
        resp_chunked = enforce_body_size(req_chunked, max_bytes=1024)
        self.assertIsNotNone(resp_chunked)
        self.assertEqual(resp_chunked.status_code, 413)

        # RequestDataTooBig raised by Django body accessor
        class _TooBigRequest:
            META = {}
            headers = {}

            @property
            def body(self):
                raise RequestDataTooBig('too big')

        resp_too_big = enforce_body_size(_TooBigRequest(), max_bytes=1024)
        self.assertIsNotNone(resp_too_big)
        self.assertEqual(resp_too_big.status_code, 413)

        # Valid small Django request passes
        req_ok = self.factory.post('/api/test/', data=b'{"ok":true}', content_type='application/json')
        self.assertIsNone(enforce_body_size(req_ok, max_bytes=1024))

    def test_validate_payload_size_uses_category_limits(self):
        req_big_csp = self.factory.post(
            '/api/csp-report/',
            data=b'a' * (BODY_LIMITS['csp_report'] + 1),
            content_type='application/json',
        )
        resp = validate_payload_size(req_big_csp, category='csp_report')
        self.assertIsNotNone(resp)
        self.assertEqual(resp.status_code, 413)

        req_ok_csp = self.factory.post(
            '/api/csp-report/',
            data=b'{"csp-report":{}}',
            content_type='application/json',
        )
        self.assertIsNone(validate_payload_size(req_ok_csp, category='csp_report'))
        self.assertTrue(issubclass(PayloadTooLargeError, InputValidationError))

    def test_get_outbound_timeout_bounds(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TEST_OUTBOUND_TIMEOUT', None)
            self.assertEqual(get_outbound_timeout('TEST_OUTBOUND_TIMEOUT', 12.5), 12.5)
        with patch.dict(os.environ, {'TEST_OUTBOUND_TIMEOUT': '0.1'}):
            self.assertEqual(get_outbound_timeout('TEST_OUTBOUND_TIMEOUT', 10.0), 1.0)
        with patch.dict(os.environ, {'TEST_OUTBOUND_TIMEOUT': '120'}):
            self.assertEqual(get_outbound_timeout('TEST_OUTBOUND_TIMEOUT', 10.0), 60.0)
        with patch.dict(os.environ, {'TEST_OUTBOUND_TIMEOUT': 'nan'}):
            self.assertEqual(get_outbound_timeout('TEST_OUTBOUND_TIMEOUT', 15.0), 15.0)
        with patch.dict(os.environ, {'TEST_OUTBOUND_TIMEOUT': 'inf'}):
            self.assertEqual(get_outbound_timeout('TEST_OUTBOUND_TIMEOUT', 15.0), 15.0)

    def test_read_bounded_json_enforces_header_and_stream_caps(self):
        ok_resp = MagicMock()
        ok_resp.headers = {'Content-Length': '12'}
        ok_resp.iter_content.return_value = [b'{"ok": true}']
        self.assertEqual(read_bounded_json(ok_resp, max_bytes=100), {'ok': True})

        hdr_resp = MagicMock()
        hdr_resp.headers = {'Content-Length': '5000'}
        with self.assertRaises(ResponseTooLargeError):
            read_bounded_json(hdr_resp, max_bytes=100)
        hdr_resp.json.assert_not_called()
        hdr_resp.close.assert_called_once()

        stream_resp = MagicMock()
        stream_resp.headers = {}
        stream_resp.iter_content.return_value = [b'x' * 60, b'y' * 60]
        with self.assertRaises(ResponseTooLargeError):
            read_bounded_json(stream_resp, max_bytes=100)
        stream_resp.close.assert_called_once()


class SchemaValidationTests(SimpleTestCase):
    """Tests for strict dict schema validation."""

    def test_validate_schema_accepts_valid_and_applies_defaults(self):
        schema = {
            'repo': {'type': str, 'required': True, 'min_len': 3, 'max_len': 100},
            'pr_number': {'type': int, 'required': True, 'min_val': 1, 'max_val': 100000},
            'mode': {'type': str, 'choices': ('fast', 'deep'), 'default': 'fast'},
            'score': {'type': float, 'min_val': 0.0, 'max_val': 1.0, 'allow_none': True},
            'tag': {'type': str, 'validator': lambda v: v.strip().lower()},
        }
        parsed = validate_schema(
            {'repo': 'octo/app', 'pr_number': 42, 'score': None, 'tag': '  Prod '},
            schema,
        )
        self.assertEqual(parsed['repo'], 'octo/app')
        self.assertEqual(parsed['pr_number'], 42)
        self.assertEqual(parsed['mode'], 'fast')
        self.assertIsNone(parsed['score'])
        self.assertEqual(parsed['tag'], 'prod')

    def test_validate_schema_rejects_unknown_fields_and_invalid_values(self):
        schema = {
            'count': {'type': int, 'required': True, 'min_val': 1, 'max_val': 10},
            'name': {'type': str, 'min_len': 2, 'max_len': 5},
            'role': {'type': str, 'choices': ('user', 'admin')},
        }
        with self.assertRaises(InputValidationError):
            validate_schema({'count': 1, 'extra': True}, schema, strict=True)

        # Non-strict mode preserves unknown keys
        passthrough = validate_schema({'count': 1, 'extra': True}, schema, strict=False)
        self.assertTrue(passthrough['extra'])

        # Bool is rejected for int type
        with self.assertRaises(InputValidationError):
            validate_schema({'count': True}, schema)

        with self.assertRaises(InputValidationError):
            validate_schema({'count': 11}, schema)

        with self.assertRaises(InputValidationError):
            validate_schema({'count': 1, 'name': 'a'}, schema)

        with self.assertRaises(InputValidationError):
            validate_schema({'count': 1, 'name': 'abcdef'}, schema)

        with self.assertRaises(InputValidationError):
            validate_schema({'count': 1, 'role': 'guest'}, schema)

        with self.assertRaises(InputValidationError):
            validate_schema({}, schema, allow_empty=False)


class SingleFlightAndCacheTests(SimpleTestCase):
    """Tests for SingleFlight concurrency deduplication and fail-open Redis caching."""

    def test_build_safe_call_key_hashes_sensitive_inputs(self):
        secret = 'ghp_SUPERSECRETTOKEN1234567890'
        k1 = build_safe_call_key('ai_resp', 'user-1', secret, 'prompt body')
        k2 = build_safe_call_key('ai_resp', 'user-1', secret, 'prompt body')
        k3 = build_safe_call_key('ai_resp', 'user-2', secret, 'prompt body')

        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)
        self.assertTrue(k1.startswith('ai_resp:'))
        self.assertNotIn(secret, k1)
        self.assertNotIn('prompt body', k1)

    def test_singleflight_dedupes_five_concurrent_threads_and_caches_once(self):
        coordinator = SingleFlight()
        calls = 0
        lock = threading.Lock()
        barrier = threading.Barrier(5)

        def expensive():
            nonlocal calls
            with lock:
                calls += 1
            time.sleep(0.08)
            return {'answer': 42}

        def worker():
            barrier.wait(timeout=5)
            return deduped_cached_call(
                'test:sf:key',
                30,
                expensive,
                singleflight=coordinator,
            )

        with patch('apps.core.in_flight.cache_get_json', return_value=None) as mock_get, \
             patch('apps.core.in_flight.cache_set_json', return_value=True) as mock_set:
            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(pool.map(lambda _: worker(), range(5)))

        self.assertEqual(calls, 1)
        self.assertEqual(results, [{'answer': 42}] * 5)
        self.assertEqual(mock_get.call_count, 5)
        mock_set.assert_called_once_with('test:sf:key', {'answer': 42}, 30)

    def test_deduped_cached_call_returns_cache_hit_without_calling_fn(self):
        fn = MagicMock(return_value={'fresh': True})
        with patch('apps.core.in_flight.cache_get_json', return_value={'cached': True}), \
             patch('apps.core.in_flight.cache_set_json') as mock_set:
            result = deduped_cached_call('test:hit', 45, fn)
        self.assertEqual(result, {'cached': True})
        fn.assert_not_called()
        mock_set.assert_not_called()

    def test_exceptions_are_not_cached_and_do_not_deadlock_followers(self):
        coordinator = SingleFlight()
        calls = 0
        lock = threading.Lock()
        barrier = threading.Barrier(5)

        def flaky():
            nonlocal calls
            with lock:
                calls += 1
                attempt = calls
            time.sleep(0.05)
            if attempt == 1:
                raise RuntimeError('transient boom')
            return {'recovered': True}

        def worker():
            barrier.wait(timeout=5)
            try:
                return deduped_cached_call('test:err', 30, flaky, singleflight=coordinator)
            except RuntimeError as exc:
                return f'ERR:{exc}'

        with patch('apps.core.in_flight.cache_get_json', return_value=None), \
             patch('apps.core.in_flight.cache_set_json') as mock_set:
            with ThreadPoolExecutor(max_workers=5) as pool:
                first_wave = list(pool.map(lambda _: worker(), range(5)))
            self.assertEqual(calls, 1)
            self.assertTrue(all(r == 'ERR:transient boom' for r in first_wave))
            mock_set.assert_not_called()

            # Subsequent call must retry cleanly without poisoning or deadlock
            recovered = deduped_cached_call('test:err', 30, flaky, singleflight=coordinator)
            self.assertEqual(recovered, {'recovered': True})
            self.assertEqual(calls, 2)
            mock_set.assert_called_once_with('test:err', {'recovered': True}, 30)


@override_settings(
    NVIDIA_API_KEY='test-nvidia',
    GEMINI_API_KEY='test-gemini',
    GROQ_API_KEY='test-groq',
)
class AiClientResourceSafetyTests(SimpleTestCase):
    """Tests for AI opt-in caching/dedupe and overall fallback chain deadline."""

    def setUp(self):
        from apps.ai.ai_client import reset_all_circuits
        reset_all_circuits()

    @patch('apps.ai.ai_client._call_nvidia')
    def test_generate_cached_dedupes_concurrent_calls_and_hashes_redacted_key(self, mock_nvidia):
        from apps.ai.ai_client import generate_cached

        secret = 'ghp_1234567890abcdefghij1234567890abcd'
        calls = 0
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def slow_provider(*args, **kwargs):
            nonlocal calls
            with lock:
                calls += 1
            time.sleep(0.06)
            return 'cached response'

        mock_nvidia.side_effect = slow_provider
        captured_keys = []

        def fake_set(key, value, ttl):
            captured_keys.append((key, ttl))
            return True

        def call_once():
            barrier.wait(timeout=5)
            return generate_cached(f'review token {secret}', uid='user-1', ttl_seconds=45)

        with patch('apps.core.in_flight.cache_get_json', return_value=None), \
             patch('apps.core.in_flight.cache_set_json', side_effect=fake_set), \
             patch('apps.ai.ai_client._consume_daily_budget'), \
             patch('apps.ai.ai_client.record_ai_call'):
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: call_once(), range(4)))

        self.assertEqual(calls, 1)
        self.assertTrue(all(r['content'] == 'cached response' and r['provider'] == 'nvidia' for r in results))
        self.assertEqual(len(captured_keys), 1)
        self.assertNotIn(secret, captured_keys[0][0])
        self.assertEqual(captured_keys[0][1], 45)

    @patch('apps.ai.ai_client._call_nvidia')
    def test_generate_json_cached_skips_caching_malformed_json(self, mock_nvidia):
        from apps.ai.ai_client import generate_json_cached
        from apps.ai.guardrails import AIInvalidOutputError

        mock_nvidia.return_value = 'not valid json'
        with patch('apps.core.in_flight.cache_get_json', return_value=None), \
             patch('apps.core.in_flight.cache_set_json') as mock_set, \
             patch('apps.ai.ai_client._consume_daily_budget'), \
             patch('apps.ai.ai_client.record_ai_call'):
            with self.assertRaises(AIInvalidOutputError):
                generate_json_cached('json prompt', uid='user-1', ttl_seconds=45)
        mock_set.assert_not_called()

        mock_nvidia.return_value = '{"summary": "ok"}'
        with patch('apps.core.in_flight.cache_get_json', return_value=None), \
             patch('apps.core.in_flight.cache_set_json', return_value=True) as mock_set, \
             patch('apps.ai.ai_client._consume_daily_budget'), \
             patch('apps.ai.ai_client.record_ai_call'):
            res = generate_json_cached('json prompt', uid='user-1', ttl_seconds=45)
        self.assertEqual(res, {'data': {'summary': 'ok'}, 'provider': 'nvidia'})
        mock_set.assert_called_once()

    @patch('apps.ai.ai_client._call_groq')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_chain_deadline_aborts_fallback_before_next_provider(self, mock_nvidia, mock_gemini, mock_groq):
        from apps.ai.ai_client import generate

        now_holder = {'t': 100.0}

        def advance_time(*args, **kwargs):
            now_holder['t'] += 5.0
            raise RuntimeError('nvidia slow failure')

        mock_nvidia.side_effect = advance_time
        with patch.dict(os.environ, {'AI_CHAIN_TIMEOUT': '2.0'}), \
             patch('apps.ai.ai_client.time.monotonic', side_effect=lambda: now_holder['t']), \
             patch('apps.ai.ai_client._consume_daily_budget'), \
             patch('apps.ai.ai_client.record_ai_call'):
            with self.assertRaises(RuntimeError) as ctx:
                generate('test deadline')

        self.assertIn('chain deadline exceeded', str(ctx.exception))
        mock_nvidia.assert_called_once()
        mock_gemini.assert_not_called()
        mock_groq.assert_not_called()


class GithubClientResourceSafetyTests(SimpleTestCase):
    """Tests for bounded GitHub outbound timeouts and response size caps."""

    def test_github_request_timeout_clamped_and_applied(self):
        from apps.github_integration import github_client

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {'Content-Length': '12'}
        mock_resp.iter_content.return_value = [b'{"id": 1234}']
        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp
        mock_session.request.return_value = mock_resp

        with patch.dict(os.environ, {'GITHUB_REQUEST_TIMEOUT': '999'}), \
             patch('apps.github_integration.github_client.get_session', return_value=mock_session), \
             patch('apps.github_integration.github_client.cache_get_json', return_value=None), \
             patch('apps.github_integration.github_client.cache_set_json'):
            github_client.get_repo('tok', 'octo', 'app')
            self.assertEqual(mock_session.get.call_args.kwargs['timeout'], 60.0)

            github_client.add_issue_labels('tok', 'octo', 'app', 1, ['bug'])
            self.assertEqual(mock_session.request.call_args.kwargs['timeout'], 60.0)

        with patch.dict(os.environ, {'GITHUB_REQUEST_TIMEOUT': '0.2'}), \
             patch('apps.github_integration.github_client.get_session', return_value=mock_session):
            github_client.list_user_repos_page('tok')
            self.assertEqual(mock_session.get.call_args.kwargs['timeout'], 1.0)

    def test_cached_get_rejects_oversized_response(self):
        from apps.github_integration import github_client
        from apps.github_integration.github_client import GitHubAPIError

        oversized_resp = MagicMock()
        oversized_resp.status_code = 200
        oversized_resp.headers = {'Content-Length': '50000'}
        mock_session = MagicMock()
        mock_session.get.return_value = oversized_resp

        with patch.dict(os.environ, {'GITHUB_MAX_RESPONSE_BYTES': '2048'}), \
             patch('apps.github_integration.github_client.get_session', return_value=mock_session), \
             patch('apps.github_integration.github_client.cache_get_json', return_value=None), \
             patch('apps.github_integration.github_client.cache_set_json') as mock_set:
            with self.assertRaises(GitHubAPIError) as ctx:
                github_client.get_repo('tok', 'octo', 'big-repo')

        self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(ctx.exception.code, 'GITHUB_RESPONSE_TOO_LARGE')
        oversized_resp.json.assert_not_called()
        mock_set.assert_not_called()
