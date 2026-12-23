# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for the Repo Health Agent batch processing infrastructure."""

from datetime import datetime, timezone, timedelta
import unittest
from unittest.mock import MagicMock, patch

from apps.agents.batch_state import (
    create_run_state,
    get_run_state,
    update_run_state,
    acquire_run_lock,
    release_run_lock,
    is_lock_stale,
    DEFAULT_PR_BATCH_SIZE,
    DEFAULT_ISSUE_BATCH_SIZE,
)
from apps.agents.batch_agent import PR_BATCH_SIZE, ISSUE_BATCH_SIZE, MAX_RETRIES_PER_ITEM


class TestBatchConstants(unittest.TestCase):
    """Test batch processing constants."""

    def test_default_pr_batch_size(self):
        """Default PR batch size should be 5."""
        assert DEFAULT_PR_BATCH_SIZE == 5

    def test_default_issue_batch_size(self):
        """Default issue batch size should be 15."""
        assert DEFAULT_ISSUE_BATCH_SIZE == 15

    def test_max_retries_per_item(self):
        """Max retries per item should be 3."""
        assert MAX_RETRIES_PER_ITEM == 3


class TestBatchStateManagement(unittest.TestCase):
    """Test Firestore run state management."""

    @patch('apps.agents.batch_state.db')
    def test_create_run_state(self, mock_db):
        """Creating a run state should set proper initial values."""
        mock_firestore = MagicMock()
        mock_db._get_firestore_client.return_value = mock_firestore

        mock_firestore.collection.return_value.document.return_value.collection.return_value.set.return_value = None

        result = create_run_state(
            uid='test-user-123',
            repo_id='test-repo',
            repo_full_name='owner/repo',
            total_prs=10,
            total_issues=25,
        )

        assert result is not None
        assert result['status'] == 'queued'
        assert result['repoId'] == 'test-repo'
        assert result['totalPrs'] == 10
        assert result['totalIssues'] == 25
        assert result['processedPrs'] == 0
        assert result['processedIssues'] == 0
        assert result['currentBatch'] == 0
        assert result['error'] is None
        assert result['runId'] is not None

    @patch('apps.agents.batch_state.db')
    def test_get_run_state(self, mock_db):
        """Getting a run state should return the stored dict."""
        mock_firestore = MagicMock()
        mock_db._get_firestore_client.return_value = mock_firestore

        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {
            'runId': 'batch_test123',
            'status': 'running',
            'totalPrs': 5,
            'totalIssues': 10,
        }
        mock_firestore.collection.return_value.document.return_value.collection.return_value \
            .document.return_value.collection.return_value.document.return_value.get.return_value = mock_doc

        result = get_run_state(
            uid='test-user-123',
            repo_id='test-repo',
            run_id='batch_test123',
        )

        assert result is not None
        assert result['status'] == 'running'
        assert result['totalPrs'] == 5

    @patch('apps.agents.batch_state.db')
    def test_update_run_state(self, mock_db):
        """Updating a run state should succeed."""
        mock_firestore = MagicMock()
        mock_db._get_firestore_client.return_value = mock_firestore

        mock_firestore.collection.return_value.document.return_value.collection.return_value \
            .document.return_value.update.return_value = None

        result = update_run_state(
            uid='test-user-123',
            repo_id='test-repo',
            run_id='batch_test123',
            updates={'status': 'completed', 'error': None},
        )

        assert result is True

    @patch('apps.agents.batch_state.update_run_state', return_value=True)
    @patch('apps.agents.batch_state.get_redis')
    def test_acquire_run_lock(self, mock_get_redis, _mock_update):
        """Acquiring a distributed lock should work."""
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis

        mock_redis.set.return_value = True

        result = acquire_run_lock(
            uid='test-user-123',
            repo_id='test-repo',
            run_id='batch_test123',
            holder_id='test:holder123',
        )

        assert result is True
        mock_redis.set.assert_called_with('batch_lock:test-repo:batch_test123', 'test:holder123', nx=True, ex=300)

    @patch('apps.agents.batch_state.update_run_state', return_value=True)
    @patch('apps.agents.batch_state.get_redis')
    def test_release_run_lock(self, mock_get_redis, _mock_update):
        """Releasing a distributed lock should work."""
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis

        # Lua script that atomically checks and deletes
        mock_redis.eval.return_value = 1  # Script returned 1 = deleted

        result = release_run_lock(
            uid='test-user-123',
            repo_id='test-repo',
            run_id='batch_test123',
            holder_id='test:holder123',
        )

        assert result is True
        mock_redis.eval.assert_called()

    @patch('apps.agents.batch_state.db')
    def test_is_lock_stale(self, mock_db):
        """Stale lock detection should work."""
        # Expired lock (in the past) should be stale
        assert is_lock_stale('2026-01-01T00:00:00') is True  # Past date

        # Future lock should not be stale
        future = (datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat()
        assert is_lock_stale(future) is False

        # None lock should not be stale (free to acquire)
        assert is_lock_stale(None) is True


class TestBatchAgentConstants(unittest.TestCase):
    """Test batch agent processing constants."""

    def test_pr_batch_size_default(self):
        """PR_BATCH_SIZE should default to 5."""
        assert PR_BATCH_SIZE == 5

    def test_issue_batch_size_default(self):
        """ISSUE_BATCH_SIZE should default to 15."""
        assert ISSUE_BATCH_SIZE == 15

    def test_max_retries_per_item_default(self):
        """MAX_RETRIES_PER_ITEM should default to 3."""
        assert MAX_RETRIES_PER_ITEM == 3


class TestConsentBehaviorInBatch(unittest.TestCase):
    """Test consent version behavior during batch runs."""

    def test_batch_run_requires_current_consent_version(self):
        """Batch runs should require the current consent version."""
        from apps.core.validation import AI_CONSENT_VERSION, require_ai_consent

        # Current version should be accepted
        data = {
            'ai_consent': True,
            'ai_consent_version': AI_CONSENT_VERSION,
        }
        result = require_ai_consent(data, require_current_version=True)
        assert result['version'] == AI_CONSENT_VERSION

    def test_old_version_rejected_for_batch(self):
        """Old consent versions should be rejected for batch runs."""
        from apps.core.validation import (
            AI_CONSENT_VERSION,
            ConsentRequiredError,
            InputValidationError,
            VALID_CONSENT_VERSIONS,
            require_ai_consent,
        )

        old_versions = [v for v in VALID_CONSENT_VERSIONS if v != AI_CONSENT_VERSION]
        assert old_versions, 'Expected at least one older consent version for rollout'
        for old_ver in old_versions:
            data = {
                'ai_consent': True,
                'ai_consent_version': old_ver,
            }
            # With require_current_version=True, old versions must be rejected
            try:
                require_ai_consent(data, require_current_version=True)
            except (ConsentRequiredError, InputValidationError):
                continue
            raise AssertionError(f'Old consent version {old_ver} was accepted for a batch run')
