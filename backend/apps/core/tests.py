"""Unit tests for core middleware, timing instrumentation, and auth/cache helpers."""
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
        fake_auth.verify_id_token.assert_called_once_with('tok-abc')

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
        fake_auth.verify_id_token.assert_called_once_with('tok-expired')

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
        self.assertEqual(fake_auth.verify_id_token.call_args_list[1][1], {'check_revoked': True})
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
        import json, os, tempfile
        import apps.core.firebase_auth as fb_mod

        fake_creds = MagicMock()
        fake_creds.Certificate.return_value = 'cert-obj'
        fake_fb = SimpleNamespace(
            credentials=fake_creds,
            get_app=MagicMock(side_effect=ValueError('no app')),
            initialize_app=MagicMock(return_value='app-obj'),
        )

        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as tmp:
            json.dump({'type': 'service_account', 'project_id': 'p1'}, tmp)
            tmp_path = tmp.name

        try:
            # 1) Existing file path wins
            fb_mod._firebase_app = None
            with self.settings(FIREBASE_ADMIN_SDK_JSON_PATH=tmp_path, FIREBASE_ADMIN_SDK_JSON='{"project_id":"p2"}', FIREBASE_PROJECT_ID='p1', FIREBASE_RTDB_URL=''), \
                 patch.dict(sys.modules, {'firebase_admin': fake_fb}), \
                 self.assertLogs('apps.core.firebase_auth', level='INFO') as cm:
                fb_mod._get_firebase_app()
            self.assertTrue(any('credential_source=file:FIREBASE_ADMIN_SDK_JSON_PATH' in m for m in cm.output))
            fake_creds.Certificate.assert_called_with(tmp_path)

            # 2) Missing file path falls back to FIREBASE_ADMIN_SDK_JSON env var
            fb_mod._firebase_app = None
            fake_creds.Certificate.reset_mock()
            with self.settings(FIREBASE_ADMIN_SDK_JSON_PATH='/nonexistent/sa.json', FIREBASE_ADMIN_SDK_JSON='{"project_id":"p2"}', FIREBASE_PROJECT_ID='p1', FIREBASE_RTDB_URL=''), \
                 patch.dict(sys.modules, {'firebase_admin': fake_fb}), \
                 self.assertLogs('apps.core.firebase_auth', level='INFO') as cm:
                fb_mod._get_firebase_app()
            self.assertTrue(any('credential_source=env:FIREBASE_ADMIN_SDK_JSON' in m for m in cm.output))
            fake_creds.Certificate.assert_called_with({'project_id': 'p2'})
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
                 patch('apps.core.firestore_client.get_user', return_value={'githubTokenEncrypted': encrypted}) as mock_get_user:
                t1 = db.get_github_token('u-cache-test')
                t2 = db.get_github_token('u-cache-test')

                self.assertEqual(t1, 'ghp_secret123')
                self.assertEqual(t2, 'ghp_secret123')
                mock_get_user.assert_called_once_with('u-cache-test')

                db.invalidate_github_token_cache('u-cache-test')
                t3 = db.get_github_token('u-cache-test')
                self.assertEqual(t3, 'ghp_secret123')
                self.assertEqual(mock_get_user.call_count, 2)
