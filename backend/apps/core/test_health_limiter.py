# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for health endpoint error redaction and atomic/worker-bounded rate limiting."""
import os
from unittest.mock import patch

from django.test import Client, TestCase

from apps.core.throttling import PublicEndpointRateLimitMiddleware


class _FakeAtomicCache:
    """Minimal in-memory Redis-like cache implementing add() and incr()."""

    def __init__(self):
        self.store = {}
        self.add_calls = 0
        self.incr_calls = 0

    def add(self, key, value, timeout=None):
        self.add_calls += 1
        if key in self.store:
            return False
        self.store[key] = value
        return True

    def incr(self, key):
        self.incr_calls += 1
        if key not in self.store:
            raise ValueError(f'Key not found: {key}')
        self.store[key] += 1
        return self.store[key]


class HealthErrorRedactionTests(TestCase):
    """Verify /api/health?deep=true never leaks exception details even when DEBUG=True."""

    def setUp(self):
        PublicEndpointRateLimitMiddleware.clear_fallback_history()

    def tearDown(self):
        self.setUp()

    def test_deep_health_redacts_exception_messages_even_when_debug_true(self):
        client = Client()
        redis_secret = 'rediss://default:superSecretRedisPass@upstash.io:6379'
        firebase_secret = '/run/secrets/firebase-admin-private-key.json'

        broken_redis = type(
            'BrokenRedis',
            (),
            {'ping': lambda _self: (_ for _ in ()).throw(RuntimeError(redis_secret))},
        )()

        with self.settings(DEBUG=True), \
             patch('apps.core.redis_client.get_redis', return_value=broken_redis), \
             patch('apps.core.firebase_auth._get_firebase_app', side_effect=RuntimeError(firebase_secret)), \
             self.assertLogs('apps.core.views', level='WARNING') as captured_logs:
            response = client.get('/api/health?deep=true', REMOTE_ADDR='10.60.0.1')

        self.assertEqual(response.status_code, 200)
        body = response.content.decode('utf-8')
        data = response.json()
        self.assertEqual(data['status'], 'degraded')
        self.assertEqual(data['checks']['redis'], {'status': 'error', 'message': 'Connectivity check failed.'})
        self.assertEqual(data['checks']['firebase'], {'status': 'error', 'message': 'Connectivity check failed.'})
        self.assertNotIn(redis_secret, body)
        self.assertNotIn('superSecretRedisPass', body)
        self.assertNotIn(firebase_secret, body)

        joined_logs = '\n'.join(captured_logs.output)
        self.assertIn('RuntimeError', joined_logs)
        self.assertNotIn('superSecretRedisPass', joined_logs)
        self.assertNotIn(firebase_secret, joined_logs)


class HealthRateLimiterConsistencyTests(TestCase):
    """Verify /api/health uses atomic cache.add/incr and bounds fallback throughput across workers."""

    def setUp(self):
        PublicEndpointRateLimitMiddleware.clear_fallback_history()

    def tearDown(self):
        self.setUp()

    def test_liveness_probe_stays_200_every_5_minutes_when_redis_down(self):
        client = Client()
        base_time = 1700000000.0
        with patch('apps.core.redis_client.get_redis') as mock_get_redis, \
             patch('apps.core.throttling.default_cache.add', side_effect=ConnectionError('Redis down')), \
             patch('apps.core.throttling.default_cache.incr', side_effect=ConnectionError('Redis down')):
            for probe_idx in range(6):
                with patch('apps.core.throttling.time.time', return_value=base_time + (probe_idx * 300)):
                    resp = client.get('/api/health', REMOTE_ADDR='10.61.0.1')
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp['Cache-Control'], 'no-store')
        mock_get_redis.assert_not_called()

    def test_atomic_cache_add_incr_enforces_429_with_headers(self):
        client = Client()
        fake_cache = _FakeAtomicCache()
        env = {k: v for k, v in os.environ.items() if k != 'HEALTH_RATE_LIMIT'}
        env['RL_PUBLIC_PER_MIN'] = '4'

        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis') as mock_get_redis, \
             patch('apps.core.throttling.default_cache', fake_cache), \
             patch('apps.core.throttling.time.time', return_value=1700000010.0):
            responses = [client.get('/api/health', REMOTE_ADDR='10.62.0.1') for _ in range(5)]

        self.assertEqual([r.status_code for r in responses], [200, 200, 200, 200, 429])
        self.assertEqual(responses[0]['X-RateLimit-Limit'], '4')
        self.assertEqual(responses[0]['X-RateLimit-Remaining'], '3')
        self.assertIn('X-RateLimit-Reset', responses[0])

        blocked = responses[4]
        self.assertEqual(blocked.json()['code'], 'RATE_LIMITED')
        self.assertIn('Retry-After', blocked)
        self.assertGreaterEqual(int(blocked['Retry-After']), 1)
        self.assertEqual(blocked['X-RateLimit-Limit'], '4')
        self.assertEqual(blocked['X-RateLimit-Remaining'], '0')
        self.assertIn('X-RateLimit-Reset', blocked)
        # Health is local-first now: the cache is only synced every 20th request.
        self.assertEqual(fake_cache.add_calls, 0)
        self.assertEqual(fake_cache.incr_calls, 0)
        mock_get_redis.assert_not_called()

    def test_fallback_divides_cap_across_two_simulated_workers(self):
        client = Client()
        env = {k: v for k, v in os.environ.items() if k != 'HEALTH_RATE_LIMIT'}
        env['RL_PUBLIC_PER_MIN'] = '60'
        env['GUNICORN_WORKERS'] = '2'

        allowed_total = 0
        blocked_total = 0
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.throttling.default_cache.add', side_effect=ConnectionError('Redis down')), \
             patch('apps.core.throttling.time.time', return_value=1700000010.0):
            for _worker_idx in range(2):
                # Each Gunicorn worker has its own in-process fallback dict
                PublicEndpointRateLimitMiddleware.clear_fallback_history()
                statuses = [client.get('/api/health', REMOTE_ADDR='10.63.0.1').status_code for _ in range(35)]
                self.assertEqual(statuses.count(200), 30)
                self.assertEqual(statuses.count(429), 5)
                allowed_total += statuses.count(200)
                blocked_total += statuses.count(429)

        self.assertEqual(allowed_total, 60)
        self.assertEqual(blocked_total, 10)

    def test_fallback_preserves_small_explicit_override_and_unexpected_error_fails_open(self):
        client = Client()
        with patch.dict(os.environ, {'HEALTH_RATE_LIMIT': '2/min', 'GUNICORN_WORKERS': '2'}), \
             patch('apps.core.throttling.default_cache.add', side_effect=ConnectionError('Redis down')), \
             patch('apps.core.throttling.time.time', return_value=1700000010.0):
            r1 = client.get('/api/health', REMOTE_ADDR='10.64.0.1')
            r2 = client.get('/api/health', REMOTE_ADDR='10.64.0.1')
            r3 = client.get('/api/health', REMOTE_ADDR='10.64.0.1')

        self.assertEqual([r1.status_code, r2.status_code, r3.status_code], [200, 200, 429])
        self.assertIn('Retry-After', r3)
        self.assertEqual(r3['X-RateLimit-Limit'], '2')

        # Unexpected failure in rate limiter middleware must fail open for liveness probes
        with patch(
            'apps.core.throttling._AtomicFixedWindowCounter.allow_with_meta',
            side_effect=RuntimeError('boom'),
        ):
            open_resp = client.get('/api/health', REMOTE_ADDR='10.64.0.2')
        self.assertEqual(open_resp.status_code, 200)
