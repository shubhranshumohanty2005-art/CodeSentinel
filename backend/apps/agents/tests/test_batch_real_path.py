# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""End-to-end batch tests through repo_health_agent.run(), mocking only GitHub and AI.

Each test drives the real run() path and asserts on AI call counts:
- 1 AI call per uncached PR (summarize_diff), grouped 5 per batch
- 15 issues per AI call (ai_client.generate triage)
- summary generation is a separate ai_client.generate call
"""

import unittest
from contextlib import ExitStack
from unittest.mock import patch

from apps.agents import repo_health_agent
from apps.agents.tests_legacy import _make_diff_summary, _make_pr


def _issue(number):
    return {
        'number': number,
        'title': f'Issue {number}',
        'labels': [],
        'html_url': f'https://example.test/issues/{number}',
        'state': 'open',
    }


class _RunHarness:
    """Patch stack for run() with mocks for GitHub, AI, and Firestore only."""

    def __init__(self, prs, issues, saved_map=None, summarize_side_effect=None, generate_side_effect=None):
        self.prs = prs
        self.issues = issues
        self.saved_map = saved_map or {}
        self.summarize_side_effect = summarize_side_effect
        self.generate_side_effect = generate_side_effect
        self.generate_prompts = []

    def _fake_generate(self, prompt, **kwargs):
        self.generate_prompts.append(prompt)
        if self.generate_side_effect is not None:
            return self.generate_side_effect(prompt, **kwargs)
        if prompt.startswith('Triage these'):
            return {'content': '[]', 'provider': 'nvidia'}
        return {'content': 'Health Score: 80/100', 'provider': 'nvidia'}

    def __enter__(self):
        self._stack = ExitStack()
        s = self._stack
        s.enter_context(patch.object(repo_health_agent.db, 'get_github_token', return_value='gho_tok'))
        s.enter_context(patch.object(repo_health_agent.db, 'save_health_report', return_value=True))
        s.enter_context(patch.object(repo_health_agent.db, 'update_job_status'))
        s.enter_context(patch.object(repo_health_agent.db, 'clear_job_status'))
        def _paged(items, page, per_page):
            # Mimic GitHub pagination: a full page implies more pages; an
            # empty page ends the walk.
            if page == 1:
                return items
            return []

        s.enter_context(patch.object(
            repo_health_agent.gh, 'list_pull_requests',
            side_effect=lambda token, owner, repo, **kw: _paged(
                self.prs, kw.get('page', 1), kw.get('per_page', 30),
            ),
        ))
        s.enter_context(patch.object(
            repo_health_agent.gh, 'list_issues',
            side_effect=lambda token, owner, repo, **kw: _paged(
                self.issues, kw.get('page', 1), kw.get('per_page', 30),
            ),
        ))
        s.enter_context(patch.object(
            repo_health_agent.gh, 'get_pr_diff',
            return_value='diff --git a/a.py b/a.py\n+x = 1',
        ))
        s.enter_context(patch.object(
            repo_health_agent, '_load_saved_pr_reviews_map', return_value=self.saved_map,
        ))
        summarize_kwargs = {}
        if self.summarize_side_effect is not None:
            summarize_kwargs['side_effect'] = self.summarize_side_effect
        else:
            summarize_kwargs['return_value'] = _make_diff_summary(risk_level='low')
        self.mock_summarize = s.enter_context(
            patch.object(repo_health_agent, 'summarize_diff', **summarize_kwargs)
        )
        s.enter_context(patch.object(repo_health_agent, 'cache_get_json', return_value=None))
        s.enter_context(patch.object(repo_health_agent, 'cache_set_json', return_value=True))
        s.enter_context(patch.object(repo_health_agent.ai_client, 'reserve_daily_budget', return_value='rk'))
        s.enter_context(patch.object(repo_health_agent.ai_client, 'refund_daily_budget'))
        self.mock_generate = s.enter_context(
            patch.object(repo_health_agent.ai_client, 'generate', side_effect=self._fake_generate)
        )
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)

    def triage_calls(self):
        return sum(1 for p in self.generate_prompts if p.startswith('Triage these'))

    def summary_calls(self):
        return sum(1 for p in self.generate_prompts if not p.startswith('Triage these'))


class RealRunPathBatchTests(unittest.TestCase):
    def test_17_prs_and_32_issues_use_17_pr_calls_and_3_issue_calls(self):
        prs = [_make_pr(i, sha=f'sha-{i}') for i in range(1, 18)]          # 17 PRs
        issues = [_issue(1000 + i) for i in range(1, 33)]                  # 32 issues
        with _RunHarness(prs, issues) as h:
            report = repo_health_agent.run('octo/mcp-hub', 'user-1')

        # 1 AI call per uncached PR -> 17.
        self.assertEqual(h.mock_summarize.call_count, 17)
        # Issues grouped 15 per call: 15 + 15 + 2 -> 3 calls.
        self.assertEqual(h.triage_calls(), 3)
        # Summary is a separate call, not counted as a PR/issue call.
        self.assertEqual(h.summary_calls(), 1)
        self.assertEqual(report['openPRCount'], 17)
        self.assertEqual(report['unreviewedPRCount'], 0)

    def test_estimate_counts_without_ai_calls(self):
        prs = [_make_pr(i, sha=f'sha-{i}') for i in range(1, 18)]     # 17 PRs
        issues = [_issue(i) for i in range(1, 33)]                    # 32 issues
        with patch.object(repo_health_agent.db, 'get_github_token', return_value='t'), \
             patch.object(repo_health_agent.gh, 'list_all_pull_requests', return_value=(prs, False)), \
             patch.object(repo_health_agent.gh, 'list_all_issues', return_value=(issues, False)), \
             patch.object(
                 repo_health_agent, 'get_cached_pr_review',
                 side_effect=lambda full, num, sha: {'summary': 'x'} if num <= 2 else None,
             ), \
             patch.object(
                 repo_health_agent.ai_client, 'get_ai_guard_status',
                 return_value={'daily_budget': 10, 'daily_used': 4, 'quota_exhausted': False},
             ), \
             patch.object(repo_health_agent, 'summarize_diff') as mock_summarize, \
             patch.object(repo_health_agent.ai_client, 'generate') as mock_generate:
            est = repo_health_agent.build_repo_health_estimate('u', 'octo/app')

        self.assertEqual(est['openPRs'], 17)
        self.assertEqual(est['openIssues'], 32)
        self.assertEqual(est['cachedReviews'], 2)
        self.assertEqual(est['uncachedPRs'], 15)
        # 15 uncached PR + ceil(32/15)=3 issue + 1 summary = 19
        self.assertEqual(est['aiCalls'], 19)
        # ceil(17/5)=4 PR batches + 3 issue batches
        self.assertEqual(est['batches'], 7)
        self.assertEqual(est['remainingQuota'], 6)
        # No AI calls were made to compute the estimate.
        mock_summarize.assert_not_called()
        mock_generate.assert_not_called()

    def test_250_issues_use_17_issue_calls(self):
        prs = []
        issues = [_issue(i) for i in range(1, 251)]                       # 250 issues
        with _RunHarness(prs, issues) as h:
            repo_health_agent.run('octo/mcp-hub', 'user-1')
        # ceil(250 / 15) = 17 issue calls.
        self.assertEqual(h.triage_calls(), 17)

    def test_continue_reuses_saved_reviews_and_repeats_nothing(self):
        prs = [_make_pr(i, sha=f'sha-{i}') for i in range(1, 18)]
        saved_map = {
            (i, f'sha-{i}'): {'number': i, 'headSha': f'sha-{i}', 'summary': 'ok', 'risk_level': 'low'}
            for i in range(1, 18)
        }
        with _RunHarness(prs, [], saved_map=saved_map) as h:
            report = repo_health_agent.run('octo/mcp-hub', 'user-1')
        # Nothing to redo: all reviews come from the saved map.
        self.assertEqual(h.mock_summarize.call_count, 0)
        self.assertEqual(report['cachedPRCount'], 17)
        self.assertEqual(report['openPRCount'], 17)

    def test_quota_pauses_run_and_continue_processes_only_remaining(self):
        """Quota exhaustion must PAUSE (not fail items); Continue reviews only what is left."""
        from apps.ai.ai_client import AllProvidersCappedError

        prs = [_make_pr(i, sha=f'sha-{i}') for i in range(1, 6)]  # 5 PRs
        calls = {'n': 0}

        def summarize_then_cap(diff, **kwargs):
            calls['n'] += 1
            if calls['n'] > 2:
                raise AllProvidersCappedError('quota exhausted')
            return _make_diff_summary(risk_level='low')

        # Run 1: two reviews succeed, then quota is exhausted.
        with patch.object(repo_health_agent.time, 'sleep'), \
             _RunHarness(prs, [], summarize_side_effect=summarize_then_cap):
            report1 = repo_health_agent.run('octo/mcp-hub', 'user-1')

        self.assertTrue(report1['paused'])
        self.assertIsNotNone(report1['pauseReason'])
        # The paused PR and everything after it are NOT marked failed.
        self.assertEqual(report1['failedPRCount'], 0)
        self.assertEqual({r['number'] for r in report1['prReviews']}, {1, 2})

        # Continue: the two done reviews are saved; only the remaining 3 are reviewed.
        saved_map = {
            (i, f'sha-{i}'): {'number': i, 'headSha': f'sha-{i}', 'summary': 'ok', 'risk_level': 'low'}
            for i in (1, 2)
        }
        with _RunHarness(prs, [], saved_map=saved_map) as h2:
            report2 = repo_health_agent.run('octo/mcp-hub', 'user-1')

        self.assertFalse(report2['paused'])
        self.assertEqual(h2.mock_summarize.call_count, 3)  # only remaining PRs 3,4,5
        self.assertEqual({r['number'] for r in report2['prReviews']}, {1, 2, 3, 4, 5})
        self.assertEqual(report2['failedPRCount'], 0)

    def test_two_tabs_second_run_is_lock_contended(self):
        from apps.agents.batch_state import acquire_run_lock, release_run_lock

        holder_1 = 'tab1:holder'
        holder_2 = 'tab2:holder'
        self.assertTrue(acquire_run_lock('user-x', 'octo_app', 'run-1', holder_1))
        try:
            # Second tab cannot acquire the same run lock.
            self.assertFalse(acquire_run_lock('user-x', 'octo_app', 'run-1', holder_2))
        finally:
            release_run_lock('user-x', 'octo_app', 'run-1', holder_1)
        # Once released, a new holder can acquire it.
        self.assertTrue(acquire_run_lock('user-x', 'octo_app', 'run-1', holder_2))
        release_run_lock('user-x', 'octo_app', 'run-1', holder_2)
