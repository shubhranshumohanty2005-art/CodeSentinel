# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for the local-only mocked AI mode and its production guard."""

import os
import unittest
from unittest.mock import patch

from django.test import override_settings

from apps.ai import ai_client


class AiMockModeTests(unittest.TestCase):
    def test_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ai_client.AI_MOCK_MODE_ENV, None)
            self.assertFalse(ai_client._ai_mock_enabled())

    @override_settings(DEBUG=True)
    def test_enabled_locally_returns_mock_provider(self):
        with patch.dict(os.environ, {ai_client.AI_MOCK_MODE_ENV: '1'}):
            for marker in ai_client._PRODUCTION_ENV_MARKERS:
                os.environ.pop(marker, None)
            self.assertTrue(ai_client._ai_mock_enabled())
            result = ai_client.generate('hello')
            self.assertEqual(result['provider'], 'mock')

    @override_settings(DEBUG=True)
    def test_refused_when_production_marker_present(self):
        with patch.dict(os.environ, {ai_client.AI_MOCK_MODE_ENV: '1', 'RENDER': 'true'}):
            self.assertFalse(ai_client._ai_mock_enabled())

    @override_settings(DEBUG=False)
    def test_refused_when_debug_and_testing_off(self):
        with patch.dict(os.environ, {ai_client.AI_MOCK_MODE_ENV: '1'}):
            for marker in ai_client._PRODUCTION_ENV_MARKERS:
                os.environ.pop(marker, None)
            with patch.object(ai_client.settings, 'TESTING', False):
                self.assertFalse(ai_client._ai_mock_enabled())

    @override_settings(DEBUG=True)
    def test_quota_pause_after_threshold_then_reset(self):
        from apps.ai.ai_client import AllProvidersCappedError

        with patch.dict(os.environ, {ai_client.AI_MOCK_MODE_ENV: '1', ai_client.AI_MOCK_FAIL_AFTER_ENV: '2'}):
            for marker in ai_client._PRODUCTION_ENV_MARKERS:
                os.environ.pop(marker, None)
            with patch('apps.ai.ai_client.get_redis', return_value=None):
                ai_client.reset_ai_mock_state()
                ai_client.generate('one')
                ai_client.generate('two')
                with self.assertRaises(AllProvidersCappedError):
                    ai_client.generate('three')  # 3rd call exceeds the limit -> pause
                # Reset clears the counter so Continue can proceed.
                ai_client.reset_ai_mock_state()
                self.assertEqual(ai_client.generate('four')['provider'], 'mock')

    @override_settings(DEBUG=True)
    def test_ai_mock_command_refused_when_not_local(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ai_client.AI_MOCK_MODE_ENV, None)
            with self.assertRaises(CommandError):
                call_command('ai_mock', 'reset')

    @override_settings(DEBUG=True)
    def test_json_mode_returns_parsable_object(self):
        with patch.dict(os.environ, {ai_client.AI_MOCK_MODE_ENV: '1'}):
            for marker in ai_client._PRODUCTION_ENV_MARKERS:
                os.environ.pop(marker, None)
            parsed = ai_client.generate_json('review this diff')
            self.assertIn('summary', parsed['data'])
            self.assertEqual(parsed['provider'], 'mock')
