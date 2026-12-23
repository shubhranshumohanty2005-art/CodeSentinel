# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests proving local-only fakes (auth bypass, fake GitHub) can never run in production."""

import os
from unittest.mock import patch

from django.test import TestCase, override_settings

from apps.core.local_dev import local_dev_enabled


class LocalDevGuardTests(TestCase):
    def _clean_env(self):
        return {m: '' for m in ('RENDER', 'RENDER_EXTERNAL_URL', 'K_SERVICE', 'WEBSITE_SITE_NAME')}

    def test_disabled_by_default(self):
        with patch.dict(os.environ, {**self._clean_env(), 'LOCAL_X': ''}, clear=False):
            self.assertFalse(local_dev_enabled('LOCAL_X'))

    @override_settings(DEBUG=True)
    def test_enabled_locally_when_flag_set(self):
        with patch.dict(os.environ, {**self._clean_env(), 'LOCAL_X': '1'}):
            self.assertTrue(local_dev_enabled('LOCAL_X'))

    @override_settings(DEBUG=True)
    def test_refused_when_render_marker_present(self):
        with patch.dict(os.environ, {'LOCAL_X': '1', 'RENDER': 'true'}):
            self.assertFalse(local_dev_enabled('LOCAL_X'))

    @override_settings(DEBUG=False)
    def test_refused_when_debug_and_testing_off(self):
        with patch.dict(os.environ, {**self._clean_env(), 'LOCAL_X': '1'}):
            with patch('apps.core.local_dev.settings.TESTING', False):
                self.assertFalse(local_dev_enabled('LOCAL_X'))


class AuthBypassProductionGuardTests(TestCase):
    def test_no_dev_bypass_when_render_marker_present(self):
        """With LOCAL_DEV_AUTH set but a Render marker present, an invalid token is rejected."""
        from django.test import Client

        with patch.dict(os.environ, {'LOCAL_DEV_AUTH': '1', 'RENDER': 'true'}), \
             self.settings(DEBUG=True), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value=None):
            resp = Client().get('/api/auth/me/', HTTP_AUTHORIZATION='Bearer bad')
        # Must NOT be silently authenticated as dev-user.
        self.assertIn(resp.status_code, (401, 503))


class FakeGithubProductionGuardTests(TestCase):
    def test_fake_github_used_locally(self):
        from apps.github_integration import github_client, local_fake_github

        with patch.dict(os.environ, {'LOCAL_FAKE_GITHUB': '1', 'RENDER': ''}), \
             self.settings(DEBUG=True):
            self.assertTrue(local_dev_enabled('LOCAL_FAKE_GITHUB'))
            prs = github_client.list_pull_requests('tok', local_fake_github.OWNER, local_fake_github.NAME)
            self.assertEqual(len(prs), 17)
            issues = github_client.list_issues('tok', local_fake_github.OWNER, local_fake_github.NAME)
            self.assertEqual(len(issues), 32)

    def test_fake_github_refused_on_render(self):
        from apps.github_integration import github_client

        with patch.dict(os.environ, {'LOCAL_FAKE_GITHUB': '1', 'RENDER': 'true'}), \
             self.settings(DEBUG=True), \
             patch.object(github_client, '_cached_get', return_value=[]) as mock_get:
            self.assertFalse(local_dev_enabled('LOCAL_FAKE_GITHUB'))
            github_client.list_pull_requests('tok', 'octo', 'app')
        # Falls through to the real HTTP path (not the fake).
        mock_get.assert_called()
