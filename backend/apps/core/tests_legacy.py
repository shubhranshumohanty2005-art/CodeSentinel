# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit tests for core middleware, timing instrumentation, and auth/cache helpers."""
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
from django.test import TestCase, Client
from apps.core.timing import timed, start_request_timings, clear_request_timings, _get_timings_list
from apps.core.firebase_auth import verify_firebase_token, clear_token_cache
from apps.core import firestore_client as db


class TimingMiddlewareTests(TestCase):
    """Verify Server-Timing and X-Response-Time-Ms headers are emitted."""

    def test_server_timing_header_on_health(self):
        client = Client()
        with patch('apps.core.redis_client.get_redis') as mock_redis, \
             patch('apps.core.firebase_auth._get_firebase_app') as mock_fb:
            response = client.get('/api/health')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertIn('Server-Timing', response)
        self.assertIn('total;dur=', response['Server-Timing'])
        self.assertIn('X-Response-Time-Ms', response)
        mock_redis.assert_not_called()
        mock_fb.assert_not_called()

    def test_timed_context_records_sub_calls(self):
        start_request_timings()
        try:
            with timed('github_api', desc='/user/repos'):
                pass
            timings = _get_timings_list()
            self.assertEqual(len(timings), 1)
            self.assertEqual(timings[0][0], 'github_api')
            self.assertEqual(timings[0][2], '/user/repos')
        finally:
            clear_request_timings()


class FirebaseAuthCacheTests(TestCase):
    """Verify Firebase ID token verification is cached by token hash."""

    def setUp(self):
        clear_token_cache()

    def test_verify_firebase_token_uses_l1_cache(self):
        fake_auth = MagicMock()
        fake_auth.verify_id_token.return_value = {'uid': 'u123', 'exp': time.time() + 600}
        fake_fb_module = SimpleNamespace(auth=fake_auth)

        with patch('apps.core.firebase_auth._get_firebase_app', return_value=object()), \
             patch('apps.core.firebase_auth.cache_get_json', return_value=None), \
             patch('apps.core.firebase_auth.cache_set_json', return_value=True), \
             patch.dict(sys.modules, {'firebase_admin': fake_fb_module}):
            first = verify_firebase_token('tok-abc')
            second = verify_firebase_token('tok-abc')

        self.assertEqual(first['uid'], 'u123')
        self.assertEqual(second['uid'], 'u123')
        fake_auth.verify_id_token.assert_called_once_with('tok-abc', clock_skew_seconds=10)

    def test_expired_cached_firebase_token_is_rejected(self):
        fake_auth = MagicMock()
        fake_auth.verify_id_token.return_value = {'uid': 'u123', 'exp': time.time() + 60}
        fake_fb_module = SimpleNamespace(auth=fake_auth)

        # Redis has an already-expired claim entry
        expired_claims = {'uid': 'u123', 'exp': time.time() - 5}
        with patch('apps.core.firebase_auth._get_firebase_app', return_value=object()), \
             patch('apps.core.firebase_auth.cache_get_json', return_value=expired_claims), \
             patch('apps.core.firebase_auth.cache_set_json', return_value=True), \
             patch.dict(sys.modules, {'firebase_admin': fake_fb_module}):
            res = verify_firebase_token('tok-expired')

        self.assertEqual(res['uid'], 'u123')
        fake_auth.verify_id_token.assert_called_once_with('tok-expired', clock_skew_seconds=10)

    def test_sensitive_route_enforces_check_revoked_and_evicts_cache(self):
        fake_auth = MagicMock()
        fake_auth.verify_id_token.side_effect = [
            {'uid': 'u123', 'exp': time.time() + 60},
            RuntimeError('Token revoked'),
        ]
        fake_fb_module = SimpleNamespace(auth=fake_auth)

        with patch('apps.core.firebase_auth._get_firebase_app', return_value=object()), \
             patch('apps.core.firebase_auth.cache_get_json', return_value=None), \
             patch('apps.core.firebase_auth.cache_set_json', return_value=True), \
             patch('apps.core.firebase_auth.cache_delete') as mock_del, \
             patch.dict(sys.modules, {'firebase_admin': fake_fb_module}):
            # First call populates 60s cache
            verify_firebase_token('tok-rev')
            # Second call with check_revoked=True bypasses cache and evicts on failure
            with self.assertRaises(RuntimeError):
                verify_firebase_token('tok-rev', check_revoked=True)

        self.assertEqual(fake_auth.verify_id_token.call_count, 2)
        self.assertEqual(
            fake_auth.verify_id_token.call_args_list[1][1],
            {'clock_skew_seconds': 10, 'check_revoked': True},
        )
        mock_del.assert_called_once()

        client = Client()
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u123'}) as mock_v, \
             patch('apps.core.data_views.db.create_or_update_user'), \
             patch('apps.github_integration.services.invalidate_user_repos_cache'):
            resp = client.post('/api/auth/data/disconnect-github/', HTTP_AUTHORIZATION='Bearer tok-abc')
        self.assertEqual(resp.status_code, 200)
        mock_v.assert_called_once_with('tok-abc', check_revoked=True)

    def test_firebase_credential_source_file_and_raw_env_fallback(self):
        import json
        import os
        import tempfile
        import apps.core.firebase_auth as fb_mod

        fake_creds = MagicMock()
        fake_creds.Certificate.return_value = 'cert-obj'
        fake_fb = SimpleNamespace(
            credentials=fake_creds,
            get_app=MagicMock(side_effect=ValueError('no app')),
            initialize_app=MagicMock(return_value='app-obj'),
        )

        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as tmp:
            json.dump({'type': 'service_account', 'project_id': 'p1', 'private_key_id': 'abcd1234efgh5678'}, tmp)
            tmp_path = tmp.name

        try:
            # 1) Existing file path wins
            fb_mod._firebase_app = None
            with self.settings(
                     FIREBASE_ADMIN_SDK_JSON_PATH=tmp_path,
                     FIREBASE_ADMIN_SDK_JSON='{"project_id":"p2"}',
                     FIREBASE_PROJECT_ID='p1',
                     FIREBASE_RTDB_URL='',
                 ), \
                 patch.dict(sys.modules, {'firebase_admin': fake_fb}), \
                 self.assertLogs('apps.core.firebase_auth', level='INFO') as cm:
                fb_mod._get_firebase_app()
            self.assertTrue(any('credential_source=file:FIREBASE_ADMIN_SDK_JSON_PATH' in m for m in cm.output))
            self.assertEqual(fb_mod.get_firebase_diagnostics().get('private_key_id'), 'abcd1234')
            fake_creds.Certificate.assert_called_with(tmp_path)

            # 2) Missing file path falls back to FIREBASE_ADMIN_SDK_JSON env var
            fb_mod._firebase_app = None
            fake_creds.Certificate.reset_mock()
            with self.settings(
                     FIREBASE_ADMIN_SDK_JSON_PATH='/nonexistent/sa.json',
                     FIREBASE_ADMIN_SDK_JSON='{"project_id":"p2","private_key_id":"z9y8x7w6v5u4"}',
                     FIREBASE_PROJECT_ID='p1',
                     FIREBASE_RTDB_URL='',
                 ), \
                 patch.dict(sys.modules, {'firebase_admin': fake_fb}), \
                 self.assertLogs('apps.core.firebase_auth', level='INFO') as cm:
                fb_mod._get_firebase_app()
            self.assertTrue(any('credential_source=env:FIREBASE_ADMIN_SDK_JSON' in m for m in cm.output))
            self.assertEqual(fb_mod.get_firebase_diagnostics().get('private_key_id'), 'z9y8x7w6')
            fake_creds.Certificate.assert_called_with({'project_id': 'p2', 'private_key_id': 'z9y8x7w6v5u4'})
        finally:
            fb_mod._firebase_app = None
            os.remove(tmp_path)


class RedisTlsTests(TestCase):
    """Verify rediss:// URLs configure TLS CA verification."""

    def test_rediss_url_passes_tls_ca_options(self):
        from apps.core import redis_client
        redis_client.reset_redis_client()
        fake_redis_mod = MagicMock()
        fake_client = MagicMock()
        fake_redis_mod.Redis.return_value = fake_client

        with self.settings(REDIS_URL='rediss://default:secret@example.upstash.io:6379'), \
             patch.dict(sys.modules, {'redis': fake_redis_mod}):
            client = redis_client.get_redis()

        self.assertIs(client, fake_client)
        _, kwargs = fake_redis_mod.ConnectionPool.from_url.call_args
        self.assertEqual(kwargs.get('ssl_cert_reqs'), 'required')
        fake_client.ping.assert_called_once()
        redis_client.reset_redis_client()


class GithubTokenCacheTests(TestCase):
    """Verify GitHub token lookup and Fernet decrypt are cached and invalidated."""

    def setUp(self):
        db.invalidate_github_token_cache('u-cache-test')

    def test_get_github_token_cached_and_invalidated(self):
        from cryptography.fernet import Fernet
        key = Fernet.generate_key().decode()
        with self.settings(FIELD_ENCRYPTION_KEY=key):
            encrypted = db.encrypt_github_token('ghp_secret123')
            with patch('apps.core.firestore_client.cache_get_json', return_value=None), \
                 patch('apps.core.firestore_client.cache_set_json', return_value=True), \
                 patch(
                     'apps.core.firestore_client.get_user',
                     return_value={'githubTokenEncrypted': encrypted},
                 ) as mock_get_user:
                t1 = db.get_github_token('u-cache-test')
                t2 = db.get_github_token('u-cache-test')

                self.assertEqual(t1, 'ghp_secret123')
                self.assertEqual(t2, 'ghp_secret123')
                mock_get_user.assert_called_once_with('u-cache-test')

                db.invalidate_github_token_cache('u-cache-test')
                t3 = db.get_github_token('u-cache-test')
                self.assertEqual(t3, 'ghp_secret123')
                self.assertEqual(mock_get_user.call_count, 2)

    def test_multi_fernet_key_rotation(self):
        """Comma-separated FIELD_ENCRYPTION_KEY values decrypt old tokens and encrypt with the primary key."""
        from cryptography.fernet import Fernet
        old_key = Fernet.generate_key().decode()
        new_key = Fernet.generate_key().decode()
        with self.settings(FIELD_ENCRYPTION_KEY=old_key):
            legacy_encrypted = db.encrypt_github_token('ghp_legacy_tok')
        with self.settings(FIELD_ENCRYPTION_KEY=f'{new_key},{old_key}'):
            self.assertEqual(db.decrypt_github_token(legacy_encrypted), 'ghp_legacy_tok')
            rotated_encrypted = db.encrypt_github_token('ghp_new_tok')
            self.assertEqual(db.decrypt_github_token(rotated_encrypted), 'ghp_new_tok')
        with self.settings(FIELD_ENCRYPTION_KEY=new_key):
            self.assertEqual(db.decrypt_github_token(rotated_encrypted), 'ghp_new_tok')


class MultiUserIsolationAndSecurityTests(TestCase):
    """Verify uid isolation across Firestore/RTDB/endpoints, input validation, and data deletion."""

    def setUp(self):
        self.client = Client()

    def _auth_headers(self, uid):
        return {'HTTP_AUTHORIZATION': f'Bearer tok-{uid}'}

    def test_cross_user_cannot_read_other_users_reports_or_jobs(self):
        def _fake_verify(token, check_revoked=False):
            return {'uid': token.replace('tok-', '')}

        seen_report_uids = []
        seen_job_uids = []

        def _fake_get_pr_review(repo_id, pr_number, uid=None):
            seen_report_uids.append(uid)
            return {'summary': 'secret'} if uid == 'user-a' else None

        def _fake_get_health(repo_id, uid=None):
            seen_report_uids.append(uid)
            return {'healthSummary': 'secret'} if uid == 'user-a' else None

        def _fake_get_job(uid, repo_id, job_id):
            seen_job_uids.append(uid)
            return {'status': 'done'} if uid == 'user-a' else None

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=_fake_verify), \
             patch('apps.core.firestore_client.get_pr_review', side_effect=_fake_get_pr_review), \
             patch('apps.core.firestore_client.get_latest_health_report', side_effect=_fake_get_health), \
             patch('apps.core.firestore_client.get_job_status', side_effect=_fake_get_job):
            r_a = self.client.get('/api/pr-review/report/octo_private/7/', **self._auth_headers('user-a'))
            r_b = self.client.get('/api/pr-review/report/octo_private/7/', **self._auth_headers('user-b'))
            h_b = self.client.get('/api/agents/repo-health/report/octo_private/', **self._auth_headers('user-b'))
            j_a = self.client.get('/api/jobs/octo_private/pr_review_7_1234abcd/', **self._auth_headers('user-a'))
            j_b = self.client.get('/api/jobs/octo_private/pr_review_7_1234abcd/', **self._auth_headers('user-b'))

        self.assertEqual(r_a.status_code, 200)
        self.assertEqual(r_b.status_code, 404)
        self.assertEqual(h_b.status_code, 404)
        self.assertEqual(j_a.status_code, 200)
        self.assertEqual(j_b.status_code, 404)
        self.assertEqual(seen_report_uids, ['user-a', 'user-b', 'user-b'])
        self.assertEqual(seen_job_uids, ['user-a', 'user-b'])

    def test_input_validation_rejects_traversal_and_malformed_repo(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'user-a'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='ghp_test'):
            bad_repo = self.client.post(
                '/api/pr-review/analyze/',
                data='{"repo":"../etc/passwd","pr_number":1,"ai_consent":true}',
                content_type='application/json',
                **self._auth_headers('user-a'),
            )
            bad_path = self.client.post(
                '/api/test-scaffolding/generate/',
                data='{"repo":"octo/app","file_path":"../../.env","ai_consent":true}',
                content_type='application/json',
                **self._auth_headers('user-a'),
            )

        self.assertEqual(bad_repo.status_code, 400)
        self.assertEqual(bad_path.status_code, 400)

    def test_anonymous_request_blocked_on_ai_routes(self):
        with self.settings(DEBUG=False):
            resp = self.client.post(
                '/api/pr-review/analyze/',
                data='{"repo":"octo/app","pr_number":1}',
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 401)

    def test_delete_my_account_clears_firestore_rtdb_and_redis(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'user-del'}), \
             patch('apps.core.firestore_client.delete_user_data', return_value=True) as mock_del_fs, \
             patch('apps.core.firestore_client.invalidate_github_token_cache') as mock_inv_tok, \
             patch('apps.github_integration.services.invalidate_user_repos_cache') as mock_inv_repos, \
             patch('apps.core.firebase_auth._get_firebase_app', return_value=None):
            resp = self.client.delete('/api/auth/data/delete/', **self._auth_headers('user-del'))

        self.assertEqual(resp.status_code, 200)
        mock_del_fs.assert_called_once_with('user-del')
        mock_inv_tok.assert_called_once_with('user-del')
        mock_inv_repos.assert_called_once_with('user-del')

    def test_first_login_creates_user_and_increments_signup_metric(self):
        from apps.core import metrics
        before = metrics.get_daily_count('signups')
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'new-user-1'}), \
             patch('apps.core.firestore_client.get_user', return_value=None), \
             patch('apps.core.firestore_client.create_or_update_user', return_value=True) as mock_create, \
             patch('apps.github_integration.services.warm_repos_cache_async'):
            resp = self.client.post(
                '/api/auth/session/',
                data='{"firebase_token":"fb-tok","github_token":"gh-tok","github_login":"newbie","oauth_scope":"public_repo"}',
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        mock_create.assert_called_once()
        self.assertGreaterEqual(metrics.get_daily_count('signups'), before + 1)


class RateLimitBudgetAndObservabilityTests(TestCase):
    """Verify AI kill-switch, global budget, DRF 429 Retry-After, JSON logs, and /api/status."""

    def setUp(self):
        from apps.core.throttling import AIGenerationHourlyThrottle
        AIGenerationHourlyThrottle._fallback_history.clear()

    def test_ai_kill_switch_and_global_budget_return_friendly_errors(self):
        import os
        from apps.ai import ai_client

        with patch.dict(os.environ, {'AI_KILL_SWITCH': 'true'}):
            with self.assertRaises(ai_client.AIServiceUnavailableError):
                ai_client.generate('hello')

        with patch.dict(os.environ, {'AI_KILL_SWITCH': 'false', 'AI_DAILY_GLOBAL_BUDGET': '1'}), \
             patch('apps.ai.ai_client.get_redis', return_value=None), \
             patch('apps.ai.ai_client._call_nvidia', return_value='ok'):
            ai_client._local_daily_budget.clear()
            self.assertEqual(ai_client.generate('one')['content'], 'ok')
            with self.assertRaises(ai_client.AIRateLimitError):
                ai_client.generate('two')

    def test_drf_throttle_returns_429_with_retry_after(self):
        import os
        from django.core.cache import cache
        client = Client()
        with self.settings(DEBUG=False), \
             patch.dict(os.environ, {'AI_RATE_LIMIT_HOURLY': '1/hour'}), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'throttle-u'}), \
             patch('apps.core.firestore_client.get_github_token', return_value=None):
            # Missing token returns 401 AFTER DRF throttle passes; 2nd request hits 429
            try:
                cache.clear()
            except Exception:
                pass
            r1 = client.post(
                '/api/pr-review/analyze/',
                data='{"repo":"octo/app","pr_number":1,"ai_consent":true}',
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-throttle',
            )
            r2 = client.post(
                '/api/pr-review/analyze/',
                data='{"repo":"octo/app","pr_number":1,"ai_consent":true}',
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-throttle',
            )
        self.assertEqual(r1.status_code, 401)
        self.assertEqual(r2.status_code, 429)
        self.assertIn('Retry-After', r2)

    def test_public_status_endpoint_and_json_log_scrubbing(self):
        import json
        import logging
        from apps.core.logging_utils import JsonLogFormatter, scrub_sentry_event

        rec = logging.LogRecord('apps.core', logging.INFO, __file__, 1, 'Bearer ghp_secretToken123 failed', (), None)
        rec.request_id = 'req123'
        rec.uid_hash = 'abc123def456'
        formatted = json.loads(JsonLogFormatter().format(rec))
        self.assertNotIn('ghp_secretToken123', formatted['message'])
        self.assertEqual(formatted['request_id'], 'req123')
        self.assertEqual(formatted['uid_hash'], 'abc123def456')

        ev = scrub_sentry_event({
            'request': {'headers': {'Authorization': 'Bearer secret'}, 'data': {'github_token': 'ghp_xxx'}},
            'user': {'id': 'raw-uid-1', 'email': 'u@example.com'},
        }, None)
        self.assertEqual(ev['request']['headers']['Authorization'], '[REDACTED]')
        self.assertEqual(ev['request']['data']['github_token'], '[REDACTED]')
        self.assertNotIn('email', ev['user'])

        resp = Client().get('/api/status')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('X-Request-ID', resp)
        data = resp.json()
        self.assertEqual(data['status'], 'operational')
        self.assertIn('signups_today', data['metrics'])


class FirebaseAuthErrorClassificationTests(TestCase):
    """Verify distinct safe 401 codes, clock-skew tolerance, and read vs sensitive route checks."""

    def test_specific_error_codes_and_refresh_recovery(self):
        class ExpiredIdTokenError(Exception):
            pass

        class RevokedIdTokenError(Exception):
            pass

        class InvalidIdTokenError(Exception):
            pass

        client = Client()
        cases = [
            (ExpiredIdTokenError('Token expired at 1000'), 'AUTH_TOKEN_EXPIRED'),
            (RevokedIdTokenError('Token has been revoked'), 'AUTH_TOKEN_REVOKED'),
            (InvalidIdTokenError('Firebase ID token has incorrect "aud" (audience) claim.'), 'AUTH_WRONG_PROJECT'),
            (InvalidIdTokenError('Token used too early, 100 < 105'), 'AUTH_CLOCK_SKEW'),
            (InvalidIdTokenError('Wrong number of segments in token'), 'AUTH_TOKEN_MALFORMED'),
        ]

        with self.settings(DEBUG=False):
            for exc, expected_code in cases:
                with patch('apps.core.firebase_auth.verify_firebase_token', side_effect=exc):
                    res = client.get('/api/repos', HTTP_AUTHORIZATION='Bearer bad-token')
                self.assertEqual(res.status_code, 401)
                self.assertEqual(res.json()['code'], expected_code)

            # Subsequent call with a refreshed token succeeds cleanly
            with patch(
                     'apps.core.firebase_auth.verify_firebase_token',
                     return_value={'uid': 'refreshed-u'},
                 ) as mock_verify, \
                 patch('apps.core.firestore_client.get_github_token', return_value='gho_valid'), \
                 patch(
                     'apps.github_integration.services.get_repos_for_user',
                     return_value={'repos': [], 'cache_status': 'MISS'},
                 ):
                ok_res = client.get('/api/repos', HTTP_AUTHORIZATION='Bearer fresh-token')
            self.assertEqual(ok_res.status_code, 200)
            mock_verify.assert_called_once_with('fresh-token', check_revoked=False)


class AiConsentRequirementTests(TestCase):
    """Verify all 5 AI generation endpoints return HTTP 400 CONSENT_REQUIRED without explicit ai_consent=True."""

    def test_all_ai_routes_reject_missing_or_false_consent(self):
        client = Client()
        endpoints = [
            ('/api/pr-review/analyze/', {'repo': 'octo/app', 'pr_number': 1}),
            ('/api/docs/generate/', {'repo': 'octo/app', 'mode': 'readme'}),
            ('/api/bug-triage/analyze/', {'repo': 'octo/app', 'issue_number': 2}),
            ('/api/test-scaffolding/generate/', {'repo': 'octo/app', 'file_path': 'src/app.py'}),
            ('/api/agents/repo-health/run/', {'repo': 'octo/app'}),
        ]
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'consent-u'}), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True):
            for url, body in endpoints:
                for extra in ({}, {'ai_consent': False}, {'ai_consent': 'true'}):
                    import json as _json
                    resp = client.post(
                        url,
                        data=_json.dumps({**body, **extra}),
                        content_type='application/json',
                        HTTP_AUTHORIZATION='Bearer tok-consent',
                    )
                    self.assertEqual(resp.status_code, 400, f'Expected 400 on {url} with {extra}')
                    self.assertEqual(resp.json().get('code'), 'CONSENT_REQUIRED')


class RedisFailOpenTests(TestCase):
    """Verify Redis quota/connection errors fail open cleanly instead of crashing API routes."""

    def test_quota_error_triggers_fail_open_and_repos_returns_200(self):
        from apps.core import redis_client

        broken_client = MagicMock()
        broken_client.get.side_effect = Exception('ERR max requests limit exceeded')

        with patch.object(redis_client, '_redis_client', broken_client), \
             patch.object(redis_client, '_redis_down_until', 0.0):
            self.assertIsNone(redis_client.cache_get_json('repos:u-quota'))
            self.assertGreater(redis_client._redis_down_until, time.time())
            self.assertIsNone(redis_client._redis_client)
            # During cooldown, subsequent calls fail open immediately without calling Redis
            self.assertIsNone(redis_client.get_redis())
            self.assertIsNone(redis_client.cache_get_json('repos:u-quota'))
            self.assertEqual(broken_client.get.call_count, 1)

            client = Client()
            with patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-quota'}), \
                 patch('apps.core.firestore_client.get_github_token', return_value='gho_valid'), \
                 patch(
                     'apps.github_integration.github_client.list_user_repos_page',
                     return_value=([{'id': 1, 'name': 'demo', 'full_name': 'octo/demo'}], '"etag-1"', False, 200),
                 ), \
                 patch('apps.core.firestore_client.get_user_repos', return_value=[]):
                resp = client.get('/api/repos', HTTP_AUTHORIZATION='Bearer tok-quota')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json().get('repos', [])), 1)


class FirestoreL1CacheAndIOCounterTests(TestCase):
    """Verify L1 user/repos caches reduce Firestore reads, invalidate on writes, and log fs I/O."""

    def setUp(self):
        with db._user_doc_cache_lock:
            db._user_doc_cache.clear()
        with db._user_repos_cache_lock:
            db._user_repos_cache.clear()

    def test_user_doc_and_repos_l1_cache_hit_and_invalidation(self):
        user_snap = SimpleNamespace(exists=True, to_dict=lambda: {'uid': 'u1', 'displayName': 'Alice'})
        user_doc_ref = MagicMock()
        user_doc_ref.get.return_value = user_snap

        repo_snap = SimpleNamespace(
            id='octo_app',
            to_dict=lambda: {'repoId': 'octo_app', 'fullName': 'octo/app'},
        )
        repos_col_ref = MagicMock()
        repos_col_ref.stream.return_value = [repo_snap]
        user_doc_ref.collection.return_value = repos_col_ref

        mock_fs = MagicMock()
        mock_fs.collection.return_value.document.return_value = user_doc_ref

        with patch.object(db, '_get_firestore_client', return_value=mock_fs):
            first_user = db.get_user('u1')
            second_user = db.get_user('u1')
            self.assertEqual(first_user['displayName'], 'Alice')
            self.assertEqual(second_user['displayName'], 'Alice')
            self.assertEqual(user_doc_ref.get.call_count, 1)

            db.create_or_update_user('u1', {'displayName': 'Alice Updated'})
            db.get_user('u1')
            self.assertEqual(user_doc_ref.get.call_count, 2)

            first_repos = db.get_user_repos('u1')
            second_repos = db.get_user_repos('u1')
            self.assertEqual(len(first_repos), 1)
            self.assertEqual(len(second_repos), 1)
            self.assertEqual(repos_col_ref.stream.call_count, 1)

            db.connect_repo('u1', 'octo_new-app', {'fullName': 'octo/new-app'})
            db.get_user_repos('u1')
            self.assertEqual(repos_col_ref.stream.call_count, 2)

    def test_timing_logs_include_fs_io_counts(self):
        from apps.core.timing import record_fs_io

        client = Client()
        with self.assertLogs('codesentinel.timing', level='INFO') as cm, \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-log'}), \
             patch(
                 'apps.core.views.db.get_user',
                 side_effect=lambda uid: (record_fs_io(reads=2, writes=1) or {'uid': uid}),
             ):
            resp = client.get('/api/auth/me/', HTTP_AUTHORIZATION='Bearer tok-log')

        self.assertEqual(resp.status_code, 200)
        joined = '\n'.join(cm.output)
        self.assertIn('fs_reads=2', joined)
        self.assertIn('fs_writes=1', joined)


class SyntheticMultiUserEndToEndIsolationTests(TestCase):
    """Prove multi-user isolation across all endpoints using synthetic users (no 2nd GitHub account needed)."""

    def test_repo_write_and_read_endpoints_bind_caller_uid_and_token(self):
        import json as _json

        client = Client()
        tokens = {'tok-a': {'uid': 'synth-alpha'}, 'tok-b': {'uid': 'synth-beta'}}
        gh_tokens = {'synth-alpha': 'gho_alpha_only', 'synth-beta': 'gho_beta_only'}
        saved_pr_reports = {('synth-alpha', 'octo_private', 11): {'summary': 'Alpha only review'}}
        seen_calls = []

        def fake_verify(tok, check_revoked=False):
            return tokens[tok]

        def fake_get_gh(uid):
            return gh_tokens.get(uid)

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=fake_verify), \
             patch('apps.core.firestore_client.get_github_token', side_effect=fake_get_gh), \
             patch(
                 'apps.github_integration.views.db.connect_repo',
                 side_effect=lambda uid, rid, data: seen_calls.append(('connect', uid, rid)),
             ), \
             patch(
                 'apps.github_integration.views.db.disconnect_repo',
                 side_effect=lambda uid, rid: seen_calls.append(('disconnect', uid, rid)),
             ), \
             patch('apps.github_integration.services.update_repo_connection_in_cache'), \
             patch(
                 'apps.pr_review.views.db.get_pr_review',
                 side_effect=lambda rid, pr, uid=None: saved_pr_reports.get((uid, rid, pr)),
             ), \
             patch(
                 'apps.pr_review.services.post_review_to_github',
                 side_effect=lambda tok, o, r, pr, rep: seen_calls.append(('post_pr', tok, o, r, pr)),
             ), \
             patch(
                 'apps.docs_generator.services.commit_docs_to_github',
                 side_effect=lambda tok, o, r, fp, c, m: (
                     seen_calls.append(('commit_docs', tok, o, r, fp)) or {'ok': True}
                 ),
             ), \
             patch(
                 'apps.bug_triage.services.apply_labels_to_github',
                 side_effect=lambda tok, o, r, num, lbl: seen_calls.append(('labels', tok, o, r, num)),
             ), \
             patch(
                 'apps.test_scaffolding.services.commit_test_to_github',
                 side_effect=lambda tok, o, r, tp, c, m: (
                     seen_calls.append(('commit_test', tok, o, r, tp)) or {'ok': True}
                 ),
             ):

            # Connect / disconnect bind strictly to caller uid
            r1 = client.post(
                '/api/github/repos/connect/',
                data=_json.dumps({'repo_id': 99, 'full_name': 'octo/private'}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-a',
            )
            r2 = client.post(
                '/api/github/repos/disconnect/',
                data=_json.dumps({'repo_id': 99}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-b',
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)

            # User beta cannot post user alpha's PR review (scoped lookup returns None -> 404)
            r3 = client.post(
                '/api/pr-review/post-to-github/',
                data=_json.dumps({'repo': 'octo/private', 'pr_number': 11}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-b',
            )
            self.assertEqual(r3.status_code, 404)

            # User alpha can post and uses alpha's token only
            r4 = client.post(
                '/api/pr-review/post-to-github/',
                data=_json.dumps({'repo': 'octo/private', 'pr_number': 11}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-a',
            )
            self.assertEqual(r4.status_code, 200)

            # Beta's write actions use beta's own GitHub token, never alpha's
            r5 = client.post(
                '/api/docs/commit/',
                data=_json.dumps({'repo': 'beta/repo', 'file_path': 'README.md', 'content': 'hi'}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-b',
            )
            r6 = client.post(
                '/api/bug-triage/apply-labels/',
                data=_json.dumps({'repo': 'beta/repo', 'issue_number': 5, 'labels': ['bug']}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-b',
            )
            r7 = client.post(
                '/api/test-scaffolding/commit/',
                data=_json.dumps({
                    'repo': 'beta/repo',
                    'test_path': 'tests/test_a.py',
                    'content': 'def test_x(): pass',
                }),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-b',
            )
            self.assertEqual((r5.status_code, r6.status_code, r7.status_code), (200, 200, 200))

        self.assertIn(('connect', 'synth-alpha', '99'), seen_calls)
        self.assertIn(('disconnect', 'synth-beta', '99'), seen_calls)
        self.assertIn(('post_pr', 'gho_alpha_only', 'octo', 'private', 11), seen_calls)
        self.assertIn(('commit_docs', 'gho_beta_only', 'beta', 'repo', 'README.md'), seen_calls)
        self.assertIn(('labels', 'gho_beta_only', 'beta', 'repo', 5), seen_calls)
        self.assertIn(('commit_test', 'gho_beta_only', 'beta', 'repo', 'tests/test_a.py'), seen_calls)

    def test_brand_new_user_no_firestore_doc_zero_and_hundred_plus_repos(self):
        client = Client()
        many_repos = [
            {'id': idx, 'name': f'r{idx}', 'full_name': f'newuser/r{idx}', 'private': False}
            for idx in range(1, 106)
        ]

        with self.settings(DEBUG=False), \
             patch('apps.core.views.db.get_user', return_value=None), \
             patch('apps.core.firestore_client.get_user_repos', return_value=[]), \
             patch('apps.core.redis_client.cache_get_json', return_value=None):
            with patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'brand-new-zero'}):
                me_res = client.get('/api/auth/me/', HTTP_AUTHORIZATION='Bearer tok-new-0')
                self.assertEqual(me_res.status_code, 404)

                with patch('apps.core.firestore_client.get_github_token', return_value='gho_new0'), \
                     patch(
                         'apps.github_integration.github_client.list_user_repos_page',
                         return_value=([], '"e0"', False, 200),
                     ):
                    zero_res = client.get('/api/repos', HTTP_AUTHORIZATION='Bearer tok-new-0')
                self.assertEqual(zero_res.status_code, 200)
                self.assertEqual(zero_res.json()['repos'], [])

            with patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'brand-new-many'}), \
                 patch('apps.core.firestore_client.get_github_token', return_value='gho_new_many'), \
                 patch(
                     'apps.github_integration.github_client.list_user_repos_page',
                     side_effect=[
                         (many_repos[:100], '"e1"', True, 200),
                         (many_repos[100:], '"e2"', False, 200),
                     ],
                 ):
                many_res = client.get('/api/repos', HTTP_AUTHORIZATION='Bearer tok-new-m')
            self.assertEqual(many_res.status_code, 200)
            self.assertGreaterEqual(len(many_res.json()['repos']), 100)

    def test_real_deletion_helper_erases_all_firestore_rtdb_and_redis_traces(self):
        from apps.core import redis_client
        from apps.github_integration import services as gh_services

        fs_store = {
            'users': {
                'del-user': {
                    'data': {'uid': 'del-user', 'githubLogin': 'deluser'},
                    'collections': {
                        'repos': {'octo_app': {'data': {'fullName': 'octo/app'}, 'collections': {}}},
                        'pr_reviews': {'pr_1': {'data': {'summary': 'secret diff'}, 'collections': {}}},
                        'consent_records': {'c_1': {'data': {'policyVersion': '2026-12-04'}, 'collections': {}}},
                    },
                },
                'keep-user': {
                    'data': {'uid': 'keep-user', 'githubLogin': 'keepuser'},
                    'collections': {
                        'repos': {'keep_repo': {'data': {'fullName': 'keep/repo'}, 'collections': {}}},
                    },
                },
            },
        }
        rtdb_store = {
            'job_status': {
                'del-user': {'octo_app': {'j1': {'status': 'done'}}},
                'keep-user': {'keep_repo': {'j2': {'status': 'done'}}},
            },
            'presence': {
                'octo_app': {'del-user': {'active': True}, 'keep-user': {'active': True}},
            },
        }
        redis_store = {
            'gh_enc_tok:del-user': '{"enc":"secret-a"}',
            'repos_swr:del-user': '{"repos":[]}',
            'gh_enc_tok:keep-user': '{"enc":"secret-b"}',
            'repos_swr:keep-user': '{"repos":[]}',
        }

        class FakeDocRef:
            def __init__(self, tree, key):
                self._tree = tree
                self._key = key

            def collections(self):
                node = self._tree.get(self._key)
                if not node:
                    return []
                return [FakeCollRef(node['collections'], cname) for cname in list(node['collections'].keys())]

            def delete(self):
                self._tree.pop(self._key, None)

        class FakeDocSnap:
            def __init__(self, tree, key):
                self.reference = FakeDocRef(tree, key)

        class FakeCollRef:
            def __init__(self, parent, name):
                self._tree = parent.setdefault(name, {})

            def document(self, key):
                return FakeDocRef(self._tree, key)

            def stream(self):
                return [FakeDocSnap(self._tree, k) for k in list(self._tree.keys())]

        class FakeBatch:
            def __init__(self):
                self._ops = []

            def delete(self, ref):
                self._ops.append(ref)

            def commit(self):
                for ref in self._ops:
                    ref.delete()
                self._ops.clear()

        class FakeFS:
            def collection(self, name):
                return FakeCollRef(fs_store, name)

            def batch(self):
                return FakeBatch()

        class FakeRTDBRef:
            def __init__(self, parts=()):
                self._parts = list(parts)

            def child(self, rel):
                return FakeRTDBRef(self._parts + [p for p in rel.split('/') if p])

            def get(self):
                cur = rtdb_store
                for part in self._parts:
                    if not isinstance(cur, dict) or part not in cur:
                        return None
                    cur = cur[part]
                return cur

            def delete(self):
                if not self._parts:
                    return
                cur = rtdb_store
                for part in self._parts[:-1]:
                    if not isinstance(cur, dict) or part not in cur:
                        return
                    cur = cur[part]
                if isinstance(cur, dict):
                    cur.pop(self._parts[-1], None)

        fake_redis = MagicMock()
        fake_redis.delete.side_effect = lambda *keys: sum(1 for k in keys if redis_store.pop(k, None) is not None)
        fake_pipe = MagicMock()
        fake_pipe.execute.return_value = [0, 1, 1, True]
        fake_redis.pipeline.return_value = fake_pipe

        with db._gh_token_cache_lock:
            db._gh_token_cache['del-user'] = (time.time() + 60, 'gho_secret')
        with gh_services._local_lock:
            gh_services._local_repo_cache['del-user'] = (time.time() + 60, {'repos': []})

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'del-user'}), \
             patch('apps.core.firebase_auth._get_firebase_app', return_value=None), \
             patch.object(db, '_get_firestore_client', return_value=FakeFS()), \
             patch.object(db, '_get_rtdb_ref', return_value=FakeRTDBRef()), \
             patch.object(redis_client, '_redis_client', fake_redis), \
             patch.object(redis_client, 'get_redis', return_value=fake_redis), \
             patch.object(redis_client, '_redis_down_until', 0.0):
            resp = Client().delete('/api/auth/data/delete/', HTTP_AUTHORIZATION='Bearer tok-del')

        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('del-user', fs_store['users'])
        self.assertNotIn('del-user', rtdb_store['job_status'])
        self.assertNotIn('del-user', rtdb_store['presence']['octo_app'])
        self.assertNotIn('gh_enc_tok:del-user', redis_store)
        self.assertNotIn('repos_swr:del-user', redis_store)
        self.assertNotIn('del-user', db._gh_token_cache)
        self.assertNotIn('del-user', gh_services._local_repo_cache)
        # Keep-user's Firestore, RTDB, and Redis data remain untouched
        self.assertIn('keep-user', fs_store['users'])
        self.assertIn('keep-user', rtdb_store['job_status'])
        self.assertIn('keep-user', rtdb_store['presence']['octo_app'])
        self.assertIn('gh_enc_tok:keep-user', redis_store)
        self.assertIn('repos_swr:keep-user', redis_store)


class SecurityHeadersAndCorsTests(TestCase):
    """Verify security headers, cookie hardening, and CORS origin restrictions."""

    def test_security_headers_emitted_on_api_responses(self):
        client = Client()
        with self.settings(
            DEBUG=False,
            SECURE_HSTS_SECONDS=31536000,
            SECURE_HSTS_INCLUDE_SUBDOMAINS=True,
            SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
            SECURE_CONTENT_TYPE_NOSNIFF=True,
            SECURE_REFERRER_POLICY='strict-origin-when-cross-origin',
            X_FRAME_OPTIONS='DENY',
        ):
            resp = client.get('/api/health', HTTP_X_FORWARDED_PROTO='https')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(resp['X-Frame-Options'], 'DENY')
        self.assertEqual(resp['Referrer-Policy'], 'strict-origin-when-cross-origin')
        self.assertIn('max-age=31536000', resp['Strict-Transport-Security'])
        self.assertIn('includeSubDomains', resp['Strict-Transport-Security'])
        csp = resp['Content-Security-Policy']
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)

    def test_cors_allows_vercel_origin_and_blocks_untrusted_origin(self):
        client = Client()
        with self.settings(
            DEBUG=False,
            CORS_ALLOW_ALL_ORIGINS=False,
            CORS_ALLOWED_ORIGINS=['https://code-sentinel-seven.vercel.app'],
            CORS_ALLOW_CREDENTIALS=True,
        ):
            allowed = client.get(
                '/api/health',
                HTTP_ORIGIN='https://code-sentinel-seven.vercel.app',
            )
            preflight = client.options(
                '/api/health',
                HTTP_ORIGIN='https://code-sentinel-seven.vercel.app',
                HTTP_ACCESS_CONTROL_REQUEST_METHOD='POST',
                HTTP_ACCESS_CONTROL_REQUEST_HEADERS='authorization,content-type',
            )
            blocked = client.get(
                '/api/health',
                HTTP_ORIGIN='https://evil.example.com',
            )

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed['Access-Control-Allow-Origin'], 'https://code-sentinel-seven.vercel.app')
        self.assertEqual(allowed['Access-Control-Allow-Credentials'], 'true')
        self.assertIn('Server-Timing', allowed['Access-Control-Expose-Headers'])
        self.assertEqual(preflight.status_code, 200)
        self.assertEqual(preflight['Access-Control-Allow-Origin'], 'https://code-sentinel-seven.vercel.app')
        self.assertEqual(blocked.status_code, 200)
        self.assertNotIn('Access-Control-Allow-Origin', blocked)

    def test_production_settings_hardening_and_cookies(self):
        import os
        import runpy
        from django.conf import settings

        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, 'Lax')
        self.assertTrue(settings.CSRF_COOKIE_HTTPONLY)
        self.assertEqual(settings.CSRF_COOKIE_SAMESITE, 'Lax')
        self.assertIn('django.middleware.clickjacking.XFrameOptionsMiddleware', settings.MIDDLEWARE)
        self.assertIn('codesentinel.settings.ApiSecurityHeadersMiddleware', settings.MIDDLEWARE)

        settings_path = os.path.join(settings.BASE_DIR, 'codesentinel', 'settings.py')
        with patch.dict(os.environ, {'DJANGO_DEBUG': 'False', 'CORS_ALLOWED_ORIGINS': ''}):
            prod = runpy.run_path(settings_path)

        self.assertFalse(prod['CORS_ALLOW_ALL_ORIGINS'])
        self.assertEqual(prod['CORS_ALLOWED_ORIGINS'], ['https://code-sentinel-seven.vercel.app'])
        self.assertEqual(prod['CSRF_TRUSTED_ORIGINS'], prod['CORS_ALLOWED_ORIGINS'])
        self.assertEqual(prod['SECURE_HSTS_SECONDS'], 63072000)
        self.assertTrue(prod['SECURE_HSTS_INCLUDE_SUBDOMAINS'])
        self.assertTrue(prod['SECURE_HSTS_PRELOAD'])
        self.assertTrue(prod['SESSION_COOKIE_SECURE'])
        self.assertTrue(prod['CSRF_COOKIE_SECURE'])


class CompressionCachingAndStartupTests(TestCase):
    """Verify SSE-safe GZip, ETag/304 conditional GET, Cache-Control, and lazy SDK imports."""

    def test_gzip_compresses_large_repos_json_and_skips_small_health(self):
        import gzip
        import json

        repos = [
            {
                'id': str(i),
                'full_name': f'octo/repo-{i}',
                'private': False,
                'default_branch': 'main',
                'updated_at': '2026-10-01T00:00:00Z',
                'connected': i % 2 == 0,
            }
            for i in range(1, 12)
        ]
        client = Client()
        with patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-gzip'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='ghp_tok'), \
             patch(
                 'apps.github_integration.services.get_repos_for_user',
                 return_value={'repos': repos, 'cache_status': 'hit'},
             ):
            resp = client.get(
                '/api/repos',
                HTTP_AUTHORIZATION='Bearer tok-gzip',
                HTTP_ACCEPT_ENCODING='gzip',
            )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get('Content-Encoding'), 'gzip')
        self.assertIn('Accept-Encoding', resp.get('Vary', ''))
        self.assertIn('Authorization', resp.get('Vary', ''))
        self.assertTrue(resp.get('ETag', '').startswith('W/"'))
        decompressed = json.loads(gzip.decompress(resp.content).decode('utf-8'))
        self.assertEqual(len(decompressed['repos']), 11)

        health_resp = client.get('/api/health', HTTP_ACCEPT_ENCODING='gzip')
        self.assertEqual(health_resp.status_code, 200)
        self.assertNotIn('Content-Encoding', health_resp)

    def test_sse_streaming_bypasses_gzip(self):
        from django.test import RequestFactory
        from apps.core.streaming import sse_job_response
        from codesentinel.settings import SSEAwareGZipMiddleware

        def _worker(emit):
            emit('progress', {'percent': 50, 'padding': 'x' * 250})
            emit('result', {'ok': True})

        req = RequestFactory().get('/api/pr-review/analyze/?stream=true', HTTP_ACCEPT_ENCODING='gzip')
        middleware = SSEAwareGZipMiddleware(lambda r: sse_job_response(_worker))
        resp = middleware(req)

        self.assertNotIn('Content-Encoding', resp)
        self.assertTrue(resp['Content-Type'].startswith('text/event-stream'))
        body = b''.join(resp.streaming_content).decode('utf-8')
        self.assertIn('event: progress', body)
        self.assertIn('event: result', body)

    def test_repos_etag_and_conditional_304(self):
        client = Client()
        repos_v1 = [
            {
                'id': '1',
                'full_name': 'octo/one',
                'private': False,
                'default_branch': 'main',
                'updated_at': '2026-10-01T00:00:00Z',
                'connected': False,
            }
        ]
        repos_v2 = [{**repos_v1[0], 'connected': True}]

        with patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-etag'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='ghp_tok'):
            with patch(
                'apps.github_integration.services.get_repos_for_user',
                return_value={'repos': repos_v1, 'cache_status': 'hit'},
            ):
                first = client.get('/api/repos', HTTP_AUTHORIZATION='Bearer tok-etag')
                self.assertEqual(first.status_code, 200)
                self.assertEqual(first['Cache-Control'], 'private, max-age=60, stale-while-revalidate=240')
                self.assertIn('Authorization', first['Vary'])
                etag = first.get('ETag')
                self.assertTrue(etag)

                not_mod = client.get(
                    '/api/repos',
                    HTTP_AUTHORIZATION='Bearer tok-etag',
                    HTTP_IF_NONE_MATCH=etag,
                )
                self.assertEqual(not_mod.status_code, 304)
                self.assertEqual(not_mod.content, b'')
                self.assertEqual(not_mod['Cache-Control'], 'private, max-age=60, stale-while-revalidate=240')

            with patch(
                'apps.github_integration.services.get_repos_for_user',
                return_value={'repos': repos_v2, 'cache_status': 'hit'},
            ):
                updated = client.get(
                    '/api/repos',
                    HTTP_AUTHORIZATION='Bearer tok-etag',
                    HTTP_IF_NONE_MATCH=etag,
                )
                self.assertEqual(updated.status_code, 200)
                self.assertTrue(updated.json()['repos'][0]['connected'])
                self.assertNotEqual(updated.get('ETag'), etag)

    def test_public_status_cache_control_and_etag(self):
        from django.conf import settings
        client = Client()
        resp = client.get('/api/status')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['version'], settings.APP_VERSION)
        self.assertEqual(resp['Cache-Control'], 'public, max-age=30')
        self.assertTrue(resp.get('ETag'))

    def test_shallow_health_skips_timing_log_and_etag(self):
        import logging
        client = Client()
        timing_logger = logging.getLogger('codesentinel.timing')
        captured = []

        class _Capture(logging.Handler):
            def emit(self, record):
                captured.append(record)

        handler = _Capture()
        timing_logger.addHandler(handler)
        try:
            resp = client.get('/api/health')
        finally:
            timing_logger.removeHandler(handler)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Cache-Control'], 'no-store')
        self.assertIn('Server-Timing', resp)
        self.assertIn('X-Response-Time-Ms', resp)
        self.assertNotIn('ETag', resp)
        self.assertEqual(captured, [])
        self.assertEqual(client.post('/api/health').status_code, 405)

    def test_ai_client_has_no_top_level_heavy_sdk_imports(self):
        import ast
        import os
        from django.conf import settings

        ai_client_path = os.path.join(settings.BASE_DIR, 'apps', 'ai', 'ai_client.py')
        with open(ai_client_path, encoding='utf-8') as f:
            tree = ast.parse(f.read(), filename=ai_client_path)

        top_level_modules = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_level_modules.add(alias.name.split('.')[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_level_modules.add(node.module.split('.')[0])

        for heavy in ('openai', 'groq', 'google', 'requests', 'firebase_admin', 'cryptography'):
            self.assertNotIn(heavy, top_level_modules)


class StrictSchemaValidationAndAuthEdgeTests(TestCase):
    """Verify strict request schema validation, unknown-field rejection, and auth edge guards."""

    def setUp(self):
        from apps.core.throttling import (
            AIGenerationDailyThrottle,
            AIGenerationHourlyThrottle,
            AIGenerationIPHourlyThrottle,
            AuthDataIPThrottle,
            AuthDataUserThrottle,
            IPBurstRateThrottle,
            PublicEndpointRateLimitMiddleware,
            UserBurstRateThrottle,
        )
        for cls in (
            AIGenerationHourlyThrottle,
            AIGenerationDailyThrottle,
            AIGenerationIPHourlyThrottle,
            AuthDataUserThrottle,
            AuthDataIPThrottle,
            IPBurstRateThrottle,
            UserBurstRateThrottle,
        ):
            cls.clear_fallback_history()
        PublicEndpointRateLimitMiddleware.clear_fallback_history()

    def test_validation_helpers_enforce_types_bounds_and_strict_fields(self):
        from apps.core.validation import (
            InputValidationError,
            parse_bool,
            parse_enum,
            parse_positive_int,
            parse_string,
            parse_string_list,
            reject_unknown_fields,
            validate_function_name,
            validate_iso_timestamp,
            validate_url,
        )

        self.assertEqual(reject_unknown_fields({'a': 1}, {'a', 'b'}), {'a': 1})
        with self.assertRaises(InputValidationError):
            reject_unknown_fields({'a': 1, 'extra': True}, {'a'})
        with self.assertRaises(InputValidationError):
            reject_unknown_fields(['not', 'a', 'dict'], {'a'})

        with self.assertRaises(InputValidationError):
            parse_positive_int(True, 'pr_number')
        with self.assertRaises(InputValidationError):
            parse_positive_int(1.5, 'pr_number')
        self.assertEqual(parse_positive_int('42', 'pr_number'), 42)

        self.assertIs(parse_bool(False, 'analytics'), False)
        with self.assertRaises(InputValidationError):
            parse_bool('true', 'analytics')
        with self.assertRaises(InputValidationError):
            parse_bool(1, 'analytics')

        with self.assertRaises(InputValidationError):
            parse_string('hello\x00world', 'content')
        with self.assertRaises(InputValidationError):
            parse_enum('invalid', 'mode', ('readme', 'changelog'))
        with self.assertRaises(InputValidationError):
            parse_string_list(['ok', 123], 'labels')
        with self.assertRaises(InputValidationError):
            validate_iso_timestamp('../../users/victim', 'timestamp')
        self.assertEqual(validate_iso_timestamp('2026-12-13T12:00:00Z', 'timestamp'), '2026-12-13T12:00:00Z')
        self.assertIsNone(validate_function_name('   '))
        self.assertEqual(validate_url('https://github.com/octo/app'), 'https://github.com/octo/app')
        with self.assertRaises(InputValidationError):
            validate_url('http://github.com/octo/app', allowed_schemes=('https',))

    def test_owned_endpoints_reject_unknown_fields_and_invalid_types(self):
        import json as _json

        client = Client()
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-strict'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_valid'):
            cases = [
                (
                    'post',
                    '/api/auth/session/',
                    {'firebase_token': 'fb', 'uid': 'spoofed'},
                    False,
                ),
                (
                    'post',
                    '/api/auth/session/',
                    {'firebase_token': 'fb', 'oauth_scope': 'admin'},
                    False,
                ),
                (
                    'post',
                    '/api/auth/data/consent/',
                    {'essential': True, 'uid': 'spoofed'},
                    True,
                ),
                (
                    'post',
                    '/api/auth/data/consent/',
                    {'essential': 'yes'},
                    True,
                ),
                (
                    'post',
                    '/api/auth/data/consent/',
                    {'timestamp': '../../bad'},
                    True,
                ),
                (
                    'post',
                    '/api/auth/data/disconnect-github/',
                    {'uid': 'victim'},
                    True,
                ),
                (
                    'delete',
                    '/api/auth/data/delete/',
                    {'uid': 'victim'},
                    True,
                ),
                (
                    'post',
                    '/api/pr-review/analyze/',
                    {'repo': 'octo/app', 'pr_number': 1, 'ai_consent': True, 'extra': 1},
                    True,
                ),
                (
                    'post',
                    '/api/pr-review/analyze/',
                    {'repo': 'octo/app', 'pr_number': True, 'ai_consent': True},
                    True,
                ),
                (
                    'post',
                    '/api/pr-review/post-to-github/',
                    {'repo': 'octo/app', 'pr_number': 1, 'uid': 'other'},
                    True,
                ),
                (
                    'post',
                    '/api/docs/generate/',
                    {'repo': 'octo/app', 'mode': 'readme', 'ai_consent': True, 'extra': 'x'},
                    True,
                ),
                (
                    'post',
                    '/api/docs/commit/',
                    {'repo': 'octo/app', 'file_path': 'README.md', 'content': '', 'message': 'hi'},
                    True,
                ),
                (
                    'post',
                    '/api/bug-triage/analyze/',
                    {'repo': 'octo/app', 'issue_number': 2, 'ai_consent': True, 'unexpected': 1},
                    True,
                ),
                (
                    'post',
                    '/api/bug-triage/apply-labels/',
                    {'repo': 'octo/app', 'issue_number': 2, 'labels': ['bug', 42]},
                    True,
                ),
                (
                    'post',
                    '/api/test-scaffolding/generate/',
                    {'repo': 'octo/app', 'file_path': 'src/a.py', 'function_name': 'bad\nname', 'ai_consent': True},
                    True,
                ),
                (
                    'post',
                    '/api/test-scaffolding/commit/',
                    {'repo': 'octo/app', 'test_path': 'tests/t.py', 'content': 'ok', 'extra': True},
                    True,
                ),
                (
                    'post',
                    '/api/agents/repo-health/run/',
                    {'repo': 'octo/app', 'ai_consent': True, 'uid': 'other'},
                    True,
                ),
            ]

            for idx, (method, url, body, use_auth) in enumerate(cases, start=1):
                headers = {
                    'REMOTE_ADDR': f'10.88.0.{idx}',
                    **({'HTTP_AUTHORIZATION': 'Bearer tok-strict'} if use_auth else {}),
                }
                resp = getattr(client, method)(
                    url,
                    data=_json.dumps(body),
                    content_type='application/json',
                    **headers,
                )
                self.assertEqual(resp.status_code, 400, f'Expected 400 for {method.upper()} {url} body={body}')
                self.assertEqual(resp.json().get('code'), 'INVALID_INPUT', f'{url} -> {resp.json()}')

    def test_valid_frontend_shaped_payloads_still_accepted(self):
        import json as _json

        client = Client()
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-valid'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_valid'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.docs_generator.services.generate_readme', return_value={'content': '# Hi'}), \
             patch('apps.test_scaffolding.services.generate_tests', return_value={'generatedTest': 'pass'}), \
             patch('apps.core.firestore_client.save_consent_record', return_value=True):
            docs_resp = client.post(
                '/api/docs/generate/',
                data=_json.dumps({
                    'repo': 'octo/app',
                    'mode': 'readme',
                    'base_ref': None,
                    'head_ref': None,
                    'ai_consent': True,
                    'ai_consent_version': '2026-12-04',
                    'ai_consent_at': '2026-12-13T00:00:00.000Z',
                }),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-v',
                REMOTE_ADDR='10.89.0.1',
            )
            test_resp = client.post(
                '/api/test-scaffolding/generate/',
                data=_json.dumps({
                    'repo': 'octo/app',
                    'file_path': 'src/app.py',
                    'function_name': None,
                    'ai_consent': True,
                    'ai_consent_version': '2026-12-04',
                    'ai_consent_at': '',
                }),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-v',
                REMOTE_ADDR='10.89.0.2',
            )
            consent_resp = client.post(
                '/api/auth/data/consent/',
                data=_json.dumps({
                    'essential': True,
                    'functional': True,
                    'analytics': False,
                    'version': '1.0.0',
                    'timestamp': '2026-12-13T12:00:00.000Z',
                }),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-v',
                REMOTE_ADDR='10.89.0.3',
            )
        self.assertEqual(docs_resp.status_code, 200)
        self.assertEqual(test_resp.status_code, 200)
        self.assertEqual(consent_resp.status_code, 200)

    def test_sensitive_paths_and_public_path_prefix_normalization(self):
        client = Client()
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-sens'}) as mock_v, \
             patch('apps.core.firestore_client.get_user', return_value={'githubLogin': 'octo'}), \
             patch('apps.core.firestore_client.get_user_repos', return_value=[]), \
             patch('apps.core.firestore_client.get_consent_records', return_value=[]), \
             patch('apps.core.firestore_client.get_user_pr_reviews', return_value=[]), \
             patch('apps.core.firestore_client.get_user_docs', return_value=[]), \
             patch('apps.core.firestore_client.get_user_triage_reports', return_value=[]), \
             patch('apps.core.firestore_client.get_user_test_scaffolds', return_value=[]), \
             patch('apps.core.firestore_client.get_user_health_reports', return_value=[]), \
             patch('apps.core.firestore_client.get_user_security_scans', return_value=[]), \
             patch('apps.core.firestore_client.get_user_dep_health_reports', return_value=[]), \
             patch('apps.core.firestore_client.get_user_coverage_gap_reports', return_value=[]), \
             patch('apps.core.firestore_client.get_user_breaking_change_reports', return_value=[]):
            dl = client.get('/api/auth/data/download/', HTTP_AUTHORIZATION='Bearer tok-sens', REMOTE_ADDR='10.89.0.4')
        self.assertEqual(dl.status_code, 200)
        mock_v.assert_called_once_with('tok-sens', check_revoked=True)

        # Missing uid in decoded token must return 401 AUTH_TOKEN_INVALID when DEBUG=False
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'email': 'a@b.com'}):
            no_uid = client.get('/api/auth/me/', HTTP_AUTHORIZATION='Bearer tok-nouid', REMOTE_ADDR='10.89.0.5')
        self.assertEqual(no_uid.status_code, 401)
        self.assertEqual(no_uid.json()['code'], 'AUTH_TOKEN_INVALID')

        # Public path matching is exact-normalized, not naive prefix
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-p'}) as mock_p:
            res = client.get('/api/health/extra/', HTTP_AUTHORIZATION='Bearer tok-p', REMOTE_ADDR='10.89.0.6')
        self.assertEqual(res.status_code, 404)
        mock_p.assert_called_once_with('tok-p', check_revoked=False)

    def test_csp_report_endpoint_accepts_sanitized_reports_and_enforces_limits(self):
        import json as _json
        client = Client()
        with self.settings(DEBUG=False), self.assertLogs('apps.core.views', level='WARNING') as logs:
            resp = client.post(
                '/api/csp-report/',
                data=_json.dumps({
                    'csp-report': {
                        'document-uri': 'https://code-sentinel-seven.vercel.app/login?token=secret123',
                        'violated-directive': 'script-src',
                        'effective-directive': 'script-src',
                        'blocked-uri': 'https://evil.example/a.js?secret=should_not_log\r\ninjected=1',
                    }
                }),
                content_type='application/csp-report',
                REMOTE_ADDR='10.89.0.20',
            )
            rep_v1 = client.post(
                '/api/csp-report/',
                data=_json.dumps([
                    {
                        'type': 'csp-violation',
                        'body': {
                            'effectiveDirective': 'style-src',
                            'blockedURL': 'inline',
                        },
                    }
                ]),
                content_type='application/reports+json',
                REMOTE_ADDR='10.89.0.21',
            )
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(rep_v1.status_code, 204)
        joined = '\n'.join(logs.output)
        self.assertNotIn('should_not_log', joined)
        self.assertNotIn('secret123', joined)

        too_big = client.post(
            '/api/csp-report/',
            data='x' * 17000,
            content_type='application/json',
            REMOTE_ADDR='10.89.0.22',
        )
        self.assertEqual(too_big.status_code, 413)
        bad_json = client.post(
            '/api/csp-report/',
            data='{bad',
            content_type='application/json',
            REMOTE_ADDR='10.89.0.23',
        )
        self.assertEqual(bad_json.status_code, 400)
        bad_method = client.get('/api/csp-report/', REMOTE_ADDR='10.89.0.24')
        self.assertEqual(bad_method.status_code, 405)

    def test_auth_session_nat_users_not_locked_out_while_token_replay_and_anon_limited(self):
        import json as _json
        from apps.core.throttling import PublicEndpointRateLimitMiddleware

        PublicEndpointRateLimitMiddleware.clear_fallback_history()
        client = Client()
        shared_ip = '198.51.100.10'

        # 1. Shared NAT: 40 distinct users with unique tokens from one IP are NOT locked out (< 40/min NAT cap),
        # and hitting 41 distinct tokens trips the 40/min shared-NAT ceiling.
        with self.settings(DEBUG=False), \
             patch('apps.core.throttling.time.time', return_value=1700000010.0), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value=None):
            for idx in range(40):
                resp = client.post(
                    '/api/auth/session/',
                    data=_json.dumps({'firebase_token': f'unique-user-token-{idx}'}),
                    content_type='application/json',
                    REMOTE_ADDR=shared_ip,
                )
                self.assertNotEqual(resp.status_code, 429, f'NAT user {idx} unexpectedly throttled')
            nat_blocked = client.post(
                '/api/auth/session/',
                data=_json.dumps({'firebase_token': 'unique-user-token-40'}),
                content_type='application/json',
                REMOTE_ADDR=shared_ip,
            )
        self.assertEqual(nat_blocked.status_code, 429)
        self.assertTrue(int(nat_blocked['Retry-After']) >= 1)

        # 2. Same token replayed > RL_AUTH_PER_MIN (5) times from one IP hits 429 with Retry-After on attempt 6
        PublicEndpointRateLimitMiddleware.clear_fallback_history()
        replay_ip = '198.51.100.11'
        with self.settings(DEBUG=False), \
             patch('apps.core.throttling.time.time', return_value=1700000010.0), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value=None):
            for idx in range(5):
                resp = client.post(
                    '/api/auth/session/',
                    data=_json.dumps({'firebase_token': 'replayed-token-secret-xyz'}),
                    content_type='application/json',
                    REMOTE_ADDR=replay_ip,
                )
                self.assertNotEqual(resp.status_code, 429, f'Replay {idx} blocked early')
            blocked = client.post(
                '/api/auth/session/',
                data=_json.dumps({'firebase_token': 'replayed-token-secret-xyz'}),
                content_type='application/json',
                REMOTE_ADDR=replay_ip,
            )
        self.assertEqual(blocked.status_code, 429)
        self.assertTrue(int(blocked['Retry-After']) >= 1)
        self.assertEqual(blocked['X-RateLimit-Limit'], '5')

        # 3. Token-less requests keep strict RL_AUTH_PER_MIN (5/min) IP-only limit
        anon_ip = '198.51.100.12'
        with self.settings(DEBUG=False), \
             patch('apps.core.throttling.time.time', return_value=1700000010.0), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value=None):
            for _idx in range(5):
                resp = client.post(
                    '/api/auth/session/',
                    data=_json.dumps({}),
                    content_type='application/json',
                    REMOTE_ADDR=anon_ip,
                )
                self.assertNotEqual(resp.status_code, 429)
            anon_blocked = client.post(
                '/api/auth/session/',
                data=_json.dumps({}),
                content_type='application/json',
                REMOTE_ADDR=anon_ip,
            )
        self.assertEqual(anon_blocked.status_code, 429)
        self.assertTrue(int(anon_blocked['Retry-After']) >= 1)

    def test_auth_session_throttle_does_not_fail_open_when_redis_unavailable(self):
        import json as _json
        from apps.core.throttling import PublicEndpointRateLimitMiddleware, _AtomicFixedWindowCounter

        PublicEndpointRateLimitMiddleware.clear_fallback_history()
        client = Client()
        fail_ip = '198.51.100.13'
        with self.settings(DEBUG=False), \
             patch.dict('os.environ', {'RL_AUTH_PER_MIN': '10'}), \
             patch('apps.core.throttling.time.time', return_value=1700000010.0), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value=None), \
             patch('apps.core.throttling.default_cache.add', side_effect=ConnectionError('redis down')):
            statuses = []
            last_resp = None
            for _idx in range(12):
                r = client.post(
                    '/api/auth/session/',
                    data=_json.dumps({'firebase_token': 'fallback-replay-token-secret'}),
                    content_type='application/json',
                    REMOTE_ADDR=fail_ip,
                )
                statuses.append(r.status_code)
                last_resp = r
        self.assertEqual(statuses.count(429), 2)
        self.assertTrue(int(last_resp['Retry-After']) >= 1)
        keys_joined = ' '.join(_AtomicFixedWindowCounter._fallback_counters.keys())
        self.assertNotIn('fallback-replay-token-secret', keys_joined)

    def test_csp_report_parallel_burst_70_enforces_429_after_30(self):
        import json as _json
        from concurrent.futures import ThreadPoolExecutor
        from apps.core.throttling import PublicEndpointRateLimitMiddleware

        PublicEndpointRateLimitMiddleware.clear_fallback_history()
        burst_ip = '198.51.100.20'
        payload = _json.dumps({'csp-report': {'effective-directive': 'script-src', 'blocked-uri': 'inline'}})

        def send_one(_):
            c = Client()
            r = c.post(
                '/api/csp-report/',
                data=payload,
                content_type='application/csp-report',
                REMOTE_ADDR=burst_ip,
            )
            return r.status_code, r.get('Retry-After')

        with self.settings(DEBUG=False), \
             patch.dict(os.environ, {'GUNICORN_WORKERS': '1'}), \
             patch('apps.core.throttling.time.time', return_value=1700000010.0):
            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(send_one, range(70)))

        codes = [code for code, _ in results]
        retry_headers = [ra for code, ra in results if code == 429]
        self.assertEqual(codes.count(204), 30)
        self.assertEqual(codes.count(429), 40)
        self.assertTrue(all(ra is not None and int(ra) >= 1 for ra in retry_headers))

    def test_get_client_ip_ignores_spoofed_headers_from_untrusted_peer(self):
        from django.test import RequestFactory
        from apps.core.throttling import get_client_ip

        rf = RequestFactory()
        untrusted_req = rf.post(
            '/api/auth/session/',
            REMOTE_ADDR='203.0.113.50',
            HTTP_X_FORWARDED_FOR='1.2.3.4, 198.51.100.99, 172.71.0.1, 10.226.0.1',
            HTTP_CF_CONNECTING_IP='198.51.100.99',
            HTTP_CF_RAY='a6959ec0fa473c23-BOM',
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3):
            self.assertEqual(get_client_ip(untrusted_req), '203.0.113.50')

        proxy_req = rf.post(
            '/api/auth/session/',
            REMOTE_ADDR='10.226.1.10',
            HTTP_X_FORWARDED_FOR='1.2.3.4, 198.51.100.99, 172.71.0.1, 10.226.0.1',
            HTTP_CF_CONNECTING_IP='198.51.100.99',
            HTTP_CF_RAY='a6959ec0fa473c23-BOM',
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=0):
            self.assertEqual(get_client_ip(proxy_req), '10.226.1.10')

    def test_auth_session_spoofed_xff_and_rotating_proxy_hops_enforce_11th_429(self):
        import json as _json
        from apps.core.throttling import PublicEndpointRateLimitMiddleware

        PublicEndpointRateLimitMiddleware.clear_fallback_history()
        real_client = '198.51.100.77'
        body = _json.dumps({'firebase_token': 'bad.token.replay'})

        # Scenario A: Cloudflare + Render Ingress (rotating CF edge, Render LB, spoofed leftmost XFF)
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3), \
             patch('apps.core.throttling.time.time', return_value=1700000200.0), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value=None):
            statuses = []
            for idx in range(6):
                c = Client()
                r = c.post(
                    '/api/auth/session/',
                    data=body,
                    content_type='application/json',
                    REMOTE_ADDR=f'10.226.{idx}.10',
                    HTTP_CF_CONNECTING_IP=real_client,
                    HTTP_CF_RAY=f'ray{idx}abc-BOM',
                    HTTP_X_FORWARDED_FOR=f'9.9.9.{idx}, {real_client}, 172.71.{idx}.5, 10.226.{idx}.10',
                )
                statuses.append((r.status_code, r.get('Retry-After')))

        self.assertTrue(all(s in (400, 401, 503) for s, _ in statuses[:5]), statuses)
        self.assertEqual(statuses[5][0], 429)
        self.assertIsNotNone(statuses[5][1])

        # Scenario B: Right-most XFF minus NUM_PROXIES without CF headers
        PublicEndpointRateLimitMiddleware.clear_fallback_history()
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3), \
             patch('apps.core.throttling.time.time', return_value=1700000300.0), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value=None):
            xff_statuses = []
            for idx in range(6):
                c = Client()
                r = c.post(
                    '/api/auth/session/',
                    data=body,
                    content_type='application/json',
                    REMOTE_ADDR=f'100.64.0.{10 + idx}',
                    HTTP_X_FORWARDED_FOR=f'8.8.8.{idx}, {real_client}, 172.71.{idx}.9, 10.226.{idx}.20',
                )
                xff_statuses.append((r.status_code, r.get('Retry-After')))

        self.assertTrue(all(s in (400, 401, 503) for s, _ in xff_statuses[:5]), xff_statuses)
        self.assertEqual(xff_statuses[5][0], 429)
        self.assertIsNotNone(xff_statuses[5][1])

    def test_ip_burst_throttle_shares_key_across_rotating_proxy_hops(self):
        from django.test import RequestFactory
        from apps.core.throttling import IPBurstRateThrottle

        rf = RequestFactory()
        throttle = IPBurstRateThrottle()
        real_client = '198.51.100.88'
        req1 = rf.get(
            '/api/health/',
            REMOTE_ADDR='10.226.1.2',
            HTTP_X_FORWARDED_FOR=f'1.1.1.1, {real_client}, 172.71.1.2, 10.226.1.2',
        )
        req2 = rf.get(
            '/api/health/',
            REMOTE_ADDR='100.64.10.20',
            HTTP_X_FORWARDED_FOR=f'2.2.2.2, 3.3.3.3, {real_client}, 172.71.9.8, 10.226.9.8',
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3):
            key1 = throttle.get_cache_key(req1, None)
            key2 = throttle.get_cache_key(req2, None)
            self.assertEqual(key1, key2)
            self.assertIn(real_client, key1)

    def test_csp_report_parallel_burst_70_across_rotating_proxies_enforces_429_after_30(self):
        import json as _json
        from concurrent.futures import ThreadPoolExecutor
        from apps.core.throttling import PublicEndpointRateLimitMiddleware

        PublicEndpointRateLimitMiddleware.clear_fallback_history()
        real_client = '198.51.100.91'
        payload = _json.dumps({'csp-report': {'effective-directive': 'script-src', 'blocked-uri': 'inline'}})

        def send_one(idx):
            c = Client()
            r = c.post(
                '/api/csp-report/',
                data=payload,
                content_type='application/csp-report',
                REMOTE_ADDR=f'100.64.1.{idx + 1}',
                HTTP_CF_CONNECTING_IP=real_client,
                HTTP_CF_RAY=f'a6959ec0{idx:04x}-BOM',
                HTTP_X_FORWARDED_FOR=f'1.2.3.{idx}, {real_client}, 172.71.0.{idx % 250}, 10.226.0.{idx % 250}',
            )
            return r.status_code, r.get('Retry-After')

        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3), patch.dict(
            os.environ, {'GUNICORN_WORKERS': '1'}
        ), patch('apps.core.throttling.time.time', return_value=1700000400.0):
            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(send_one, range(70)))

        codes = [code for code, _ in results]
        retry_headers = [ra for code, ra in results if code == 429]
        self.assertEqual(codes.count(204), 30)
        self.assertEqual(codes.count(429), 40)
        self.assertTrue(all(ra is not None and int(ra) >= 1 for ra in retry_headers))

