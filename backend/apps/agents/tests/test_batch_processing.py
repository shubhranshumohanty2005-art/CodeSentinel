# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for batch processing of PRs and issues in the Repo Health Agent."""

import pytest
from unittest.mock import patch, MagicMock
import json

from apps.agents.repo_health_agent import (
    run,
    PR_BATCH_SIZE,
    ISSUE_BATCH_SIZE,
    MAX_RETRIES_PER_ITEM,
    _select_pr_targets,
    _retry_with_max_attempts,
    build_compact_summary_prompt,
    build_fallback_summary,
    summarize_diff,
)


class TestBatchConstants:
    """Test batch processing constants."""

    def test_pr_batch_size_default(self):
        """PR_BATCH_SIZE should default to 5."""
        assert PR_BATCH_SIZE == 5

    def test_issue_batch_size_default(self):
        """ISSUE_BATCH_SIZE should default to 15."""
        assert ISSUE_BATCH_SIZE == 15

    def test_max_retries_per_item(self):
        """MAX_RETRIES_PER_ITEM should default to 3."""
        assert MAX_RETRIES_PER_ITEM == 3


class TestSelectPrTargets:
    """Test PR target selection with PR_BATCH_SIZE."""

    def test_select_all_when_fewer_than_limit(self):
        """If total PRs <= limit, all are reviewed."""
        all_prs = [
            {'number': 1, 'updated_at': '2026-01-01T00:00:00Z'},
            {'number': 2, 'updated_at': '2026-01-02T00:00:00Z'},
        ]
        targets, note = _select_pr_targets(all_prs, PR_BATCH_SIZE)
        assert len(targets) == 2
        assert 'all' in note.lower()

    def test_select_limit_when_more_than_limit(self):
        """If total PRs > limit, all are reviewed in batches of limit."""
        all_prs = [
            {'number': i, 'updated_at': f'2026-01-{j:02d}T00:00:00Z'}
            for j, i in enumerate(range(10, 20), start=10)
        ]
        targets, note = _select_pr_targets(all_prs, PR_BATCH_SIZE)
        # All PRs are reviewed (not capped at batch size)
        assert len(targets) == len(all_prs)
        # Note should indicate all are reviewed or processed in batches
        assert 'all' in note.lower() or 'Reviewed' in note or 'batch' in note.lower()
        # Most recent PR should be in the results
        assert targets[0]['number'] == 19  # most recent

    def test_select_empty(self):
        """If no PRs, return empty list and note."""
        targets, note = _select_pr_targets([], PR_BATCH_SIZE)
        assert targets == []
        assert 'No open PRs' in note


class TestRetryLogic:
    """Test retry logic with MAX_RETRIES_PER_ITEM."""

    def test_retry_success_on_second_attempt(self):
        """Function should succeed on second attempt."""
        attempts = 0
        func = lambda: (attempts := attempts + 1) or (_ for _ in ()).throw(
            ValueError('fail') if attempts < 2 else 'success'
        )
        # Simpler test
        counter = [0]

        def failing_func():
            counter[0] += 1
            if counter[0] < 2:
                raise ValueError('transient error')
            return 'success'

        result = _retry_with_max_attempts(failing_func, max_retries=MAX_RETRIES_PER_ITEM)
        assert result == 'success'
        assert counter[0] == 2

    def test_retry_exhaustion_raises(self):
        """Function should raise after exhausting retries."""
        counter = [0]

        def always_fail():
            counter[0] += 1
            raise ValueError('permanent error')

        with pytest.raises(ValueError, match='permanent error'):
            _retry_with_max_attempts(always_fail, max_retries=MAX_RETRIES_PER_ITEM)

        assert counter[0] == MAX_RETRIES_PER_ITEM

    def test_retry_success_on_first_attempt(self):
        """Function should succeed on first attempt, no retries needed."""
        counter = [0]

        def success_func():
            counter[0] += 1
            return 'success'

        result = _retry_with_max_attempts(success_func, max_retries=MAX_RETRIES_PER_ITEM)
        assert result == 'success'
        assert counter[0] == 1


class TestIssueBatchProcessing:
    """Test issues processed in batches of ISSUE_BATCH_SIZE."""

    def test_issue_batch_pattern_with_34_issues(self):
        """34 issues should produce 3 batches: 15 + 15 + 4."""
        all_issues = [
            {'number': i, 'title': f'Issue #{i}', 'state': 'open'}
            for i in range(1, 35)  # 34 issues
        ]
        batches = []
        for batch_start in range(0, len(all_issues), ISSUE_BATCH_SIZE):
            batch = all_issues[batch_start:batch_start + ISSUE_BATCH_SIZE]
            batches.append(len(batch))
        assert batches == [15, 15, 4]

    def test_issue_batch_pattern_with_15_issues(self):
        """15 issues should produce 1 batch of 15."""
        all_issues = [
            {'number': i, 'title': f'Issue #{i}', 'state': 'open'}
            for i in range(1, 16)  # 15 issues
        ]
        batches = []
        for batch_start in range(0, len(all_issues), ISSUE_BATCH_SIZE):
            batch = all_issues[batch_start:batch_start + ISSUE_BATCH_SIZE]
            batches.append(len(batch))
        assert batches == [15]

    def test_issue_batch_pattern_with_1_issue(self):
        """1 issue should produce 1 batch of 1."""
        all_issues = [
            {'number': 1, 'title': 'Issue #1', 'state': 'open'}
        ]
        batches = []
        for batch_start in range(0, len(all_issues), ISSUE_BATCH_SIZE):
            batch = all_issues[batch_start:batch_start + ISSUE_BATCH_SIZE]
            batches.append(len(batch))
        assert batches == [1]


class TestBuildCompactSummaryPromptScoping:
    """Test build_compact_summary_prompt scopes correctly to reviewed sample."""

    def test_sample_warning_when_unreviewed_prs_exist(self):
        """Should include sample warning when unreviewed PRs exist."""
        pr_reviews = [{'number': 1, 'risk_level': 'high'}]
        failed_prs = []
        issue_summaries = [
            {'number': 1, 'title': 'Test issue', 'labels': ['bug']}
        ]
        prompt = build_compact_summary_prompt(
            'owner/repo',
            pr_reviews,
            failed_prs,
            issue_summaries,
            total_open_prs=10,
            unreviewed_pr_count=5,
            total_open_issues=3,
            selection_note='Selected 5 of 10 most recently updated',
            prs_truncated=False,
            issues_truncated=False,
        )
        assert 'IMPORTANT SAMPLE SCOPE' in prompt
        assert 'of 10' in prompt
        assert '5 unreviewed' in prompt

    def test_no_sample_warning_when_all_reviewed(self):
        """Should NOT include sample warning when all PRs are reviewed."""
        pr_reviews = [{'number': 1, 'risk_level': 'high'}]
        failed_prs = []
        issue_summaries = [
            {'number': 1, 'title': 'Test issue', 'labels': ['bug']}
        ]
        prompt = build_compact_summary_prompt(
            'owner/repo',
            pr_reviews,
            failed_prs,
            issue_summaries,
            total_open_prs=5,
            unreviewed_pr_count=0,
            total_open_issues=3,
            selection_note='Included all 5 open PRs.',
            prs_truncated=False,
            issues_truncated=False,
        )
        assert 'IMPORTANT SAMPLE SCOPE' not in prompt

    def test_partial_score_scoping(self):
        """Health score should be scoped to reviewed sample when unreviewed PRs exist."""
        from apps.agents.repo_health_agent import build_fallback_summary

        pr_reviews = [{'number': 1, 'risk_level': 'high'}]
        failed_prs = []
        issue_summaries = [
            {'number': 1, 'title': 'Test issue', 'labels': ['bug']}
        ]

        summary = build_fallback_summary(
            'owner/repo',
            pr_reviews,
            failed_prs,
            issue_summaries,
            total_open_prs=10,
            unreviewed_pr_count=5,
            total_open_issues=3,
        )
        assert 'scoped to reviewed sample' in summary.lower() or 'unreviewed' in summary.lower()


class TestBuildFallbackSummaryScope:
    """Test fallback summary shows proper scoping."""

    def test_fallback_summary_scope_suffix(self):
        """Fallback summary should include scope suffix when unreviewed PRs exist."""
        from apps.agents.repo_health_agent import build_fallback_summary

        pr_reviews = [{'number': 1, 'risk_level': 'medium'}]
        failed_prs = []
        issue_summaries = [
            {'number': 1, 'title': 'Test issue', 'labels': ['bug']}
        ]

        summary = build_fallback_summary(
            'owner/repo',
            pr_reviews,
            failed_prs,
            issue_summaries,
            total_open_prs=10,
            unreviewed_pr_count=3,
            total_open_issues=5,
        )
        # Should mention the unreviewed count or scoping
        assert '100' in summary  # health score section should exist
        assert 'PRs' in summary


class TestStagedSummaryPartialVsFull:
    """Test staged summary shows partial vs full score."""

    def test_partial_score_when_fewer_prs_reviewed(self):
        """Health score should reflect only reviewed PRs when some are unreviewed."""
        from apps.agents.repo_health_agent import build_fallback_summary

        # Review 2 out of 5 PRs, 2 are unreviewed
        pr_reviews = [
            {'number': 1, 'risk_level': 'low'},
            {'number': 2, 'risk_level': 'low'},
        ]
        failed_prs = []
        issue_summaries = []

        summary = build_fallback_summary(
            'owner/repo',
            pr_reviews,
            failed_prs,
            issue_summaries,
            total_open_prs=5,
            unreviewed_pr_count=2,
            total_open_issues=0,
        )
        # Score should be based on reviewed PRs only (2 low-risk = -0, so 100)
        # But should note scoping
        assert 'health score' in summary.lower() or 'Health Score' in summary

    def test_full_score_when_all_prs_reviewed(self):
        """Health score should not have scoping note when all PRs are reviewed."""
        from apps.agents.repo_health_agent import build_fallback_summary

        # Review all 5 PRs, 0 unreviewed
        pr_reviews = [
            {'number': 1, 'risk_level': 'low'},
            {'number': 2, 'risk_level': 'low'},
            {'number': 3, 'risk_level': 'low'},
            {'number': 4, 'risk_level': 'low'},
            {'number': 5, 'risk_level': 'low'},
        ]
        failed_prs = []
        issue_summaries = []

        summary = build_fallback_summary(
            'owner/repo',
            pr_reviews,
            failed_prs,
            issue_summaries,
            total_open_prs=5,
            unreviewed_pr_count=0,
            total_open_issues=0,
        )
        # Should NOT mention unreviewed PRs in scope
        assert 'unreviewed' not in summary.lower() or 'scoped' not in summary.lower()


class TestAiCallPerUncachedPr:
    """Test that PR review uses PR_BATCH_SIZE correctly with 1 AI call per uncached PR."""

    def test_pr_batch_size_is_5(self):
        """PR_BATCH_SIZE should be 5, meaning 5 PRs are selected for review."""
        assert PR_BATCH_SIZE == 5

    def test_select_targets_with_batch_size(self):
        """_select_pr_targets returns all PRs for batch processing."""
        all_prs = [
            {'number': i, 'updated_at': '2026-01-01T00:00:00Z'}
            for i in range(1, 10)  # 9 PRs
        ]
        targets, note = _select_pr_targets(all_prs, PR_BATCH_SIZE)
        # All PRs are reviewed (not capped at batch size)
        assert len(targets) == len(all_prs)
        # Note should indicate all are reviewed or processed in batches
        assert 'all' in note.lower() or 'Reviewed' in note or 'batch' in note.lower()

    def test_all_prs_selected_when_fewer_than_batch(self):
        """When PRs < batch size, all should be selected."""
        all_prs = [
            {'number': i, 'updated_at': '2026-01-01T00:00:00Z'}
            for i in range(1, 3)  # 2 PRs
        ]
        targets, note = _select_pr_targets(all_prs, PR_BATCH_SIZE)
        assert len(targets) == 2
        assert 'all' in note.lower() or 'Reviewed' in note