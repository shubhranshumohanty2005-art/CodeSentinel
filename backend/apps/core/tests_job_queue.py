# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for the Redis-backed background job queue and queue API endpoints."""
from __future__ import annotations

import json
import os
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import uuid

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIClient

from apps.core import job_queue
from apps.core.rate_limit import RateLimitResult


class _FakeRedis:
    """Minimal stateful Redis double covering strings, lists, zsets, TTLs, and NX."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kv: dict[str, str] = {}
        self._lists: dict[str, list[str]] = {}
        self._zsets: dict[str, dict[str, float]] = {}
        self._expires: dict[str, float] = {}
        self.now = time.time()

    def _purge_if_expired(self, key: str) -> None:
        exp = self._expires.get(key)
        if exp is not None and exp <= self.now:
            self._kv.pop(key, None)
            self._lists.pop(key, None)
            self._zsets.pop(key, None)
            self._expires.pop(key, None)

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        with self._lock:
            self._purge_if_expired(key)
            if nx and key in self._kv:
                return False
            self._kv[key] = str(value)
            if ex is not None:
                self._expires[key] = self.now + int(ex)
            else:
                self._expires.pop(key, None)
            return True

    def get(self, key: str) -> str | None:
        with self._lock:
            self._purge_if_expired(key)
            return self._kv.get(key)

    def delete(self, key: str) -> int:
        with self._lock:
            removed = 0
            for store in (self._kv, self._lists, self._zsets):
                if key in store:
                    store.pop(key, None)
                    removed = 1
            self._expires.pop(key, None)
            return removed

    def expire(self, key: str, seconds: int) -> bool:
        with self._lock:
            self._purge_if_expired(key)
            if key in self._kv or key in self._lists or key in self._zsets:
                self._expires[key] = self.now + int(seconds)
                return True
            return False

    def ttl(self, key: str) -> int:
        with self._lock:
            self._purge_if_expired(key)
            if key not in self._kv and key not in self._lists and key not in self._zsets:
                return -2
            exp = self._expires.get(key)
            if exp is None:
                return -1
            return max(0, int(exp - self.now))

    def rpush(self, key: str, value: str) -> int:
        with self._lock:
            self._purge_if_expired(key)
            lst = self._lists.setdefault(key, [])
            lst.append(str(value))
            return len(lst)

    def lpop(self, key: str) -> str | None:
        with self._lock:
            self._purge_if_expired(key)
            lst = self._lists.get(key)
            if not lst:
                return None
            item = lst.pop(0)
            if not lst:
                self._lists.pop(key, None)
                self._expires.pop(key, None)
            return item

    def llen(self, key: str) -> int:
        with self._lock:
            self._purge_if_expired(key)
            return len(self._lists.get(key, []))

    def lrange(self, key: str, start: int, stop: int) -> list[str]:
        with self._lock:
            self._purge_if_expired(key)
            lst = self._lists.get(key, [])
            if stop == -1:
                return list(lst[start:])
            return list(lst[start:stop + 1])

    def ltrim(self, key: str, start: int, stop: int) -> bool:
        with self._lock:
            self._purge_if_expired(key)
            lst = self._lists.get(key)
            if lst is None:
                return True
            if stop == -1:
                trimmed = lst[start:]
            else:
                trimmed = lst[start:stop + 1]
            if trimmed:
                self._lists[key] = trimmed
            else:
                self._lists.pop(key, None)
            return True

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        with self._lock:
            self._purge_if_expired(key)
            zs = self._zsets.setdefault(key, {})
            added = 0
            for member, score in mapping.items():
                if member not in zs:
                    added += 1
                zs[str(member)] = float(score)
            return added

    def zrem(self, key: str, member: str) -> int:
        with self._lock:
            self._purge_if_expired(key)
            zs = self._zsets.get(key)
            if not zs or member not in zs:
                return 0
            zs.pop(member, None)
            if not zs:
                self._zsets.pop(key, None)
                self._expires.pop(key, None)
            return 1

    def zcard(self, key: str) -> int:
        with self._lock:
            self._purge_if_expired(key)
            return len(self._zsets.get(key, {}))

    def zrangebyscore(
        self,
        key: str,
        min_score: float | str,
        max_score: float | str,
        start: int | None = None,
        num: int | None = None,
    ) -> list[str]:
        with self._lock:
            self._purge_if_expired(key)
            zs = self._zsets.get(key, {})
            lo = float('-inf') if min_score == '-inf' else float(min_score)
            hi = float('inf') if max_score == '+inf' else float(max_score)
            matched = sorted(
                ((score, member) for member, score in zs.items() if lo <= score <= hi),
                key=lambda item: (item[0], item[1]),
            )
            members = [m for _, m in matched]
            if start is not None and num is not None:
                return members[start:start + num]
            return members

    def ping(self) -> bool:
        return True


class _FakeFirestore:
    """Minimal Firestore double recording writes to ``users/{uid}/queued_jobs/{job_id}``."""

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], dict] = {}
        self.write_count = 0

    def _get_firestore_client(self):
        return self

    def collection(self, name: str):
        assert name == 'users'
        return _UsersColl(self)

    def _record_fs_io(self, reads: int = 0, writes: int = 0, uid: str | None = None) -> None:
        return None


class _UsersColl:
    def __init__(self, store: _FakeFirestore) -> None:
        self._store = store

    def document(self, uid: str):
        return _UserDoc(self._store, uid)


class _UserDoc:
    def __init__(self, store: _FakeFirestore, uid: str) -> None:
        self._store = store
        self._uid = uid

    def collection(self, name: str):
        assert name == 'queued_jobs'
        return _JobsColl(self._store, self._uid)


class _JobsColl:
    def __init__(self, store: _FakeFirestore, uid: str) -> None:
        self._store = store
        self._uid = uid

    def document(self, job_id: str):
        return _JobDoc(self._store, self._uid, job_id)


class _JobDoc:
    def __init__(self, store: _FakeFirestore, uid: str, job_id: str) -> None:
        self._store = store
        self._uid = uid
        self._job_id = job_id

    def set(self, data: dict, merge: bool = False) -> None:
        key = (self._uid, self._job_id)
        if merge and key in self._store.docs:
            merged = dict(self._store.docs[key])
            merged.update(data)
            self._store.docs[key] = merged
        else:
            self._store.docs[key] = dict(data)
        self._store.write_count += 1

    def get(self):
        snap = MagicMock()
        key = (self._uid, self._job_id)
        if key in self._store.docs:
            snap.exists = True
            snap.to_dict.return_value = dict(self._store.docs[key])
        else:
            snap.exists = False
            snap.to_dict.return_value = None
        return snap


def _allow_rl(*_args, **_kwargs) -> RateLimitResult:
    return RateLimitResult(
        allowed=True,
        limit=100,
        remaining=99,
        reset=int(time.time()) + 60,
        retry_after=0,
        tier='EXPENSIVE',
        backend='fake',
        error_response=None,
    )


class JobQueueUnitTests(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.redis = _FakeRedis()
        self.fs = _FakeFirestore()
        self.saved_handlers = dict(job_queue._handlers)

    def tearDown(self) -> None:
        job_queue._handlers.clear()
        job_queue._handlers.update(self.saved_handlers)
        job_queue.reset_worker_state()
        super().tearDown()

    def test_builtin_handlers_registered(self) -> None:
        for task in ('batch_repo_health', 'security_scan', 'dep_health', 'ai_summary'):
            self.assertIsNotNone(job_queue.get_handler(task))

    def test_enqueue_and_process_succeeds_with_firestore_transitions(self) -> None:
        seen = []

        def fake_handler(job: dict) -> dict:
            seen.append(job['job_id'])
            return {'repoId': job['repo_id'], 'status': 'ok'}

        job_queue.register_handler('dep_health', fake_handler)
        with patch('apps.core.firestore_client._get_firestore_client', return_value=self.fs):
            res = job_queue.enqueue_job(
                'dep_health',
                'user-1',
                repo_id='octo_demo',
                params={'repo': 'octo/demo', 'include_ai': False},
                client=self.redis,
                now=1000.0,
            )
            self.assertFalse(res['deduplicated'])
            self.assertEqual(res['status'], 'queued')
            job_id = res['job_id']
            self.assertEqual(res['poll_url'], f'/api/queue/jobs/{job_id}/')
            self.assertGreater(self.redis.ttl(job_queue.PENDING_KEY), 0)
            self.assertGreater(self.redis.ttl(f'{job_queue.JOB_KEY_PREFIX}{job_id}'), 0)

            processed = job_queue.process_one_job(client=self.redis, now=1001.0)
            self.assertIsNotNone(processed)
            self.assertEqual(processed['status'], 'completed')
            self.assertEqual(processed['attempt'], 1)
            self.assertEqual(processed['progress'], 100)
            self.assertEqual(processed['result_ref'], {'repoId': 'octo_demo', 'status': 'ok'})
            self.assertEqual(seen, [job_id])

            # 3 transitions written: queued -> running -> completed
            self.assertEqual(self.fs.write_count, 3)
            fs_doc = self.fs.docs[('user-1', job_id)]
            self.assertEqual(fs_doc['status'], 'completed')
            self.assertEqual(fs_doc['uid'], 'user-1')
            self.assertEqual(self.redis.zcard(job_queue.INFLIGHT_KEY), 0)

    def test_retry_exponential_backoff_then_dead_letter(self) -> None:
        env = {
            'JOB_QUEUE_MAX_RETRIES': '3',
            'JOB_QUEUE_RETRY_BASE_SECONDS': '5',
            'JOB_QUEUE_RETRY_MAX_BACKOFF_SECONDS': '60',
            'JOB_QUEUE_DLQ_MAX_LEN': '2',
        }

        def failing_handler(_job: dict) -> dict:
            raise RuntimeError('transient boom')

        job_queue.register_handler('security_scan', failing_handler)
        with patch.dict(os.environ, env), patch(
            'apps.core.firestore_client._get_firestore_client', return_value=self.fs
        ):
            self.assertEqual(job_queue.compute_backoff_seconds(1), 5.0)
            self.assertEqual(job_queue.compute_backoff_seconds(2), 10.0)
            self.assertEqual(job_queue.compute_backoff_seconds(3), 20.0)
            self.assertEqual(job_queue.compute_backoff_seconds(10), 60.0)

            res = job_queue.enqueue_job(
                'security_scan',
                'user-r',
                repo_id='octo_app',
                params={'repo': 'octo/app', 'pr_number': 7},
                client=self.redis,
                now=1000.0,
            )
            job_id = res['job_id']

            # Attempt 1 fails -> delayed by 5s (due at 1005.0)
            first = job_queue.process_one_job(client=self.redis, now=1000.0)
            self.assertEqual(first['status'], 'retrying')
            self.assertEqual(first['attempt'], 1)
            self.assertEqual(self.redis.zcard(job_queue.DELAYED_KEY), 1)
            self.assertGreater(self.redis.ttl(job_queue.DELAYED_KEY), 0)
            # Not due yet at 1004.0
            self.assertIsNone(job_queue.process_one_job(client=self.redis, now=1004.0))

            # Attempt 2 fails at 1005.0 -> delayed by 10s (due at 1015.0)
            second = job_queue.process_one_job(client=self.redis, now=1005.0)
            self.assertEqual(second['status'], 'retrying')
            self.assertEqual(second['attempt'], 2)
            self.assertIsNone(job_queue.process_one_job(client=self.redis, now=1014.0))

            # Attempt 3 fails at 1015.0 -> dead_letter in DLQ + Firestore
            third = job_queue.process_one_job(client=self.redis, now=1015.0)
            self.assertEqual(third['status'], 'dead_letter')
            self.assertEqual(third['attempt'], 3)
            self.assertIn('RuntimeError: transient boom', third['error'])
            self.assertEqual(self.redis.lrange(job_queue.DLQ_KEY, 0, -1), [job_id])
            self.assertGreater(self.redis.ttl(job_queue.DLQ_KEY), 0)
            self.assertEqual(self.fs.docs[('user-r', job_id)]['status'], 'dead_letter')

            # DLQ cap via LTRIM keeps at most 2 entries
            for idx in range(2):
                extra = job_queue.enqueue_job(
                    'security_scan',
                    'user-r',
                    params={'repo': 'octo/app', 'pr_number': 10 + idx},
                    max_retries=1,
                    client=self.redis,
                    now=2000.0 + idx,
                )
                job_queue.process_one_job(client=self.redis, now=2000.0 + idx)
                last_id = extra['job_id']
            dlq_items = self.redis.lrange(job_queue.DLQ_KEY, 0, -1)
            self.assertEqual(len(dlq_items), 2)
            self.assertEqual(dlq_items[-1], last_id)

    def test_expired_inflight_lease_reclaimed_after_worker_crash(self) -> None:
        calls = []

        def recover_handler(job: dict) -> dict:
            calls.append(job['attempt'])
            return {'recovered': True}

        job_queue.register_handler('batch_repo_health', recover_handler)
        with patch.dict(os.environ, {'JOB_QUEUE_LEASE_SECONDS': '10'}), patch(
            'apps.core.firestore_client._get_firestore_client', return_value=self.fs
        ):
            res = job_queue.enqueue_job(
                'batch_repo_health',
                'user-c',
                repo_id='octo_repo',
                params={'repo': 'octo/repo'},
                client=self.redis,
                now=100.0,
            )
            job_id = res['job_id']

            # Simulate worker 1 claiming the job and crashing before completion.
            claimed = job_queue._atomic_claim(self.redis, 100.0, 10.0, 3600)
            self.assertEqual(claimed, job_id)
            self.assertEqual(self.redis.zcard(job_queue.INFLIGHT_KEY), 1)
            self.assertEqual(self.redis.llen(job_queue.PENDING_KEY), 0)

            # Before lease expiry, another worker cannot claim it.
            self.assertIsNone(job_queue.process_one_job(client=self.redis, now=105.0))

            # After lease expiry (t=111.0), job is reclaimed and completed.
            result = job_queue.process_one_job(client=self.redis, now=111.0)
            self.assertIsNotNone(result)
            self.assertEqual(result['job_id'], job_id)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(calls, [1])
            self.assertEqual(self.redis.zcard(job_queue.INFLIGHT_KEY), 0)

    def test_idempotency_deduplicates_per_user(self) -> None:
        with patch('apps.core.firestore_client._get_firestore_client', return_value=self.fs):
            first = job_queue.enqueue_job(
                'dep_health',
                'user-a',
                params={'repo': 'octo/repo', 'include_ai': False},
                idempotency_key='idem-123',
                client=self.redis,
                now=500.0,
            )
            second = job_queue.enqueue_job(
                'dep_health',
                'user-a',
                params={'repo': 'octo/repo', 'include_ai': False},
                idempotency_key='idem-123',
                client=self.redis,
                now=501.0,
            )
            other_user = job_queue.enqueue_job(
                'dep_health',
                'user-b',
                params={'repo': 'octo/repo', 'include_ai': False},
                idempotency_key='idem-123',
                client=self.redis,
                now=501.0,
            )
            self.assertFalse(first['deduplicated'])
            self.assertTrue(second['deduplicated'])
            self.assertEqual(first['job_id'], second['job_id'])
            self.assertFalse(other_user['deduplicated'])
            self.assertNotEqual(first['job_id'], other_user['job_id'])
            # Exactly 2 pending items: one for user-a, one for user-b.
            self.assertEqual(self.redis.llen(job_queue.PENDING_KEY), 2)

    def test_queue_full_raises_and_clears_idempotency_key(self) -> None:
        with patch.dict(os.environ, {'JOB_QUEUE_MAX_LEN': '1'}), patch(
            'apps.core.firestore_client._get_firestore_client', return_value=self.fs
        ):
            job_queue.enqueue_job(
                'dep_health',
                'user-1',
                params={'repo': 'octo/one', 'include_ai': False},
                client=self.redis,
            )
            with self.assertRaises(job_queue.QueueFullError):
                job_queue.enqueue_job(
                    'dep_health',
                    'user-1',
                    params={'repo': 'octo/two', 'include_ai': False},
                    idempotency_key='retry-later',
                    client=self.redis,
                )
            # Drain queue and ensure the rejected idempotency key was rolled back.
            job_queue.register_handler('dep_health', lambda _j: {'ok': True})
            job_queue.process_one_job(client=self.redis)
            retried = job_queue.enqueue_job(
                'dep_health',
                'user-1',
                params={'repo': 'octo/two', 'include_ai': False},
                idempotency_key='retry-later',
                client=self.redis,
            )
            self.assertFalse(retried['deduplicated'])

    def test_param_validation_rejects_secrets_raw_code_and_oversized_payload(self) -> None:
        with self.assertRaises(job_queue.QueueValidationError):
            job_queue.validate_job_params('unknown_task', {})
        with self.assertRaises(job_queue.QueueValidationError):
            job_queue.validate_job_params('security_scan', {'github_token': 'ghp_secret'})
        with self.assertRaises(job_queue.QueueValidationError):
            job_queue.validate_job_params('security_scan', {'diff': '+++ b/secret.py'})
        with patch.dict(os.environ, {'JOB_QUEUE_MAX_PAYLOAD_BYTES': '128'}):
            with self.assertRaises(job_queue.QueueValidationError):
                job_queue.validate_job_params('dep_health', {'repo': 'a/' + 'b' * 200})

    def test_start_queue_worker_once_prevents_duplicates(self) -> None:
        job_queue.reset_worker_state()
        with patch.dict(os.environ, {'ENABLE_JOB_QUEUE_WORKER': 'false'}):
            self.assertFalse(job_queue.start_queue_worker_once())

        with patch.dict(os.environ, {'ENABLE_JOB_QUEUE_WORKER': 'true', 'JOB_QUEUE_POLL_SECONDS': '0.5'}), patch(
            'apps.core.job_queue.sys.argv', ['gunicorn', 'codesentinel.wsgi:application']
        ), patch('apps.core.job_queue.process_one_job', return_value=None):
            started_first = job_queue.start_queue_worker_once()
            thread_ref = job_queue._worker_thread
            started_second = job_queue.start_queue_worker_once()
            self.assertTrue(started_first)
            self.assertFalse(started_second)
            self.assertIs(job_queue._worker_thread, thread_ref)
            self.assertIsNotNone(thread_ref)
            self.assertTrue(thread_ref.daemon)
            job_queue.stop_queue_worker(timeout=1.0)

    def test_fork_safety_and_no_prefork_thread(self) -> None:
        from django.apps import apps as django_apps
        from apps.core import redis_client

        core_config = django_apps.get_app_config('core')
        with patch('apps.core.job_queue.start_queue_worker_once') as mock_start, patch(
            'apps.core.logging_utils.init_sentry'
        ):
            core_config.ready()
        mock_start.assert_not_called()

        old_redis_lock = redis_client._lock
        redis_client._redis_client = object()
        redis_client._redis_pool = object()
        redis_client._redis_down_until = 999999.0
        redis_client._reset_after_fork()
        self.assertIsNot(redis_client._lock, old_redis_lock)
        self.assertIsNone(redis_client._redis_client)
        self.assertIsNone(redis_client._redis_pool)
        self.assertEqual(redis_client._redis_down_until, 0.0)

        old_worker_lock = job_queue._worker_lock
        job_queue._worker_pid = 12345
        job_queue._worker_thread = object()
        job_queue._reset_worker_after_fork()
        self.assertIsNot(job_queue._worker_lock, old_worker_lock)
        self.assertIsNone(job_queue._worker_pid)
        self.assertIsNone(job_queue._worker_thread)


@override_settings(DEBUG=True)
class QueueApiEndpointTests(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.redis = _FakeRedis()
        self.fs = _FakeFirestore()
        self.client = APIClient()

    def _auth_headers(self, uid: str) -> dict[str, str]:
        return {'HTTP_AUTHORIZATION': f'Bearer tok-{uid}'}

    def _verify_token(self, token: str, **_kwargs) -> dict:
        uid = token.removeprefix('tok-')
        return {'uid': uid}

    def test_post_enqueue_get_status_and_uid_isolation(self) -> None:
        with patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._verify_token), patch(
            'apps.core.queue_views.enforce_rate_limit', side_effect=_allow_rl
        ), patch('apps.core.job_queue.get_redis', return_value=self.redis), patch(
            'apps.core.firestore_client._get_firestore_client', return_value=self.fs
        ):
            resp = self.client.post(
                '/api/queue/jobs/',
                data={
                    'task_type': 'security_scan',
                    'repo_id': 'octo_demo',
                    'params': {'repo': 'octo/demo', 'pr_number': 42},
                    'idempotency_key': 'req-42',
                    'ai_consent': True,
                },
                format='json',
                **self._auth_headers('user-a'),
            )
            self.assertEqual(resp.status_code, 202)
            body = resp.json()
            self.assertEqual(body['status'], 'queued')
            self.assertFalse(body['deduplicated'])
            job_id = body['job_id']
            self.assertEqual(body['poll_url'], f'/api/queue/jobs/{job_id}/')

            # Duplicate submission returns existing job_id with deduplicated=True
            dup = self.client.post(
                '/api/queue/jobs/',
                data={
                    'task_type': 'security_scan',
                    'repo_id': 'octo_demo',
                    'params': {'repo': 'octo/demo', 'pr_number': 42},
                    'idempotency_key': 'req-42',
                    'ai_consent': True,
                },
                format='json',
                **self._auth_headers('user-a'),
            )
            self.assertEqual(dup.status_code, 202)
            self.assertTrue(dup.json()['deduplicated'])
            self.assertEqual(dup.json()['job_id'], job_id)

            # Owner can poll status (and idempotency hash is not leaked)
            status_a = self.client.get(f'/api/queue/jobs/{job_id}/', **self._auth_headers('user-a'))
            self.assertEqual(status_a.status_code, 200)
            self.assertEqual(status_a.json()['status'], 'queued')
            self.assertNotIn('idempotency_key', status_a.json())

            # Different user gets 404
            status_b = self.client.get(f'/api/queue/jobs/{job_id}/', **self._auth_headers('user-b'))
            self.assertEqual(status_b.status_code, 404)

            # Firestore fallback works when Redis key expires
            self.redis.delete(f'{job_queue.JOB_KEY_PREFIX}{job_id}')
            status_fs = self.client.get(f'/api/queue/jobs/{job_id}/', **self._auth_headers('user-a'))
            self.assertEqual(status_fs.status_code, 200)
            self.assertEqual(status_fs.json()['job_id'], job_id)
            status_fs_b = self.client.get(f'/api/queue/jobs/{job_id}/', **self._auth_headers('user-b'))
            self.assertEqual(status_fs_b.status_code, 404)

    def test_post_validation_errors_queue_full_and_redis_unavailable(self) -> None:
        with patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._verify_token), patch(
            'apps.core.queue_views.enforce_rate_limit', side_effect=_allow_rl
        ), patch('apps.core.job_queue.get_redis', return_value=self.redis), patch(
            'apps.core.firestore_client._get_firestore_client', return_value=self.fs
        ):
            # Unknown task_type -> 400
            bad_task = self.client.post(
                '/api/queue/jobs/',
                data={'task_type': 'drop_database', 'params': {}},
                format='json',
                **self._auth_headers('user-a'),
            )
            self.assertEqual(bad_task.status_code, 400)

            # Missing ai_consent for ai_summary -> 400
            no_consent = self.client.post(
                '/api/queue/jobs/',
                data={'task_type': 'ai_summary', 'params': {'repo': 'octo/demo'}},
                format='json',
                **self._auth_headers('user-a'),
            )
            self.assertEqual(no_consent.status_code, 400)
            self.assertEqual(no_consent.json()['code'], 'CONSENT_REQUIRED')

            # Oversized payload -> 400
            with patch.dict(os.environ, {'JOB_QUEUE_MAX_PAYLOAD_BYTES': '128'}):
                big = self.client.post(
                    '/api/queue/jobs/',
                    data={
                        'task_type': 'dep_health',
                        'params': {'repo': 'octo/' + 'x' * 220, 'include_ai': False},
                    },
                    format='json',
                    **self._auth_headers('user-a'),
                )
            self.assertEqual(big.status_code, 400)

            # Queue full -> 429
            with patch.dict(os.environ, {'JOB_QUEUE_MAX_LEN': '1'}):
                ok = self.client.post(
                    '/api/queue/jobs/',
                    data={'task_type': 'dep_health', 'params': {'repo': 'octo/one', 'include_ai': False}},
                    format='json',
                    **self._auth_headers('user-a'),
                )
                self.assertEqual(ok.status_code, 202)
                full = self.client.post(
                    '/api/queue/jobs/',
                    data={'task_type': 'dep_health', 'params': {'repo': 'octo/two', 'include_ai': False}},
                    format='json',
                    **self._auth_headers('user-a'),
                )
                self.assertEqual(full.status_code, 429)
                self.assertEqual(full.json()['code'], 'QUEUE_FULL')

        # Redis unavailable -> 503
        with patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._verify_token), patch(
            'apps.core.queue_views.enforce_rate_limit', side_effect=_allow_rl
        ), patch('apps.core.job_queue.get_redis', return_value=None):
            down = self.client.post(
                '/api/queue/jobs/',
                data={'task_type': 'dep_health', 'params': {'repo': 'octo/one', 'include_ai': False}},
                format='json',
                **self._auth_headers('user-a'),
            )
            self.assertEqual(down.status_code, 503)


@unittest.skipUnless(os.getenv('TEST_REDIS_URL'), 'TEST_REDIS_URL not configured')
class RealRedisJobQueueTests(SimpleTestCase):
    """End-to-end verification against a real Redis server executing Lua scripts."""

    def setUp(self) -> None:
        super().setUp()
        import redis

        self.redis = redis.Redis.from_url(os.environ['TEST_REDIS_URL'], decode_responses=True)
        self.redis.flushdb()
        self.fs = _FakeFirestore()
        self.saved_handlers = dict(job_queue._handlers)

    def tearDown(self) -> None:
        self.redis.flushdb()
        self.redis.close()
        job_queue._handlers.clear()
        job_queue._handlers.update(self.saved_handlers)
        super().tearDown()

    def test_real_redis_lua_enqueue_claim_reclaim_retry_dlq_and_ttls(self) -> None:
        env = {
            'JOB_QUEUE_MAX_LEN': '2',
            'JOB_QUEUE_MAX_RETRIES': '2',
            'JOB_QUEUE_RETRY_BASE_SECONDS': '1',
            'JOB_QUEUE_RETRY_MAX_BACKOFF_SECONDS': '5',
            'JOB_QUEUE_DLQ_MAX_LEN': '1',
        }
        job_queue.register_handler('dep_health', lambda job: {'ok': True, 'id': job['job_id']})

        with patch.dict(os.environ, env), patch(
            'apps.core.firestore_client._get_firestore_client', return_value=self.fs
        ):
            r1 = job_queue.enqueue_job(
                'dep_health',
                'real-u1',
                repo_id='octo_r1',
                params={'repo': 'octo/r1', 'include_ai': False},
                idempotency_key=f'idem-{uuid.uuid4().hex[:8]}',
                client=self.redis,
                now=1000.0,
            )
            r2 = job_queue.enqueue_job(
                'dep_health',
                'real-u1',
                repo_id='octo_r2',
                params={'repo': 'octo/r2', 'include_ai': False},
                client=self.redis,
                now=1000.0,
            )
            with self.assertRaises(job_queue.QueueFullError):
                job_queue.enqueue_job(
                    'dep_health',
                    'real-u1',
                    repo_id='octo_r3',
                    params={'repo': 'octo/r3', 'include_ai': False},
                    client=self.redis,
                    now=1000.0,
                )

            # Every key written so far has a positive TTL.
            self.assertGreater(self.redis.ttl(job_queue.PENDING_KEY), 0)
            self.assertGreater(self.redis.ttl(f"{job_queue.JOB_KEY_PREFIX}{r1['job_id']}"), 0)
            idem_keys = list(self.redis.scan_iter(match=f'{job_queue.IDEM_KEY_PREFIX}*'))
            self.assertEqual(len(idem_keys), 1)
            self.assertGreater(self.redis.ttl(idem_keys[0]), 0)

            # Simulate worker crash on r1: claim at t=1000 with lease 5s, reclaim at t=1006.
            claimed = job_queue._atomic_claim(self.redis, 1000.0, 5.0, 3600)
            self.assertEqual(claimed, r1['job_id'])
            self.assertGreater(self.redis.ttl(job_queue.INFLIGHT_KEY), 0)

            # Next claim at t=1002 picks r2 (r1 is still leased).
            done_r2 = job_queue.process_one_job(client=self.redis, now=1002.0)
            self.assertEqual(done_r2['job_id'], r2['job_id'])
            self.assertEqual(done_r2['status'], 'completed')

            # At t=1006, r1's expired lease is reclaimed and completed.
            done_r1 = job_queue.process_one_job(client=self.redis, now=1006.0)
            self.assertEqual(done_r1['job_id'], r1['job_id'])
            self.assertEqual(done_r1['status'], 'completed')
            raw = json.loads(self.redis.get(f"{job_queue.JOB_KEY_PREFIX}{r1['job_id']}"))
            self.assertEqual(raw['status'], 'completed')

            # Retry + DLQ path on real Redis
            def fail_always(_job: dict) -> dict:
                raise ValueError('bad input')

            job_queue.register_handler('security_scan', fail_always)
            bad = job_queue.enqueue_job(
                'security_scan',
                'real-u1',
                params={'repo': 'octo/bad', 'pr_number': 1},
                client=self.redis,
                now=2000.0,
            )
            step1 = job_queue.process_one_job(client=self.redis, now=2000.0)
            self.assertEqual(step1['status'], 'retrying')
            self.assertGreater(self.redis.ttl(job_queue.DELAYED_KEY), 0)
            self.assertIsNone(job_queue.process_one_job(client=self.redis, now=2000.5))
            step2 = job_queue.process_one_job(client=self.redis, now=2001.5)
            self.assertEqual(step2['status'], 'dead_letter')
            self.assertEqual(self.redis.lrange(job_queue.DLQ_KEY, 0, -1), [bad['job_id']])
            self.assertGreater(self.redis.ttl(job_queue.DLQ_KEY), 0)
