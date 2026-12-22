# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit tests for per-provider daily AI quota tracking, fallback skipping, and /api/status."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from django.test import Client, TestCase, override_settings

from apps.ai import ai_client
from apps.ai import provider_quota
from apps.core import usage


class _FakePipeline:
    """Minimal Redis MULTI/EXEC pipeline supporting incr and expire."""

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
        self._redis.pipeline_executions += 1
        results = []
        for op in self._ops:
            if op[0] == 'incr':
                key = op[1]
                val = int(self._redis.store.get(key, 0)) + 1
                self._redis.store[key] = str(val)
                results.append(val)
            elif op[0] == 'expire':
                _, key, ttl = op
                self._redis.ttls[key] = ttl
                results.append(True)
        self._ops.clear()
        return results


class _FakeRedis:
    """Minimal in-memory Redis mock with atomic pipeline support."""

    def __init__(self):
        self.store = {}
        self.ttls = {}
        self.pipeline_executions = 0
        self.get_calls = 0
        self.quota_get_calls = 0

    def get(self, key):
        self.get_calls += 1
        if str(key).startswith('ai:prov_quota:'):
            self.quota_get_calls += 1
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = value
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

    def expire(self, key, ttl):
        self.ttls[key] = int(ttl)
        return True

    def pipeline(self, transaction=True):
        return _FakePipeline(self)


@override_settings(
    NVIDIA_API_KEY='nvapi-super-secret-test-key',
    GEMINI_API_KEY='AIzaSuperSecretTestKeyValue123456789',
    GROQ_API_KEY='gsk_supersecrettestkeyvalue1234567890',
    AI_CAP_NVIDIA_DAILY=2,
    AI_CAP_GEMINI_DAILY=2,
    AI_CAP_GROQ_DAILY=1,
    AI_QUOTA_WARNING_RATIO=0.8,
)
class ProviderQuotaTests(TestCase):
    """Verify per-provider caps, warnings, all-capped 503 error, reset, fail-open, and /api/status."""

    def setUp(self):
        provider_quota.reset_local_provider_quota()
        ai_client.reset_all_circuits()
        ai_client._local_daily_budget.clear()
        usage.reset_local_usage()

    def tearDown(self):
        provider_quota.reset_local_provider_quota()
        ai_client.reset_all_circuits()
        ai_client._local_daily_budget.clear()
        usage.reset_local_usage()

    def test_per_provider_cap_skips_to_next_provider_in_fixed_order(self):
        fake_redis = _FakeRedis()
        with patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
             patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch('apps.core.usage.get_redis', return_value=fake_redis), \
             patch('apps.ai.ai_client._call_nvidia', return_value='from-nvidia') as mock_nv, \
             patch('apps.ai.ai_client._call_gemini', return_value='from-gemini') as mock_gem, \
             patch('apps.ai.ai_client._call_groq', return_value='from-groq') as mock_groq:
            r1 = ai_client.generate('p1')
            r2 = ai_client.generate('p2')
            r3 = ai_client.generate('p3')
            r4 = ai_client.generate('p4')
            r5 = ai_client.generate('p5')

        self.assertEqual([r1['provider'], r2['provider'], r3['provider'], r4['provider'], r5['provider']], [
            'nvidia', 'nvidia', 'gemini', 'gemini', 'groq',
        ])
        self.assertEqual(mock_nv.call_count, 2)
        self.assertEqual(mock_gem.call_count, 2)
        self.assertEqual(mock_groq.call_count, 1)
        self.assertEqual(fake_redis.pipeline_executions, 5)

    def test_all_providers_capped_raises_error_with_utc_midnight_retry_after(self):
        from apps.ai.provider_quota import AllProvidersCappedError as ExportedError

        self.assertIs(ExportedError, ai_client.AllProvidersCappedError)
        self.assertTrue(issubclass(ExportedError, ai_client.AIRateLimitError))

        fake_redis = _FakeRedis()
        fixed_now = datetime(2026, 6, 15, 22, 0, 0, tzinfo=timezone.utc)
        expected_retry_after = 2 * 3600  # 2h until UTC midnight

        with patch('apps.ai.provider_quota._utc_now', return_value=fixed_now), \
             patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
             patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch('apps.core.usage.get_redis', return_value=fake_redis), \
             patch('apps.ai.ai_client._call_nvidia', return_value='nv'), \
             patch('apps.ai.ai_client._call_gemini', return_value='gem'), \
             patch('apps.ai.ai_client._call_groq', return_value='groq'):
            # Exhaust nvidia (2), gemini (2), groq (1)
            for idx in range(5):
                ai_client.generate(f'prompt-{idx}')

            with self.assertRaises(ai_client.AllProvidersCappedError) as ctx:
                ai_client.generate('prompt-over-cap')

        exc = ctx.exception
        self.assertEqual(exc.status_code, 503)
        self.assertEqual(exc.code, 'AI_ALL_PROVIDERS_CAPPED')
        self.assertEqual(exc.retry_after, expected_retry_after)

        # Redis TTL must be until UTC midnight + 1 hour buffer
        for key, ttl in fake_redis.ttls.items():
            if key.startswith('ai:prov_quota:'):
                self.assertEqual(ttl, expected_retry_after + 3600)

    @override_settings(AI_CAP_NVIDIA_DAILY=10, AI_QUOTA_WARNING_RATIO=0.8)
    def test_structured_warning_emitted_at_80_and_100_percent(self):
        fake_redis = _FakeRedis()
        with patch('apps.ai.provider_quota.get_redis', return_value=fake_redis):
            with self.assertLogs('apps.ai.provider_quota', level='WARNING') as cm:
                for _ in range(10):
                    provider_quota.record_provider_usage('nvidia')

        records = [r for r in cm.records if getattr(r, 'event', None) == 'ai_quota_warning']
        self.assertEqual(len(records), 2)

        warn_80, warn_100 = records
        self.assertEqual(warn_80.provider, 'nvidia')
        self.assertEqual(warn_80.used, 8)
        self.assertEqual(warn_80.cap, 10)
        self.assertEqual(warn_80.percent, 80.0)

        self.assertEqual(warn_100.provider, 'nvidia')
        self.assertEqual(warn_100.used, 10)
        self.assertEqual(warn_100.cap, 10)
        self.assertEqual(warn_100.percent, 100.0)

        # Ensure logs never contain secrets
        joined = ' '.join(r.getMessage() for r in records)
        self.assertNotIn('nvapi-', joined)
        self.assertNotIn('AIza', joined)
        self.assertNotIn('gsk_', joined)

    def test_utc_midnight_reset_starts_fresh_counter(self):
        fake_redis = _FakeRedis()
        day1 = datetime(2026, 6, 15, 23, 59, 50, tzinfo=timezone.utc)
        day2 = datetime(2026, 6, 16, 0, 0, 5, tzinfo=timezone.utc)

        with patch('apps.ai.provider_quota.get_redis', return_value=fake_redis):
            with patch('apps.ai.provider_quota._utc_now', return_value=day1):
                provider_quota.record_provider_usage('groq')
                allowed, used, cap, retry_after = provider_quota.check_provider_available('groq')
                self.assertFalse(allowed)
                self.assertEqual(used, 1)
                self.assertEqual(cap, 1)
                self.assertEqual(retry_after, 10)

            with patch('apps.ai.provider_quota._utc_now', return_value=day2):
                allowed, used, cap, retry_after = provider_quota.check_provider_available('groq')
                self.assertTrue(allowed)
                self.assertEqual(used, 0)
                self.assertEqual(cap, 1)
                self.assertEqual(retry_after, 0)

        self.assertIn('ai:prov_quota:groq:2026-06-15', fake_redis.store)

    def test_redis_outage_fails_open(self):
        broken_redis = MagicMock()
        broken_redis.get.side_effect = ConnectionError('Redis down')
        broken_redis.pipeline.side_effect = ConnectionError('Redis down')
        broken_redis.incr.side_effect = ConnectionError('Redis down')

        with patch('apps.ai.provider_quota.get_redis', return_value=broken_redis), \
             patch('apps.ai.ai_client.get_redis', return_value=broken_redis), \
             patch('apps.core.usage.get_redis', return_value=broken_redis), \
             patch('apps.ai.ai_client._call_nvidia', return_value='ok-during-outage'):
            allowed, used, cap, retry_after = provider_quota.check_provider_available('nvidia')
            self.assertTrue(allowed)
            self.assertEqual(used, 0)
            self.assertEqual(cap, 2)
            self.assertEqual(retry_after, 0)

            self.assertEqual(provider_quota.record_provider_usage('nvidia'), 0)

            result = ai_client.generate('hello despite redis outage')
            self.assertEqual(result['provider'], 'nvidia')
            self.assertEqual(result['content'], 'ok-during-outage')

            summary = provider_quota.get_provider_health_summary()
            self.assertEqual(summary['nvidia']['status'], 'ok')

    @override_settings(
        AI_CAP_NVIDIA_DAILY=10,
        AI_CAP_GEMINI_DAILY=10,
        AI_CAP_GROQ_DAILY=5,
        AI_QUOTA_WARNING_RATIO=0.8,
    )
    def test_status_endpoint_returns_providers_summary_cached_and_secret_free(self):
        fake_redis = _FakeRedis()
        with patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
             patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
             patch('apps.core.usage.get_redis', return_value=fake_redis), \
             patch('apps.core.metrics.get_redis', return_value=fake_redis):
            # nvidia: 8/10 -> warning
            for _ in range(8):
                provider_quota.record_provider_usage('nvidia')
            # groq: 5/5 -> capped
            for _ in range(5):
                provider_quota.record_provider_usage('groq')
            # gemini: circuit_open
            ai_client._open_circuit('gemini', seconds=60)
            provider_quota.invalidate_health_cache()

            # /api/status serves an in-process snapshot; refresh it from this fake Redis once.
            from apps.core import status_snapshot
            status_snapshot.reset_status_snapshot()
            status_snapshot.maybe_refresh(now=1700000000.0)

            resp1 = Client().get('/api/status')
            quota_gets_after_first = fake_redis.quota_get_calls
            resp2 = Client().get('/api/status')
            # Second status call must reuse 30s in-process cache for provider summary
            self.assertEqual(resp1.status_code, 200)
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(quota_gets_after_first, 3)
            self.assertEqual(fake_redis.quota_get_calls, quota_gets_after_first)

        body = resp1.json()
        # Existing top-level fields preserved
        for key in ('status', 'service', 'version', 'timestamp', 'ai', 'metrics', 'usage', 'providers'):
            self.assertIn(key, body)

        providers = body['providers']
        self.assertEqual(set(providers.keys()), {'nvidia', 'gemini', 'groq'})
        self.assertEqual(providers['nvidia'], {'status': 'warning', 'used': 8, 'cap': 10, 'percent': 80.0})
        self.assertEqual(providers['gemini']['status'], 'circuit_open')
        self.assertEqual(providers['groq'], {'status': 'capped', 'used': 5, 'cap': 5, 'percent': 100.0})

        raw_text = resp1.content.decode('utf-8')
        self.assertNotIn('nvapi-super-secret-test-key', raw_text)
        self.assertNotIn('AIzaSuperSecretTestKeyValue123456789', raw_text)
        self.assertNotIn('gsk_supersecrettestkeyvalue1234567890', raw_text)
        self.assertNotIn('api_key', raw_text.lower())

    def test_invalid_provider_rejected(self):
        with self.assertRaises(ValueError):
            provider_quota.check_provider_available('unknown')
        with self.assertRaises(ValueError):
            provider_quota.record_provider_usage('unknown')
