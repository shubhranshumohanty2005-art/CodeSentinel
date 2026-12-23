# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit and view tests for the Repo Health Agent."""
from contextlib import ExitStack
import json
import os
import threading
import time
from unittest.mock import MagicMock, patch

from django.test import Client, TestCase

from apps.agents import repo_health_agent
from apps.ai.ai_client import AIRateLimitError, AllProvidersCappedError
from apps.core.rate_limit import RateLimitResult
from apps.github_integration import github_client as gh

_ALLOWED_RL = RateLimitResult(
    allowed=True,
    limit=10,
    remaining=9,
    reset=60,
    retry_after=0,
    tier='EXPENSIVE',
    backend='memory',
)


def _make_pr(number, title='Fix bug', sha='abc123def456', author='alice'):
    return {
        'number': number,
        'title': title,
        'html_url': f'https://github.com/octo/app/pull/{number}',
        'user': {'login': author},
        'head': {'sha': sha},
    }


def _make_issue(number, title='Crash on startup', labels=None):
    return {
        'number': number,
        'title': title,
        'html_url': f'https://github.com/octo/app/issues/{number}',
        'labels': [{'name': lbl} for lbl in (labels or [])],
        'state': 'open',
        'created_at': '2026-12-01T00:00:00Z',
    }


def _make_diff_summary(
    summary='Updated auth handling.',
    risk_level='medium',
    change_type='bugfix',
    key_changes=None,
    provider='nvidia',
):
    return {
        'data': {
            'summary': summary,
            'risk_level': risk_level,
            'change_type': change_type,
            'key_changes': key_changes if key_changes is not None else ['Tightened token validation'],
        },
        'provider': provider,
    }


class RepoHealthAgentTests(TestCase):
    """Test concurrency cap, caching, access scoping, compact prompts, fallback, summary_only, and quota."""

    def test_concurrency_capped_at_two(self):
        prs = [_make_pr(i, f'PR {i}', sha=f'sha{i}') for i in range(1, 6)]
        lock = threading.Lock()
        active = 0
        max_active = 0

        def slow_summarize(diff_content, context=None, charge_quota=True, chain_timeout=None):
            nonlocal active, max_active
            self.assertFalse(charge_quota)
            self.assertIsNotNone(chain_timeout)
            self.assertLessEqual(chain_timeout, 18.0)
            with lock:
                active += 1
                if active > max_active:
                    max_active = active
            time.sleep(0.05)
            with lock:
                active -= 1
            return _make_diff_summary(summary=f'Summary for {context}', risk_level='low')

        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.db, 'update_job_status'), \
             patch.object(repo_health_agent.db, 'clear_job_status'), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=prs), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=[]), \
             patch.object(repo_health_agent.gh, 'get_pr_diff', return_value='diff --git a/a.py b/a.py\n+x = 1'), \
             patch.object(repo_health_agent, 'summarize_diff', side_effect=slow_summarize), \
             patch.object(repo_health_agent, 'cache_get_json', return_value=None), \
             patch.object(repo_health_agent, 'cache_set_json', return_value=True), \
             patch.object(
                 repo_health_agent.ai_client, 'reserve_daily_budget', return_value='ai_usage:daily:2026-12-23'
             ) as mock_reserve, \
             patch.object(repo_health_agent.ai_client, 'refund_daily_budget') as mock_refund, \
             patch.object(
                 repo_health_agent.ai_client,
                 'generate',
                 return_value={'content': 'Score: 95/100', 'provider': 'nvidia'},
             ):
            report = repo_health_agent.run('octo/app', 'user-1')

        self.assertLessEqual(max_active, 2, f'Expected max concurrency <= 2, got {max_active}')
        self.assertEqual(report['openPRCount'], 5)
        self.assertEqual(report['totalOpenPRs'], 5)
        self.assertEqual(report['failedPRCount'], 0)
        self.assertEqual(report['cachedPRCount'], 0)
        mock_reserve.assert_called_once_with(1)
        mock_refund.assert_not_called()

    def test_pr_cache_key_format_and_ttl_clamping(self):
        key = repo_health_agent.build_pr_cache_key('Octo/App', '42', 'deadbeef')
        self.assertEqual(
            key,
            f'repo_health:pr_review:v{repo_health_agent.PR_REVIEW_PROMPT_VERSION}:octo/app:42:deadbeef',
        )

        with patch.dict(os.environ, {'REPO_HEALTH_PR_CACHE_TTL': '10'}):
            self.assertEqual(repo_health_agent._get_pr_cache_ttl(), 60)
        with patch.dict(os.environ, {'REPO_HEALTH_PR_CACHE_TTL': '999999'}):
            self.assertEqual(repo_health_agent._get_pr_cache_ttl(), 3600)
        with patch.dict(os.environ, {'REPO_HEALTH_PR_CACHE_TTL': 'bad'}):
            self.assertEqual(repo_health_agent._get_pr_cache_ttl(), 3600)
        self.assertLessEqual(repo_health_agent._get_total_deadline_seconds(), 75.0)
        with patch.dict(os.environ, {'REPO_HEALTH_DEADLINE_SECONDS': '200'}):
            self.assertEqual(repo_health_agent._get_total_deadline_seconds(), 75.0)

    def test_pr_cache_hit_skips_summarize_diff_and_tracks_cached_count(self):
        prs = [
            _make_pr(1, 'Cached PR', sha='sha-cached'),
            _make_pr(2, 'Fresh PR', sha='sha-fresh'),
            _make_pr(3, 'No SHA PR', sha=''),
        ]
        cached_entry = {
            'number': 1,
            'title': 'Cached PR',
            'url': 'https://github.com/octo/app/pull/1',
            'author': 'alice',
            'headSha': 'sha-cached',
            'summary': 'Already reviewed',
            'risk_level': 'low',
            'change_type': 'docs',
            'key_changes': ['Updated README'],
            'provider': 'gemini',
        }

        def fake_cache_get(key):
            if key == repo_health_agent.build_pr_cache_key('octo/app', 1, 'sha-cached'):
                return cached_entry
            return None

        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=prs), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=[]), \
             patch.object(repo_health_agent.gh, 'get_pr_diff', return_value='+line'), \
             patch.object(repo_health_agent, 'summarize_diff', return_value=_make_diff_summary()) as mock_sum, \
             patch.object(repo_health_agent, 'cache_get_json', side_effect=fake_cache_get) as mock_cget, \
             patch.object(repo_health_agent, 'cache_set_json', return_value=True) as mock_cset, \
             patch.object(
                 repo_health_agent.ai_client, 'reserve_daily_budget', return_value='ai_usage:daily:2026-12-23'
             ), \
             patch.object(
                 repo_health_agent.ai_client,
                 'generate',
                 return_value={'content': 'Healthy repo.', 'provider': 'nvidia'},
             ):
            report = repo_health_agent.run('octo/app', 'user-1')

        # Only PR #2 and PR #3 should call summarize_diff; PR #1 came from cache.
        self.assertEqual(mock_sum.call_count, 2)
        # Only PR #2 (non-empty headSha) should be written to cache; PR #3 skipped.
        self.assertEqual(mock_cset.call_count, 1)
        written_key = mock_cset.call_args.args[0]
        self.assertEqual(written_key, repo_health_agent.build_pr_cache_key('octo/app', 2, 'sha-fresh'))
        # PR #3 has empty headSha so cache_get should not have been called for it.
        self.assertEqual(mock_cget.call_count, 2)

        self.assertEqual(report['openPRCount'], 3)
        self.assertEqual(report['totalOpenPRs'], 3)
        self.assertEqual(report['cachedPRCount'], 1)
        self.assertEqual(report['failedPRCount'], 0)
        cached_item = next(r for r in report['prReviews'] if r['number'] == 1)
        self.assertTrue(cached_item['cached'])
        fresh_item = next(r for r in report['prReviews'] if r['number'] == 2)
        self.assertFalse(fresh_item['cached'])

    def test_set_cached_pr_review_redacts_secrets_and_skips_errors(self):
        with patch.object(repo_health_agent, 'cache_set_json', return_value=True) as mock_cset:
            self.assertFalse(repo_health_agent.set_cached_pr_review('octo/app', 1, 'sha1', {'error': 'boom'}))
            self.assertFalse(repo_health_agent.set_cached_pr_review('octo/app', 1, '', {'summary': 'ok'}))
            mock_cset.assert_not_called()

            secret_key = 'sk-' + 'proj-' + '1234567890' + 'abcdefghijklmnop'
            ok = repo_health_agent.set_cached_pr_review(
                'octo/app',
                1,
                'sha1',
                {
                    'number': 1,
                    'title': f'Uses {secret_key}',
                    'summary': f'Found key {secret_key} in config',
                    'risk_level': 'high',
                    'change_type': 'config',
                    'key_changes': [f'Added {secret_key}'],
                    'provider': 'nvidia',
                },
            )
            self.assertTrue(ok)
            stored = mock_cset.call_args.args[1]
            self.assertNotIn(secret_key, json.dumps(stored))

    def test_access_error_does_not_serve_cached_pr_reviews(self):
        access_errors = [
            gh.GitHubTokenExpiredError(),
            gh.GitHubPermissionError('Forbidden', status_code=403),
            gh.GitHubPermissionError('Not Found', status_code=404),
            gh.GitHubAPIError('Denied', status_code=403),
            gh.GitHubAPIError('Missing', status_code=404),
        ]
        for exc in access_errors:
            with self.subTest(exc=repr(exc)):
                with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
                     patch.object(repo_health_agent.gh, 'list_pull_requests', side_effect=exc), \
                     patch.object(repo_health_agent.gh, 'list_issues', return_value=[]), \
                     patch.object(repo_health_agent, 'cache_get_json') as mock_cget, \
                     patch.object(repo_health_agent.ai_client, 'reserve_daily_budget') as mock_reserve:
                    with self.assertRaises(type(exc)):
                        repo_health_agent.run('octo/app', 'user-1')
                mock_cget.assert_not_called()
                mock_reserve.assert_not_called()

    def test_failed_pr_reviews_excluded_from_open_pr_count_and_not_cached(self):
        prs = [
            _make_pr(1, 'Good PR', sha='sha1'),
            _make_pr(2, 'Broken PR', sha='sha2'),
        ]

        def diff_side_effect(token, owner, repo_name, pr_number):
            if pr_number == 2:
                raise gh.GitHubAPIError('boom sk-proj-secret12345678901234567890', status_code=500)
            return '+ok'

        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=prs), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=[]), \
             patch.object(repo_health_agent.gh, 'get_pr_diff', side_effect=diff_side_effect), \
             patch.object(repo_health_agent, 'summarize_diff', return_value=_make_diff_summary(risk_level='low')), \
             patch.object(repo_health_agent, 'cache_get_json', return_value=None), \
             patch.object(repo_health_agent, 'cache_set_json', return_value=True) as mock_cset, \
             patch.object(
                 repo_health_agent.ai_client, 'reserve_daily_budget', return_value='ai_usage:daily:2026-12-23'
             ), \
             patch.object(
                 repo_health_agent.ai_client,
                 'generate',
                 return_value={'content': 'One PR failed.', 'provider': 'groq'},
             ):
            report = repo_health_agent.run('octo/app', 'user-1')

        self.assertEqual(report['openPRCount'], 1)
        self.assertEqual(report['totalOpenPRs'], 2)
        self.assertEqual(report['failedPRCount'], 1)
        self.assertEqual([r['number'] for r in report['prReviews']], [1])
        self.assertEqual([r['number'] for r in report['failedPRs']], [2])
        self.assertNotIn('sk-proj-', json.dumps(report['failedPRs']))
        self.assertEqual(mock_cset.call_count, 1)
        self.assertIn(':1:sha1', mock_cset.call_args.args[0])

    def test_compact_summary_prompt_excludes_diffs_includes_counts_and_caps_length(self):
        long_summary = 'A' * 500
        pr_reviews = [
            {
                'number': i,
                'title': f'PR {i} title ' + ('T' * 200),
                'author': f'dev{i}',
                'risk_level': 'high' if i == 1 else ('medium' if i == 2 else 'low'),
                'change_type': 'feature',
                'summary': long_summary,
                'key_changes': ['Finding one ' + ('K' * 200), 'Finding two', 'Finding three ignored'],
                'diff': 'DIFF_SHOULD_NEVER_APPEAR_IN_PROMPT',
            }
            for i in range(1, 6)
        ]
        failed_prs = [{'number': 99, 'title': 'Failed PR', 'code': 'GITHUB_RATE_LIMIT'}]
        issues = [_make_issue(i, f'Issue {i} ' + ('I' * 150), labels=['bug', 'urgent']) for i in range(1, 12)]

        prompt = repo_health_agent.build_compact_summary_prompt(
            'octo/app',
            pr_reviews,
            failed_prs,
            issues,
            max_chars=8000,
        )
        self.assertNotIn('DIFF_SHOULD_NEVER_APPEAR_IN_PROMPT', prompt)
        self.assertIn('high=1, medium=1, low=3', prompt)
        self.assertIn('Failed PR reviews: 1 (#99)', prompt)
        self.assertIn('<untrusted_data name="repo_health_data">', prompt)
        self.assertNotIn('Finding three ignored', prompt)
        self.assertLessEqual(len(prompt), 8000)

        tight_prompt = repo_health_agent.build_compact_summary_prompt(
            'octo/app',
            pr_reviews,
            failed_prs,
            issues,
            max_chars=1000,
        )
        self.assertLessEqual(len(tight_prompt), 1000)

    def test_summary_failure_degrades_gracefully_and_refunds_when_no_ai_succeeded(self):
        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=[_make_pr(1, sha='s1')]), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=[_make_issue(10, labels=['bug'])]), \
             patch.object(repo_health_agent.gh, 'get_pr_diff', return_value='+x'), \
             patch.object(
                 repo_health_agent, 'summarize_diff', side_effect=AIRateLimitError('nvapi-secret1234567890')
             ), \
             patch.object(repo_health_agent, 'cache_get_json', return_value=None), \
             patch.object(repo_health_agent, 'cache_set_json', return_value=True), \
             patch.object(
                 repo_health_agent.ai_client, 'reserve_daily_budget', return_value='ai_usage:daily:2026-12-23'
             ) as mock_reserve, \
             patch.object(repo_health_agent.ai_client, 'refund_daily_budget') as mock_refund, \
             patch.object(
                 repo_health_agent.ai_client,
                 'generate',
                 side_effect=AllProvidersCappedError('All capped sk-proj-shouldnotleak1234567890'),
             ) as mock_gen:
            report = repo_health_agent.run('octo/app', 'user-1')

        self.assertEqual(report['aiProvider'], 'fallback-rule')
        self.assertTrue(report['summaryFallback'])
        self.assertEqual(report['summaryErrorCode'], 'AI_ALL_PROVIDERS_CAPPED')
        self.assertIsInstance(report['summaryError'], str)
        self.assertNotIn('sk-proj-', report['summaryError'])
        self.assertNotIn('Health summary generation failed:', report['healthSummary'])
        self.assertIn('Health Score:', report['healthSummary'])
        self.assertIn('Top 3 Action Items:', report['healthSummary'])
        self.assertEqual(mock_gen.call_args.kwargs.get('charge_quota'), False)
        mock_reserve.assert_called_once_with(1)
        mock_refund.assert_called_once_with('ai_usage:daily:2026-12-23', 1)

    def test_summary_failure_does_not_refund_when_uncached_pr_ai_succeeded(self):
        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=[_make_pr(1, sha='s1')]), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=[]), \
             patch.object(repo_health_agent.gh, 'get_pr_diff', return_value='+x'), \
             patch.object(repo_health_agent, 'summarize_diff', return_value=_make_diff_summary(risk_level='high')), \
             patch.object(repo_health_agent, 'cache_get_json', return_value=None), \
             patch.object(repo_health_agent, 'cache_set_json', return_value=True), \
             patch.object(
                 repo_health_agent.ai_client, 'reserve_daily_budget', return_value='ai_usage:daily:2026-12-23'
             ) as mock_reserve, \
             patch.object(repo_health_agent.ai_client, 'refund_daily_budget') as mock_refund, \
             patch.object(repo_health_agent.ai_client, 'generate', side_effect=RuntimeError('boom')):
            report = repo_health_agent.run('octo/app', 'user-1')

        self.assertEqual(report['aiProvider'], 'fallback-rule')
        self.assertTrue(report['summaryFallback'])
        self.assertEqual(report['summaryErrorCode'], 'AI_SUMMARY_FAILED')
        self.assertIn('PR #1', report['healthSummary'])
        mock_reserve.assert_called_once_with(1)
        mock_refund.assert_not_called()

    def test_summary_only_skips_pr_ai_and_reuses_cache_and_saved_report(self):
        prs = [
            _make_pr(1, 'Redis cached', sha='sha-1'),
            _make_pr(2, 'Saved report', sha='sha-2'),
            _make_pr(3, 'Missing review', sha='sha-3'),
        ]
        redis_entry = {
            'number': 1,
            'title': 'Redis cached',
            'url': 'https://github.com/octo/app/pull/1',
            'author': 'alice',
            'headSha': 'sha-1',
            'summary': 'From Redis',
            'risk_level': 'low',
            'change_type': 'docs',
            'key_changes': [],
            'provider': 'nvidia',
        }
        saved_report = {
            'prReviews': [
                {
                    'number': 2,
                    'title': 'Saved report',
                    'url': 'https://github.com/octo/app/pull/2',
                    'author': 'bob',
                    'headSha': 'sha-2',
                    'summary': 'From Firestore',
                    'risk_level': 'medium',
                    'change_type': 'refactor',
                    'key_changes': ['Simplified helper'],
                    'provider': 'gemini',
                },
                {
                    'number': 3,
                    'title': 'Stale commit',
                    'headSha': 'old-sha-3',
                    'summary': 'Should not match',
                    'risk_level': 'low',
                    'change_type': 'test',
                    'provider': 'groq',
                },
            ],
        }

        def fake_cache_get(key):
            return redis_entry if key == repo_health_agent.build_pr_cache_key('octo/app', 1, 'sha-1') else None

        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'get_latest_health_report', return_value=saved_report), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=prs), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=[]), \
             patch.object(repo_health_agent, 'summarize_diff') as mock_sum, \
             patch.object(repo_health_agent, 'cache_get_json', side_effect=fake_cache_get), \
             patch.object(
                 repo_health_agent.ai_client, 'reserve_daily_budget', return_value='ai_usage:daily:2026-12-23'
             ) as mock_reserve, \
             patch.object(
                 repo_health_agent.ai_client,
                 'generate',
                 return_value={'content': 'Retried summary.', 'provider': 'gemini'},
             ) as mock_gen:
            report = repo_health_agent.run('octo/app', 'user-1', summary_only=True)

        mock_sum.assert_not_called()
        mock_reserve.assert_called_once_with(1)
        self.assertEqual(mock_gen.call_args.kwargs.get('charge_quota'), False)
        self.assertEqual(report['openPRCount'], 2)
        self.assertEqual(report['totalOpenPRs'], 3)
        self.assertEqual(report['cachedPRCount'], 2)
        self.assertEqual(report['failedPRCount'], 1)
        self.assertEqual(report['failedPRs'][0]['number'], 3)
        self.assertEqual(report['failedPRs'][0]['code'], 'NOT_CACHED')
        self.assertFalse(report['summaryFallback'])
        self.assertIsNone(report['summaryError'])
        self.assertIsNone(report['summaryErrorCode'])


class RepoHealthViewValidationTests(TestCase):
    """Test request validation and summary_only forwarding on /api/agents/repo-health/run/."""

    def test_rejects_non_bool_summary_only_and_unknown_fields(self):
        client = Client()
        bad_bodies = [
            {'repo': 'octo/app', 'ai_consent': True, 'summary_only': 'true'},
            {'repo': 'octo/app', 'ai_consent': True, 'summary_only': 1},
            {'repo': 'octo/app', 'ai_consent': True, 'summary_only': None},
            {'repo': 'octo/app', 'ai_consent': True, 'uid': 'other'},
        ]
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-view'}), \
             patch('apps.agents.views.enforce_rate_limit', return_value=_ALLOWED_RL), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationIPHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.IPBurstRateThrottle.allow_request', return_value=True), \
             patch('apps.agents.repo_health_agent.run') as mock_run:
            for idx, body in enumerate(bad_bodies, start=1):
                resp = client.post(
                    '/api/agents/repo-health/run/',
                    data=json.dumps(body),
                    content_type='application/json',
                    HTTP_AUTHORIZATION='Bearer tok-view',
                    REMOTE_ADDR=f'10.99.0.{idx}',
                )
                self.assertEqual(resp.status_code, 400, f'Expected 400 for body={body}, got {resp.content}')
                self.assertEqual(resp.json().get('code'), 'INVALID_INPUT')
        mock_run.assert_not_called()

    def test_accepts_summary_only_true_and_forwards_to_agent(self):
        client = Client()
        fake_report = {'id': 'health_1', 'repoFullName': 'octo/app', 'healthSummary': 'ok'}
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-view'}), \
             patch('apps.agents.views.enforce_rate_limit', return_value=_ALLOWED_RL), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_valid'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.metrics.increment'), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationIPHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.IPBurstRateThrottle.allow_request', return_value=True), \
             patch('apps.agents.repo_health_agent.run', return_value=fake_report) as mock_run:
            resp = client.post(
                '/api/agents/repo-health/run/',
                data=json.dumps({'repo': 'octo/app', 'ai_consent': True, 'summary_only': True}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-view',
                REMOTE_ADDR='10.99.0.50',
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(mock_run.call_args.kwargs.get('summary_only'), True)
        self.assertEqual(resp.json().get('report'), fake_report)

    def test_defaults_summary_only_false_when_omitted(self):
        client = Client()
        fake_report = {'id': 'health_3', 'repoFullName': 'octo/app', 'healthSummary': 'ok'}
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-view'}), \
             patch('apps.agents.views.enforce_rate_limit', return_value=_ALLOWED_RL), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_valid'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.metrics.increment'), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationIPHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.IPBurstRateThrottle.allow_request', return_value=True), \
             patch('apps.agents.repo_health_agent.run', return_value=fake_report) as mock_run:
            resp = client.post(
                '/api/agents/repo-health/run/',
                data=json.dumps({'repo': 'octo/app', 'ai_consent': True}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-view',
                REMOTE_ADDR='10.99.0.52',
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(mock_run.call_args.kwargs.get('summary_only'), False)

    def test_sse_stream_forwards_summary_only_true(self):
        client = Client()
        fake_report = {'id': 'health_2', 'repoFullName': 'octo/app', 'healthSummary': 'ok'}
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-view'}), \
             patch('apps.agents.views.enforce_rate_limit', return_value=_ALLOWED_RL), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_valid'), \
             patch('apps.core.metrics.increment'), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationIPHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.IPBurstRateThrottle.allow_request', return_value=True), \
             patch('apps.agents.repo_health_agent.run', return_value=fake_report) as mock_run:
            resp = client.post(
                '/api/agents/repo-health/run/?stream=true',
                data=json.dumps({'repo': 'octo/app', 'ai_consent': True, 'summary_only': True}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-view',
                HTTP_ACCEPT='text/event-stream, application/json',
                REMOTE_ADDR='10.99.0.51',
            )
            self.assertEqual(resp.status_code, 200)
            body = b''.join(resp.streaming_content).decode('utf-8')
        self.assertIn('event: result', body)
        self.assertEqual(mock_run.call_args.kwargs.get('summary_only'), True)


class RepoHealthEndToEndTests(TestCase):
    """Mocked end-to-end tests: success, partial failure, all providers failing, Redis down, Retry summary."""

    def setUp(self):
        from apps.ai import ai_client
        ai_client.reset_all_circuits()
        ai_client.reset_local_attempt_counters()
        ai_client._local_daily_budget.clear()

    def _post_health(self, body, addr='10.99.1.1'):
        client = Client()
        return client.post(
            '/api/agents/repo-health/run/',
            data=json.dumps(body),
            content_type='application/json',
            HTTP_AUTHORIZATION='Bearer tok-e2e',
            REMOTE_ADDR=addr,
        )

    def _base_patches(self, *, prs, redis_obj=None, saved_report=None):
        return (
            self.settings(DEBUG=False, NVIDIA_API_KEY='nv-k', GEMINI_API_KEY='gm-k', GROQ_API_KEY='gq-k'),
            patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-e2e'}),
            patch('apps.agents.views.enforce_rate_limit', return_value=_ALLOWED_RL),
            patch('apps.core.firestore_client.get_github_token', return_value='gho_e2e'),
            patch('apps.core.firestore_client.update_job_status'),
            patch('apps.core.firestore_client.clear_job_status'),
            patch('apps.core.firestore_client.save_health_report', return_value=True),
            patch('apps.core.firestore_client.get_latest_health_report', return_value=saved_report),
            patch('apps.core.metrics.increment'),
            patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True),
            patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True),
            patch('apps.core.throttling.AIGenerationIPHourlyThrottle.allow_request', return_value=True),
            patch('apps.core.throttling.IPBurstRateThrottle.allow_request', return_value=True),
            patch('apps.agents.repo_health_agent.gh.list_pull_requests', return_value=prs),
            patch('apps.agents.repo_health_agent.gh.list_issues', return_value=[]),
            patch('apps.agents.repo_health_agent.gh.get_pr_diff', return_value='diff --git a/x.py b/x.py\n+x = 1'),
            patch('apps.ai.ai_client.get_redis', return_value=redis_obj),
            patch('apps.ai.provider_quota.get_redis', return_value=redis_obj),
        )

    def test_e2e_success_partial_failure_all_fail_redis_down_and_retry_summary(self):
        from apps.ai import ai_client

        prs = [_make_pr(1, sha='sha1'), _make_pr(2, sha='sha2')]
        cache_store = {}

        def fake_get(key):
            return cache_store.get(key)

        def fake_set(key, val, ttl):
            cache_store[key] = val
            return True

        # 1) Full success
        json_ok = json.dumps({
            'summary': 'Small safe fix',
            'files_changed': ['x.py'],
            'change_type': 'bugfix',
            'risk_level': 'low',
            'key_changes': ['Fixed x'],
        })
        with ExitStack() as stack:
            for ctx in self._base_patches(prs=prs):
                stack.enter_context(ctx)
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_get_json', side_effect=fake_get))
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_set_json', side_effect=fake_set))
            stack.enter_context(patch(
                'apps.ai.ai_client._call_nvidia',
                side_effect=lambda *a, **kw: json_ok if kw.get('json_mode') else 'Health Score: 92/100',
            ))
            resp = self._post_health({'repo': 'octo/app', 'ai_consent': True}, addr='10.99.1.1')
        self.assertEqual(resp.status_code, 200, resp.content)
        rep = resp.json()['report']
        self.assertEqual(rep['openPRCount'], 2)
        self.assertEqual(rep['failedPRCount'], 0)
        self.assertFalse(rep['summaryFallback'])
        self.assertEqual(rep['aiProvider'], 'nvidia')

        # 2) Partial PR failure (PR #2 diff fetch fails; PR #1 succeeds)
        ai_client.reset_all_circuits()

        def partial_diff(tok, owner, repo, num):
            if num == 2:
                raise RuntimeError('GitHub diff unavailable')
            return 'diff --git a/x.py b/x.py\n+x = 1'

        with ExitStack() as stack:
            for idx, ctx in enumerate(self._base_patches(prs=prs)):
                if idx == 15:
                    continue
                stack.enter_context(ctx)
            stack.enter_context(patch('apps.agents.repo_health_agent.gh.get_pr_diff', side_effect=partial_diff))
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_get_json', return_value=None))
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_set_json', return_value=True))
            stack.enter_context(patch(
                'apps.ai.ai_client._call_nvidia',
                side_effect=lambda *a, **kw: json_ok if kw.get('json_mode') else 'Health Score: 75/100',
            ))
            resp2 = self._post_health({'repo': 'octo/app', 'ai_consent': True}, addr='10.99.1.2')
        rep2 = resp2.json()['report']
        self.assertEqual(rep2['openPRCount'], 1)
        self.assertEqual(rep2['totalOpenPRs'], 2)
        self.assertEqual(rep2['failedPRCount'], 1)
        self.assertEqual(rep2['failedPRs'][0]['number'], 2)

        # 3) All providers failing -> graceful deterministic fallback summary
        ai_client.reset_all_circuits()
        ai_client.reset_local_attempt_counters()
        with ExitStack() as stack:
            for ctx in self._base_patches(prs=prs):
                stack.enter_context(ctx)
            stack.enter_context(patch.dict(os.environ, {'AI_MAX_RETRIES_PER_PROVIDER': '0'}))
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_get_json', side_effect=fake_get))
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_set_json', side_effect=fake_set))
            stack.enter_context(patch('apps.ai.ai_client._call_nvidia', side_effect=RuntimeError('boom-nv')))
            stack.enter_context(patch('apps.ai.ai_client._call_gemini', side_effect=RuntimeError('boom-gm')))
            stack.enter_context(patch('apps.ai.ai_client._call_groq', side_effect=RuntimeError('boom-gq')))
            resp3 = self._post_health({'repo': 'octo/app', 'ai_consent': True}, addr='10.99.1.3')
        self.assertEqual(resp3.status_code, 200, resp3.content)
        rep3 = resp3.json()['report']
        self.assertTrue(rep3['summaryFallback'])
        self.assertEqual(rep3['aiProvider'], 'fallback-rule')
        self.assertIn('Health Score:', rep3['healthSummary'])
        self.assertEqual(rep3['openPRCount'], 2)
        self.assertEqual(rep3['cachedPRCount'], 2)

        # 4) Redis down (errors on get/set/incr) -> still completes safely via bounded fallback
        ai_client.reset_all_circuits()
        ai_client.reset_local_attempt_counters()
        broken_redis = MagicMock()
        broken_redis.get.side_effect = ConnectionError('redis down')
        broken_redis.incr.side_effect = ConnectionError('redis down')
        broken_redis.incrby.side_effect = ConnectionError('redis down')
        broken_redis.decrby.side_effect = ConnectionError('redis down')
        broken_redis.setex.side_effect = ConnectionError('redis down')
        with ExitStack() as stack:
            for ctx in self._base_patches(prs=prs, redis_obj=broken_redis):
                stack.enter_context(ctx)
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_get_json', return_value=None))
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_set_json', return_value=False))
            stack.enter_context(patch(
                'apps.ai.ai_client._call_nvidia',
                side_effect=lambda *a, **kw: json_ok if kw.get('json_mode') else 'Health Score: 88/100',
            ))
            resp4 = self._post_health({'repo': 'octo/app', 'ai_consent': True}, addr='10.99.1.4')
        self.assertEqual(resp4.status_code, 200, resp4.content)
        self.assertEqual(resp4.json()['report']['aiProvider'], 'nvidia')

        # 5) Retry summary (summary_only=True) skips PR AI reviews and recovers AI summary
        ai_client.reset_all_circuits()
        ai_client.reset_local_attempt_counters()
        with ExitStack() as stack:
            for ctx in self._base_patches(prs=prs, saved_report=rep3):
                stack.enter_context(ctx)
            stack.enter_context(patch('apps.agents.repo_health_agent.cache_get_json', side_effect=fake_get))
            mock_sum = stack.enter_context(patch('apps.agents.repo_health_agent.summarize_diff'))
            stack.enter_context(patch('apps.ai.ai_client._call_nvidia', return_value='Recovered Summary 90/100'))
            resp5 = self._post_health(
                {'repo': 'octo/app', 'ai_consent': True, 'summary_only': True},
                addr='10.99.1.5',
            )
        self.assertEqual(resp5.status_code, 200, resp5.content)
        rep5 = resp5.json()['report']
        mock_sum.assert_not_called()
        self.assertFalse(rep5['summaryFallback'])
        self.assertEqual(rep5['aiProvider'], 'nvidia')
        self.assertEqual(rep5['cachedPRCount'], 2)
        self.assertEqual(rep5['openPRCount'], 2)


class RepoHealthPaginationAndCountsTests(TestCase):
    """Tests for true open PR/issue counts with pagination, sample selection, and prompt honesty."""

    def test_17_open_prs_reviews_all_in_batches_of_5(self):
        prs = [
            {
                **_make_pr(i, title=f'PR {i}', sha=f'sha-{i}'),
                'updated_at': f'2026-12-{i:02d}T12:00:00Z',
            }
            for i in range(1, 18)
        ]
        # Mix 3 real issues with PR entries so PRs are never counted as issues.
        raw_issues = [
            {'number': 100 + i, 'title': f'Issue {i}', 'labels': []} for i in range(1, 4)
        ] + [
            {'number': 1, 'title': 'PR as issue', 'pull_request': {'url': 'https://example.test/1'}},
        ]

        captured_prompt = {}

        def fake_generate(prompt, **kwargs):
            captured_prompt['text'] = prompt
            return {'content': '### Health Score: 80/100', 'provider': 'nvidia'}

        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.db, 'update_job_status'), \
             patch.object(repo_health_agent.db, 'clear_job_status'), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=prs), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=raw_issues), \
             patch.object(repo_health_agent.gh, 'get_pr_diff', return_value='diff --git a/a.py b/a.py\n+x = 1'), \
             patch.object(repo_health_agent, 'summarize_diff', return_value=_make_diff_summary(risk_level='low')), \
             patch.object(repo_health_agent, 'cache_get_json', return_value=None), \
             patch.object(repo_health_agent, 'cache_set_json', return_value=True), \
             patch.object(repo_health_agent.ai_client, 'reserve_daily_budget', return_value='rk'), \
             patch.object(repo_health_agent.ai_client, 'refund_daily_budget'), \
             patch.object(repo_health_agent.ai_client, 'generate', side_effect=fake_generate):
            report = repo_health_agent.run('octo/mcp-hub', 'user-1')

        # ALL 17 open PRs are reviewed (1 AI call each, grouped 5 per batch).
        self.assertEqual(report['openPRCount'], 17)
        self.assertEqual(report['totalOpenPRs'], 17)
        self.assertEqual(report['unreviewedPRCount'], 0)
        self.assertEqual(report['failedPRCount'], 0)
        self.assertFalse(report['prsTruncated'])
        self.assertEqual(report['openIssueCount'], 3)
        self.assertEqual(report['totalOpenIssues'], 3)
        self.assertEqual(report['prSelectionMethod'], 'most_recently_updated')
        self.assertIn('Processing all 17 open PRs in batches of 5', report['prSelectionNote'])
        reviewed_numbers = {r['number'] for r in report['prReviews']}
        self.assertEqual(reviewed_numbers, set(range(1, 18)))

        prompt = captured_prompt['text']
        self.assertIn('Total open PRs: 17 (reviewed: 17, failed: 0, unreviewed: 0)', prompt)
        self.assertIn('Total open issues (excluding PRs): 3', prompt)

    def test_saved_reviews_reused_and_remaining_prs_still_reviewed(self):
        """Saved reviews are reused (no repeat AI call) while the rest are still reviewed."""
        prs = [
            {
                **_make_pr(i, title=f'PR {i}', sha=f'sha-{i}'),
                'updated_at': f'2026-12-{i:02d}T12:00:00Z',
            }
            for i in range(1, 18)
        ]
        # Already-reviewed (saved) reviews for the 5 most recently updated PRs (13..17).
        saved_map = {
            (i, f'sha-{i}'): {'number': i, 'headSha': f'sha-{i}', 'summary': f'PR {i} ok', 'risk_level': 'low'}
            for i in range(13, 18)
        }

        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.db, 'update_job_status'), \
             patch.object(repo_health_agent.db, 'clear_job_status'), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=prs), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=[]), \
             patch.object(repo_health_agent.gh, 'get_pr_diff', return_value='diff --git a/a.py b/a.py\n+x = 1'), \
             patch.object(repo_health_agent, '_load_saved_pr_reviews_map', return_value=saved_map), \
             patch.object(
                 repo_health_agent, 'summarize_diff', return_value=_make_diff_summary(risk_level='low')
             ) as mock_sum, \
             patch.object(repo_health_agent, 'cache_get_json', return_value=None), \
             patch.object(repo_health_agent, 'cache_set_json', return_value=True), \
             patch.object(repo_health_agent.ai_client, 'reserve_daily_budget', return_value='rk'), \
             patch.object(repo_health_agent.ai_client, 'refund_daily_budget'), \
             patch.object(
                 repo_health_agent.ai_client, 'generate',
                 return_value={'content': 'Health Score: 80/100', 'provider': 'nvidia'},
             ):
            report = repo_health_agent.run('octo/mcp-hub', 'user-1')

        # 5 previously-saved (reused) + 12 newly reviewed = all 17 reviewed.
        reviewed_numbers = {r['number'] for r in report['prReviews']}
        self.assertEqual(reviewed_numbers, set(range(1, 18)))
        self.assertEqual(report['cachedPRCount'], 5)
        self.assertEqual(report['unreviewedPRCount'], 0)
        # The 5 saved PRs are NOT re-reviewed by AI; only the other 12 are.
        self.assertEqual(mock_sum.call_count, 12)

    def test_over_100_prs_and_mixed_issues_paginate_across_multiple_pages(self):
        page1_prs = [
            {**_make_pr(i, title=f'PR {i}', sha=f'sha-{i}'), 'updated_at': f'2026-11-01T00:{i % 60:02d}:00Z'}
            for i in range(1, 101)
        ]
        page2_prs = [
            {**_make_pr(i, title=f'PR {i}', sha=f'sha-{i}'), 'updated_at': '2026-12-23T00:00:00Z'}
            for i in range(101, 126)
        ]
        # Page 1 of /issues contains 100 PRs (0 real issues), page 2 has 4 real issues + 2 PRs
        page1_issues = [
            {'number': i, 'title': f'PR {i}', 'pull_request': {'url': f'https://example.test/{i}'}}
            for i in range(1, 101)
        ]
        page2_issues = [
            {'number': 200 + i, 'title': f'Real issue {i}', 'labels': []} for i in range(1, 5)
        ] + [
            {'number': 101, 'title': 'PR 101', 'pull_request': {'url': 'https://example.test/101'}},
            {'number': 102, 'title': 'PR 102', 'pull_request': {'url': 'https://example.test/102'}},
        ]

        def fake_list_prs(token, owner, repo, state='open', per_page=30, page=1, **kwargs):
            return page1_prs if page == 1 else (page2_prs if page == 2 else [])

        def fake_list_issues(token, owner, repo, state='open', per_page=30, page=1, **kwargs):
            return page1_issues if page == 1 else (page2_issues if page == 2 else [])

        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.db, 'update_job_status'), \
             patch.object(repo_health_agent.db, 'clear_job_status'), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', side_effect=fake_list_prs) as mock_prs, \
             patch.object(repo_health_agent.gh, 'list_issues', side_effect=fake_list_issues) as mock_issues, \
             patch.object(repo_health_agent.gh, 'get_pr_diff', return_value='diff --git a/a.py b/a.py\n+x = 1'), \
             patch.object(repo_health_agent, 'summarize_diff', return_value=_make_diff_summary(risk_level='low')), \
             patch.object(repo_health_agent, 'cache_get_json', return_value=None), \
             patch.object(repo_health_agent, 'cache_set_json', return_value=True), \
             patch.object(repo_health_agent.ai_client, 'reserve_daily_budget', return_value='rk'), \
             patch.object(repo_health_agent.ai_client, 'refund_daily_budget'), \
             patch.object(
                 repo_health_agent.ai_client,
                 'generate',
                 return_value={'content': '### Health Score: 70/100', 'provider': 'nvidia'},
             ):
            report = repo_health_agent.run('octo/huge-repo', 'user-1')

        self.assertEqual(mock_prs.call_count, 2)
        self.assertEqual(mock_issues.call_count, 2)
        self.assertEqual(report['totalOpenPRs'], 125)
        self.assertEqual(report['openPRCount'], 125)
        self.assertEqual(report['unreviewedPRCount'], 0)
        self.assertFalse(report['prsTruncated'])
        self.assertEqual(report['openIssueCount'], 4)
        self.assertEqual(report['totalOpenIssues'], 4)
        self.assertFalse(report['issuesTruncated'])

    def test_zero_open_prs_reports_cleanly_without_sample_warning(self):
        captured_prompt = {}

        def fake_generate(prompt, **kwargs):
            captured_prompt['text'] = prompt
            return {'content': '### Health Score: 100/100', 'provider': 'nvidia'}

        with patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'), \
             patch.object(repo_health_agent.db, 'save_health_report', return_value=True), \
             patch.object(repo_health_agent.db, 'update_job_status'), \
             patch.object(repo_health_agent.db, 'clear_job_status'), \
             patch.object(repo_health_agent.gh, 'list_pull_requests', return_value=[]), \
             patch.object(repo_health_agent.gh, 'list_issues', return_value=[]), \
             patch.object(repo_health_agent, 'summarize_diff') as mock_sum, \
             patch.object(repo_health_agent.ai_client, 'reserve_daily_budget', return_value='rk'), \
             patch.object(repo_health_agent.ai_client, 'refund_daily_budget'), \
             patch.object(repo_health_agent.ai_client, 'generate', side_effect=fake_generate):
            report = repo_health_agent.run('octo/empty-repo', 'user-1')

        mock_sum.assert_not_called()
        self.assertEqual(report['openPRCount'], 0)
        self.assertEqual(report['totalOpenPRs'], 0)
        self.assertEqual(report['unreviewedPRCount'], 0)
        self.assertEqual(report['openIssueCount'], 0)
        self.assertEqual(report['prSelectionNote'], 'No open PRs found.')
        self.assertNotIn('IMPORTANT SAMPLE SCOPE', captured_prompt['text'])

    def test_truncation_flag_set_when_max_pages_full(self):
        full_page = [{'number': i, 'title': f'PR {i}'} for i in range(1, 101)]
        with patch.object(gh, 'list_pull_requests', return_value=full_page):
            items, truncated = gh.list_all_pull_requests('tok', 'octo', 'mega', per_page=100, max_pages=2)
        self.assertEqual(len(items), 200)
        self.assertTrue(truncated)

    def test_fallback_summary_scopes_score_to_reviewed_sample(self):
        summary = repo_health_agent.build_fallback_summary(
            'octo/mcp-hub',
            [{'number': 17, 'title': 'Bump foo', 'risk_level': 'low'}],
            [],
            [],
            total_open_prs=17,
            unreviewed_pr_count=16,
            total_open_issues=0,
        )
        self.assertIn('scoped to reviewed sample; 16 PR(s) unreviewed', summary)
        self.assertIn('reviewed 1 of 17 open PR(s)', summary)

    def test_out_of_order_prs_request_updated_desc_and_order_all_targets(self):
        # Deliberately out-of-order across 2 pages; PRs #3, #105, #7, #102, #1 have newest updated_at
        page1 = [
            {**_make_pr(1, sha='s1'), 'updated_at': '2026-12-20T10:00:00Z'},
            {**_make_pr(2, sha='s2'), 'updated_at': '2026-11-01T00:00:00Z'},
            {**_make_pr(3, sha='s3'), 'updated_at': '2026-12-23T09:00:00Z'},
            *[
                {**_make_pr(i, sha=f's{i}'), 'updated_at': '2026-10-01T00:00:00Z'}
                for i in range(4, 101)
            ],
        ]
        page1[3] = {**_make_pr(7, sha='s7'), 'updated_at': '2026-12-22T12:00:00Z'}
        page2 = [
            {**_make_pr(102, sha='s102'), 'updated_at': '2026-12-21T08:00:00Z'},
            {**_make_pr(105, sha='s105'), 'updated_at': '2026-12-23T07:00:00Z'},
        ]
        seen_kwargs = []

        def fake_list(token, owner, repo, state='open', per_page=30, page=1, sort=None, direction=None):
            seen_kwargs.append((page, per_page, sort, direction))
            return page1 if page == 1 else page2

        with patch.object(gh, 'list_pull_requests', side_effect=fake_list):
            all_prs, truncated = gh.list_all_pull_requests(
                'tok', 'octo', 'ooo', state='open', per_page=100, max_pages=10,
            )
        self.assertFalse(truncated)
        self.assertEqual(seen_kwargs, [(1, 100, 'updated', 'desc'), (2, 100, 'updated', 'desc')])
        targets, note = repo_health_agent._select_pr_targets(all_prs, limit=5)
        # All PRs are targets, ordered most-recently-updated first.
        self.assertEqual(len(targets), 102)
        self.assertEqual([t['number'] for t in targets[:5]], [3, 105, 7, 102, 1])
        self.assertIn('Processing all 102 open PRs in batches of 5', note)

    def test_later_page_rate_limit_or_deadline_marks_partial_count(self):
        full_page = [{'number': i, 'title': f'PR {i}'} for i in range(1, 101)]

        def rate_limit_page2(token, owner, repo, **kwargs):
            if kwargs.get('page') == 2:
                raise gh.GitHubRateLimitError(retry_after=60)
            return full_page

        with patch.object(gh, 'list_pull_requests', side_effect=rate_limit_page2):
            prs, prs_trunc = gh.list_all_pull_requests('tok', 'octo', 'rl', per_page=100, max_pages=5)
        self.assertEqual(len(prs), 100)
        self.assertTrue(prs_trunc)

        def rate_limit_issue_page2(token, owner, repo, **kwargs):
            if kwargs.get('page') == 2:
                raise gh.GitHubRateLimitError(retry_after=60)
            return [{'number': i, 'title': f'Issue {i}'} for i in range(1, 101)]

        with patch.object(gh, 'list_issues', side_effect=rate_limit_issue_page2):
            issues, issues_trunc = gh.list_all_issues('tok', 'octo', 'rl', per_page=100, max_pages=5)
        self.assertEqual(len(issues), 100)
        self.assertTrue(issues_trunc)

        # Expired deadline stops before page 2 and returns partial count with truncated=True
        with patch.object(gh, 'list_pull_requests', return_value=full_page) as mock_prs:
            prs_dl, dl_trunc = gh.list_all_pull_requests(
                'tok', 'octo', 'dl', per_page=100, max_pages=5, deadline=0.0,
            )
        self.assertEqual(mock_prs.call_count, 1)
        self.assertEqual(len(prs_dl), 100)
        self.assertTrue(dl_trunc)


class BatchRunApiTests(TestCase):
    """API-level tests for /api/agents/repo-health/batch/run/ (two tabs, resume)."""

    def _stack(self, stack, lock_contended=False):
        from apps.core.validation import AI_CONSENT_VERSION
        stack.enter_context(patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-batch'}))
        stack.enter_context(patch('apps.agents.views.enforce_rate_limit', return_value=_ALLOWED_RL))
        for throttle in (
            'AIGenerationHourlyThrottle', 'AIGenerationDailyThrottle',
            'AIGenerationIPHourlyThrottle', 'IPBurstRateThrottle',
        ):
            stack.enter_context(patch(f'apps.core.throttling.{throttle}.allow_request', return_value=True))
        stack.enter_context(patch('apps.core.firestore_client.get_github_token', return_value='gho_valid'))
        result_status = 'lock_contended' if lock_contended else 'running'
        stack.enter_context(patch('apps.agents.views.batch_agent.run_batch_step', return_value={
            'runId': 'run-1',
            'repoFullName': 'octo/app',
            'status': result_status,
            'paused': False,
            'pauseReason': None,
            'canContinue': True,
            'hasMore': not lock_contended,
            'percent': 25,
            'message': 'Reviewed 5 of 17 PRs (batch 1/8).',
            'currentBatch': 1,
            'totalBatches': 8,
            'processedPrs': 5,
            'totalPrs': 17,
            'processedIssues': 0,
            'totalIssues': 32,
            'cachedPrs': 0,
            'failedPrs': 0,
            'aiCallsThisBatch': 5,
            'aiCallsTotal': 5,
            'report': None,
            'error': 'Batch run is already in progress for this repository.' if lock_contended else None,
        }))
        return AI_CONSENT_VERSION

    def _post(self, client, version, addr):
        return client.post(
            '/api/agents/repo-health/batch/run/',
            data=json.dumps({'repo': 'octo/app', 'ai_consent': True, 'ai_consent_version': version}),
            content_type='application/json',
            HTTP_AUTHORIZATION='Bearer tok',
            REMOTE_ADDR=addr,
        )

    def test_second_tab_gets_409_when_run_lock_held(self):
        """A second tab (lock already held) must be rejected with 409."""
        with ExitStack() as stack:
            version = self._stack(stack, lock_contended=True)
            resp = self._post(Client(), version, '10.50.0.1')
        self.assertEqual(resp.status_code, 409, resp.content)

    def test_resume_status_returns_saved_run(self):
        """After a run starts, GET status returns the persisted run (resume)."""
        client = Client()
        with ExitStack() as stack:
            version = self._stack(stack, lock_contended=False)
            resp = self._post(client, version, '10.50.0.2')
            self.assertEqual(resp.status_code, 200, resp.content)
            run_id = resp.json()['runId']
            self.assertEqual(run_id, 'run-1')
            stack.enter_context(patch('apps.agents.views.resolve_repo_id_for_run', return_value='octo_app'))
            stack.enter_context(patch('apps.agents.views.get_run_state', return_value={
                'runId': 'run-1', 'repoFullName': 'octo/app', 'status': 'paused',
                'totalPrs': 17, 'processedPrs': 5, 'totalIssues': 32, 'processedIssues': 0,
                'currentBatch': 1, 'totalBatches': 8, 'aiCallsTotal': 5, 'results': {}, 'error': None,
            }))
            status_resp = client.get(
                f'/api/agents/repo-health/batch/run/{run_id}/?repo=octo/app',
                HTTP_AUTHORIZATION='Bearer tok',
                REMOTE_ADDR='10.50.0.3',
            )
        self.assertEqual(status_resp.status_code, 200, status_resp.content)
        self.assertEqual(status_resp.json()['status'], 'paused')
