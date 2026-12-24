# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Regression tests for GitHub owner/repo validation and batch resilience."""

from unittest.mock import MagicMock, patch

from django.test import TestCase
from rest_framework.test import APIRequestFactory

from apps.agents import batch_state, repo_health_agent, views as agent_views
from apps.core import rate_limit
from apps.core.validation import InputValidationError, parse_repo_full_name, validate_repo_id
from apps.github_integration.url_safety import (
    MSG_OWNER_INVALID,
    MSG_OWNER_TOO_LONG,
    MSG_REPO_DOT_SEGMENT,
    MSG_REPO_FORMAT,
    MSG_REPO_INVALID,
    MSG_REPO_TOO_LONG,
    make_safe_repo_key_segment,
)

LONG_TRAILING_HYPHEN_REPO = (
    'shubhranshumohanty2005-art/'
    'Autonomous-Incident-Response-Root-Cause-Analysis-Agent-for-Cloud-Systems-'
)


class GitHubRepoNameValidationTests(TestCase):
    """Validates exact GitHub owner/repo naming rules and safe key generation."""

    def test_exact_long_trailing_hyphen_repo_is_accepted(self):
        owner, repo, repo_id = parse_repo_full_name(LONG_TRAILING_HYPHEN_REPO)
        self.assertEqual(owner, 'shubhranshumohanty2005-art')
        self.assertEqual(
            repo,
            'Autonomous-Incident-Response-Root-Cause-Analysis-Agent-for-Cloud-Systems-',
        )
        self.assertEqual(repo_id, f'{owner}_{repo}')
        self.assertEqual(validate_repo_id(repo_id), repo_id)

    def test_100_char_repo_name_accepted_and_101_rejected(self):
        repo_100 = 'a' * 99 + '-'
        owner, repo, _ = parse_repo_full_name(f'octo/{repo_100}')
        self.assertEqual(owner, 'octo')
        self.assertEqual(len(repo), 100)

        repo_101 = 'a' * 101
        with self.assertRaises(InputValidationError) as ctx:
            parse_repo_full_name(f'octo/{repo_101}')
        self.assertEqual(str(ctx.exception), MSG_REPO_TOO_LONG)
        self.assertNotIn(repo_101, str(ctx.exception))

    def test_trailing_hyphen_dot_underscore_allowed_on_repo(self):
        for name in ('foo-', 'foo.', 'foo_', 'a.b_c-d.', '123-'):
            owner, repo, _ = parse_repo_full_name(f'octo/{name}')
            self.assertEqual(owner, 'octo')
            self.assertEqual(repo, name)

    def test_dot_segments_and_double_dot_rejected(self):
        for bad in ('.', '..'):
            with self.assertRaises(InputValidationError) as ctx:
                parse_repo_full_name(f'octo/{bad}')
            self.assertEqual(str(ctx.exception), MSG_REPO_DOT_SEGMENT)

        with self.assertRaises(InputValidationError) as ctx:
            parse_repo_full_name('octo/foo..bar')
        self.assertEqual(str(ctx.exception), MSG_REPO_DOT_SEGMENT)

    def test_owner_rules_length_and_hyphens(self):
        owner_39 = 'a' + 'b' * 37 + 'c'
        owner, repo, _ = parse_repo_full_name(f'{owner_39}/app')
        self.assertEqual(owner, owner_39)
        self.assertEqual(repo, 'app')

        with self.assertRaises(InputValidationError) as ctx:
            parse_repo_full_name(f"{'a' * 40}/app")
        self.assertEqual(str(ctx.exception), MSG_OWNER_TOO_LONG)

        for bad_owner in ('-octo', 'octo-', 'octo_dev', 'octo.dev'):
            with self.assertRaises(InputValidationError) as ctx:
                parse_repo_full_name(f'{bad_owner}/app')
            self.assertEqual(str(ctx.exception), MSG_OWNER_INVALID)

    def test_unicode_and_slash_injection_rejected_without_echo(self):
        payloads = (
            'octo/répo-secret-token',
            'octo/repo/extra-path',
            'octo/repo?admin=1',
            'octo/../etc',
        )
        for bad in payloads:
            with self.assertRaises(InputValidationError) as ctx:
                parse_repo_full_name(bad)
            msg = str(ctx.exception)
            self.assertIn(msg, {MSG_REPO_FORMAT, MSG_REPO_INVALID, MSG_REPO_DOT_SEGMENT})
            self.assertNotIn('secret-token', msg)
            self.assertNotIn('extra-path', msg)
            self.assertNotIn('admin=1', msg)

    def test_estimate_endpoint_returns_specific_400_without_echo(self):
        factory = APIRequestFactory()
        raw_bad = 'octo/' + ('x' * 101)
        req = factory.get('/api/agents/repo-health/estimate/', {'repo': raw_bad})
        req.user_id = 'u1'
        with patch('apps.agents.views.enforce_rate_limit') as mock_rl:
            mock_rl.return_value.allowed = True
            mock_rl.return_value.headers = {}
            resp = agent_views.repo_health_estimate_view(req)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['error'], MSG_REPO_TOO_LONG)
        self.assertNotIn(raw_bad, resp.data['error'])

    def test_safe_key_segments_and_cache_key_backwards_compat(self):
        self.assertEqual(
            repo_health_agent.build_pr_cache_key('Octo/App', 42, 'deadbeef'),
            'repo_health:pr_review:v1.0.0:octo/app:42:deadbeef',
        )
        long_key = repo_health_agent.build_pr_cache_key(LONG_TRAILING_HYPHEN_REPO, 7, 'abc123')
        self.assertTrue(long_key.startswith('repo_health:pr_review:v1.0.0:'))
        self.assertTrue(long_key.endswith(':7:abc123'))
        self.assertEqual(make_safe_repo_key_segment('test-repo', max_len=100), 'test-repo')
        hashed = make_safe_repo_key_segment('a' * 120, max_len=100)
        self.assertLessEqual(len(hashed), 100)

    def test_lock_key_handles_long_repo_id(self):
        mock_redis = MagicMock()
        mock_redis.set.return_value = True
        with patch('apps.agents.batch_state.get_redis', return_value=mock_redis), \
             patch('apps.agents.batch_state.update_run_state', return_value=True):
            self.assertTrue(batch_state.acquire_run_lock('u1', 'a' * 130, 'batch_1', 'h1'))
        lock_key = mock_redis.set.call_args[0][0]
        self.assertTrue(lock_key.startswith('batch_lock:'))
        self.assertLessEqual(len(lock_key), len('batch_lock:') + 100 + len(':batch_1'))


class RateLimitRedisReconnectTests(TestCase):
    """Verifies transient Redis TCP ConnectionError resets the client before retry."""

    def test_connection_error_calls_reset_redis_client_before_retry(self):
        pipe_ok = MagicMock()
        pipe_ok.execute.return_value = [0, 1, 1, True, 4]
        client_ok = MagicMock()
        client_ok.pipeline.return_value = pipe_ok

        client_bad = MagicMock()
        pipe_bad = MagicMock()
        pipe_bad.execute.side_effect = ConnectionError('Connection lost')
        client_bad.pipeline.return_value = pipe_bad

        with patch('apps.core.rate_limit._get_upstash_credentials', return_value=None), \
             patch('apps.core.redis_client.get_redis', side_effect=[client_bad, client_ok]), \
             patch('apps.core.redis_client.reset_redis_client') as mock_reset, \
             patch('apps.core.rate_limit.time.sleep'):
            counts, backend = rate_limit._execute_window_checks([('k1', 60, 61)], 1000.0)

        self.assertEqual(counts, [1])
        self.assertEqual(backend, 'redis')
        mock_reset.assert_called_once()


class BatchSingleExpensiveAndResilienceTests(TestCase):
    """Verifies one-batch = one EXPENSIVE request, concurrency, and retry_failed_only."""

    def _allowed_rl(self):
        rl = MagicMock()
        rl.allowed = True
        rl.headers = {}
        rl.limit = 8
        rl.remaining = 7
        rl.reset = 999999
        rl.retry_after = 0
        rl.tier = 'EXPENSIVE'
        return rl

    def test_new_batch_uses_expensive_and_active_continuation_uses_global(self):
        factory = APIRequestFactory()
        allowed_rl = self._allowed_rl()
        step_result = {'runId': 'batch_active1', 'status': 'running', 'hasMore': True, 'percent': 25}

        # 1. New run (no run_id) -> EXPENSIVE
        req_new = factory.post(
            '/api/agents/repo-health/batch/run/',
            {'repo': 'octo/app', 'ai_consent': True, 'ai_consent_version': '2026-12-23'},
            format='json',
        )
        req_new.user_id = 'u1'
        with patch('apps.agents.views.enforce_rate_limit', return_value=allowed_rl) as mock_rl, \
             patch('apps.agents.views.db.get_github_token', return_value='tok'), \
             patch('apps.agents.views.batch_agent.run_batch_step', return_value=step_result):
            resp = agent_views.batch_run_health_agent_view(req_new)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_rl.call_args[0][1], 'EXPENSIVE')

        # 2. Verified active owned continuation -> GLOBAL & skips BatchStartAIHourlyThrottle
        req_cont = factory.post(
            '/api/agents/repo-health/batch/run/',
            {
                'repo': 'octo/app',
                'run_id': 'batch_active1',
                'ai_consent': True,
                'ai_consent_version': '2026-12-23',
            },
            format='json',
        )
        req_cont.user_id = 'u1'
        with patch('apps.agents.views.get_run_state', return_value={'status': 'running'}), \
             patch('apps.agents.views.enforce_rate_limit', return_value=allowed_rl) as mock_rl, \
             patch('apps.agents.views.db.get_github_token', return_value='tok'), \
             patch('apps.agents.views.batch_agent.run_batch_step', return_value=step_result):
            resp_cont = agent_views.batch_run_health_agent_view(req_cont)
            throttle_req = MagicMock(
                user_id='u1',
                data={
                    'repo': 'octo/app',
                    'run_id': 'batch_active1',
                    'ai_consent': True,
                    'ai_consent_version': '2026-12-23',
                },
                _verified_batch_continuation=None,
            )
            throttle = agent_views.BatchStartAIHourlyThrottle()
            self.assertTrue(throttle.allow_request(throttle_req, None))
        self.assertEqual(resp_cont.status_code, 200)
        self.assertEqual(mock_rl.call_args[0][1], 'GLOBAL')

        # 3. Fake/nonexistent run_id -> EXPENSIVE
        req_fake = factory.post(
            '/api/agents/repo-health/batch/run/',
            {
                'repo': 'octo/app',
                'run_id': 'batch_fake',
                'ai_consent': True,
                'ai_consent_version': '2026-12-23',
            },
            format='json',
        )
        req_fake.user_id = 'u1'
        with patch('apps.agents.views.get_run_state', return_value=None), \
             patch('apps.agents.views.enforce_rate_limit', return_value=allowed_rl) as mock_rl, \
             patch('apps.agents.views.db.get_github_token', return_value='tok'), \
             patch('apps.agents.views.batch_agent.run_batch_step', side_effect=LookupError('not found')):
            resp_fake = agent_views.batch_run_health_agent_view(req_fake)
        self.assertEqual(resp_fake.status_code, 404)
        self.assertEqual(mock_rl.call_args[0][1], 'EXPENSIVE')

        # 4. retry_failed_only=True -> EXPENSIVE
        req_retry = factory.post(
            '/api/agents/repo-health/batch/run/',
            {
                'repo': 'octo/app',
                'run_id': 'batch_active1',
                'retry_failed_only': True,
                'ai_consent': True,
                'ai_consent_version': '2026-12-23',
            },
            format='json',
        )
        req_retry.user_id = 'u1'
        with patch('apps.agents.views.get_run_state', return_value={'status': 'completed'}), \
             patch('apps.agents.views.enforce_rate_limit', return_value=allowed_rl) as mock_rl, \
             patch('apps.agents.views.db.get_github_token', return_value='tok'), \
             patch('apps.agents.views.batch_agent.run_batch_step', return_value=step_result) as mock_step:
            resp_retry = agent_views.batch_run_health_agent_view(req_retry)
        self.assertEqual(resp_retry.status_code, 200)
        self.assertEqual(mock_rl.call_args[0][1], 'EXPENSIVE')
        self.assertTrue(mock_step.call_args.kwargs.get('retry_failed_only'))

    def test_retry_failed_only_skips_succeeded_prs_and_emits_progress(self):
        pr_queue = [
            {'number': 1, 'title': 'PR 1', 'html_url': '', 'user': {'login': 'a'}, 'head': {'sha': 's1'}},
            {'number': 2, 'title': 'PR 2', 'html_url': '', 'user': {'login': 'b'}, 'head': {'sha': 's2'}},
        ]
        run_state = {
            'status': 'completed',
            'prQueue': pr_queue,
            'issueQueue': [],
            'totalPrs': 2,
            'totalIssues': 0,
            'currentBatch': 1,
            'results': {
                'prReviews': [{'number': 1, 'headSha': 's1', 'summary': 'good', 'risk_level': 'low'}],
                'failedPrs': [{'number': 2, 'title': 'PR 2', 'code': 'PR_REVIEW_FAILED', 'error': 'boom'}],
                'issueSummaries': [],
            },
        }
        seen_prs = []
        progress_events = []

        def fake_review(_tok, _owner, _repo, pr, chain_timeout=15.0):
            seen_prs.append(int(pr['number']))
            return True, {'number': int(pr['number']), 'headSha': 's2', 'summary': 'retried', 'risk_level': 'low'}

        with patch('apps.agents.repo_health_agent.db.get_github_token', return_value='tok'), \
             patch('apps.agents.repo_health_agent.get_cached_pr_review', return_value=None), \
             patch('apps.agents.repo_health_agent._review_single_pr', side_effect=fake_review), \
             patch('apps.core.rate_limit.enforce_rate_limit') as mock_rl:
            step = repo_health_agent.run_batch_step(
                repo_full='octo/app',
                uid='u1',
                run_id='batch_r1',
                run_state=run_state,
                progress_cb=progress_events.append,
                retry_failed_only=True,
            )

        self.assertEqual(seen_prs, [2])
        self.assertEqual(step['failedPrs'], 0)
        self.assertEqual(step['processedPrs'], 2)
        self.assertTrue(len(progress_events) >= 2)
        mock_rl.assert_not_called()
