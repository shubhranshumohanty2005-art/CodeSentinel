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
