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


class FirestoreEmulatorProductionGuardTests(TestCase):
    def tearDown(self):
        from apps.core import firestore_client
        firestore_client._firestore_client = None

    def _run_with_mocked_firestore(self, env_overrides, debug_flag):
        import types
        from unittest.mock import MagicMock
        from apps.core import firestore_client

        firestore_client._firestore_client = None
        mock_gc_fs = types.ModuleType('google.cloud.firestore')
        mock_gc_fs.Client = MagicMock(return_value='emu-client')
        mock_fb_fs = types.ModuleType('firebase_admin.firestore')
        mock_fb_fs.client = MagicMock(return_value='admin-client')
        mock_gc_pkg = types.ModuleType('google.cloud')
        mock_gc_pkg.firestore = mock_gc_fs
        mock_fb_pkg = types.ModuleType('firebase_admin')
        mock_fb_pkg.firestore = mock_fb_fs

        with patch.dict(os.environ, env_overrides), \
             self.settings(DEBUG=debug_flag, FIREBASE_PROJECT_ID='demo-codesentinel'), \
             patch.dict('sys.modules', {
                 'google.cloud': mock_gc_pkg,
                 'google.cloud.firestore': mock_gc_fs,
                 'firebase_admin': mock_fb_pkg,
                 'firebase_admin.firestore': mock_fb_fs,
             }), \
             patch('apps.core.firebase_auth._get_firebase_app') as mock_app:
            client = firestore_client._get_firestore_client()
        return client, mock_app, mock_fb_fs.client, mock_gc_fs.Client

    def test_anonymous_emulator_creds_refused_on_render(self):
        """Even if FIRESTORE_EMULATOR_HOST and DEBUG are set, RENDER disables AnonymousCredentials."""
        client, mock_app, mock_admin_client, mock_anon_client = self._run_with_mocked_firestore(
            {'FIRESTORE_EMULATOR_HOST': '127.0.0.1:8085', 'RENDER': 'true'},
            debug_flag=True,
        )
        self.assertEqual(client, 'admin-client')
        mock_anon_client.assert_not_called()
        mock_app.assert_called_once()
        mock_admin_client.assert_called_once()

    def test_anonymous_emulator_creds_refused_when_debug_false(self):
        """With DEBUG=False, FIRESTORE_EMULATOR_HOST never triggers AnonymousCredentials."""
        client, mock_app, mock_admin_client, mock_anon_client = self._run_with_mocked_firestore(
            {'FIRESTORE_EMULATOR_HOST': '127.0.0.1:8085', 'RENDER': ''},
            debug_flag=False,
        )
        self.assertEqual(client, 'admin-client')
        mock_anon_client.assert_not_called()
        mock_app.assert_called_once()
        mock_admin_client.assert_called_once()

    def test_anonymous_emulator_creds_allowed_locally(self):
        """With DEBUG=True, no Render marker, and FIRESTORE_EMULATOR_HOST set, emulator client is used."""
        client, mock_app, mock_admin_client, mock_emu_client = self._run_with_mocked_firestore(
            {'FIRESTORE_EMULATOR_HOST': '127.0.0.1:8085', 'RENDER': ''},
            debug_flag=True,
        )
        self.assertEqual(client, 'emu-client')
        mock_emu_client.assert_called_once()
        mock_app.assert_not_called()
        mock_admin_client.assert_not_called()

