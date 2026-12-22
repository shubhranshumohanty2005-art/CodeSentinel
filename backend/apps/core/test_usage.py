# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit and API tests for daily free-tier usage tracking, protective mode, and /api/status."""
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from django.test import Client, TestCase, override_settings

from apps.ai import ai_client
from apps.core import firestore_client as db
from apps.core import redis_client
from apps.core import usage
from apps.core.logging_utils import hash_uid


class _FakeRedis:
    """Minimal in-memory Redis mock supporting incr, incrby, expire, get, setex, delete."""

    def __init__(self):
        self.store = {}
        self.ttls = {}

    def ping(self):
        return True

    def incr(self, key):
        return self.incrby(key, 1)

    def incrby(self, key, amount):
        val = int(self.store.get(key, 0)) + int(amount)
        self.store[key] = str(val)
        return val

    def expire(self, key, seconds):
        self.ttls[key] = int(seconds)
        return True

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = value
        self.ttls[key] = int(ttl)
        return True

    def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0


class UsageTrackingAndProtectiveModeTests(TestCase):
    """Verify <80% normal, >=80% warning, >=95% protective mode, UID hashing, and fail-open."""

    def setUp(self):
        usage.reset_local_usage()
        ai_client.reset_all_circuits()
        ai_client._local_daily_budget.clear()
        with db._user_doc_cache_lock:
            db._user_doc_cache.clear()
        with db._user_repos_cache_lock:
            db._user_repos_cache.clear()

    def tearDown(self):
        usage.reset_local_usage()
        ai_client.reset_all_circuits()
        ai_client._local_daily_budget.clear()

    def test_normal_usage_below_80_percent_and_status_payload(self):
        fake_redis = _FakeRedis()
        with patch('apps.core.usage.get_redis', return_value=fake_redis):
            empty = usage.get_usage_status_summary()
            self.assertEqual(empty['max_percent'], 0.0)
            self.assertFalse(empty['warning'])
            self.assertFalse(empty['protective_mode'])
            self.assertIsNone(empty['highest_metric'])
            self.assertIsNone(empty['message'])

            usage.record_ai_call(200)          # 50.0% of 400
            usage.record_redis_commands(1000)  # ~6.0% of 16666
            usage.record_firestore_reads(5000) # 10.0% of 50000
            usage.record_firestore_writes(1000)  # 5.0% of 20000

            summary = usage.get_usage_status_summary()
            self.assertEqual(summary['max_percent'], 50.0)
            self.assertEqual(summary['highest_metric'], 'ai')
            self.assertFalse(summary['warning'])
            self.assertFalse(summary['protective_mode'])
            self.assertIsNone(summary['message'])
            self.assertEqual(summary['counts']['ai'], 200)
            self.assertEqual(summary['counts']['redis'], 1000)
            self.assertEqual(summary['counts']['firestore_reads'], 5000)
            self.assertEqual(summary['counts']['firestore_writes'], 1000)

            with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
                 patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
                 patch('apps.core.metrics.get_redis', return_value=fake_redis):
                # /api/status serves an in-process snapshot refreshed by real traffic.
                from apps.core import status_snapshot
                status_snapshot.reset_status_snapshot()
                status_snapshot.maybe_refresh(now=1700000000.0)
                resp = Client().get('/api/status')

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn('usage', body)
        self.assertEqual(body['usage']['max_percent'], 50.0)
        self.assertFalse(body['usage']['warning'])
        self.assertFalse(body['usage']['protective_mode'])

    def test_warning_flag_at_80_percent(self):
        fake_redis = _FakeRedis()
        with patch('apps.core.usage.get_redis', return_value=fake_redis):
            usage.record_firestore_writes(16000)  # 80.0% of 20000
            summary = usage.get_usage_status_summary()

            self.assertEqual(summary['max_percent'], 80.0)
            self.assertEqual(summary['highest_metric'], 'firestore_writes')
            self.assertTrue(summary['warning'])
            self.assertFalse(summary['protective_mode'])
            self.assertIsInstance(summary['message'], str)
            self.assertIn('operating normally', summary['message'].lower())

            with patch('apps.ai.ai_client.get_redis', return_value=fake_redis), \
                 patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
                 patch('apps.core.metrics.get_redis', return_value=fake_redis):
                from apps.core import status_snapshot
                status_snapshot.reset_status_snapshot()
                status_snapshot.maybe_refresh(now=1700000000.0)
                resp = Client().get('/api/status')

        self.assertEqual(resp.status_code, 200)
        status_usage = resp.json()['usage']
        self.assertTrue(status_usage['warning'])
        self.assertFalse(status_usage['protective_mode'])
        self.assertEqual(status_usage['highest_metric'], 'firestore_writes')
        self.assertTrue(status_usage['message'])

    @override_settings(
        NVIDIA_API_KEY='test-nvidia',
        GEMINI_API_KEY='test-gemini',
        GROQ_API_KEY='test-groq',
    )
    def test_protective_mode_at_95_percent_caps_ai_tokens_and_updates_status(self):
        fake_redis = _FakeRedis()
        with patch('apps.core.usage.get_redis', return_value=fake_redis), \
             patch('apps.ai.ai_client.get_redis', return_value=fake_redis):
            usage.record_ai_call(380)  # 95.0% of 400
            summary = usage.get_usage_status_summary()

            self.assertEqual(summary['max_percent'], 95.0)
            self.assertTrue(summary['warning'])
            self.assertTrue(summary['protective_mode'])
            self.assertEqual(summary['highest_metric'], 'ai')
            self.assertIn('protective mode', summary['message'].lower())

            with patch('apps.ai.ai_client._call_nvidia', return_value='concise ok') as mock_nvidia:
                res = ai_client.generate('review diff', system='be concise')

            self.assertEqual(res['content'], 'concise ok')
            self.assertEqual(mock_nvidia.call_args.kwargs['max_tokens'], 1024)

            # Verify actual provider helpers honor the shortened max_tokens cap in protective mode
            mock_openai_client = MagicMock()
            mock_openai_client.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='nvidia short'))]
            )
            with patch('apps.ai.ai_client._get_nvidia_client', return_value=mock_openai_client):
                ai_client._call_nvidia('hello')
            self.assertEqual(
                mock_openai_client.chat.completions.create.call_args.kwargs['max_tokens'],
                1024,
            )

            with patch('apps.ai.provider_quota.get_redis', return_value=fake_redis), \
                 patch('apps.core.metrics.get_redis', return_value=fake_redis):
                from apps.core import status_snapshot
                status_snapshot.reset_status_snapshot()
                status_snapshot.maybe_refresh(now=1700000000.0)
                resp = Client().get('/api/status')

        self.assertEqual(resp.status_code, 200)
        status_usage = resp.json()['usage']
        self.assertTrue(status_usage['warning'])
        self.assertTrue(status_usage['protective_mode'])
        self.assertGreaterEqual(status_usage['max_percent'], 95.0)
        self.assertIn('protective mode', status_usage['message'].lower())

    def test_actor_tracking_hashes_uid_and_sets_48h_ttl(self):
        fake_redis = _FakeRedis()
        raw_uid = 'firebase-raw-uid-sensitive-12345'
        expected_hash = hash_uid(raw_uid)

        with patch('apps.core.usage.get_redis', return_value=fake_redis):
            usage.record_ai_call(uid=raw_uid)
            usage.record_firestore_reads(3, uid=raw_uid)

            self.assertEqual(usage.get_actor_daily_usage('ai_calls', raw_uid), 1)
            self.assertEqual(usage.get_actor_daily_usage('firestore_reads', raw_uid), 3)

        all_keys = list(fake_redis.store.keys())
        self.assertTrue(any(expected_hash in k for k in all_keys))
        self.assertFalse(any(raw_uid in k for k in all_keys))
        for key in all_keys:
            self.assertEqual(fake_redis.ttls.get(key), 48 * 3600)

    def test_redis_failure_fails_open_and_wrapper_avoids_recursion(self):
        from apps.core import status_snapshot

        status_snapshot.reset_status_snapshot()
        broken_redis = MagicMock()
        broken_redis.incr.side_effect = RuntimeError('ERR max requests limit exceeded')
        broken_redis.incrby.side_effect = RuntimeError('ERR max requests limit exceeded')
        broken_redis.get.side_effect = RuntimeError('ERR max requests limit exceeded')
        broken_redis.setex.side_effect = RuntimeError('ERR max requests limit exceeded')

        with patch('apps.core.usage.get_redis', return_value=broken_redis), \
             patch('apps.ai.ai_client.get_redis', return_value=broken_redis), \
             patch('apps.core.metrics.get_redis', return_value=broken_redis):
            usage.record_ai_call(4)
            usage.record_redis_commands(10)
            summary = usage.get_usage_status_summary()
            self.assertEqual(summary['counts']['ai'], 4)
            self.assertEqual(summary['counts']['redis'], 10)
            self.assertFalse(usage.is_protective_mode())

            resp = Client().get('/api/status')
            self.assertEqual(resp.status_code, 200)
            # With a broken Redis no snapshot can be collected: status reports unknown fields.
            self.assertEqual(resp.json()['usage']['counts'], {})

        # Verify redis_client wrappers record commands without recursive INCR loops
        usage.reset_local_usage()
        healthy_redis = _FakeRedis()
        with patch.object(redis_client, '_redis_client', healthy_redis), \
             patch.object(redis_client, '_redis_down_until', 0.0), \
             patch('apps.core.usage.get_redis', return_value=healthy_redis):
            self.assertTrue(redis_client.cache_set_json('k:1', {'ok': True}, 60))
            self.assertEqual(redis_client.cache_get_json('k:1'), {'ok': True})
            self.assertIsNone(redis_client.cache_get_json('k:missing'))
            self.assertTrue(redis_client.cache_delete('k:1'))

            self.assertEqual(usage.get_daily_usage('redis_commands'), 4)

    def test_firestore_client_records_reads_and_writes(self):
        fake_redis = _FakeRedis()
        user_snap = SimpleNamespace(exists=True, to_dict=lambda: {'uid': 'fs-u1', 'displayName': 'Ada'})
        user_doc_ref = MagicMock()
        user_doc_ref.get.return_value = user_snap
        mock_fs = MagicMock()
        mock_fs.collection.return_value.document.return_value = user_doc_ref

        with patch('apps.core.usage.get_redis', return_value=fake_redis), \
             patch.object(db, '_get_firestore_client', return_value=mock_fs):
            doc = db.get_user('fs-u1')
            self.assertEqual(doc['displayName'], 'Ada')
            self.assertTrue(db.create_or_update_user('fs-u1', {'displayName': 'Ada L.'}))

            self.assertEqual(usage.get_daily_usage('firestore_reads'), 1)
            self.assertEqual(usage.get_daily_usage('firestore_writes'), 1)
            self.assertEqual(usage.get_actor_daily_usage('firestore_reads', 'fs-u1'), 1)
            self.assertEqual(usage.get_actor_daily_usage('firestore_writes', 'fs-u1'), 1)

    def test_invalid_metric_and_env_override_behavior(self):
        with self.assertRaises(ValueError):
            usage.record_usage('unknown_metric')
        with self.assertRaises(ValueError):
            usage.get_daily_usage('unknown_metric')

        with patch.dict(os.environ, {'AI_DAILY_GLOBAL_BUDGET': '10'}), \
             patch('apps.core.usage.get_redis', return_value=None):
            usage.record_ai_call(8)
            summary = usage.get_usage_status_summary()
            self.assertEqual(summary['limits']['ai'], 10)
            self.assertEqual(summary['percentages']['ai'], 80.0)
            self.assertTrue(summary['warning'])
            self.assertFalse(summary['protective_mode'])
