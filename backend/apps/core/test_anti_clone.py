# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Comprehensive unit tests for anti-clone backend defenses."""
from __future__ import annotations

import json
import os
from unittest.mock import patch

from django.http import JsonResponse
from django.test import Client, RequestFactory, TestCase, override_settings

from apps.ai import ai_client
from apps.core.bot_heuristics import evaluate_bot_heuristics, get_bot_expensive_limit
from apps.core.client_integrity import (
    INTEGRITY_HEADER,
    enforce_client_integrity,
    extract_integrity_token,
    mint_integrity_token,
    should_refresh_token,
    verify_integrity_token,
)
from apps.core.honeypot_views import honeypot_view
from apps.core.rate_limit import (
    _hash_component,
    apply_rate_limit_headers,
    enforce_rate_limit,
    is_clone_banned,
    reset_local_state,
)
from apps.core.watermark import (
    build_trace_id,
    check_daily_output_cap,
    embed_zero_width_watermark,
    extract_zero_width_watermark,
    record_output_chars,
    strip_zero_width_watermark,
)


class _FakePipeline:
    """In-memory sorted-set pipeline matching rate_limit.py usage."""

    def __init__(self, zsets: dict[str, dict[str, int]]):
        self._zsets = zsets
        self._ops: list[tuple] = []

    def zremrangebyscore(self, key: str, min_score, max_score):
        self._ops.append(('zremrangebyscore', key, max_score))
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
                _, key, max_score = op
                zset = self._zsets.setdefault(key, {})
                max_val = float(max_score)
                stale = [m for m, s in zset.items() if float(s) <= max_val]
                for m in stale:
                    zset.pop(m, None)
                results.append(len(stale))
            elif name == 'zadd':
                _, key, mapping = op
                zset = self._zsets.setdefault(key, {})
                for member, score in mapping.items():
                    zset[member] = int(score)
                results.append(len(mapping))
            elif name == 'zcard':
                _, key = op
                results.append(len(self._zsets.get(key, {})))
            elif name == 'pexpire':
                results.append(1)
            elif name == 'incrby':
                _, key, amount = op
                self._zsets.setdefault(key, {})
                results.append(amount)
            elif name == 'expire':
                results.append(1)
        self._ops.clear()
        return results


class FakeRedis:
    """Full in-memory fake Redis supporting KV, TTL tracking, incrby, and zset pipelines."""

    def __init__(self):
        self.kv: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.zsets: dict[str, dict[str, int]] = {}

    def get(self, key: str):
        return self.kv.get(key)

    def mget(self, keys):
        return [self.kv.get(k) for k in keys]

    def setex(self, key: str, ttl: int, value):
        self.kv[key] = str(value)
        self.ttls[key] = int(ttl)
        return True

    def incr(self, key: str):
        val = int(self.kv.get(key, '0')) + 1
        self.kv[key] = str(val)
        return val

    def incrby(self, key: str, amount: int):
        val = int(self.kv.get(key, '0')) + int(amount)
        self.kv[key] = str(val)
        return val

    def expire(self, key: str, ttl: int):
        self.ttls[key] = int(ttl)
        return True

    def delete(self, *keys: str):
        removed = 0
        for key in keys:
            if key in self.kv:
                del self.kv[key]
                removed += 1
            if key in self.zsets:
                del self.zsets[key]
                removed += 1
        return removed

    def pipeline(self, transaction: bool = True):
        return _FakePipeline(self.zsets)


class ClientIntegrityTests(TestCase):
    """Tests for HMAC-signed client integrity tokens, enforcement, and silent refresh."""

    def setUp(self):
        reset_local_state()
        self.rf = RequestFactory()
        self.fake_redis = FakeRedis()

    def _clean_env(self):
        return {
            k: v for k, v in os.environ.items()
            if not k.startswith('RL_')
            and not k.startswith('UPSTASH_REDIS_REST_')
            and k != 'CLIENT_INTEGRITY_SECRET'
        }

    def test_mint_and_verify_valid_token_no_raw_pii(self):
        req = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='203.0.113.10')
        uid = 'firebase-uid-secret-123'
        now = 1700000000.0
        token = mint_integrity_token(req, uid, now=now)

        self.assertEqual(token.count('.'), 1)
        self.assertNotIn(uid, token)
        self.assertNotIn('203.0.113.10', token)

        valid, reason, payload = verify_integrity_token(token, req, uid, now=now + 60)
        self.assertTrue(valid)
        self.assertIsNone(reason)
        self.assertEqual(payload['exp'], int(now) + 900)
        self.assertFalse(should_refresh_token(payload, now=now + 60))

    def test_verify_rejects_tampered_expired_uid_and_ip_mismatch(self):
        req = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='203.0.113.10')
        now = 1700000000.0
        token = mint_integrity_token(req, 'user-a', ttl_seconds=600, now=now)

        # Tampered signature
        payload_b64, sig_b64 = token.split('.')
        tampered = f'{payload_b64}.{"A" if sig_b64[0] != "A" else "B"}{sig_b64[1:]}'
        valid, reason, _ = verify_integrity_token(tampered, req, 'user-a', now=now + 10)
        self.assertFalse(valid)
        self.assertEqual(reason, 'bad_signature')

        # Expired
        valid, reason, _ = verify_integrity_token(token, req, 'user-a', now=now + 600)
        self.assertFalse(valid)
        self.assertEqual(reason, 'expired')

        # UID mismatch
        valid, reason, _ = verify_integrity_token(token, req, 'user-b', now=now + 10)
        self.assertFalse(valid)
        self.assertEqual(reason, 'uid_mismatch')

        # IP mismatch
        other_ip_req = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='203.0.113.99')
        valid, reason, _ = verify_integrity_token(token, other_ip_req, 'user-a', now=now + 10)
        self.assertFalse(valid)
        self.assertEqual(reason, 'ip_mismatch')

        # Query param ignored (headers only)
        qp_req = self.rf.post(f'/api/pr-review/analyze/?token={token}', REMOTE_ADDR='203.0.113.10')
        self.assertEqual(extract_integrity_token(qp_req), '')

    @override_settings(REQUIRE_CLIENT_INTEGRITY=True, CLIENT_INTEGRITY_TTL_SECONDS=900)
    def test_enforce_returns_403_and_silent_refresh_header(self):
        now = 1700000000.0
        uid = 'user-enforce-1'

        # Missing token -> 403 INTEGRITY_TOKEN_REQUIRED
        req_missing = self.rf.post('/api/pr-review/analyze/', REMOTE_ADDR='203.0.113.20')
        with self.assertLogs('apps.core.client_integrity', level='WARNING'):
            err = enforce_client_integrity(req_missing, uid, now=now)
        self.assertIsNotNone(err)
        self.assertEqual(err.status_code, 403)
        self.assertEqual(json.loads(err.content)['code'], 'INTEGRITY_TOKEN_REQUIRED')

        # Invalid token -> 403 INTEGRITY_TOKEN_INVALID
        req_invalid = self.rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='203.0.113.20',
            HTTP_X_INTEGRITY_TOKEN='bad.token',
        )
        with self.assertLogs('apps.core.client_integrity', level='WARNING'):
            err_inv = enforce_client_integrity(req_invalid, uid, now=now)
        self.assertIsNotNone(err_inv)
        self.assertEqual(err_inv.status_code, 403)
        self.assertEqual(json.loads(err_inv.content)['code'], 'INTEGRITY_TOKEN_INVALID')

        # Valid token with < 5 min remaining -> allowed + silent refresh token attached
        token = mint_integrity_token(req_missing, uid, ttl_seconds=900, now=now)
        req_refresh = self.rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='203.0.113.20',
            HTTP_X_INTEGRITY_TOKEN=token,
            HTTP_USER_AGENT='Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
            HTTP_ORIGIN='https://code-sentinel-seven.vercel.app',
        )
        with patch.dict(os.environ, self._clean_env(), clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=now + 700):
            rl_res = enforce_rate_limit(req_refresh, 'EXPENSIVE', 'pr_review', user_id=uid)

        self.assertTrue(rl_res.allowed)
        self.assertIsNotNone(rl_res.integrity_refresh_token)
        self.assertNotEqual(rl_res.integrity_refresh_token, token)

        resp = JsonResponse({'ok': True})
        apply_rate_limit_headers(resp, rl_res)
        self.assertEqual(resp[INTEGRITY_HEADER], rl_res.integrity_refresh_token)

    def test_session_and_integrity_token_endpoints(self):
        client = Client()
        with patch.dict(os.environ, self._clean_env(), clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'uid-sess-1'}), \
             patch('apps.core.views.db.get_user', return_value={'githubLogin': 'octocat'}), \
             patch('apps.core.views.db.encrypt_github_token', return_value='enc'), \
             patch('apps.core.views.db.create_or_update_user', return_value=None):
            sess_resp = client.post(
                '/api/auth/session/',
                data=json.dumps({'firebase_token': 'tok-123', 'github_token': 'gh-123', 'github_login': 'octocat'}),
                content_type='application/json',
                REMOTE_ADDR='203.0.113.30',
            )
            self.assertEqual(sess_resp.status_code, 200)
            body = sess_resp.json()
            self.assertEqual(body['uid'], 'uid-sess-1')
            self.assertEqual(body['githubLogin'], 'octocat')
            self.assertIn('integrityToken', body)
            self.assertEqual(sess_resp[INTEGRITY_HEADER], body['integrityToken'])

            # GET /api/auth/integrity-token/ without auth -> 401
            unauth_resp = client.get('/api/auth/integrity-token/', REMOTE_ADDR='203.0.113.30')
            self.assertEqual(unauth_resp.status_code, 401)

            # GET /api/auth/integrity-token/ with auth -> 200 fresh token
            auth_resp = client.get(
                '/api/auth/integrity-token/',
                HTTP_AUTHORIZATION='Bearer valid-fb-token',
                REMOTE_ADDR='203.0.113.30',
            )
            self.assertEqual(auth_resp.status_code, 200)
            tok_body = auth_resp.json()
            self.assertIn('integrityToken', tok_body)
            self.assertEqual(auth_resp[INTEGRITY_HEADER], tok_body['integrityToken'])
            self.assertEqual(auth_resp['Cache-Control'], 'no-store')


class BotHeuristicsTests(TestCase):
    """Tests for soft bot heuristics scoring, logging, cadence check, and lowered rate limit."""

    def setUp(self):
        reset_local_state()
        self.rf = RequestFactory()
        self.fake_redis = FakeRedis()

    def test_legitimate_browser_not_flagged(self):
        req = self.rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='198.51.100.1',
            HTTP_USER_AGENT='Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0',
            HTTP_ORIGIN='https://code-sentinel-seven.vercel.app',
        )
        with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            r1 = evaluate_bot_heuristics(req, user_id='u-human', now=1000.0)
            r2 = evaluate_bot_heuristics(req, user_id='u-human', now=1001.5)
        self.assertFalse(r1.flagged)
        self.assertEqual(r1.score, 0)
        self.assertFalse(r2.flagged)

    def test_missing_origin_alone_not_flagged(self):
        req = self.rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='198.51.100.2',
            HTTP_USER_AGENT='Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)',
        )
        with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            res = evaluate_bot_heuristics(req, user_id='u-privacy', now=1000.0)
        self.assertFalse(res.flagged)
        self.assertEqual(res.reasons, ('missing_origin_and_referer',))

    def test_automation_ua_headless_and_rapid_cadence_flagged(self):
        bot_req = self.rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='198.51.100.3',
            HTTP_USER_AGENT='python-requests/2.31.0',
            HTTP_X_PLAYWRIGHT='1',
        )
        with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             self.assertLogs('apps.core.bot_heuristics', level='WARNING') as cm:
            res = evaluate_bot_heuristics(bot_req, user_id='u-bot-raw-id', now=1000.0)

        self.assertTrue(res.flagged)
        self.assertIn('automation_user_agent', res.reasons)
        self.assertIn('headless_header', res.reasons)
        self.assertIn('missing_origin_and_referer', res.reasons)
        log_record = next(r for r in cm.records if getattr(r, 'event', None) == 'bot_heuristic_triggered')
        self.assertNotIn('198.51.100.3', log_record.getMessage())
        self.assertNotIn('u-bot-raw-id', log_record.getMessage())

        # Rapid cadence (<300ms) flags otherwise normal browser
        browser_req = self.rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='198.51.100.4',
            HTTP_USER_AGENT='Mozilla/5.0 Chrome/130.0',
            HTTP_ORIGIN='https://code-sentinel-seven.vercel.app',
        )
        with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            first = evaluate_bot_heuristics(browser_req, user_id='u-fast', now=2000.0)
            with self.assertLogs('apps.core.bot_heuristics', level='WARNING'):
                second = evaluate_bot_heuristics(browser_req, user_id='u-fast', now=2000.1)
        self.assertFalse(first.flagged)
        self.assertTrue(second.flagged)
        self.assertIn('rapid_cadence', second.reasons)

    @override_settings(ENABLE_BOT_HEURISTICS=True, RL_BOT_EXPENSIVE_PER_MIN=2, REQUIRE_CLIENT_INTEGRITY=False)
    def test_enforce_rate_limit_lowers_limit_for_flagged_bot(self):
        bot_req = self.rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='198.51.100.5',
            HTTP_USER_AGENT='curl/8.5.0',
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith('RL_') and not k.startswith('UPSTASH_')}
        with patch.dict(os.environ, env, clear=True), \
             patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.core.rate_limit.time.time', return_value=1700000000.0):
            r1 = enforce_rate_limit(bot_req, 'EXPENSIVE', 'pr_review', user_id='u-curl')
            r2 = enforce_rate_limit(bot_req, 'EXPENSIVE', 'pr_review', user_id='u-curl')
            r3 = enforce_rate_limit(bot_req, 'EXPENSIVE', 'pr_review', user_id='u-curl')

        self.assertEqual(get_bot_expensive_limit(), 2)
        self.assertTrue(r1.allowed)
        self.assertEqual(r1.limit, 2)
        self.assertTrue(r2.allowed)
        self.assertFalse(r3.allowed)
        self.assertEqual(r3.error_response.status_code, 429)

    def test_cadence_check_fails_open_when_redis_down(self):
        req = self.rf.post(
            '/api/pr-review/analyze/',
            REMOTE_ADDR='198.51.100.6',
            HTTP_USER_AGENT='Mozilla/5.0 Chrome/130.0',
            HTTP_ORIGIN='https://code-sentinel-seven.vercel.app',
        )
        with patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')):
            res = evaluate_bot_heuristics(req, user_id='u-safe', now=1000.0)
        self.assertFalse(res.flagged)


class WatermarkTests(TestCase):
    """Tests for zero-width watermarking round-trip, JSON/code safety, and daily char cap."""

    def setUp(self):
        self.fake_redis = FakeRedis()

    @override_settings(ENABLE_OUTPUT_WATERMARK=True)
    def test_embed_extract_and_strip_round_trip(self):
        prose = 'Summary: no critical vulnerabilities detected in this pull request.'
        watermarked = embed_zero_width_watermark(prose, 'uid-wm-1', day='2026-12-20')

        self.assertNotEqual(watermarked, prose)
        self.assertTrue(watermarked.startswith(prose))
        extracted = extract_zero_width_watermark(watermarked)
        self.assertEqual(extracted, build_trace_id('uid-wm-1', day='2026-12-20'))
        self.assertNotEqual(extracted, build_trace_id('uid-wm-2', day='2026-12-20'))
        self.assertEqual(strip_zero_width_watermark(watermarked), prose)

    @override_settings(ENABLE_OUTPUT_WATERMARK=True)
    def test_skips_json_and_pure_code_blocks_and_respects_toggle(self):
        json_text = '{"findings": [], "score": 95}'
        self.assertEqual(embed_zero_width_watermark(json_text, 'uid-wm-1'), json_text)

        code_only = '```python\ndef add(a, b):\n    return a + b\n```'
        self.assertEqual(embed_zero_width_watermark(code_only, 'uid-wm-1'), code_only)

        mixed = 'Explanation line.\n```python\nprint("hi")\n```\nDone.'
        wm_mixed = embed_zero_width_watermark(mixed, 'uid-wm-1', day='2026-12-20')
        self.assertIn('```python\nprint("hi")\n```', wm_mixed)
        self.assertEqual(extract_zero_width_watermark(wm_mixed), build_trace_id('uid-wm-1', day='2026-12-20'))

        with override_settings(ENABLE_OUTPUT_WATERMARK=False):
            self.assertEqual(embed_zero_width_watermark('Plain text', 'uid-wm-1'), 'Plain text')

    @override_settings(ENABLE_OUTPUT_WATERMARK=True, AI_OUTPUT_DAILY_CHARS_PER_USER=50)
    def test_daily_output_char_cap_and_ai_client_integration(self):
        with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             patch('apps.ai.ai_client.get_redis', return_value=self.fake_redis):
            allowed, used, limit = check_daily_output_cap('uid-cap-1')
            self.assertTrue(allowed)
            self.assertEqual((used, limit), (0, 50))

            record_output_chars('uid-cap-1', 30)
            # Raw UID must not appear in Redis key
            self.assertFalse(any('uid-cap-1' in k for k in self.fake_redis.kv))

            with patch('apps.ai.ai_client._call_nvidia', return_value='{"ok": true}'):
                json_res = ai_client.generate_json('return json', uid='uid-cap-1')
            self.assertEqual(json_res['data'], {'ok': True})
            self.assertEqual(json_res['traceId'], build_trace_id('uid-cap-1'))

            with patch('apps.ai.ai_client._call_nvidia', return_value='x' * 30):
                prose_res = ai_client.generate('explain', uid='uid-cap-1')
            self.assertEqual(extract_zero_width_watermark(prose_res['content']), build_trace_id('uid-cap-1'))

            # Now total chars >= 50 -> next call blocked by AI_OUTPUT_CAP_EXCEEDED
            with self.assertRaises(ai_client.AIRateLimitError) as ctx:
                ai_client.generate('one more', uid='uid-cap-1')
            self.assertEqual(ctx.exception.code, 'AI_OUTPUT_CAP_EXCEEDED')

    def test_output_cap_fails_open_on_redis_error(self):
        with patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('down')):
            allowed, used, _limit = check_daily_output_cap('uid-open')
            self.assertTrue(allowed)
            self.assertEqual(used, 0)
            self.assertEqual(record_output_chars('uid-open', 100), 0)


class HoneypotTests(TestCase):
    """Tests for decoy honeypot endpoints, structured logging, temporary bans, and fail-open."""

    def setUp(self):
        reset_local_state()
        self.fake_redis = FakeRedis()
        self.rf = RequestFactory()
        self.client = Client()

    def test_honeypot_logs_sets_ban_returns_404_and_subsequent_calls_get_403(self):
        attacker_ip = '198.51.100.77'
        attacker_uid = 'probe-uid-secret'
        decoy_paths = (
            '/api/internal/export',
            '/api/internal/export/',
            '/api/admin/dump',
            '/api/admin/dump/',
            '/api/internal/config/',
            '/api/debug/env/',
        )

        # Verify all 6 routes are wired and return generic 404 (never revealing honeypot)
        from apps.core.rate_limit import reset_clone_ban_cache

        for path in decoy_paths:
            local_redis = FakeRedis()
            # Each route is checked in isolation: drop the in-process ban cache so the
            # previous probe's ban does not short-circuit this one with a 403.
            reset_clone_ban_cache()
            with patch('apps.core.redis_client.get_redis', return_value=local_redis), \
                 self.assertLogs('apps.core.honeypot_views', level='WARNING') as cm:
                resp = self.client.get(path, REMOTE_ADDR=attacker_ip)
            self.assertEqual(resp.status_code, 404, f'Failed on {path}')
            body = resp.json()
            self.assertEqual(body, {'error': True, 'message': 'Not found.', 'status_code': 404})
            self.assertNotIn('honeypot', resp.content.decode('utf-8').lower())

            rec = next(r for r in cm.records if getattr(r, 'event', None) == 'clone_probe_detected')
            self.assertNotIn(attacker_ip, rec.getMessage())
            self.assertEqual(rec.ip_hash, _hash_component(attacker_ip))
            self.assertIn(f'rl:clone_ban:{_hash_component(attacker_ip)}', local_redis.kv)
            self.assertEqual(local_redis.ttls[f'rl:clone_ban:{_hash_component(attacker_ip)}'], 3600)

        # Direct call with authenticated user bans both UID hash and IP hash -> enforce_rate_limit returns 403
        req = self.rf.post('/api/internal/export/', REMOTE_ADDR=attacker_ip)
        req.user_id = attacker_uid
        with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis), \
             self.assertLogs('apps.core.honeypot_views', level='WARNING'):
            hp_resp = honeypot_view(req)
        self.assertEqual(hp_resp.status_code, 404)

        with patch('apps.core.redis_client.get_redis', return_value=self.fake_redis):
            self.assertTrue(is_clone_banned(attacker_ip, None))
            self.assertTrue(is_clone_banned('203.0.113.5', attacker_uid))
            blocked = enforce_rate_limit(
                self.rf.get('/api/repos/', REMOTE_ADDR=attacker_ip),
                'GLOBAL',
                'repos_list',
            )
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.error_response.status_code, 403)
        self.assertEqual(json.loads(blocked.error_response.content), {'error': 'Access denied.'})

    def test_honeypot_and_ban_check_fail_open_when_redis_down(self):
        with patch('apps.core.redis_client.get_redis', side_effect=ConnectionError('redis down')), \
             self.assertLogs('apps.core.honeypot_views', level='WARNING'):
            resp = self.client.get('/api/debug/env/', REMOTE_ADDR='198.51.100.88')
            self.assertFalse(is_clone_banned('198.51.100.88', 'any-uid'))
        self.assertEqual(resp.status_code, 404)
