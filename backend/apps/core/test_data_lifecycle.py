# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Synthetic two-user data lifecycle tests covering export and deletion isolation
across Firestore, Realtime Database, Redis, and in-process caches.
"""
import fnmatch
import json
import time
from unittest.mock import MagicMock, patch
from django.test import Client, TestCase
from apps.core import firestore_client as db
from apps.core import redis_client
from apps.core import scan_utils
from apps.github_integration import services as gh_services


class _FakeDocSnapshot:
    def __init__(self, doc_id, data, tree_ref):
        self.id = doc_id
        self._data = data
        self.exists = data is not None
        self.reference = _FakeDocRef(tree_ref, doc_id)

    def to_dict(self):
        return dict(self._data) if isinstance(self._data, dict) else {}


class _FakeDocRef:
    def __init__(self, parent_dict, key):
        self._parent = parent_dict
        self._key = key

    def collection(self, name):
        node = self._parent.setdefault(self._key, {'data': {}, 'collections': {}})
        return _FakeCollectionRef(node['collections'], name)

    def collections(self):
        node = self._parent.get(self._key)
        if not node:
            return []
        return [_FakeCollectionRef(node['collections'], cname) for cname in list(node['collections'].keys())]

    def get(self):
        node = self._parent.get(self._key)
        if not node:
            return _FakeDocSnapshot(self._key, None, self._parent)
        return _FakeDocSnapshot(self._key, node.get('data'), self._parent)

    def set(self, data, merge=False):
        existing = self._parent.get(self._key)
        if merge and existing:
            existing['data'].update(data)
        else:
            colls = existing['collections'] if existing else {}
            self._parent[self._key] = {'data': dict(data), 'collections': colls}

    def delete(self):
        self._parent.pop(self._key, None)


class _FakeCollectionRef:
    def __init__(self, parent_dict, name):
        self._tree = parent_dict.setdefault(name, {})

    def document(self, doc_id):
        return _FakeDocRef(self._tree, str(doc_id))

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def stream(self):
        return [
            _FakeDocSnapshot(k, v.get('data'), self._tree)
            for k, v in list(self._tree.items())
        ]


class _FakeBatch:
    def __init__(self):
        self._ops = []

    def delete(self, ref):
        self._ops.append(ref)

    def commit(self):
        for ref in self._ops:
            ref.delete()
        self._ops.clear()


class _FakeFirestore:
    def __init__(self, store):
        self._store = store

    def collection(self, name):
        return _FakeCollectionRef(self._store, name)

    def batch(self):
        return _FakeBatch()


class _FakeRTDBRef:
    def __init__(self, store, parts=()):
        self._store = store
        self._parts = list(parts)

    def child(self, rel):
        extra = [p for p in rel.split('/') if p]
        return _FakeRTDBRef(self._store, self._parts + extra)

    def get(self):
        cur = self._store
        for part in self._parts:
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur

    def delete(self):
        if not self._parts:
            return
        cur = self._store
        for part in self._parts[:-1]:
            if not isinstance(cur, dict) or part not in cur:
                return
            cur = cur[part]
        if isinstance(cur, dict):
            cur.pop(self._parts[-1], None)


class _FakePipeline:
    def __init__(self, store):
        self._store = store
        self._ops = []

    def delete(self, key):
        self._ops.append(('delete', key))
        return self

    def zremrangebyscore(self, key, min_score, max_score):
        self._ops.append(('zremrangebyscore', key, max_score))
        return self

    def zadd(self, key, mapping):
        self._ops.append(('zadd', key, mapping))
        return self

    def zcard(self, key):
        self._ops.append(('zcard', key))
        return self

    def pexpire(self, key, ms):
        self._ops.append(('pexpire', key, ms))
        return self

    def incrby(self, key, amount):
        self._ops.append(('incrby', key, amount))
        return self

    def expire(self, key, ttl):
        self._ops.append(('expire', key, ttl))
        return self

    def execute(self):
        results = []
        for op in self._ops:
            kind = op[0]
            if kind == 'delete':
                results.append(1 if self._store.pop(op[1], None) is not None else 0)
            elif kind == 'zremrangebyscore':
                z = self._store.setdefault(op[1], {})
                if isinstance(z, dict):
                    rm = [m for m, sc in z.items() if sc <= op[2]]
                    for m in rm:
                        del z[m]
                    results.append(len(rm))
                else:
                    results.append(0)
            elif kind == 'zadd':
                z = self._store.setdefault(op[1], {})
                if isinstance(z, dict):
                    z.update(op[2])
                results.append(len(op[2]))
            elif kind == 'zcard':
                z = self._store.get(op[1], {})
                results.append(len(z) if isinstance(z, dict) else 0)
            elif kind == 'incrby':
                results.append(op[2])
            else:
                results.append(True)
        self._ops.clear()
        return results


class _FakeRedis:
    def __init__(self, store):
        self._store = store

    def ping(self):
        return True

    def get(self, key):
        return self._store.get(key)

    def setex(self, key, ttl, val):
        self._store[key] = val
        return True

    def delete(self, *keys):
        return sum(1 for k in keys if self._store.pop(k, None) is not None)

    def pipeline(self, transaction=True):
        return _FakePipeline(self._store)

    def scan_iter(self, match='*', count=100):
        for key in list(self._store.keys()):
            if fnmatch.fnmatch(key, match):
                yield key


def _build_user_tree(uid, login, encrypted_tok, repo_id, full_name):
    return {
        'data': {
            'githubLogin': login,
            'githubTokenEncrypted': encrypted_tok,
            'oauthScope': 'public_repo',
        },
        'collections': {
            'repos': {
                repo_id: {'data': {'fullName': full_name, 'connectedAt': '2026-12-06T00:00:00'}, 'collections': {}},
            },
            'consent_records': {
                '2026-12-06T00:00:00': {
                    'data': {
                        'essential': True,
                        'functional': True,
                        'analytics': False,
                        'timestamp': '2026-12-06T00:00:00',
                    },
                    'collections': {},
                },
            },
            'repo_data': {
                repo_id: {
                    'data': {},
                    'collections': {
                        'pr_reviews': {
                            '10': {'data': {'owner': uid, 'summary': f'PR review for {login}'}, 'collections': {}},
                        },
                        'docs': {
                            'readme_main': {'data': {'owner': uid, 'content': f'Docs for {login}'}, 'collections': {}},
                        },
                        'triage': {
                            '42': {'data': {'owner': uid, 'severity': 'high'}, 'collections': {}},
                        },
                        'tests': {
                            'test_app': {
                                'data': {'owner': uid, 'code': f'def test_{login}(): pass'},
                                'collections': {},
                            },
                        },
                        'health_reports': {
                            'health_1': {
                                'data': {'owner': uid, 'healthSummary': f'Health {login}'},
                                'collections': {},
                            },
                        },
                        'security_scans': {'10': {'data': {'owner': uid, 'riskScore': 15}, 'collections': {}}},
                        'dep_health': {'latest': {'data': {'owner': uid, 'grade': 'A'}, 'collections': {}}},
                        'coverage_gaps': {'10': {'data': {'owner': uid, 'gapScore': 10}, 'collections': {}}},
                        'breaking_changes': {'10': {'data': {'owner': uid, 'verdict': 'Safe'}, 'collections': {}}},
                    },
                },
            },
        },
    }


class DataLifecycleIsolationTests(TestCase):
    """Prove export and account deletion isolate User A from User B across all stores."""

    def setUp(self):
        with db._user_doc_cache_lock:
            db._user_doc_cache.clear()
        with db._user_repos_cache_lock:
            db._user_repos_cache.clear()
        with db._gh_token_cache_lock:
            db._gh_token_cache.clear()
        with gh_services._local_lock:
            gh_services._local_repo_cache.clear()
        scan_utils.reset_local_job_records()

        self.fs_store = {
            'users': {
                'user-a': _build_user_tree('user-a', 'alice', 'enc-alice-secret', 'alice_repo', 'alice/repo'),
                'user-b': _build_user_tree('user-b', 'bob', 'enc-bob-secret', 'bob_repo', 'bob/repo'),
            },
        }
        self.rtdb_store = {
            'job_status': {
                'user-a': {'alice_repo': {'job-a1': {'status': 'done', 'percent': 100}}},
                'user-b': {'bob_repo': {'job-b1': {'status': 'done', 'percent': 100}}},
            },
            'presence': {
                'alice_repo': {'user-a': {'online': True}, 'user-b': {'online': True}},
                'bob_repo': {'user-b': {'online': True}},
            },
        }
        self.redis_store = {
            'repos_swr:user-a': '{"repos":[{"id":"1","full_name":"alice/repo"}]}',
            'repos_lock:user-a': 'lock-a',
            'gh_enc_tok:user-a': '{"enc":"enc-alice-secret"}',
            'ai_cache:pr_review:user-a:alice/repo:10:sha1': '{"summary":"a"}',
            'ai_cache:docs:readme:user-a:alice/repo:tree1': '{"content":"a"}',
            'ai_cache:triage:user-a:alice/repo:42:ts1': '{"severity":"high"}',
            'ai_cache:tests:user-a:alice/repo:app.py:sha2:': '{"code":"a"}',
            'ai_cache:security_scan:user-a:alice/repo:10:sha1:ai=1': '{"riskScore":15}',
            'ai_cache:dep_health:user-a:alice/repo:main:sha1:ai=1': '{"grade":"A"}',
            'ai_cache:coverage_gap:user-a:alice/repo:10:sha1:ai=1': '{"gapScore":10}',
            'ai_cache:breaking_change:user-a:alice/repo:10:sha1:ai=1': '{"verdict":"Safe"}',
            'job_rec:user-a:alice_repo:job-a1': '{"status":"done"}',
            # Prefix-adjacent user and User B must remain untouched
            'ai_cache:pr_review:user-a2:other/repo:1:sha3': '{"summary":"a2"}',
            'job_rec:user-a2:other_repo:job-a2': '{"status":"done"}',
            'repos_swr:user-b': '{"repos":[{"id":"2","full_name":"bob/repo"}]}',
            'gh_enc_tok:user-b': '{"enc":"enc-bob-secret"}',
            'ai_cache:pr_review:user-b:bob/repo:10:sha9': '{"summary":"b"}',
            'job_rec:user-b:bob_repo:job-b1': '{"status":"done"}',
        }

        with db._gh_token_cache_lock:
            db._gh_token_cache['user-a'] = (time.time() + 60, 'gho_alice_plain')
            db._gh_token_cache['user-b'] = (time.time() + 60, 'gho_bob_plain')
        with gh_services._local_lock:
            gh_services._local_repo_cache['user-a'] = {'repos': [], 'expires_at': time.time() + 60}
            gh_services._local_repo_cache['user-b'] = {'repos': [], 'expires_at': time.time() + 60}
        with scan_utils._job_record_lock:
            scan_utils._local_job_records[('user-a', 'alice_repo', 'job-a1')] = {'status': 'done', 'uid': 'user-a'}
            scan_utils._local_job_records[('user-b', 'bob_repo', 'job-b1')] = {'status': 'done', 'uid': 'user-b'}

        self.fake_fs = _FakeFirestore(self.fs_store)
        self.fake_rtdb = _FakeRTDBRef(self.rtdb_store)
        self.fake_redis = _FakeRedis(self.redis_store)

    @staticmethod
    def _fake_verify(token, check_revoked=False):
        if token == 'tok-a':
            return {'uid': 'user-a'}
        if token == 'tok-b':
            return {'uid': 'user-b'}
        raise ValueError('Invalid token')

    def test_export_includes_all_nine_subcollections_and_never_leaks_user_b(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch.object(db, '_get_firestore_client', return_value=self.fake_fs):
            resp = Client().get('/api/auth/data/download/', HTTP_AUTHORIZATION='Bearer tok-a')

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['uid'], 'user-a')
        self.assertEqual(body['profile']['githubLogin'], 'alice')
        self.assertNotIn('githubTokenEncrypted', body['profile'])
        self.assertEqual(len(body['connectedRepos']), 1)
        self.assertEqual(body['connectedRepos'][0]['fullName'], 'alice/repo')
        self.assertEqual(len(body['consentRecords']), 1)

        expected_buckets = (
            'prReviews',
            'docs',
            'triageReports',
            'testScaffolds',
            'healthReports',
            'securityScans',
            'depHealthReports',
            'coverageGapReports',
            'breakingChangeReports',
        )
        for bucket in expected_buckets:
            self.assertEqual(len(body[bucket]), 1, f'Expected 1 record in {bucket}')
            self.assertEqual(body[bucket][0]['owner'], 'user-a')
            self.assertEqual(body[bucket][0]['repoId'], 'alice_repo')

        serialized = json.dumps(body)
        self.assertNotIn('user-b', serialized)
        self.assertNotIn('bob', serialized)
        self.assertNotIn('enc-alice-secret', serialized)
        self.assertNotIn('enc-bob-secret', serialized)

    def test_delete_clears_all_user_a_stores_without_touching_user_b_or_prefix_neighbor(self):
        fake_auth = MagicMock()
        fake_firebase_admin = MagicMock(auth=fake_auth)
        with self.settings(DEBUG=False), \
             patch.dict('sys.modules', {'firebase_admin': fake_firebase_admin, 'firebase_admin.auth': fake_auth}), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firebase_auth._get_firebase_app', return_value=object()), \
             patch.object(db, '_get_firestore_client', return_value=self.fake_fs), \
             patch.object(db, '_get_rtdb_ref', return_value=self.fake_rtdb), \
             patch.object(redis_client, '_redis_client', self.fake_redis), \
             patch.object(redis_client, 'get_redis', return_value=self.fake_redis), \
             patch.object(redis_client, '_redis_down_until', 0.0):
            resp = Client().delete('/api/auth/data/delete/', HTTP_AUTHORIZATION='Bearer tok-a')

        self.assertEqual(resp.status_code, 200)
        fake_auth.delete_user.assert_called_once_with('user-a')

        # Firestore User A gone; User B completely intact
        self.assertNotIn('user-a', self.fs_store['users'])
        self.assertIn('user-b', self.fs_store['users'])
        b_repo_colls = self.fs_store['users']['user-b']['collections']['repo_data']['bob_repo']['collections']
        self.assertEqual(len(b_repo_colls), 9)

        # RTDB User A gone; User B completely intact
        self.assertNotIn('user-a', self.rtdb_store['job_status'])
        self.assertNotIn('user-a', self.rtdb_store['presence']['alice_repo'])
        self.assertIn('user-b', self.rtdb_store['job_status'])
        self.assertIn('user-b', self.rtdb_store['presence']['alice_repo'])
        self.assertIn('user-b', self.rtdb_store['presence']['bob_repo'])

        # Redis User A keys gone; User B & prefix neighbor user-a2 intact
        user_a_keys = [k for k in self.redis_store if ':user-a:' in k or k.endswith(':user-a')]
        self.assertEqual(user_a_keys, [])
        self.assertIn('repos_swr:user-b', self.redis_store)
        self.assertIn('gh_enc_tok:user-b', self.redis_store)
        self.assertIn('ai_cache:pr_review:user-b:bob/repo:10:sha9', self.redis_store)
        self.assertIn('job_rec:user-b:bob_repo:job-b1', self.redis_store)
        self.assertIn('ai_cache:pr_review:user-a2:other/repo:1:sha3', self.redis_store)
        self.assertIn('job_rec:user-a2:other_repo:job-a2', self.redis_store)

        # In-memory caches cleared for User A, intact for User B
        self.assertNotIn('user-a', db._gh_token_cache)
        self.assertNotIn('user-a', gh_services._local_repo_cache)
        self.assertNotIn(('user-a', 'alice_repo', 'job-a1'), scan_utils._local_job_records)
        self.assertIn('user-b', db._gh_token_cache)
        self.assertIn('user-b', gh_services._local_repo_cache)
        self.assertIn(('user-b', 'bob_repo', 'job-b1'), scan_utils._local_job_records)

        # Post-deletion export for User A is empty while User B still exports cleanly
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch.object(db, '_get_firestore_client', return_value=self.fake_fs):
            after_a = Client().get('/api/auth/data/download/', HTTP_AUTHORIZATION='Bearer tok-a')
            after_b = Client().get('/api/auth/data/download/', HTTP_AUTHORIZATION='Bearer tok-b')

        self.assertEqual(after_a.status_code, 200)
        self.assertEqual(after_a.json()['profile'], {})
        self.assertEqual(after_a.json()['prReviews'], [])
        self.assertEqual(after_b.status_code, 200)
        self.assertEqual(after_b.json()['profile']['githubLogin'], 'bob')
        self.assertEqual(len(after_b.json()['prReviews']), 1)

    def test_unauthenticated_export_and_delete_rejected(self):
        with self.settings(DEBUG=False):
            dl_resp = Client().get('/api/auth/data/download/')
            del_resp = Client().delete('/api/auth/data/delete/')

        self.assertEqual(dl_resp.status_code, 401)
        self.assertEqual(del_resp.status_code, 401)
