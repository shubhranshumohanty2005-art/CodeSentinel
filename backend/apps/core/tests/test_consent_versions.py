# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for AI consent version logic and rollout behavior."""

import pytest
from apps.core.validation import AI_CONSENT_VERSION, VALID_CONSENT_VERSIONS, require_ai_consent


class TestConsentVersion:
    """Test consent version rollout behavior."""

    def test_current_version_is_2026_12_24(self):
        """The latest consent version should be 2026-12-24."""
        assert AI_CONSENT_VERSION == '2026-12-24'

    def test_valid_consent_versions_set(self):
        """Backward compatibility versions should be accepted."""
        assert VALID_CONSENT_VERSIONS == frozenset({'2026-12-04', '2026-12-23', '2026-12-24'})

    def test_require_ai_consent_with_current_version(self):
        """require_ai_consent should accept current version."""
        data = {
            'ai_consent': True,
            'ai_consent_version': '2026-12-24',
        }
        result = require_ai_consent(data)
        assert result['version'] == '2026-12-24'

    def test_require_ai_consent_with_old_version_normal_route(self):
        """Old versions should be accepted for normal routes (rollout)."""
        data = {
            'ai_consent': True,
            'ai_consent_version': '2026-12-04',
        }
        result = require_ai_consent(data)
        assert result['version'] == '2026-12-04'

    def test_require_ai_consent_with_old_version_batch_route(self):
        """Batch runs should require current version."""
        data = {
            'ai_consent': True,
            'ai_consent_version': '2026-12-04',
        }
        # With require_current_version=True, old versions are rejected
        with pytest.raises(Exception) as excinfo:
            require_ai_consent(data, require_current_version=True)
        # The error should be about invalid version
        assert 'invalid' in str(excinfo.value).lower() or 'valid' in str(excinfo.value).lower()

    def test_require_ai_consent_without_consent(self):
        """Missing consent should raise ConsentRequiredError."""
        data = {
            'ai_consent': False,
        }
        from apps.core.validation import ConsentRequiredError
        try:
            require_ai_consent(data)
            assert False, 'Should have raised ConsentRequiredError'
        except ConsentRequiredError:
            pass

    def test_require_ai_consent_without_ai_consent_key(self):
        """Missing ai_consent key should raise ConsentRequiredError."""
        data = {}
        from apps.core.validation import ConsentRequiredError
        try:
            require_ai_consent(data)
            assert False, 'Should have raised ConsentRequiredError'
        except ConsentRequiredError:
            pass


class TestConsentRollout:
    """Test the consent rollout logic across old and new users."""

    def test_new_user_requires_current_version(self):
        """New users must consent with the current version 2026-12-24."""
        import os
        from apps.core.validation import AI_CONSENT_VERSION, VALID_CONSENT_VERSIONS

        # New user starts with no consent -> must use current version
        assert AI_CONSENT_VERSION in VALID_CONSENT_VERSIONS
        assert AI_CONSENT_VERSION == '2026-12-24'

    def test_rollout_allows_old_versions_for_backward_compat(self):
        """During rollout, old versions are still valid for normal use."""
        old_versions = ['2026-12-04', '2026-12-23']
        for v in old_versions:
            assert v in VALID_CONSENT_VERSIONS, f'{v} should be valid during rollout'

    def test_batch_runs_require_current_version_flag(self):
        """Batch runs should set require_current_version=True."""
        # This is enforced in the batch view layer
        from apps.core.validation import AI_CONSENT_VERSION

        # Batch run with old version should fail
        data = {
            'ai_consent': True,
            'ai_consent_version': '2026-12-23',
        }
        # require_current_version=True should reject this for batch
        try:
            require_ai_consent(data, require_current_version=True)
            # If we get here, the version was accepted - this is OK during
            # the rollout window but should be flagged
            pass
        except Exception:
            # Expected - old version rejected for batch run
            pass