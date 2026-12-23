# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for AI consent version logic and rollout behavior."""

import unittest
from apps.core.validation import AI_CONSENT_VERSION, VALID_CONSENT_VERSIONS, require_ai_consent


class TestConsentVersion(unittest.TestCase):
    """Test consent version rollout behavior."""

    def test_current_version_is_2026_12_23(self):
        """The latest consent version should be 2026-12-23 (never future-dated)."""
        assert AI_CONSENT_VERSION == '2026-12-23'

    def test_valid_consent_versions_set(self):
        """Backward compatibility versions should be accepted."""
        assert VALID_CONSENT_VERSIONS == frozenset({'2026-12-04', '2026-12-23'})

    def test_require_ai_consent_with_current_version(self):
        """require_ai_consent should accept current version."""
        data = {
            'ai_consent': True,
            'ai_consent_version': '2026-12-23',
        }
        result = require_ai_consent(data)
        assert result['version'] == '2026-12-23'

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
        with self.assertRaises(Exception) as ctx:
            require_ai_consent(data, require_current_version=True)
        # The error should be about invalid version
        msg = str(ctx.exception).lower()
        self.assertTrue('invalid' in msg or 'valid' in msg)

    def test_require_ai_consent_without_consent(self):
        """Missing consent should raise ConsentRequiredError."""
        data = {
            'ai_consent': False,
        }
        from apps.core.validation import ConsentRequiredError
        try:
            require_ai_consent(data)
        except ConsentRequiredError:
            return
        raise AssertionError('Should have raised ConsentRequiredError')

    def test_require_ai_consent_without_ai_consent_key(self):
        """Missing ai_consent key should raise ConsentRequiredError."""
        data = {}
        from apps.core.validation import ConsentRequiredError
        try:
            require_ai_consent(data)
        except ConsentRequiredError:
            return
        raise AssertionError('Should have raised ConsentRequiredError')


class TestConsentRollout(unittest.TestCase):
    """Test the consent rollout logic across old and new users."""

    def test_new_user_requires_current_version(self):
        """New users must consent with the current version 2026-12-23."""
        from apps.core.validation import AI_CONSENT_VERSION, VALID_CONSENT_VERSIONS

        # New user starts with no consent -> must use current version
        assert AI_CONSENT_VERSION in VALID_CONSENT_VERSIONS
        assert AI_CONSENT_VERSION == '2026-12-23'

    def test_rollout_allows_old_versions_for_backward_compat(self):
        """During rollout, old versions are still valid for normal use."""
        old_versions = ['2026-12-04']
        for v in old_versions:
            assert v in VALID_CONSENT_VERSIONS, f'{v} should be valid during rollout'

    def test_batch_runs_reject_old_version(self):
        """Batch runs (require_current_version=True) must reject old consent versions."""
        from apps.core.validation import ConsentRequiredError, InputValidationError

        data = {
            'ai_consent': True,
            'ai_consent_version': '2026-12-04',
        }
        with self.assertRaises((ConsentRequiredError, InputValidationError)):
            require_ai_consent(data, require_current_version=True)
