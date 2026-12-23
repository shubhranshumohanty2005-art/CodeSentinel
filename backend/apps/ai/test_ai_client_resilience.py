# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Comprehensive resilience tests for AI client error classification, retries, timeouts, logging, and quota refunds."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from apps.ai import ai_client, provider_quota
from apps.ai.guardrails import MAX_PROMPT_CHARS


class _FakeRateLimitError(Exception):
    def __init__(self, message='Too many requests', status_code=429, headers=None):
        super().__init__(message)
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code, headers=headers or {})


class _FakeResourceExhausted(Exception):
    pass


class _FakeInternalServerError(Exception):
    status_code = 500


class _FakeServiceUnavailableError(Exception):
    status_code = 503


class _FakeAuthenticationError(Exception):
    status_code = 401


class _FakePermissionDeniedError(Exception):
    status_code = 403


class _FakeAPIStatusError(Exception):
    def __init__(self, message, status_code=None, code=None, headers=None):
        super().__init__(message)
        self.status_code = status_code
        if code is not None:
            self.code = code
        self.response = SimpleNamespace(status_code=status_code, headers=headers or {})


class _FakeRedis:
    """Minimal in-memory Redis mock supporting atomic incr/incrby/decrby/setex/expire."""

    def __init__(self):
        self.store = {}
        self.ttls = {}

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = str(value)
        self.ttls[key] = int(ttl)
        return True

    def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0

    def incr(self, key):
        val = int(self.store.get(key, 0)) + 1
        self.store[key] = str(val)
        return val

    def incrby(self, key, amount):
        val = int(self.store.get(key, 0)) + int(amount)
        self.store[key] = str(val)
        return val

    def decrby(self, key, amount):
        val = int(self.store.get(key, 0)) - int(amount)
        self.store[key] = str(val)
        return val

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return False
        self.store[key] = str(value)
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    def ttl(self, key):
        return self.ttls.get(key, -1)

    def expire(self, key, ttl):
        self.ttls[key] = int(ttl)
        return True

    def pipeline(self, transaction=True):
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, redis_mock):
        self._redis = redis_mock
        self._ops = []

    def incr(self, key):
        self._ops.append(('incr', key))
        return self

    def expire(self, key, ttl):
        self._ops.append(('expire', key, int(ttl)))
        return self

    def execute(self):
        results = []
        for op in self._ops:
            if op[0] == 'incr':
                results.append(self._redis.incr(op[1]))
            elif op[0] == 'expire':
                results.append(self._redis.expire(op[1], op[2]))
        self._ops.clear()
        return results


@override_settings(
    NVIDIA_API_KEY='test-nvidia-key',
    GEMINI_API_KEY='test-gemini-key',
    GROQ_API_KEY='test-groq-key',
)
class AiClientResilienceTests(TestCase):
    """Verify timeout units, strict classification, retries, backoff, logging, and quota refund."""

    def setUp(self):
        ai_client.reset_all_circuits()
        ai_client._local_daily_budget.clear()
        ai_client._sdk_clients.clear()
        provider_quota.reset_local_provider_quota()

    def tearDown(self):
        ai_client.reset_all_circuits()
        ai_client._local_daily_budget.clear()
        ai_client._sdk_clients.clear()
        provider_quota.reset_local_provider_quota()

    def test_gemini_client_receives_timeout_in_milliseconds(self):
        fake_client_cls = MagicMock(return_value=MagicMock())
        fake_genai = SimpleNamespace(Client=fake_client_cls)
        fake_google = SimpleNamespace(genai=fake_genai)

        with patch.object(ai_client, 'PROVIDER_TIMEOUT', 10.0), \
             patch.dict(sys.modules, {'google': fake_google, 'google.genai': fake_genai}):
            ai_client._get_gemini_client('gem-key-ms-10')

        fake_client_cls.assert_called_once_with(
            api_key='gem-key-ms-10',
            http_options={'timeout': 10000},
        )

        # Very small timeout is floored at 1000 ms
        fake_client_cls.reset_mock()
        with patch.object(ai_client, 'PROVIDER_TIMEOUT', 0.25), \
             patch.dict(sys.modules, {'google': fake_google, 'google.genai': fake_genai}):
            ai_client._get_gemini_client('gem-key-ms-min')

        fake_client_cls.assert_called_once_with(
            api_key='gem-key-ms-min',
            http_options={'timeout': 1000},
        )

    def test_classify_provider_error_strict_no_false_rate_limit(self):
        cases = [
            (ValueError('NVIDIA_API_KEY not configured'), 'config_error', False, False),
            (RuntimeError('Gemini returned empty content'), 'empty_response', False, False),
            (
                _FakeAPIStatusError('Model gemini-1.5-flash is deprecated in generate_content', status_code=404),
                'model_error',
                False,
                True,
            ),
            (
                RuntimeError('separate argument error in generate_content'),
                'unknown',
                False,
                False,
            ),
            (
                _FakeAPIStatusError('model retired and does not exist', status_code=400),
                'model_error',
                False,
                True,
            ),
            (
                _FakeAPIStatusError('bad payload schema', status_code=400),
                'bad_request',
                False,
                False,
            ),
            (
                _FakeAPIStatusError('payload too large', status_code=413),
                'bad_request',
                False,
                False,
            ),
            (
                _FakeAPIStatusError('unprocessable entity', status_code=422),
                'bad_request',
                False,
                False,
            ),
            (_FakeRateLimitError('Rate limit exceeded', status_code=429), 'rate_limit', True, True),
            (_FakeResourceExhausted('quota exceeded'), 'rate_limit', True, True),
            (RuntimeError('HTTP 429 too many requests'), 'rate_limit', True, True),
            (RuntimeError('resource exhausted by upstream'), 'rate_limit', True, True),
            (RuntimeError('request was rate-limited'), 'rate_limit', True, True),
            (TimeoutError('socket timed out'), 'timeout', False, True),
            (RuntimeError('deadline exceeded waiting for response'), 'timeout', False, True),
            (_FakeInternalServerError('boom'), 'server_error', True, True),
            (_FakeServiceUnavailableError('down'), 'server_error', True, True),
            (_FakeAPIStatusError('gateway timeout', status_code=504), 'server_error', True, True),
            (_FakeAPIStatusError('bad gateway', status_code=502), 'server_error', True, True),
            (_FakeAuthenticationError('invalid key'), 'auth_error', False, True),
            (_FakePermissionDeniedError('forbidden'), 'auth_error', False, True),
        ]

        for exc, exp_cat, exp_retry, exp_trip in cases:
            info = ai_client._classify_provider_error(exc)
            self.assertEqual(info['category'], exp_cat, f'Unexpected category for {exc!r}: {info}')
            self.assertEqual(info['retryable'], exp_retry, f'Unexpected retryable for {exc!r}: {info}')
            self.assertEqual(info['trip_circuit'], exp_trip, f'Unexpected trip_circuit for {exc!r}: {info}')
            self.assertLessEqual(len(info['summary']), 240)

        # Ensure secrets are redacted from summary
        secret = 'nvapi-' + 'test-nvidia-' + '1234567890abcdef'
        leaky = RuntimeError(f'failed with key {secret} ' + ('x' * 400))
        info = ai_client._classify_provider_error(leaky)
        self.assertNotIn(secret, info['summary'])
        self.assertLessEqual(len(info['summary']), 240)

    @patch('apps.ai.ai_client.time.sleep')
    @patch('apps.ai.ai_client._call_gemini', return_value='gemini-ok')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_first_provider_429_retries_then_falls_through_to_gemini(self, mock_nvidia, mock_gemini, mock_sleep):
        mock_nvidia.side_effect = _FakeRateLimitError('Rate limited', status_code=429)

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '1', 'AI_CHAIN_TIMEOUT': '25'}), \
             patch('apps.ai.ai_client.record_ai_call') as mock_record:
            result = ai_client.generate('hello world')

        self.assertEqual(result['provider'], 'gemini')
        self.assertEqual(result['content'], 'gemini-ok')
        self.assertEqual(result['attempts'], 3)
        self.assertIn('model', result)
        self.assertEqual(mock_nvidia.call_count, 2)
        mock_gemini.assert_called_once()
        mock_sleep.assert_called_once()
        mock_record.assert_called_once()
        self.assertTrue(ai_client._is_circuit_open('nvidia'))

    @patch('apps.ai.ai_client.time.sleep')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_first_provider_429_succeeds_on_retry_without_opening_circuit(self, mock_nvidia, mock_sleep):
        mock_nvidia.side_effect = [
            _FakeRateLimitError('Temporary 429', status_code=429),
            'nvidia-recovered',
        ]

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '1', 'AI_CHAIN_TIMEOUT': '25'}), \
             patch('apps.ai.ai_client.record_ai_call') as mock_record:
            result = ai_client.generate('retry me')

        self.assertEqual(result['provider'], 'nvidia')
        self.assertEqual(result['content'], 'nvidia-recovered')
        self.assertEqual(result['attempts'], 2)
        self.assertEqual(mock_nvidia.call_count, 2)
        mock_sleep.assert_called_once()
        mock_record.assert_called_once()
        self.assertFalse(ai_client._is_circuit_open('nvidia'))

    @patch('apps.ai.ai_client.time.sleep')
    @patch('apps.ai.ai_client._call_groq', return_value='groq-ok')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_deprecated_model_error_not_treated_as_rate_limit(self, mock_nvidia, mock_gemini, mock_groq, mock_sleep):
        mock_nvidia.side_effect = _FakeAPIStatusError(
            'Model deprecated in generate_content endpoint', status_code=404
        )
        mock_gemini.side_effect = _FakeAPIStatusError(
            'generate_content: model does not exist', status_code=404
        )

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '1'}):
            result = ai_client.generate('test fallback')

        self.assertEqual(result['provider'], 'groq')
        self.assertEqual(result['content'], 'groq-ok')
        self.assertEqual(mock_nvidia.call_count, 1)
        self.assertEqual(mock_gemini.call_count, 1)
        mock_sleep.assert_not_called()

    @patch('apps.ai.ai_client.time.sleep')
    @patch('apps.ai.ai_client._call_groq')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_all_providers_genuine_429_raises_rate_limit_error(self, mock_nv, mock_gem, mock_groq, mock_sleep):
        mock_nv.side_effect = _FakeRateLimitError('Too many requests', status_code=429, headers={'Retry-After': '180'})
        mock_gem.side_effect = _FakeRateLimitError('Too many requests', status_code=429)
        mock_groq.side_effect = _FakeRateLimitError('Too many requests', status_code=429)

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '0'}), \
             patch('apps.ai.ai_client.record_ai_call') as mock_record:
            with self.assertRaises(ai_client.AIRateLimitError) as ctx:
                ai_client.generate('busy')

        self.assertIn('High demand right now', str(ctx.exception))
        self.assertIn('3 minutes', str(ctx.exception))
        self.assertEqual(ctx.exception.retry_after, 180)
        mock_record.assert_not_called()
        mock_sleep.assert_not_called()

    @patch('apps.ai.ai_client.time.sleep')
    @patch('apps.ai.ai_client._call_groq')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_mixed_errors_raise_all_providers_failed_not_high_demand(self, mock_nv, mock_gem, mock_groq, mock_sleep):
        mock_nv.side_effect = _FakeRateLimitError('Rate limited', status_code=429)
        mock_gem.side_effect = TimeoutError('timed out')
        mock_groq.side_effect = _FakeAPIStatusError('Model deprecated', status_code=404)

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '0'}), \
             patch('apps.ai.ai_client.record_ai_call') as mock_record:
            with self.assertRaises(ai_client.AIAllProvidersFailedError) as ctx:
                ai_client.generate('mixed')

        self.assertNotIsInstance(ctx.exception, ai_client.AIRateLimitError)
        self.assertNotIn('High demand', str(ctx.exception))
        self.assertEqual(ctx.exception.code, 'AI_ALL_PROVIDERS_FAILED')
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(len(ctx.exception.attempts), 3)
        mock_record.assert_not_called()
        mock_sleep.assert_not_called()

    @patch('apps.ai.ai_client.time.sleep')
    @patch('apps.ai.ai_client._call_groq')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_all_timeouts_and_all_model_errors_set_codes(self, mock_nv, mock_gem, mock_groq, mock_sleep):
        mock_nv.side_effect = TimeoutError('timed out')
        mock_gem.side_effect = TimeoutError('timed out')
        mock_groq.side_effect = TimeoutError('timed out')

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '0'}):
            with self.assertRaises(ai_client.AIAllProvidersFailedError) as ctx_t:
                ai_client.generate('timeout')
        self.assertEqual(ctx_t.exception.code, 'AI_TIMEOUT')
        self.assertEqual(ctx_t.exception.status_code, 504)

        ai_client.reset_all_circuits()
        mock_nv.side_effect = _FakeAPIStatusError('deprecated', status_code=404)
        mock_gem.side_effect = _FakeAPIStatusError('retired', status_code=404)
        mock_groq.side_effect = _FakeAPIStatusError('model not found', status_code=404)

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '0'}):
            with self.assertRaises(ai_client.AIAllProvidersFailedError) as ctx_m:
                ai_client.generate('model err')
        self.assertEqual(ctx_m.exception.code, 'AI_MODEL_ERROR')
        self.assertEqual(ctx_m.exception.status_code, 503)
        mock_sleep.assert_not_called()

    @patch('apps.ai.ai_client.time.sleep')
    @patch('apps.ai.ai_client._call_groq')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_shrunk_circuit_breaker_subset_does_not_claim_high_demand(self, mock_nv, mock_gem, mock_groq, mock_sleep):
        ai_client._open_circuit('nvidia', seconds=60)
        mock_gem.side_effect = _FakeRateLimitError('Too many requests', status_code=429)
        mock_groq.side_effect = _FakeRateLimitError('Too many requests', status_code=429)

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '0'}):
            with self.assertRaises(ai_client.AIAllProvidersFailedError) as ctx:
                ai_client.generate('circuit shrunk')

        self.assertNotIsInstance(ctx.exception, ai_client.AIRateLimitError)
        self.assertNotIn('High demand', str(ctx.exception))
        mock_nv.assert_not_called()
        mock_sleep.assert_not_called()

    @patch('apps.ai.ai_client.time.sleep')
    @patch('apps.ai.ai_client._call_groq')
    @patch('apps.ai.ai_client._call_gemini')
    @patch('apps.ai.ai_client._call_nvidia')
    def test_retry_after_respected_and_clamped_against_chain_deadline(self, mock_nv, mock_gem, mock_groq, mock_sleep):
        # Retry-After: 2 fits inside AI_CHAIN_TIMEOUT=10 -> sleeps exactly 2.0s and retries
        mock_nv.side_effect = [
            _FakeRateLimitError('Rate limited', status_code=429, headers={'Retry-After': '2'}),
            'ok-after-wait',
        ]
        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '1', 'AI_CHAIN_TIMEOUT': '10'}):
            res = ai_client.generate('wait briefly')
        self.assertEqual(res['content'], 'ok-after-wait')
        mock_sleep.assert_called_once_with(2.0)

        # Retry-After: 60 exceeds remaining AI_CHAIN_TIMEOUT=3 -> skips sleep and falls through immediately
        mock_sleep.reset_mock()
        mock_nv.reset_mock()
        mock_nv.side_effect = _FakeRateLimitError('Rate limited', status_code=429, headers={'Retry-After': '60'})
        mock_gem.return_value = 'gem-fast-fallback'
        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '1', 'AI_CHAIN_TIMEOUT': '3'}):
            res2 = ai_client.generate('no long sleep')
        self.assertEqual(res2['provider'], 'gemini')
        mock_nv.assert_called_once()
        mock_sleep.assert_not_called()

        # HTTP-date Retry-After is also parsed
        future_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=5), usegmt=True)
        parsed = ai_client._extract_retry_after(
            _FakeRateLimitError('Rate limited', status_code=429, headers={'Retry-After': future_date})
        )
        self.assertIsNotNone(parsed)
        self.assertGreaterEqual(parsed, 1)
        self.assertLessEqual(parsed, 10)
        mock_groq.assert_not_called()

    @patch('apps.ai.ai_client._call_nvidia', return_value='ok')
    def test_oversized_input_capped_and_secrets_redacted(self, mock_nvidia):
        secret_nv = 'nvapi-' + 'abcdef1234567890' + 'TESTKEY'
        secret_gh = 'ghp_' + '1234567890abcdefghij' + '1234567890abcd'
        prompt = f'nv={secret_nv} gh={secret_gh} ' + ('z' * (MAX_PROMPT_CHARS + 500))

        ai_client.generate(prompt)
        sent_prompt = mock_nvidia.call_args.args[0]
        self.assertNotIn(secret_nv, sent_prompt)
        self.assertNotIn(secret_gh, sent_prompt)
        self.assertIn('[truncated', sent_prompt)
        self.assertLessEqual(len(sent_prompt), MAX_PROMPT_CHARS + 80)

    def test_quota_reserve_and_refund_on_failure_and_clamp_at_zero(self):
        fake_redis = _FakeRedis()
        with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
             patch.dict(os.environ, {'AI_DAILY_GLOBAL_BUDGET': '1', 'AI_MAX_RETRIES_PER_PROVIDER': '0'}), \
             patch('apps.ai.ai_client._call_nvidia', side_effect=RuntimeError('boom')), \
             patch('apps.ai.ai_client._call_gemini', side_effect=RuntimeError('boom')), \
             patch('apps.ai.ai_client._call_groq', side_effect=RuntimeError('boom')), \
             patch('apps.ai.ai_client.record_ai_call') as mock_record:
            with self.assertRaises(ai_client.AIAllProvidersFailedError):
                ai_client.generate('fail me')

        # Daily global budget was refunded back to 0 and record_ai_call was never called
        day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        daily_key = f'ai_usage:daily:{day}'
        self.assertEqual(int(fake_redis.store.get(daily_key, 0)), 0)
        mock_record.assert_not_called()

        # Over-budget reserve rolls back its own increment
        with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch.dict(os.environ, {'AI_DAILY_GLOBAL_BUDGET': '1'}):
            rk = ai_client.reserve_daily_budget(1)
            self.assertTrue(rk.startswith(f'{daily_key}|'))
            self.assertEqual(int(fake_redis.store[daily_key]), 1)
            with self.assertRaises(ai_client.AIRateLimitError):
                ai_client.reserve_daily_budget(1)
            self.assertEqual(int(fake_redis.store[daily_key]), 1)
            self.assertTrue(ai_client.refund_daily_budget(rk, 5))
            self.assertFalse(ai_client.refund_daily_budget(rk, 1))
            self.assertEqual(int(fake_redis.store[daily_key]), 0)

        # charge_quota=False skips budget reservation and record_ai_call
        with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch.dict(os.environ, {'AI_DAILY_GLOBAL_BUDGET': '1'}), \
             patch('apps.ai.ai_client._call_nvidia', return_value='free-call'), \
             patch('apps.ai.ai_client.record_ai_call') as mock_record:
            res = ai_client.generate('no charge', charge_quota=False)
        self.assertEqual(res['content'], 'free-call')
        self.assertEqual(int(fake_redis.store.get(daily_key, 0)), 0)
        mock_record.assert_not_called()

        # refund_provider_usage clamps at 0 in both Redis and local fallback
        with patch('apps.ai.provider_quota.get_redis', return_value=fake_redis):
            self.assertEqual(provider_quota.record_provider_usage('nvidia'), 1)
            self.assertEqual(provider_quota.refund_provider_usage('nvidia', 5), 0)
            self.assertEqual(provider_quota.check_provider_available('nvidia')[1], 0)

        with patch('apps.ai.provider_quota.get_redis', return_value=None):
            provider_quota.reset_local_provider_quota()
            self.assertEqual(provider_quota.record_provider_usage('gemini'), 1)
            self.assertEqual(provider_quota.refund_provider_usage('gemini', 10), 0)

        # Redis failure during refund fails open
        broken_redis = MagicMock()
        broken_redis.decrby.side_effect = ConnectionError('redis down')
        with patch('apps.ai.ai_client.get_redis', return_value=broken_redis), \
             patch('apps.ai.provider_quota.get_redis', return_value=broken_redis):
            ai_client.refund_daily_budget(daily_key, 1)
            self.assertEqual(provider_quota.refund_provider_usage('nvidia', 1), 0)

    def test_per_attempt_structured_logs_never_leak_secrets_or_source(self):
        secret_key = 'nvapi-' + 'test-nvidia-' + '1234567890abcdef'
        source_snippet = 'def super_secret_algorithm(): return 42'
        err = _FakeRateLimitError(
            f'Upstream rejected key {secret_key}', status_code=429, headers={'Retry-After': '3'}
        )

        with patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '0'}), \
             patch('apps.ai.ai_client._call_nvidia', side_effect=err), \
             patch('apps.ai.ai_client._call_gemini', return_value='ok-from-gem'), \
             self.assertLogs('apps.ai.ai_client', level='INFO') as cm:
            ai_client.generate(source_snippet)

        attempt_records = [r for r in cm.records if getattr(r, 'event', None) == 'ai_provider_attempt']
        self.assertEqual(len(attempt_records), 2)

        nv_rec, gem_rec = attempt_records
        for field in (
            'provider', 'model', 'status_code', 'error_category', 'error_body',
            'latency_ms', 'estimated_prompt_tokens', 'attempt', 'retry_after',
        ):
            self.assertTrue(hasattr(nv_rec, field), f'Missing log extra field: {field}')
            self.assertTrue(hasattr(gem_rec, field), f'Missing log extra field: {field}')

        self.assertEqual(nv_rec.provider, 'nvidia')
        self.assertEqual(nv_rec.status_code, 429)
        self.assertEqual(nv_rec.error_category, 'rate_limit')
        self.assertEqual(nv_rec.retry_after, 3)
        self.assertEqual(nv_rec.attempt, 1)
        self.assertGreater(nv_rec.estimated_prompt_tokens, 0)
        self.assertGreaterEqual(nv_rec.latency_ms, 0)
        self.assertNotIn(secret_key, nv_rec.error_body)

        self.assertEqual(gem_rec.provider, 'gemini')
        self.assertEqual(gem_rec.status_code, 200)
        self.assertIsNone(gem_rec.error_category)
        self.assertEqual(gem_rec.error_body, '')

        all_log_text = ' '.join(
            f'{r.getMessage()} {getattr(r, "error_body", "")}' for r in cm.records
        )
        self.assertNotIn(secret_key, all_log_text)
        self.assertNotIn(source_snippet, all_log_text)

    def test_circuit_open_skip_logs_reason_and_all_open_probes(self):
        fake_redis = _FakeRedis()
        ai_client.reset_all_circuits()
        ai_client.reset_local_attempt_counters()
        with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
             patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '0'}), \
             patch('apps.ai.ai_client._call_nvidia', side_effect=_FakeRateLimitError('429')), \
             patch('apps.ai.ai_client._call_gemini', return_value='ok-gem'):
            res1 = ai_client.generate('first call')
            self.assertEqual(res1['provider'], 'gemini')

        # Second call skips NVIDIA due to open circuit breaker and logs the exact reason
        with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
             patch('apps.ai.ai_client._call_nvidia') as mock_nv, \
             patch('apps.ai.ai_client._call_gemini', return_value='ok-gem-2'), \
             self.assertLogs('apps.ai.ai_client', level='WARNING') as cm:
            res2 = ai_client.generate('second call')

        self.assertEqual(res2['provider'], 'gemini')
        mock_nv.assert_not_called()
        skip_records = [r for r in cm.records if getattr(r, 'event', None) == 'ai_provider_skipped']
        self.assertEqual(len(skip_records), 1)
        self.assertEqual(skip_records[0].provider, 'nvidia')
        self.assertEqual(skip_records[0].reason, 'circuit_open')
        self.assertEqual(skip_records[0].circuit_category, 'rate_limit')
        self.assertEqual(skip_records[0].status_code, 429)
        self.assertGreater(skip_records[0].remaining_seconds, 0)

        # When ALL circuits are open, logs probe event and attempts recovery
        ai_client._open_circuit('gemini', category='timeout')
        ai_client._open_circuit('groq', category='server_error', status_code=503)
        with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
             patch('apps.ai.ai_client._call_nvidia', return_value='recovered'), \
             self.assertLogs('apps.ai.ai_client', level='WARNING') as cm_probe:
            res3 = ai_client.generate('probe call')
        self.assertEqual(res3['provider'], 'nvidia')
        probe_records = [r for r in cm_probe.records if getattr(r, 'event', None) == 'ai_provider_circuit_probe']
        self.assertEqual(len(probe_records), 1)

    def test_separate_provider_attempt_limits_include_failures_and_retries(self):
        fake_redis = _FakeRedis()
        ai_client.reset_all_circuits()
        ai_client.reset_local_attempt_counters()

        # Per-user daily attempt cap is never refunded on failure (blocks retry storms)
        with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
             patch.dict(
                 os.environ,
                 {
                     'AI_DAILY_GLOBAL_BUDGET': '100',
                     'AI_MAX_PROVIDER_ATTEMPTS_PER_USER_DAILY': '2',
                     'AI_MAX_PROVIDER_ATTEMPTS_GLOBAL_DAILY': '100',
                     'AI_MAX_RETRIES_PER_PROVIDER': '0',
                 },
             ), \
             patch('apps.ai.ai_client._call_nvidia', side_effect=RuntimeError('fail1')), \
             patch('apps.ai.ai_client._call_gemini', side_effect=RuntimeError('fail2')), \
             patch('apps.ai.ai_client._call_groq', side_effect=RuntimeError('fail3')):
            with self.assertRaises(ai_client.AIRateLimitError) as ctx:
                ai_client.generate('attempt test', uid='retry-user', charge_quota=False)
            self.assertEqual(ctx.exception.code, 'AI_ATTEMPT_LIMIT_EXCEEDED')

        # Per-call attempt cap stops excessive attempts inside a single call
        ai_client.reset_all_circuits()
        ai_client.reset_local_attempt_counters()
        fake_redis_2 = _FakeRedis()
        with patch('apps.ai.ai_client.get_redis', return_value=fake_redis_2), \
             patch('apps.ai.provider_quota.get_redis', return_value=fake_redis_2), \
             patch.dict(
                 os.environ,
                 {
                     'AI_MAX_ATTEMPTS_PER_CALL': '2',
                     'AI_MAX_RETRIES_PER_PROVIDER': '2',
                     'AI_MAX_PROVIDER_ATTEMPTS_PER_USER_DAILY': '100',
                 },
             ), \
             patch('apps.ai.ai_client._call_nvidia', side_effect=_FakeRateLimitError('429')) as mock_nv, \
             patch('apps.ai.ai_client._call_gemini') as mock_gem, \
             patch('apps.ai.ai_client.time.sleep'):
            with self.assertRaises(ai_client.AIAllProvidersFailedError) as ctx2:
                ai_client.generate('per call cap', uid='u-call')
        self.assertEqual(mock_nv.call_count, 2)
        mock_gem.assert_not_called()
        self.assertIn('AI max attempts per call exceeded (2)', str(ctx2.exception))

    def test_parallel_quota_reservation_no_overspend_no_double_refund_and_redis_outage_capped(self):
        ai_client.reset_local_attempt_counters()
        ai_client._local_daily_budget.clear()

        # Thread-safe Redis fake matching atomic INCR/DECRBY/SET NX
        class _AtomicFakeRedis(_FakeRedis):
            def __init__(self):
                super().__init__()
                self._lock = threading.Lock()

            def incr(self, key):
                with self._lock:
                    return super().incr(key)

            def incrby(self, key, amount):
                with self._lock:
                    return super().incrby(key, amount)

            def decrby(self, key, amount):
                with self._lock:
                    return super().decrby(key, amount)

            def set(self, key, value, nx=False, ex=None):
                with self._lock:
                    return super().set(key, value, nx=nx, ex=ex)

        atomic_redis = _AtomicFakeRedis()
        winners = []
        denied = []

        def try_reserve(_):
            try:
                winners.append(ai_client.reserve_daily_budget(1))
            except ai_client.AIRateLimitError:
                denied.append(1)

        with patch('apps.ai.ai_client.get_redis', return_value=atomic_redis), \
             patch.dict(os.environ, {'AI_DAILY_GLOBAL_BUDGET': '3'}):
            with ThreadPoolExecutor(max_workers=10) as pool:
                list(pool.map(try_reserve, range(10)))

        # Exactly 3 succeeded, 7 denied, counter never overspent
        self.assertEqual(len(winners), 3)
        self.assertEqual(len(denied), 7)
        day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        daily_key = f'ai_usage:daily:{day}'
        self.assertEqual(int(atomic_redis.store[daily_key]), 3)

        # Double refund on same reservation token only refunds once (3 -> 2, NOT 1)
        with patch('apps.ai.ai_client.get_redis', return_value=atomic_redis):
            self.assertTrue(ai_client.refund_daily_budget(winners[0], 1))
            self.assertFalse(ai_client.refund_daily_budget(winners[0], 1))
            self.assertEqual(int(atomic_redis.store[daily_key]), 2)

        # Redis failure during reserve does NOT allow unlimited use — enforces bounded local cap
        ai_client._local_daily_budget.clear()
        broken_redis = MagicMock()
        broken_redis.incr.side_effect = ConnectionError('redis down')
        broken_redis.incrby.side_effect = ConnectionError('redis down')
        with patch('apps.ai.ai_client.get_redis', return_value=broken_redis), \
             patch.dict(os.environ, {'AI_DAILY_GLOBAL_BUDGET': '4', 'GUNICORN_WORKERS': '2'}):
            rk1 = ai_client.reserve_daily_budget(1)
            rk2 = ai_client.reserve_daily_budget(1)
            self.assertIn('|local|', rk1)
            self.assertIn('|local|', rk2)
            with self.assertRaises(ai_client.AIRateLimitError):
                ai_client.reserve_daily_budget(1)
            self.assertTrue(ai_client.refund_daily_budget(rk1, 1))
            self.assertFalse(ai_client.refund_daily_budget(rk1, 1))
            self.assertEqual(ai_client._local_daily_budget[daily_key], 1)
