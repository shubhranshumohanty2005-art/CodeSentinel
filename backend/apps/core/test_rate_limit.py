# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit tests for the shared sliding-window rate-limit core, middleware, and settings wiring."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
from unittest.mock import MagicMock, patch

from django.http import JsonResponse
from django.test import RequestFactory, TestCase

from apps.core import rate_limit
from apps.core.rate_limit import (
    LIMITER_CONFIGS,
    RateLimitReset,
    RateLimitResult,
    TierConfig,
    apply_rate_limit_headers,
    enforceRateLimit,
    enforce_rate_limit,
    getClientIp,
    get_client_ip,
    get_tier_config,
    rateLimitResponse,
    rate_limit_response,
    reset_local_state,
    reset_degraded_mode,
    get_degraded_mode_state,
    reset_store_errors,
)
from apps.core.throttling import GlobalApiRateLimitMiddleware, PublicEndpointRateLimitMiddleware

SETTINGS_PATH = Path(__file__).resolve().parents[2] / 'codesentinel' / 'settings.py'


class FakeSortedSetPipeline:
    """In-memory Redis sorted-set pipeline simulating ZREMRANGEBYSCORE/ZADD/ZCARD/PEXPIRE/INCRBY/EXPIRE."""

    def __init__(self, store: dict[str, dict[str, int]], counters: dict[str, int] | None = None):
        self._store = store
        self._counters = counters if counters is not None else {}
        self._ops: list[tuple] = []

    def zremrangebyscore(self, key: str, min_score, max_score):
        self._ops.append(('zremrangebyscore', key, min_score, max_score))
        return self

    def zadd(self, key: str, mapping: dict[str, int]):
        self._ops.append(('zadd', key, mapping))
        return self

    def zcard(self, key: str):
        self._ops.append(('zcard', key))
        return self

    def pexpire(self, key: str, ttl_ms: int):
        self._ops.append(('pexpire', key, ttl_ms))
        return self

    def incrby(self, key: str, amount: int):
        self._ops.append(('incrby', key, amount))
        return self

    def expire(self, key: str, ttl: int):
        self._ops.append(('expire', key, ttl))
        return self

    def execute(self):
        results = []
        for op in self._ops:
            name = op[0]
            if name == 'zremrangebyscore':
                _, key, _, max_score = op
                zset = self._store.setdefault(key, {})
                max_val = float(max_score)
                to_del = [m for m, s in zset.items() if float(s) <= max_val]
                for m in to_del:
                    zset.pop(m, None)
                results.append(len(to_del))
            elif name == 'zadd':
                _, key, mapping = op
                zset = self._store.setdefault(key, {})
                added = 0
                for member, score in mapping.items():
                    if member not in zset:
                        added += 1
                    zset[member] = int(score)
                results.append(added)
            elif name == 'zcard':
                _, key = op
                results.append(len(self._store.get(key, {})))
            elif name == 'pexpire':
                results.append(1)
            elif name == 'incrby':
                _, key, amount = op
                self._counters[key] = self._counters.get(key, 0) + int(amount)
                results.append(self._counters[key])
            elif name == 'expire':
                results.append(1)
        self._ops.clear()
        return results


class FakeRedisClient:
    """Minimal fake Redis client exposing pipeline() and tracking keys."""

    def __init__(self):
        self.store: dict[str, dict[str, int]] = {}
        self.counters: dict[str, int] = {}
        self.pipeline_executions = 0
        self.commands_executed = 0
        self.mget_calls = 0
        self.mget_keys: list[list[str]] = []

    def mget(self, keys):
        self.mget_calls += 1
        self.mget_keys.append(list(keys))
        return [None for _ in keys]

    def pipeline(self, transaction: bool = True):
        owner = self

        class _TrackingPipeline(FakeSortedSetPipeline):
            def execute(self):
                results = super().execute()
                owner.pipeline_executions += 1
                owner.commands_executed += len(results)
                return results

        return _TrackingPipeline(self.store, self.counters)


class SlidingWindowTierTests(TestCase):
    """Verify exact defaults, sliding-window enforcement, 429 JSON shape, and headers for all 5 tiers."""

    def setUp(self):
        reset_local_state()
        self.rf = RequestFactory()
        self.fake_redis = FakeRedisClient()

    def tearDown(self):
        reset_local_state()

    def _clean_rl_env(self):
        return {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }

    def test_tier_defaults_and_exports(self):
        with patch.dict(os.environ, self._clean_rl_env(), clear=True):
            self.assertEqual(get_tier_config('GLOBAL').limit, 100)
            self.assertEqual(get_tier_config('AUTH').limit, 5)
            self.assertEqual(get_tier_config('EXPENSIVE').limit, 8)
            self.assertEqual(get_tier_config('EXPENSIVE').daily_user_limit, 100)
            self.assertEqual(get_tier_config('PUBLIC').limit, 60)
            self.assertEqual(get_tier_config('WEBHOOK').limit, 30)

            self.assertFalse(get_tier_config('GLOBAL').fail_closed)
            self.assertFalse(get_tier_config('PUBLIC').fail_closed)
            self.assertFalse(get_tier_config('WEBHOOK').fail_closed)
            self.assertTrue(get_tier_config('AUTH').fail_closed)
            self.assertTrue(get_tier_config('EXPENSIVE').fail_closed)

        self.assertIsInstance(LIMITER_CONFIGS['AUTH'], TierConfig)
        self.assertIs(getClientIp, get_client_ip)
        self.assertIs(enforceRateLimit, enforce_rate_limit)
        self.assertIs(rateLimitResponse, rate_limit_response)
        with self.assertRaises(ValueError):
            get_tier_config('UNKNOWN_TIER')

    def test_all_five_tiers_enforce_exact_default_limits_and_429_shape(self):
        # AUTH / EXPENSIVE / WEBHOOK stay on the Redis sliding window.
        redis_cases = [
            ('AUTH', 5, '198.51.100.2'),
            ('EXPENSIVE', 8, '198.51.100.3'),
            ('WEBHOOK', 30, '198.51.100.5'),
        ]
        # PUBLIC / GLOBAL are enforced in-process (limit split across 2 workers).
        in_process_cases = [
            ('GLOBAL', 100, '198.51.100.1'),
            ('PUBLIC', 60, '198.51.100.4'),
        ]
        with patch.dict(os.environ, self._clean_rl_env(), clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            for tier, expected_limit, ip in redis_cases:
                req = self.rf.post('/api/test/', REMOTE_ADDR=ip)
                for idx in range(expected_limit):
                    res = enforce_rate_limit(req, tier, key_prefix=f't_{tier.lower()}')
                    self.assertTrue(res.allowed, f'{tier} blocked early at request {idx + 1}')
                    self.assertEqual(res.backend, 'redis')
                    self.assertEqual(res.limit, expected_limit)
                    self.assertEqual(res.remaining, expected_limit - (idx + 1))
                    self.assertIsNone(res.error_response)

                blocked = enforce_rate_limit(req, tier, key_prefix=f't_{tier.lower()}')
                self.assertFalse(blocked.allowed, f'{tier} failed to block at {expected_limit + 1}')
                self.assertEqual(blocked.remaining, 0)
                self.assertGreaterEqual(blocked.retry_after, 1)
                resp = blocked.error_response
                self.assertIsNotNone(resp)
                self.assertEqual(resp.status_code, 429)
                body = json.loads(resp.content)
                self.assertEqual(body['error'], 'Too many requests')
                self.assertIsInstance(body['retryAfter'], int)
                self.assertEqual(body['retryAfter'], int(resp['Retry-After']))
                self.assertEqual(resp['X-RateLimit-Limit'], str(expected_limit))
                self.assertEqual(resp['X-RateLimit-Remaining'], '0')
                self.assertEqual(resp['X-RateLimit-Reset'], str(blocked.reset))

            for tier, expected_limit, ip in in_process_cases:
                req = self.rf.post('/api/test/', REMOTE_ADDR=ip)
                worker_limit = expected_limit // 2  # limit split across 2 Gunicorn workers
                for idx in range(worker_limit):
                    res = enforce_rate_limit(req, tier, key_prefix=f't_{tier.lower()}')
                    self.assertTrue(res.allowed, f'{tier} blocked early at request {idx + 1}')
                    self.assertEqual(res.backend, 'in_process')
                    self.assertEqual(res.limit, expected_limit)
                    self.assertEqual(res.remaining, worker_limit - (idx + 1))
                    self.assertIsNone(res.error_response)

                blocked = enforce_rate_limit(req, tier, key_prefix=f't_{tier.lower()}')
                self.assertFalse(blocked.allowed, f'{tier} failed to block at {worker_limit + 1}')
                self.assertEqual(blocked.remaining, 0)
                self.assertGreaterEqual(blocked.retry_after, 1)
                self.assertEqual(blocked.error_response.status_code, 429)

    def test_sliding_window_expires_old_entries(self):
        req = self.rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.55')
        with patch.dict(os.environ, self._clean_rl_env(), clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            with patch('apps.core.rate_limit.time.time', return_value=1000.0):
                for _ in range(5):
                    self.assertTrue(enforce_rate_limit(req, 'AUTH', 'login').allowed)
                self.assertFalse(enforce_rate_limit(req, 'AUTH', 'login').allowed)

            # Advance just past the 60s sliding window
            with patch('apps.core.rate_limit.time.time', return_value=1061.0):
                allowed_again = enforce_rate_limit(req, 'AUTH', 'login')
                self.assertTrue(allowed_again.allowed)
                self.assertEqual(allowed_again.remaining, 4)

    def test_expensive_daily_user_cap_enforced_across_routes_and_hashed(self):
        env = {**self._clean_rl_env(), 'RL_EXPENSIVE_PER_MIN': '10', 'RL_EXPENSIVE_DAILY_PER_USER': '3'}
        req_a = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='198.51.100.10')
        req_b = self.rf.post('/api/docs/generate/', REMOTE_ADDR='198.51.100.11')
        raw_uid_a = 'secret-firebase-uid-alpha'
        raw_uid_b = 'secret-firebase-uid-beta'

        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            self.assertTrue(enforce_rate_limit(req_a, 'EXPENSIVE', 'pr_review', user_id=raw_uid_a).allowed)
            self.assertTrue(enforce_rate_limit(req_a, 'EXPENSIVE', 'docs_gen', user_id=raw_uid_a).allowed)
            self.assertTrue(enforce_rate_limit(req_a, 'EXPENSIVE', 'bug_triage', user_id=raw_uid_a).allowed)

            blocked = enforce_rate_limit(req_a, 'EXPENSIVE', 'security_scan', user_id=raw_uid_a)
            self.assertFalse(blocked.allowed)
            self.assertEqual(blocked.error_response.status_code, 429)
            self.assertEqual(blocked.limit, 3)

            # Different user is unaffected
            other_user = enforce_rate_limit(req_b, 'EXPENSIVE', 'docs_gen', user_id=raw_uid_b)
            self.assertTrue(other_user.allowed)

        # Raw UIDs must never appear in Redis keys
        keys_joined = ' '.join(self.fake_redis.store.keys())
        self.assertNotIn(raw_uid_a, keys_joined)
        self.assertNotIn(raw_uid_b, keys_joined)

    def test_auth_tier_hashes_extra_key_and_separates_accounts(self):
        env = {**self._clean_rl_env(), 'RL_AUTH_PER_MIN': '2'}
        req = self.rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.20')
        raw_secret = 'alice@example.com-secret-token'

        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            self.assertTrue(enforce_rate_limit(req, 'AUTH', 'session', extra_key=raw_secret).allowed)
            self.assertTrue(enforce_rate_limit(req, 'AUTH', 'session', extra_key=raw_secret).allowed)
            self.assertFalse(enforce_rate_limit(req, 'AUTH', 'session', extra_key=raw_secret).allowed)
            self.assertTrue(enforce_rate_limit(req, 'AUTH', 'session', extra_key='bob@example.com').allowed)

        keys_joined = ' '.join(self.fake_redis.store.keys())
        self.assertNotIn(raw_secret, keys_joined)
        self.assertNotIn('alice@example.com', keys_joined)
        self.assertNotIn('bob@example.com', keys_joined)

    def test_apply_rate_limit_headers_and_reset_helper(self):
        res = RateLimitResult(
            allowed=True,
            limit=60,
            remaining=42,
            reset=1700000060,
            retry_after=0,
            tier='PUBLIC',
            backend='redis',
        )
        http_resp = apply_rate_limit_headers(JsonResponse({'ok': True}), res)
        self.assertEqual(http_resp['X-RateLimit-Limit'], '60')
        self.assertEqual(http_resp['X-RateLimit-Remaining'], '42')
        self.assertEqual(http_resp['X-RateLimit-Reset'], '1700000060')

        rate_limit._local_state['dummy'] = [1.0]
        with RateLimitReset():
            self.assertEqual(rate_limit._local_state, {})


class UpstashRestAndFailurePolicyTests(TestCase):
    """Verify Upstash HTTPS pipeline contract, TLS verification, timeout, fail-open, and fail-closed."""

    def setUp(self):
        reset_local_state()
        self.rf = RequestFactory()

    def test_upstash_rest_https_pipeline_enforces_tls_and_timeout(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = [
            {'result': 0},
            {'result': 1},
            {'result': 3},
            {'result': 1},
            {'result': 1},
            {'result': 5},
        ]
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith('RL_')},
            'UPSTASH_REDIS_REST_URL': 'https://demo-123.upstash.io/',
            'UPSTASH_REDIS_REST_TOKEN': 'upstash-test-token',
        }
        req = self.rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.30')

        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.requests.post', return_value=mock_resp) as mock_post:
            result = enforce_rate_limit(req, 'AUTH', 'session')

        self.assertTrue(result.allowed)
        self.assertEqual(result.backend, 'upstash_rest')
        self.assertEqual(result.remaining, 2)
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], 'https://demo-123.upstash.io/pipeline')
        self.assertEqual(kwargs['verify'], True)
        self.assertEqual(kwargs['timeout'], 2.0)
        self.assertEqual(kwargs['allow_redirects'], False)
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer upstash-test-token')
        commands = kwargs['json']
        self.assertEqual(
            [cmd[0] for cmd in commands],
            ['ZREMRANGEBYSCORE', 'ZADD', 'ZCARD', 'PEXPIRE', 'EXPIRE', 'INCRBY'],
        )

    def test_upstash_rejects_insecure_http_url(self):
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith('RL_')},
            'UPSTASH_REDIS_REST_URL': 'http://insecure.upstash.io',
            'UPSTASH_REDIS_REST_TOKEN': 'tok',
        }
        req = self.rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.31')
        fake_redis = FakeRedisClient()
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.requests.post') as mock_post, \
             patch('apps.core.redis_client.get_redis', return_value=fake_redis):
            res = enforce_rate_limit(req, 'AUTH', 'session')

        # The insecure URL is never dialed; the limiter falls back to REDIS_URL.
        mock_post.assert_not_called()
        self.assertTrue(res.allowed)
        self.assertEqual(res.backend, 'redis')

    def test_fail_open_on_public_global_webhook_when_redis_raises(self):
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        req = self.rf.get('/api/repos', REMOTE_ADDR='198.51.100.40')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')):
            # PUBLIC/GLOBAL are in-process now: Redis is not consulted at all.
            for tier in ('PUBLIC', 'GLOBAL'):
                res = enforce_rate_limit(req, tier, f'open_{tier.lower()}')
                self.assertTrue(res.allowed, f'{tier} must stay available')
                self.assertEqual(res.backend, 'in_process')
                self.assertIsNone(res.error_response)
            # WEBHOOK remains a fail-open Redis tier.
            with self.assertLogs('apps.core.rate_limit', level='WARNING'):
                res = enforce_rate_limit(req, 'WEBHOOK', 'open_webhook')
            self.assertTrue(res.allowed)
            self.assertEqual(res.backend, 'fail_open')
            self.assertIsNone(res.error_response)

    def test_fail_closed_503_on_auth_and_expensive_when_store_raises(self):
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        req = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='198.51.100.41')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')):
            for tier in ('AUTH', 'EXPENSIVE'):
                with self.assertLogs('apps.core.rate_limit', level='ERROR'):
                    res = enforce_rate_limit(req, tier, f'closed_{tier.lower()}')
                self.assertFalse(res.allowed, f'{tier} must fail closed')
                self.assertEqual(res.backend, 'fail_closed')
                resp = res.error_response
                self.assertEqual(resp.status_code, 503)
                body = json.loads(resp.content)
                self.assertEqual(body, {'error': 'Rate limit service temporarily unavailable', 'retryAfter': 5})
                self.assertEqual(resp['Retry-After'], '5')
                self.assertIn('X-RateLimit-Limit', resp)
                self.assertEqual(resp['X-RateLimit-Remaining'], '0')
                self.assertIn('X-RateLimit-Reset', resp)

        # Also verify fail-closed when Upstash REST raises a timeout AND Redis TCP also fails
        upstash_env = {
            **env,
            'UPSTASH_REDIS_REST_URL': 'https://demo-123.upstash.io',
            'UPSTASH_REDIS_REST_TOKEN': 'tok',
        }
        with patch.dict(os.environ, upstash_env, clear=True), \
             patch('apps.core.rate_limit.requests.post', side_effect=TimeoutError('timeout')), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')), \
             self.assertLogs('apps.core.rate_limit', level='ERROR'):
            res_u = enforce_rate_limit(req, 'AUTH', 'upstash_timeout')
        self.assertFalse(res_u.allowed)
        self.assertEqual(res_u.backend, 'fail_closed')
        self.assertEqual(res_u.error_response.status_code, 503)


class ClientIpAndMiddlewareAndSettingsTests(TestCase):
    """Verify trusted-proxy IP resolution, GlobalApiRateLimitMiddleware, and settings.py wiring."""

    def setUp(self):
        self.rf = RequestFactory()
        self.fake_redis = FakeRedisClient()
        PublicEndpointRateLimitMiddleware.clear_fallback_history()

    def test_get_client_ip_resists_spoofed_xff(self):
        # Untrusted direct peer -> ignores XFF & CF headers completely
        untrusted = self.rf.get(
            '/api/repos',
            REMOTE_ADDR='203.0.113.9',
            HTTP_X_FORWARDED_FOR='1.2.3.4, 198.51.100.77, 172.71.0.1, 10.0.0.1',
            HTTP_CF_CONNECTING_IP='198.51.100.77',
            HTTP_CF_RAY='abc-BOM',
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3):
            self.assertEqual(get_client_ip(untrusted), '203.0.113.9')

        # Trusted proxy peer -> ignores spoofed leftmost XFF, uses right-indexed hop
        trusted = self.rf.get(
            '/api/repos',
            REMOTE_ADDR='10.0.0.5',
            HTTP_X_FORWARDED_FOR='9.9.9.9, 198.51.100.88, 172.71.0.2, 10.0.0.5',
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3):
            self.assertEqual(get_client_ip(trusted), '198.51.100.88')

    def test_global_api_middleware_attaches_headers_blocks_and_skips_dedicated_paths(self):
        mw = GlobalApiRateLimitMiddleware(lambda r: JsonResponse({'ok': True}))
        env = {**os.environ, 'RL_GLOBAL_PER_MIN': '2'}
        env.pop('UPSTASH_REDIS_REST_URL', None)
        env.pop('UPSTASH_REDIS_REST_TOKEN', None)

        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            # Dedicated paths are skipped (no global headers added)
            health_resp = mw(self.rf.get('/api/health', REMOTE_ADDR='198.51.100.70'))
            self.assertEqual(health_resp.status_code, 200)
            self.assertNotIn('X-RateLimit-Limit', health_resp)

            # Regular /api/* route gets headers and 429 on 3rd request
            req = self.rf.get('/api/repos', REMOTE_ADDR='198.51.100.71')
            r1 = mw(req)
            r2 = mw(req)
            r3 = mw(req)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1['X-RateLimit-Limit'], '2')
            self.assertEqual(r1['X-RateLimit-Remaining'], '1')
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2['X-RateLimit-Remaining'], '0')
            self.assertEqual(r3.status_code, 429)
            self.assertIn('Retry-After', r3)
            self.assertEqual(json.loads(r3.content)['error'], 'Too many requests')

    def test_settings_expose_headers_allowed_origin_and_max_body_bytes(self):
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ('MAX_BODY_BYTES', 'DATA_UPLOAD_MAX_MEMORY_SIZE', 'FILE_UPLOAD_MAX_MEMORY_SIZE',
                         'ALLOWED_ORIGIN', 'CORS_ALLOWED_ORIGINS')
        }
        with patch.dict(os.environ, {**clean_env, 'DJANGO_DEBUG': 'False'}, clear=True), \
             patch('dotenv.load_dotenv', return_value=False):
            cfg = runpy.run_path(str(SETTINGS_PATH))

        for header in ('X-RateLimit-Limit', 'X-RateLimit-Remaining', 'X-RateLimit-Reset'):
            self.assertIn(header, cfg['CORS_EXPOSE_HEADERS'])
        self.assertEqual(cfg['MAX_BODY_BYTES'], 1048576)
        self.assertEqual(cfg['DATA_UPLOAD_MAX_MEMORY_SIZE'], 1048576)
        self.assertEqual(cfg['FILE_UPLOAD_MAX_MEMORY_SIZE'], 1048576)
        self.assertEqual(cfg['ALLOWED_ORIGIN'], 'https://code-sentinel-seven.vercel.app')
        self.assertEqual(cfg['CORS_ALLOWED_ORIGINS'], ['https://code-sentinel-seven.vercel.app'])

        # Explicit DATA_UPLOAD_MAX_MEMORY_SIZE override still works, and wildcard ALLOWED_ORIGIN is rejected
        override_env = {
            **clean_env,
            'DJANGO_DEBUG': 'False',
            'MAX_BODY_BYTES': '524288',
            'DATA_UPLOAD_MAX_MEMORY_SIZE': '2097152',
            'ALLOWED_ORIGIN': 'https://*.evil.example',
        }
        with patch.dict(os.environ, override_env, clear=True), \
             patch('dotenv.load_dotenv', return_value=False):
            cfg_override = runpy.run_path(str(SETTINGS_PATH))

        self.assertEqual(cfg_override['MAX_BODY_BYTES'], 524288)
        self.assertEqual(cfg_override['DATA_UPLOAD_MAX_MEMORY_SIZE'], 2097152)
        self.assertEqual(cfg_override['FILE_UPLOAD_MAX_MEMORY_SIZE'], 524288)
        self.assertEqual(cfg_override['ALLOWED_ORIGIN'], 'https://code-sentinel-seven.vercel.app')
        self.assertNotIn('https://*.evil.example', cfg_override['CORS_ALLOWED_ORIGINS'])


class RateLimitMonitoringAndCircuitBreakerTests(TestCase):
    """Verify global expensive circuit breaker, UTC daily cap reset, abuse alerts, and reconnect."""

    def setUp(self):
        reset_local_state()
        self.fake_redis = FakeRedisClient()
        self.rf = RequestFactory()

    def _clean_rl_env(self):
        return {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }

    def test_global_expensive_circuit_breaker_blocks_distributed_ips_with_503(self):
        env = {**self._clean_rl_env(), 'RL_EXPENSIVE_PER_MIN': '10', 'RL_EXPENSIVE_GLOBAL_PER_MIN': '3'}
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            for idx in range(3):
                req = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR=f'203.0.113.{idx + 1}')
                res = enforce_rate_limit(req, 'EXPENSIVE', 'pr_review_analyze', user_id=f'dist-u-{idx}')
                self.assertTrue(res.allowed)

            req4 = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='203.0.113.99')
            with self.assertLogs('apps.core.rate_limit', level='WARNING') as cm:
                blocked = enforce_rate_limit(req4, 'EXPENSIVE', 'pr_review_analyze', user_id='dist-u-99')

        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.error_response.status_code, 503)
        self.assertIn('Retry-After', blocked.error_response)
        self.assertTrue(any(getattr(r, 'event', None) == 'expensive_circuit_breaker_open' for r in cm.records))

    def test_daily_user_cap_resets_at_utc_midnight_and_blocks_ip_rotation(self):
        from datetime import datetime, timezone

        env = {**self._clean_rl_env(), 'RL_EXPENSIVE_PER_MIN': '20', 'RL_EXPENSIVE_DAILY_PER_USER': '2'}
        before_midnight = datetime(2026, 12, 19, 23, 59, 0, tzinfo=timezone.utc).timestamp()
        after_midnight = datetime(2026, 12, 20, 0, 0, 5, tzinfo=timezone.utc).timestamp()

        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            with patch('apps.core.rate_limit.time.time', return_value=before_midnight):
                r1 = enforce_rate_limit(
                    self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='198.51.100.1'),
                    'EXPENSIVE', 'pr_review', user_id='rotate-user',
                )
                r2 = enforce_rate_limit(
                    self.rf.post('/api/docs/generate/', REMOTE_ADDR='198.51.100.2'),
                    'EXPENSIVE', 'docs', user_id='rotate-user',
                )
                r3 = enforce_rate_limit(
                    self.rf.post('/api/bug-triage/analyze/', REMOTE_ADDR='198.51.100.3'),
                    'EXPENSIVE', 'triage', user_id='rotate-user',
                )
                self.assertTrue(r1.allowed)
                self.assertTrue(r2.allowed)
                self.assertFalse(r3.allowed)
                self.assertEqual(r3.error_response.status_code, 429)
                self.assertEqual(r3.retry_after, 60)

            # Immediately after UTC midnight, quota resets cleanly
            with patch('apps.core.rate_limit.time.time', return_value=after_midnight):
                r_next_day = enforce_rate_limit(
                    self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='198.51.100.4'),
                    'EXPENSIVE', 'pr_review', user_id='rotate-user',
                )
                self.assertTrue(r_next_day.allowed)

    def test_repeated_429_triggers_structured_abuse_alert(self):
        env = {
            **self._clean_rl_env(),
            'RL_AUTH_PER_MIN': '1',
            'RL_ABUSE_ALERT_THRESHOLD': '20',
            'RL_ABUSE_ALERT_WINDOW_SECONDS': '600',
        }
        req = self.rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.200')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700001000.0):
            # 1 allowed + 20 blocked (no alert yet)
            self.assertTrue(enforce_rate_limit(req, 'AUTH', 'login').allowed)
            for _ in range(20):
                self.assertFalse(enforce_rate_limit(req, 'AUTH', 'login').allowed)

            # 21st 429 in window triggers structured abuse alert without leaking raw IP
            with self.assertLogs('apps.core.rate_limit', level='WARNING') as cm:
                self.assertFalse(enforce_rate_limit(req, 'AUTH', 'login').allowed)

        abuse_logs = [r for r in cm.records if getattr(r, 'event', None) == 'rate_limit_abuse_detected']
        self.assertEqual(len(abuse_logs), 1)
        self.assertEqual(abuse_logs[0].actor_type, 'ip')
        self.assertEqual(abuse_logs[0].count, 21)
        self.assertNotIn('198.51.100.200', abuse_logs[0].getMessage())

    def test_structured_fail_open_and_fail_closed_logs(self):
        req = self.rf.get('/api/status', REMOTE_ADDR='198.51.100.210')
        with patch.dict(os.environ, self._clean_rl_env(), clear=True), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('down')):
            with self.assertLogs('apps.core.rate_limit', level='WARNING') as cm_open:
                res_open = enforce_rate_limit(req, 'WEBHOOK', 'webhook')
            with self.assertLogs('apps.core.rate_limit', level='ERROR') as cm_closed:
                res_closed = enforce_rate_limit(req, 'AUTH', 'login')

        self.assertTrue(res_open.allowed)
        self.assertEqual(res_closed.error_response.status_code, 503)
        self.assertTrue(any(getattr(r, 'event', None) == 'rate_limit_fail_open' for r in cm_open.records))
        self.assertTrue(any(getattr(r, 'event', None) == 'rate_limit_fail_closed' for r in cm_closed.records))

    def test_cold_start_redis_reconnect_after_cooldown(self):
        from apps.core import redis_client

        redis_client.reset_redis_client()
        try:
            # Simulate transient Render cold-start Redis drop
            with patch.object(redis_client, '_FAIL_OPEN_COOLDOWN_SEC', 1):
                redis_client._trip_fail_open(ConnectionError('sleeping'))
            with patch('apps.core.rate_limit.time.time', return_value=1700002000.0):
                res_down = enforce_rate_limit(
                    self.rf.get('/api/status', REMOTE_ADDR='198.51.100.220'), 'WEBHOOK', 'webhook'
                )
                self.assertEqual(res_down.backend, 'fail_open')

            # After cooldown expires, get_redis() reconnects cleanly and rate limiting resumes on Redis
            redis_client._redis_down_until = 0.0
            with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
                 patch('apps.core.rate_limit.time.time', return_value=1700002010.0):
                res_up = enforce_rate_limit(
                    self.rf.get('/api/status', REMOTE_ADDR='198.51.100.220'), 'WEBHOOK', 'webhook'
                )
                self.assertTrue(res_up.allowed)
                self.assertEqual(res_up.backend, 'redis')
        finally:
            redis_client.reset_redis_client()


class DegradedModeTests(TestCase):
    """Tests for Redis-outage degraded mode (local in-process limiter fallback)."""

    def setUp(self):
        reset_local_state()
        reset_degraded_mode()
        self.rf = RequestFactory()
        self.fake_redis = FakeRedisClient()

    def tearDown(self):
        reset_local_state()
        reset_degraded_mode()

    def _clean_rl_env(self):
        return {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }

    def test_degraded_mode_allows_authenticated_user_at_strict_local_rate(self):
        """When Redis is down, authenticated EXPENSIVE users with valid integrity pass at 1/min per worker."""
        env = {**self._clean_rl_env(), 'REQUIRE_CLIENT_INTEGRITY': 'true'}
        req = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.30')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')):
            # First authenticated request with valid integrity should be allowed via degraded mode
            res = enforce_rate_limit(
                req, 'EXPENSIVE', 'repo_health_run', user_id='auth-user-1',
            )
        self.assertTrue(res.allowed, 'Degraded mode should allow first authenticated request')
        self.assertEqual(res.backend, 'degraded')
        self.assertEqual(res.error_response, None)

    def test_degraded_mode_blocks_second_authenticated_request_within_window(self):
        """Second authenticated request within the 60s degraded window should be blocked."""
        env = {**self._clean_rl_env(), 'REQUIRE_CLIENT_INTEGRITY': 'true'}
        req = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.31')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')):
            self.assertTrue(enforce_rate_limit(req, 'EXPENSIVE', 'repo_health_run', user_id='auth-user-2').allowed)
            res2 = enforce_rate_limit(req, 'EXPENSIVE', 'repo_health_run', user_id='auth-user-2')
        self.assertFalse(res2.allowed, 'Degraded mode should block second request within window')
        self.assertEqual(res2.backend, 'degraded')
        self.assertEqual(res2.error_response.status_code, 503)
        self.assertGreater(res2.retry_after, 0)

    def test_degraded_mode_blocks_anonymous_requests(self):
        """Anonymous (no user_id) EXPENSIVE requests should still be fail-closed (503) when Redis is down."""
        env = {**self._clean_rl_env(), 'REQUIRE_CLIENT_INTEGRITY': 'true'}
        req = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.32')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')):
            res = enforce_rate_limit(req, 'EXPENSIVE', 'repo_health_run')
        self.assertFalse(res.allowed, 'Anonymous EXPENSIVE must fail closed when Redis is down')
        self.assertEqual(res.backend, 'fail_closed')
        self.assertEqual(res.error_response.status_code, 503)
        self.assertEqual(res.error_response['Retry-After'], '5')

    def test_degraded_mode_blocks_auth_tier(self):
        """AUTH tier must remain fail-closed (503) when Redis is down, no degraded fallback."""
        env = {**self._clean_rl_env()}
        req = self.rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.33')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')):
            res = enforce_rate_limit(req, 'AUTH', 'session')
        self.assertFalse(res.allowed, 'AUTH tier must fail closed when Redis is down')
        self.assertEqual(res.backend, 'fail_closed')
        self.assertEqual(res.error_response.status_code, 503)

    def test_recovery_when_redis_returns(self):
        """After Redis returns, rate limiting resumes normally through Redis (not degraded)."""
        env = {**self._clean_rl_env()}
        req = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.34')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')):
            res_down = enforce_rate_limit(
                req, 'EXPENSIVE', 'repo_health_run', user_id='auth-user-3',
            )
        self.assertEqual(res_down.backend, 'degraded')

        # Redis comes back
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.time.time', return_value=1700000010.0), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            res_up = enforce_rate_limit(
                req, 'EXPENSIVE', 'repo_health_run', user_id='auth-user-3',
            )
        self.assertTrue(res_up.allowed, 'Redis recovery should allow via normal Redis path')
        self.assertEqual(res_up.backend, 'redis')

    def test_degraded_mode_state_exposed(self):
        """get_degraded_mode_state() returns active/counter/tracked_users without secrets."""
        reset_degraded_mode()
        state = get_degraded_mode_state()
        self.assertIn('active', state)
        self.assertIn('degraded_mode_requests', state)
        self.assertIn('tracked_users', state)
        self.assertFalse(state['active'])


class CombinedPipelineTests(TestCase):
    """Tests for the combined EXPENSIVE pipeline (reduced Redis round trips)."""

    def setUp(self):
        reset_local_state()
        reset_degraded_mode()
        self.rf = RequestFactory()
        self.fake_redis = FakeRedisClient()

    def tearDown(self):
        reset_local_state()
        reset_degraded_mode()

    def _clean_rl_env(self):
        return {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }

    def test_expensive_allowed_request_uses_two_pipelines_fifteen_commands(self):
        """Allowed EXPENSIVE: window pipeline + (daily+global) pipeline = 15 commands, 2 round trips."""
        env = {
            **self._clean_rl_env(),
            'RL_EXPENSIVE_PER_MIN': '10',
            'RL_EXPENSIVE_GLOBAL_PER_MIN': '5',
        }
        req = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.40')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            res = enforce_rate_limit(req, 'EXPENSIVE', 'repo_health_run', user_id='pipeline-user')
        self.assertTrue(res.allowed)
        self.assertEqual(res.backend, 'redis')
        self.assertEqual(res.limit, 10)
        # Phase 1: 4 window + EXPIRE(budget, once/day) + INCRBY = 6.
        # Phase 2: 8 daily/global + INCRBY = 9. Total 15 commands over 2 round trips.
        self.assertEqual(self.fake_redis.pipeline_executions, 2)
        self.assertEqual(self.fake_redis.commands_executed, 15)

    def test_expensive_denied_request_stops_after_window_pipeline(self):
        """Denied EXPENSIVE: only the window pipeline runs; no daily/global writes."""
        env = {**self._clean_rl_env(), 'RL_EXPENSIVE_PER_MIN': '1'}
        req = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.44')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            self.assertTrue(enforce_rate_limit(req, 'EXPENSIVE', 'repo_health_run', user_id='denied-user').allowed)
            self.fake_redis.pipeline_executions = 0
            self.fake_redis.commands_executed = 0
            blocked = enforce_rate_limit(req, 'EXPENSIVE', 'repo_health_run', user_id='denied-user')
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.error_response.status_code, 429)
        # Window pipeline only (4 + INCRBY = 5); abuse counter is now in-process (0 Redis commands).
        self.assertEqual(self.fake_redis.pipeline_executions, 1)
        self.assertEqual(self.fake_redis.commands_executed, 5)
        # The daily/global keys were never touched by the denied request.
        daily_keys = [k for k in self.fake_redis.store if k.startswith('rl:expensive_daily')]
        self.assertEqual(len(daily_keys), 1)
        daily_count = len(self.fake_redis.store[daily_keys[0]])
        self.assertEqual(daily_count, 1)  # only the allowed request wrote it

    def test_upstash_rest_failure_falls_back_to_redis_url(self):
        """When Upstash REST creds are set but REST fails, the REDIS_URL pool still enforces limits."""
        env = {
            **self._clean_rl_env(),
            'UPSTASH_REDIS_REST_URL': 'https://demo-123.upstash.io',
            'UPSTASH_REDIS_REST_TOKEN': 'expired-token',
            'RL_EXPENSIVE_PER_MIN': '5',
            'RL_EXPENSIVE_GLOBAL_PER_MIN': '5',
        }
        req = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.43')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.requests.post', side_effect=ConnectionError('rest unreachable')), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            res = enforce_rate_limit(req, 'EXPENSIVE', 'repo_health_run', user_id='fallback-user')
        self.assertTrue(res.allowed, 'REDIS_URL fallback should enforce the limit instead of failing closed')
        self.assertEqual(res.backend, 'redis')

    def test_expensive_global_circuit_breaker_503(self):
        """Global expensive cap returns 503 with Retry-After via combined pipeline."""
        env = {
            **self._clean_rl_env(),
            'RL_EXPENSIVE_PER_MIN': '100',
            'RL_EXPENSIVE_GLOBAL_PER_MIN': '1',
        }
        req1 = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.41')
        req2 = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.42')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            self.assertTrue(enforce_rate_limit(req1, 'EXPENSIVE', 'repo_health_run', user_id='gcb-user-1').allowed)
            blocked = enforce_rate_limit(req2, 'EXPENSIVE', 'repo_health_run', user_id='gcb-user-2')
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.error_response.status_code, 503)
        self.assertIn('Retry-After', blocked.error_response)


class StoreErrorDiagnosticsTests(TestCase):
    """The sanitized store-error ring buffer must never leak URLs, tokens, passwords, or keys."""

    def setUp(self):
        reset_store_errors()

    def tearDown(self):
        reset_store_errors()

    def test_classifies_known_redis_errors(self):
        from apps.core.rate_limit import _classify_store_error

        cases = [
            (Exception("OOM command not allowed when used memory > 'maxmemory'."), 'OOM'),
            (Exception('ERR max daily request limit exceeded'), 'max_daily_request_limit_exceeded'),
            (Exception('ERR max requests limit exceeded'), 'max_requests_limit_exceeded'),
            (Exception('ERR max number of clients reached'), 'max_clients_reached'),
            (Exception('NOAUTH Authentication required.'), 'NOAUTH'),
            (Exception('WRONGPASS invalid username-password pair or user is disabled.'), 'WRONGPASS'),
            (Exception('READONLY You can not write against a read only replica.'), 'READONLY'),
            (Exception('Timeout reading from socket'), 'timeout'),
            (Exception('Connection reset by peer'), 'connection_reset'),
            (Exception('SSL: CERTIFICATE_VERIFY_FAILED certificate verify failed'), 'tls_error'),
            (ConnectionError('Redis client unavailable'), 'redis_unavailable'),
            (BrokenPipeError('secret://token@host'), 'BrokenPipeError'),
            (Exception('something totally different'), 'Exception'),
        ]
        for exc, expected in cases:
            self.assertEqual(_classify_store_error(exc), expected, str(exc))

    def test_unmatched_exception_subclass_sanitizes_and_never_leaks_secret(self):
        from apps.core.rate_limit import _classify_store_error, _record_store_error, get_recent_store_errors

        exc = BrokenPipeError('secret://token@host')
        self.assertEqual(_classify_store_error(exc), 'BrokenPipeError')

        _record_store_error(exc, path='redis_url', command='zset_pipeline')
        entry = get_recent_store_errors()[-1]
        self.assertEqual(entry['exception'], 'BrokenPipeError')
        self.assertEqual(entry['error'], 'BrokenPipeError')
        self.assertNotIn('secret', json.dumps(entry))
        self.assertNotIn('token', json.dumps(entry))
        self.assertNotIn('host', json.dumps(entry))

        # Invalid/unsafe class name falls back to 'other'.
        weird_cls = type('Bad$Name-With Spaces', (Exception,), {})
        self.assertEqual(_classify_store_error(weird_cls('no match here')), 'other')

    def test_redis_unavailable_error_label(self):
        from apps.core.rate_limit import _classify_store_error

        self.assertEqual(_classify_store_error(ConnectionError('Redis client unavailable')), 'redis_unavailable')

    def test_ring_buffer_keeps_only_last_five(self):
        from apps.core.rate_limit import _record_store_error, get_recent_store_errors

        for i in range(8):
            _record_store_error(Exception(f'ERR max requests limit exceeded {i}'), path='rest', command='zset_pipeline')
        errors = get_recent_store_errors()
        self.assertEqual(len(errors), 5)
        self.assertTrue(all(e['error'] == 'max_requests_limit_exceeded' for e in errors))

    def test_no_url_token_password_or_key_can_appear_in_output(self):
        from apps.core.rate_limit import _record_store_error, get_degraded_mode_state, get_recent_store_errors

        # Fake values are assembled at runtime so no literal key-like string lives in source.
        fake_password = 'super' + '-secret-password'
        fake_host = 'fluent' + '-mule-12345.upstash.io'
        fake_gh_token = 'gh' + 'p_' + 'abcdef1234567890'
        fake_jwt = 'eyJ' + 'hbGciOi.abc.def'
        fake_rest_token = 'upstash' + '_secret_value_123'
        poisoned = [
            ConnectionError(
                f'Error 111 connecting to rediss://default:{fake_password}@{fake_host}:6379. Connection refused.'
            ),
            Exception(f'WRONGPASS invalid username-password pair or user is disabled; presented {fake_gh_token}'),
            Exception(
                f'ERR max daily request limit exceeded; for rl:auth:u:deadbeef; bearer {fake_jwt}'
            ),
            Exception(f'OOM command not allowed; env value {fake_rest_token}'),
        ]
        for exc in poisoned:
            _record_store_error(exc, path='redis_url', command='zset_pipeline')

        errors = get_recent_store_errors()
        serialized = json.dumps(errors)
        for needle in (
            fake_password,
            fake_host,
            'upstash.io',
            'rediss://',
            fake_gh_token,
            fake_jwt,
            fake_rest_token,
            'deadbeef',
        ):
            self.assertNotIn(needle, serialized, f'leaked {needle}')

        # Every entry only carries whitelisted fields with fixed-shape values.
        for entry in errors:
            self.assertEqual(
                set(entry.keys()),
                {'exception', 'error', 'path', 'command', 'timestamp'},
            )
            self.assertIn(entry['path'], ('rest', 'redis_url'))
            self.assertIn(
                entry['error'],
                {
                    'OOM',
                    'max_daily_request_limit_exceeded',
                    'max_requests_limit_exceeded',
                    'max_request_size_exceeded',
                    'NOAUTH',
                    'WRONGPASS',
                    'READONLY',
                    'WRONGTYPE',
                    'NOPERM',
                    'connection_reset',
                    'connection_refused',
                    'dns_failure',
                    'tls_error',
                    'timeout',
                    'other',
                },
            )

        # Exposed through the same object /api/status returns.
        state = get_degraded_mode_state()
        self.assertIn('last_errors', state)
        self.assertEqual(len(state['last_errors']), 4)

    def test_structured_event_emitted_with_sanitized_fields(self):
        from apps.core.rate_limit import _record_store_error

        with self.assertLogs('apps.core.rate_limit', level='WARNING') as cm:
            _record_store_error(
                Exception('NOAUTH Authentication required. rediss://default:leak-me@host.upstash.io'),
                path='rest',
                command='zset_pipeline',
            )
        rec = next(r for r in cm.records if getattr(r, 'event', None) == 'rate_limit_store_error')
        self.assertEqual(rec.store_error, 'NOAUTH')
        self.assertEqual(rec.store_path, 'rest')
        self.assertEqual(rec.store_command, 'zset_pipeline')
        self.assertNotIn('leak-me', rec.getMessage())
        self.assertNotIn('upstash.io', rec.getMessage())


class InProcessAndBudgetTests(TestCase):
    """PUBLIC/GLOBAL run in process; the Redis budget drives warning/critical modes."""

    def setUp(self):
        reset_local_state()
        self.rf = RequestFactory()
        self.fake_redis = FakeRedisClient()

    def tearDown(self):
        reset_local_state()

    def _clean_rl_env(self):
        return {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }

    def test_public_and_global_use_no_redis_until_the_20th_request(self):
        env = {**self._clean_rl_env(), 'RL_PUBLIC_PER_MIN': '100', 'GUNICORN_WORKERS': '1'}
        req = self.rf.get('/api/status', REMOTE_ADDR='198.51.100.60')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            for _ in range(19):
                res = enforce_rate_limit(req, 'PUBLIC', 'status')
                self.assertTrue(res.allowed)
                self.assertEqual(res.backend, 'in_process')
            self.assertEqual(self.fake_redis.pipeline_executions, 0)
            # 20th request stays pure in-process (0 Redis pipelines).
            enforce_rate_limit(req, 'PUBLIC', 'status')
            self.assertEqual(self.fake_redis.pipeline_executions, 0)

            global_req = self.rf.get('/api/repos', REMOTE_ADDR='198.51.100.61')
            res_global = enforce_rate_limit(global_req, 'GLOBAL', 'global_api')
            self.assertTrue(res_global.allowed)
            self.assertEqual(res_global.backend, 'in_process')

    def test_budget_warning_switches_cheap_tiers_to_local_only(self):
        from apps.core.rate_limit import _note_budget_spend, get_redis_budget_state

        env = {**self._clean_rl_env(), 'RL_PUBLIC_PER_MIN': '100', 'RL_REDIS_DAILY_BUDGET': '100'}
        req = self.rf.get('/api/status', REMOTE_ADDR='198.51.100.62')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            with self.assertLogs('apps.core.rate_limit', level='WARNING') as cm:
                _note_budget_spend(70)
            events = [getattr(r, 'event', None) for r in cm.records]
            self.assertIn('rate_limit_budget_warning', events)
            state = get_redis_budget_state()
            self.assertEqual(state['mode'], 'warning')
            self.assertEqual(state['percent'], 70.0)

            # In warning mode the every-20th-request Redis sync is skipped.
            for _ in range(20):
                enforce_rate_limit(req, 'PUBLIC', 'status')
            self.assertEqual(self.fake_redis.pipeline_executions, 0)

    def test_budget_critical_serves_authenticated_expensive_via_degraded(self):
        from apps.core.rate_limit import _note_budget_spend, get_redis_budget_state

        env = {**self._clean_rl_env(), 'RL_REDIS_DAILY_BUDGET': '100'}
        req = self.rf.post('/api/agents/repo-health/run/', REMOTE_ADDR='198.51.100.63')
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0), \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('down')):
            _note_budget_spend(90)
            self.assertEqual(get_redis_budget_state()['mode'], 'critical')
            res = enforce_rate_limit(req, 'EXPENSIVE', 'repo_health_run', user_id='budget-user')
        self.assertTrue(res.allowed, 'Authenticated EXPENSIVE must be served (degraded), not 503, at 90%')
        self.assertEqual(res.backend, 'degraded')

    def test_clone_ban_negative_cache_and_trusted_uid_only_lookup(self):
        from apps.core.rate_limit import is_clone_banned

        with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            self.assertFalse(is_clone_banned('203.0.113.9', 'user-1', trusted=True))
            self.assertEqual(self.fake_redis.mget_calls, 1)
            # Trusted actor only checks the UID ban key, never the IP key.
            self.assertEqual(len(self.fake_redis.mget_keys[0]), 1)
            self.assertTrue(self.fake_redis.mget_keys[0][0].startswith('rl:clone_ban:'))

            # Cached "not banned" avoids the lookup for 60 seconds.
            self.assertFalse(is_clone_banned('203.0.113.9', 'user-1', trusted=True))
            self.assertEqual(self.fake_redis.mget_calls, 1)

            # After the 60s cache TTL the lookup happens again.
            with patch('apps.core.rate_limit.time.time', return_value=__import__('time').time() + 61):
                self.assertFalse(is_clone_banned('203.0.113.9', 'user-1', trusted=True))
            self.assertEqual(self.fake_redis.mget_calls, 2)

    def test_status_object_exposes_budget_without_secrets(self):
        from apps.core.rate_limit import get_degraded_mode_state

        state = get_degraded_mode_state()
        self.assertIn('redis_budget', state)
        self.assertEqual(
            set(state['redis_budget'].keys()),
            {'budget', 'used', 'percent', 'mode'},
        )


class StatusSnapshotTests(TestCase):
    """GET /api/status must cost zero Redis commands and the snapshot refreshes at most every 10 min."""

    def setUp(self):
        reset_local_state()
        from apps.core.status_snapshot import reset_status_snapshot

        reset_status_snapshot()
        from apps.core.throttling import PublicEndpointRateLimitMiddleware

        PublicEndpointRateLimitMiddleware.clear_fallback_history()

    def tearDown(self):
        reset_local_state()

    def test_api_status_makes_zero_redis_calls(self):
        from django.test import Client
        from apps.core.status_snapshot import get_status_snapshot

        with patch('apps.core.status_snapshot._collect') as collect_mock, \
             patch('apps.core.rate_limit._execute_window_checks') as exec_mock, \
             patch('apps.core.throttling.default_cache') as cache_mock, \
             patch('apps.core.redis_client.get_redis', side_effect=AssertionError('Redis touched')):
            resp = Client().get('/api/status')

        self.assertEqual(resp.status_code, 200)
        collect_mock.assert_not_called()
        exec_mock.assert_not_called()
        cache_mock.add.assert_not_called()
        cache_mock.incr.assert_not_called()

        data = resp.json()
        self.assertFalse(data['snapshot']['available'])
        self.assertEqual(data['providers']['nvidia'], {
            'status': 'unknown', 'used': None, 'cap': None, 'percent': None,
        })
        self.assertIsNone(data['usage']['highest_metric'])
        self.assertIn('rate_limit', data)
        self.assertFalse(get_status_snapshot()['available'])

    def test_api_status_stays_zero_redis_after_twenty_polls(self):
        from django.test import Client
        from apps.core.throttling import _AtomicFixedWindowCounter

        _AtomicFixedWindowCounter.clear()
        with patch('apps.core.throttling.default_cache') as cache_mock:
            for _ in range(20):
                resp = Client().get('/api/status')
                self.assertEqual(resp.status_code, 200)
        # public_status never syncs to Redis (sync_every=0).
        cache_mock.add.assert_not_called()
        cache_mock.incr.assert_not_called()

    def test_snapshot_refreshes_at_most_once_per_ten_minutes(self):
        from apps.core.status_snapshot import maybe_refresh

        with patch('apps.core.status_snapshot._collect', return_value={'available': True}) as collect_mock:
            self.assertTrue(maybe_refresh(now=1000.0))
            self.assertFalse(maybe_refresh(now=1300.0))
            self.assertFalse(maybe_refresh(now=1599.0))
            self.assertTrue(maybe_refresh(now=1601.0))
        self.assertEqual(collect_mock.call_count, 2)

    def test_snapshot_refreshes_only_after_a_successful_redis_pipeline(self):
        from apps.core.status_snapshot import get_status_snapshot
        from apps.core.throttling import GlobalApiRateLimitMiddleware
        from django.http import JsonResponse
        from django.test import RequestFactory

        rf = RequestFactory()
        fake_redis = FakeRedisClient()
        # Patch collect so no extra Redis reads happen during the refresh.
        with patch('apps.core.status_snapshot._collect', return_value={'available': True, 'marker': 'fresh'}):
            with patch('apps.core.redis_client.get_redis', return_value=fake_redis):
                enforce_rate_limit(rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.70'), 'AUTH', 'snap')
            self.assertTrue(get_status_snapshot()['available'])

        # A failing pipeline must not refresh the snapshot.
        from apps.core.status_snapshot import reset_status_snapshot
        reset_status_snapshot()
        with patch('apps.core.status_snapshot._collect') as collect_mock, \
             patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('down')):
            with self.assertLogs('apps.core.rate_limit', level='ERROR'):
                enforce_rate_limit(rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.71'), 'AUTH', 'snap2')
        collect_mock.assert_not_called()

        mw = GlobalApiRateLimitMiddleware(lambda r: JsonResponse({'ok': True}))
        with patch('apps.core.status_snapshot._collect') as collect_mock2:
            mw(rf.get('/api/repos', REMOTE_ADDR='198.51.100.72'))
        collect_mock2.assert_not_called()  # in-process tier: no Redis touch, no refresh


class RedisKeepaliveAndRetryTests(TestCase):
    """Verify TCP keepalive pool options, pool cleanup, and live ConnectionError retry."""

    def setUp(self):
        reset_local_state()
        from apps.core import redis_client

        redis_client.reset_redis_client()

    def tearDown(self):
        from apps.core import redis_client

        redis_client.reset_redis_client()
        reset_local_state()

    def test_get_redis_enables_keepalive_health_check_and_retry_on_timeout(self):
        import socket
        from apps.core import redis_client

        mock_pool = MagicMock()
        mock_client = MagicMock()
        mock_client.ping.return_value = True

        with patch('redis.ConnectionPool.from_url', return_value=mock_pool) as mock_from_url, \
             patch('redis.Redis', return_value=mock_client), \
             self.settings(REDIS_URL='redis://127.0.0.1:6379/0'):
            client = redis_client.get_redis()

        self.assertIs(client, mock_client)
        mock_from_url.assert_called_once()
        _args, kwargs = mock_from_url.call_args
        self.assertTrue(kwargs.get('socket_keepalive'))
        self.assertEqual(kwargs.get('health_check_interval'), 30)
        self.assertTrue(kwargs.get('retry_on_timeout'))

        expected_opts = {}
        if hasattr(socket, 'TCP_KEEPIDLE'):
            expected_opts[socket.TCP_KEEPIDLE] = 60
        if hasattr(socket, 'TCP_KEEPINTVL'):
            expected_opts[socket.TCP_KEEPINTVL] = 10
        if hasattr(socket, 'TCP_KEEPCNT'):
            expected_opts[socket.TCP_KEEPCNT] = 3
        if expected_opts:
            self.assertEqual(kwargs.get('socket_keepalive_options'), expected_opts)

        redis_client.reset_redis_client()
        mock_pool.disconnect.assert_called_once()

    def test_live_connection_error_on_pipeline_execute_resets_and_retries(self):
        from apps.core.rate_limit import _execute_window_checks, get_degraded_mode_state

        rf = RequestFactory()
        fake_redis = FakeRedisClient()
        failing_client = MagicMock()
        failing_pipe = MagicMock()
        failing_pipe.execute.side_effect = ConnectionError('broken socket')
        failing_client.pipeline.return_value = failing_pipe

        clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.redis_client.get_redis', side_effect=[failing_client, fake_redis]), \
             patch('apps.core.redis_client.reset_redis_client') as mock_reset, \
             patch('apps.core.rate_limit.time.sleep') as mock_sleep:
            counts, backend = _execute_window_checks([('rl:auth:retry_test', 60, 61)], 1700000000.0)
            self.assertEqual(counts, [1])
            self.assertEqual(backend, 'redis')
            mock_reset.assert_called_once()
            mock_sleep.assert_called_once()

        # Also verify end-to-end via enforce_rate_limit does not enter degraded mode.
        reset_local_state()
        req = rf.post('/api/pr-review/analyze/', REMOTE_ADDR='198.51.100.88')
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.rate_limit.is_clone_banned', return_value=False), \
             patch('apps.core.redis_client.get_redis', side_effect=[failing_client, fake_redis, fake_redis]), \
             patch('apps.core.redis_client.reset_redis_client') as mock_reset2, \
             patch('apps.core.rate_limit.time.sleep'):
            res = enforce_rate_limit(req, 'EXPENSIVE', 'pr_review_retry', user_id='retry-user')

        self.assertTrue(res.allowed)
        self.assertEqual(res.backend, 'redis')
        mock_reset2.assert_called_once()
        self.assertFalse(get_degraded_mode_state()['active'])

    def test_redis_exceptions_connection_error_also_resets_and_retries(self):
        from redis.exceptions import ConnectionError as RedisConnectionError
        from apps.core.rate_limit import _execute_window_checks

        fake_redis = FakeRedisClient()
        failing_client = MagicMock()
        failing_pipe = MagicMock()
        failing_pipe.execute.side_effect = RedisConnectionError('Error while reading from socket')
        failing_client.pipeline.return_value = failing_pipe

        clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.redis_client.get_redis', side_effect=[failing_client, fake_redis]), \
             patch('apps.core.redis_client.reset_redis_client') as mock_reset, \
             patch('apps.core.rate_limit.time.sleep'):
            counts, backend = _execute_window_checks([('rl:auth:retry_redis_exc', 60, 61)], 1700000000.0)

        self.assertEqual(counts, [1])
        self.assertEqual(backend, 'redis')
        mock_reset.assert_called_once()


class StoreCapCooldownTests(TestCase):
    """Tests for honest store_capped mode and 15-minute cooldown with single probe."""

    def setUp(self):
        reset_local_state()

    def tearDown(self):
        reset_local_state()

    def test_max_requests_limit_exceeded_sets_store_capped_and_skips_retries(self):
        from redis.exceptions import ResponseError
        from apps.core.rate_limit import (
            _STORE_CAP_COOLDOWN_SECONDS,
            _execute_window_checks,
            get_redis_budget_state,
        )

        failing_client = MagicMock()
        failing_pipe = MagicMock()
        failing_pipe.execute.side_effect = ResponseError('max requests limit exceeded')
        failing_client.pipeline.return_value = failing_pipe

        clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        now = 1700010000.0
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=failing_client) as mock_get_redis, \
             patch('apps.core.rate_limit.time.sleep') as mock_sleep:
            with self.assertRaises(ResponseError):
                _execute_window_checks([('rl:auth:cap_test', 60, 61)], now)
            # Only 1 attempt (no retry storm or backoff sleep).
            self.assertEqual(mock_get_redis.call_count, 1)
            mock_sleep.assert_not_called()

            # Budget mode is now honestly reported as store_capped.
            budget = get_redis_budget_state()
            self.assertEqual(budget['mode'], 'store_capped')

            # During the 15-minute cooldown, Redis is NOT touched again.
            with self.assertRaises(ConnectionError):
                _execute_window_checks([('rl:auth:cap_test', 60, 61)], now + _STORE_CAP_COOLDOWN_SECONDS - 1)
            self.assertEqual(mock_get_redis.call_count, 1)

    def test_single_probe_after_cooldown_clears_on_success(self):
        from redis.exceptions import ResponseError
        from apps.core import rate_limit
        from apps.core.rate_limit import (
            _STORE_CAP_COOLDOWN_SECONDS,
            _execute_window_checks,
            get_redis_budget_state,
        )

        fake_redis = FakeRedisClient()
        failing_client = MagicMock()
        failing_pipe = MagicMock()
        failing_pipe.execute.side_effect = ResponseError('max requests limit exceeded')
        failing_client.pipeline.return_value = failing_pipe

        clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        now = 1700020000.0
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=failing_client):
            with self.assertRaises(ResponseError):
                _execute_window_checks([('rl:auth:probe', 60, 61)], now)
        self.assertEqual(get_redis_budget_state()['mode'], 'store_capped')

        # After cooldown expires: exactly one probe allowed; concurrent caller skips Redis.
        self.assertTrue(rate_limit._check_store_cap_gate(now + _STORE_CAP_COOLDOWN_SECONDS))
        self.assertFalse(rate_limit._check_store_cap_gate(now + _STORE_CAP_COOLDOWN_SECONDS + 1))

        # Reset probing flag and run a real successful probe via _execute_window_checks.
        rate_limit._store_cap_probing = False
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=fake_redis):
            counts, backend = _execute_window_checks(
                [('rl:auth:probe', 60, 61)],
                now + _STORE_CAP_COOLDOWN_SECONDS + 2,
            )
        self.assertEqual(counts, [1])
        self.assertEqual(backend, 'redis')
        # Cooldown cleared; subsequent calls are allowed normally.
        self.assertFalse(rate_limit._store_cap_until > 0.0)

    def test_capped_store_uses_degraded_mode_for_authenticated_expensive(self):
        from apps.core.rate_limit import get_redis_budget_state

        rf = RequestFactory()
        failing_client = MagicMock()
        failing_pipe = MagicMock()
        failing_pipe.execute.side_effect = Exception('max requests limit exceeded')
        failing_client.pipeline.return_value = failing_pipe

        clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        req = rf.post('/api/pr-review/analyze/', REMOTE_ADDR='198.51.100.77')
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.rate_limit.is_clone_banned', return_value=False), \
             patch('apps.core.redis_client.get_redis', return_value=failing_client) as mock_get_redis, \
             patch('apps.core.rate_limit.time.time', return_value=1700030000.0):
            res1 = enforce_rate_limit(req, 'EXPENSIVE', 'pr_review_cap', user_id='cap-user')
            res2 = enforce_rate_limit(req, 'EXPENSIVE', 'pr_review_cap', user_id='cap-user')

        self.assertTrue(res1.allowed)
        self.assertEqual(res1.backend, 'degraded')
        self.assertFalse(res2.allowed)
        self.assertEqual(res2.error_response.status_code, 503)
        self.assertEqual(mock_get_redis.call_count, 1)
        self.assertEqual(get_redis_budget_state()['mode'], 'store_capped')


class EphemeralRedisAndSoftBudgetTests(TestCase):
    """Tests for 0-Redis in-process tiers, soft 70% budget, mid-run flush, and startup hydration."""

    def setUp(self):
        reset_local_state()

    def tearDown(self):
        reset_local_state()

    def test_default_redis_daily_budget_is_3000(self):
        from apps.core.rate_limit import get_redis_daily_budget

        clean_env = {k: v for k, v in os.environ.items() if k != 'RL_REDIS_DAILY_BUDGET'}
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(get_redis_daily_budget(), 3000)

    def test_public_global_and_abuse_counters_make_zero_redis_calls(self):
        from apps.core.rate_limit import _record_429_abuse

        rf = RequestFactory()
        clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.rate_limit.is_clone_banned', return_value=False), \
             patch('apps.core.redis_client.get_redis') as mock_get_redis:
            for i in range(45):
                req_pub = rf.get('/api/status', REMOTE_ADDR=f'198.51.100.{(i % 5) + 1}')
                enforce_rate_limit(req_pub, 'PUBLIC', 'status')
                req_glob = rf.get('/api/auth/me/', REMOTE_ADDR=f'198.51.100.{(i % 5) + 1}')
                enforce_rate_limit(req_glob, 'GLOBAL', 'me')
            with self.assertLogs('apps.core.rate_limit', level='WARNING'):
                for _ in range(21):
                    _record_429_abuse('PUBLIC', 'status', '198.51.100.9', None, 1700040000.0)

        mock_get_redis.assert_not_called()

    def test_webhook_shifts_to_in_process_above_70_percent_budget(self):
        from apps.core import rate_limit

        rf = RequestFactory()
        clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        clean_env['RL_REDIS_DAILY_BUDGET'] = '100'
        req = rf.post('/api/github/webhook/', REMOTE_ADDR='198.51.100.44')
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.rate_limit.is_clone_banned', return_value=False), \
             patch('apps.core.redis_client.get_redis') as mock_get_redis:
            rate_limit._note_budget_spend(75)  # 75% -> warning mode
            res = enforce_rate_limit(req, 'WEBHOOK', 'github_webhook')

        self.assertTrue(res.allowed)
        self.assertEqual(res.backend, 'in_process')
        mock_get_redis.assert_not_called()

    def test_bot_cadence_makes_zero_redis_calls(self):
        from apps.core.bot_heuristics import evaluate_bot_heuristics, reset_cadence_state

        reset_cadence_state()
        rf = RequestFactory()
        req = rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='198.51.100.55',
            HTTP_USER_AGENT='Mozilla/5.0 Chrome/130.0',
            HTTP_ORIGIN='https://code-sentinel-seven.vercel.app',
        )
        with patch('apps.core.redis_client.get_redis') as mock_get_redis:
            r1 = evaluate_bot_heuristics(req, user_id='u-cad', now=3000.0)
            r2 = evaluate_bot_heuristics(req, user_id='u-cad', now=3000.1)
        self.assertFalse(r1.flagged)
        self.assertTrue(r2.flagged)
        self.assertIn('rapid_cadence', r2.reasons)
        mock_get_redis.assert_not_called()
        reset_cadence_state()

    def test_mid_run_redis_flush_resets_counters_without_crash(self):
        rf = RequestFactory()
        fake_redis = FakeRedisClient()
        clean_env = {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }
        req = rf.post('/api/auth/session/', REMOTE_ADDR='198.51.100.66')
        with patch.dict(os.environ, clean_env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=fake_redis):
            r1 = enforce_rate_limit(req, 'AUTH', 'session')
            self.assertTrue(r1.allowed)
            # Simulate an ephemeral Render Key Value restart (empty store).
            fake_redis.store.clear()
            fake_redis.counters.clear()
            r2 = enforce_rate_limit(req, 'AUTH', 'session')
            self.assertTrue(r2.allowed)
            self.assertEqual(r2.backend, 'redis')
            self.assertEqual(r2.remaining, r2.limit - 1)

    def test_provider_quota_hydrates_from_firestore_once_per_day_no_writes(self):
        from apps.ai import provider_quota

        provider_quota.reset_local_provider_quota()
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {'nvidia': 42, 'gemini': 15}
        mock_client = MagicMock()
        mock_client.collection.return_value.document.return_value.get.return_value = mock_doc

        with patch('apps.ai.provider_quota.get_redis', return_value=None), \
             patch('apps.core.firestore_client._get_firestore_client', return_value=mock_client):
            c1 = provider_quota._read_provider_count('nvidia')
            c2 = provider_quota._read_provider_count('gemini')
            c3 = provider_quota._read_provider_count('nvidia')

        self.assertEqual(c1, 42)
        self.assertEqual(c2, 15)
        self.assertEqual(c3, 42)
        mock_client.collection.return_value.document.return_value.get.assert_called_once()
        mock_client.collection.return_value.document.return_value.set.assert_not_called()
        provider_quota.reset_local_provider_quota()


class RedisCloudFreeTierLimitsTests(TestCase):
    """Graceful handling for Redis Cloud rejected connections and max-client limits."""

    def setUp(self):
        reset_local_state()
        reset_degraded_mode()
        self.rf = RequestFactory()

    def tearDown(self):
        reset_local_state()
        reset_degraded_mode()

    def _clean_rl_env(self):
        return {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_') and not k.startswith('UPSTASH_REDIS_REST_')
        }

    def test_max_clients_reached_logs_exact_subtype_and_uses_degraded_mode(self):
        from redis.exceptions import ResponseError
        from apps.core.rate_limit import get_recent_store_errors

        failing_client = MagicMock()
        failing_pipe = MagicMock()
        secret_pw = 'cloud' + '-secret-pw-999'
        failing_pipe.execute.side_effect = ResponseError(
            f'ERR max number of clients reached rediss://default:{secret_pw}@redis-cloud.example:12345'
        )
        failing_client.pipeline.return_value = failing_pipe

        req = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='198.51.100.91')
        with patch.dict(os.environ, self._clean_rl_env(), clear=True), \
             patch('apps.core.rate_limit.is_clone_banned', return_value=False), \
             patch('apps.core.redis_client.get_redis', return_value=failing_client), \
             patch('apps.core.rate_limit.time.sleep'), \
             patch('apps.core.rate_limit.time.time', return_value=1700050000.0), \
             self.assertLogs('apps.core.rate_limit', level='WARNING') as cm:
            res1 = enforce_rate_limit(req, 'EXPENSIVE', 'pr_review_max_clients', user_id='rc-user-1')
            res2 = enforce_rate_limit(req, 'EXPENSIVE', 'pr_review_max_clients', user_id='rc-user-1')

        self.assertTrue(res1.allowed)
        self.assertEqual(res1.backend, 'degraded')
        self.assertFalse(res2.allowed)
        self.assertEqual(res2.backend, 'degraded')
        self.assertEqual(res2.error_response.status_code, 503)

        store_logs = [r for r in cm.records if getattr(r, 'event', None) == 'rate_limit_store_error']
        self.assertTrue(store_logs)
        for rec in store_logs:
            self.assertEqual(rec.store_error, 'max_clients_reached')
            self.assertNotIn(secret_pw, rec.getMessage())
            self.assertNotIn('redis-cloud.example', rec.getMessage())
            self.assertNotIn('rediss://', rec.getMessage())

        serialized = json.dumps(get_recent_store_errors())
        self.assertNotIn(secret_pw, serialized)
        self.assertNotIn('redis-cloud.example', serialized)
        self.assertNotIn('rediss://', serialized)

    def test_connection_refused_logs_exact_subtype_and_uses_degraded_mode(self):
        from apps.core.rate_limit import get_recent_store_errors

        secret_pw = 'refused' + '-secret-pw-888'
        exc = ConnectionError(
            f'Error 111 connecting to rediss://default:{secret_pw}@redis-cloud.example:12345. Connection refused.'
        )
        req = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='198.51.100.92')
        with patch.dict(os.environ, self._clean_rl_env(), clear=True), \
             patch('apps.core.rate_limit.is_clone_banned', return_value=False), \
             patch('apps.core.redis_client.get_redis', side_effect=exc), \
             patch('apps.core.rate_limit.time.sleep'), \
             patch('apps.core.rate_limit.time.time', return_value=1700051000.0), \
             self.assertLogs('apps.core.rate_limit', level='WARNING') as cm:
            res = enforce_rate_limit(req, 'EXPENSIVE', 'pr_review_refused', user_id='rc-user-2')

        self.assertTrue(res.allowed)
        self.assertEqual(res.backend, 'degraded')

        store_logs = [r for r in cm.records if getattr(r, 'event', None) == 'rate_limit_store_error']
        self.assertTrue(store_logs)
        for rec in store_logs:
            self.assertEqual(rec.store_error, 'connection_refused')
            self.assertNotIn(secret_pw, rec.getMessage())
            self.assertNotIn('redis-cloud.example', rec.getMessage())
            self.assertNotIn('rediss://', rec.getMessage())

        serialized = json.dumps(get_recent_store_errors())
        self.assertNotIn(secret_pw, serialized)
        self.assertNotIn('redis-cloud.example', serialized)
        self.assertNotIn('rediss://', serialized)
