"""Tests for /api/repos SWR caching, ETag 304, slim fields, and pagination."""
import time
from unittest.mock import patch
from django.test import TestCase, Client
from apps.github_integration import services


class RepoListServiceTests(TestCase):
    """Test GitHub repo list projection, SWR caching, ETag 304, and background pagination."""

    def setUp(self):
        services.invalidate_user_repos_cache('user-1')
        self.sample_raw = [
            {
                'id': 101,
                'full_name': 'octo/hello-world',
                'name': 'hello-world',
                'owner': {'login': 'octo'},
                'description': 'Ignored bulky field',
                'language': 'Python',
                'private': False,
                'default_branch': 'main',
                'updated_at': '2026-10-01T00:00:00Z',
                'extra_blob': {'nested': True},
            }
        ]

    def tearDown(self):
        services.invalidate_user_repos_cache('user-1')

    def test_slim_projection_and_warm_cache_hit(self):
        with patch('apps.github_integration.github_client.list_user_repos_page',
                   return_value=(self.sample_raw, '"etag-1"', False, 200)) as mock_gh, \
             patch('apps.core.firestore_client.get_user_repos',
                   return_value=[{'id': '101'}]):
            cold = services.get_repos_for_user('user-1', 'ghp_tok')
            warm = services.get_repos_for_user('user-1', 'ghp_tok')

        self.assertEqual(cold['cache_status'], 'miss')
        self.assertEqual(warm['cache_status'], 'hit')
        mock_gh.assert_called_once()
        repo = cold['repos'][0]
        self.assertEqual(set(repo.keys()), {'id', 'full_name', 'private', 'default_branch', 'updated_at', 'connected'})
        self.assertTrue(repo['connected'])

    def test_stale_while_revalidate_serves_stale_and_handles_304(self):
        # Seed a stale cache entry
        services._write_cache(
            'user-1',
            [{'id': '101', 'full_name': 'octo/hello-world', 'private': False,
              'default_branch': 'main', 'updated_at': '2026-10-01T00:00:00Z', 'connected': False}],
            etag='"etag-1"',
            fresh_until=time.time() - 10,
        )

        # Synchronous call to _fetch_and_cache with 304 refreshes TTL cleanly
        with patch('apps.github_integration.github_client.list_user_repos_page',
                   return_value=(None, '"etag-1"', False, 304)) as mock_gh, \
             patch('apps.core.firestore_client.get_user_repos',
                   return_value=[{'id': '101'}]):
            cached = services._read_cache('user-1')
            repos, not_modified = services._fetch_and_cache(
                'user-1', 'ghp_tok', cached_etag=cached['etag'], prev_repos=cached['repos']
            )

        self.assertTrue(not_modified)
        self.assertTrue(repos[0]['connected'])
        mock_gh.assert_called_once_with('ghp_tok', page=1, per_page=100, etag='"etag-1"')

    def test_background_pagination_merges_page_2(self):
        page1 = [
            {
                'id': i,
                'full_name': f'octo/repo-{i}',
                'private': False,
                'default_branch': 'main',
                'updated_at': '2026-10-01T00:00:00Z',
                'connected': False,
            }
            for i in range(1, 101)
        ]
        page2_raw = [
            {
                'id': 101,
                'full_name': 'octo/repo-101',
                'private': True,
                'default_branch': 'develop',
                'updated_at': '2026-09-01T00:00:00Z',
            }
        ]
        services._write_cache('user-1', page1, '"etag-p1"', time.time() + 300)

        with patch('apps.github_integration.github_client.list_user_repos_page',
                   return_value=(page2_raw, '"etag-p2"', False, 200)):
            services._fetch_remaining_pages_and_merge('user-1', 'ghp_tok', page1, '"etag-p1"', set())

        merged = services._read_cache('user-1')['repos']
        self.assertEqual(len(merged), 101)
        self.assertEqual(merged[-1]['full_name'], 'octo/repo-101')
        self.assertEqual(merged[-1]['default_branch'], 'develop')

    def test_api_repos_endpoint_headers_and_alias(self):
        client = Client()
        with patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'user-1'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='ghp_tok'), \
             patch('apps.github_integration.services.get_repos_for_user',
                   return_value={'repos': [{'id': '1', 'full_name': 'a/b', 'private': False,
                                            'default_branch': 'main', 'updated_at': '', 'connected': False}],
                                 'cache_status': 'hit'}):
            resp = client.get('/api/repos', HTTP_AUTHORIZATION='Bearer dev-tok')
            self.assertEqual(resp.status_code, 200)
            self.assertIn('private', resp['Cache-Control'])
            self.assertIn('stale-while-revalidate', resp['Cache-Control'])
            self.assertEqual(resp['X-Cache-Status'], 'hit')

            alias_resp = client.get('/api/github/repos/', HTTP_AUTHORIZATION='Bearer dev-tok')
            self.assertEqual(alias_resp.status_code, 200)

    def test_zero_repos_new_user_returns_empty_list(self):
        services.invalidate_user_repos_cache('user-zero')
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'user-zero'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='ghp_zero'), \
             patch('apps.core.firestore_client.get_user_repos', return_value=[]), \
             patch('apps.github_integration.github_client.list_user_repos_page', return_value=([], '"e0"', False, 200)):
            resp = Client().get('/api/repos', HTTP_AUTHORIZATION='Bearer fb-zero')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['repos'], [])

    def test_expired_github_token_clears_token_and_returns_401_reconnect(self):
        from apps.github_integration.github_client import GitHubTokenExpiredError
        services.invalidate_user_repos_cache('user-exp')
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'user-exp'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='ghp_bad'), \
             patch('apps.core.firestore_client.clear_github_token', return_value=True) as mock_clear, \
             patch('apps.github_integration.github_client.list_user_repos_page', side_effect=GitHubTokenExpiredError()):
            resp = Client().get('/api/repos', HTTP_AUTHORIZATION='Bearer fb-exp')
        self.assertEqual(resp.status_code, 401)
        data = resp.json()
        self.assertEqual(data['code'], 'GITHUB_TOKEN_EXPIRED')
        self.assertTrue(data['reconnect'])
        self.assertGreaterEqual(mock_clear.call_count, 1)

    def test_org_restriction_and_rate_limit_return_structured_responses(self):
        from apps.github_integration.github_client import GitHubOrgRestrictionError, GitHubRateLimitError
        services.invalidate_user_repos_cache('user-org')
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'user-org'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='ghp_org'), \
             patch('apps.github_integration.github_client.list_user_repos_page',
                   side_effect=GitHubOrgRestrictionError(approval_url='https://github.com/settings/connections/applications/123')):
            org_resp = Client().get('/api/repos', HTTP_AUTHORIZATION='Bearer fb-org')
        self.assertEqual(org_resp.status_code, 403)
        self.assertEqual(org_resp.json()['code'], 'GITHUB_ORG_APPROVAL_REQUIRED')
        self.assertIn('github.com/settings/connections/applications/123', org_resp.json()['approval_url'])

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'user-org'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='ghp_org'), \
             patch('apps.github_integration.github_client.list_user_repos_page',
                   side_effect=GitHubRateLimitError(retry_after=120)):
            rl_resp = Client().get('/api/repos', HTTP_AUTHORIZATION='Bearer fb-org')
        self.assertEqual(rl_resp.status_code, 429)
        self.assertEqual(rl_resp['Retry-After'], '120')
        self.assertEqual(rl_resp.json()['code'], 'GITHUB_RATE_LIMIT')

    def test_pr_diff_streaming_cap_and_422_error(self):
        from unittest.mock import MagicMock
        from apps.github_integration import github_client
        from apps.github_integration.github_client import GitHubAPIError

        resp_422 = MagicMock()
        resp_422.status_code = 422
        resp_422.headers = {}
        resp_422.json.return_value = {'message': 'Sorry, the diff exceeded the maximum number of files.'}
        mock_session = MagicMock()
        mock_session.get.return_value = resp_422
        with patch('apps.github_integration.github_client.get_session', return_value=mock_session):
            with self.assertRaises(GitHubAPIError) as ctx:
                github_client.get_pr_diff('gho_tok', 'octo', 'app', 1)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.code, 'GITHUB_UNPROCESSABLE')

        # Bounded streaming read stops at max_bytes instead of reading unlimited body
        big_resp = MagicMock()
        big_resp.status_code = 200
        big_resp.headers = {}
        big_resp.iter_content.return_value = [b'a' * 65536 for _ in range(40)]
        mock_session.get.return_value = big_resp
        with patch('apps.github_integration.github_client.get_session', return_value=mock_session):
            diff_text = github_client.get_pr_diff('gho_tok', 'octo', 'app', 1, max_bytes=128 * 1024)
        self.assertEqual(len(diff_text), 128 * 1024)
        big_resp.close.assert_called_once()
