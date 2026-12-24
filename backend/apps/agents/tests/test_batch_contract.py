# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Contract tests guaranteeing frontend/src/api/client.js and backend batch views agree."""

from pathlib import Path
import re
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIRequestFactory

from apps.agents import views as agent_views
from apps.core.validation import reject_unknown_fields
from apps.github_integration import github_client, local_fake_github


class BatchContractAgreementTests(TestCase):
    """Fails immediately if client.js and apps/agents/views.py drift apart."""

    def _client_source(self) -> str:
        repo_root = Path(__file__).resolve().parents[4]
        return (repo_root / 'frontend' / 'src' / 'api' / 'client.js').read_text(encoding='utf-8')

    def test_client_batch_paths_omit_double_api_prefix(self):
        src = self._client_source()
        self.assertNotIn("'/api/agents/repo-health/", src)
        self.assertNotIn('`/api/agents/repo-health/', src)
        self.assertIn("'/agents/repo-health/batch/run/'", src)
        self.assertIn("'/agents/repo-health/estimate/'", src)
        self.assertIn('`/agents/repo-health/batch/run/${runId}/`', src)
        self.assertIn('`/agents/repo-health/batch/run/${runId}/cancel/`', src)

    def test_client_batch_run_payload_keys_match_backend_allowlist(self):
        src = self._client_source()
        match = re.search(
            r'export function runBatchHealth\(([^)]*)\)\s*\{([\s\S]*?)^\}',
            src,
            re.MULTILINE,
        )
        self.assertIsNotNone(match, 'runBatchHealth not found in client.js')
        fn_body = match.group(2)
        self.assertNotIn('repo_fulls', fn_body)
        self.assertIn('const body = { repo };', fn_body)
        self.assertIn('body.run_id = opts.runId;', fn_body)
        self.assertIn('body.retry_failed_only = true;', fn_body)

        allowed = agent_views._BATCH_RUN_ALLOWED_FIELDS
        self.assertEqual(
            allowed,
            frozenset({
                'repo',
                'run_id',
                'ai_consent',
                'ai_consent_version',
                'ai_consent_at',
                'retry_failed_only',
            }),
        )
        # Verify the exact client payload passes backend strict field validation.
        sample = {
            'repo': 'local/demo-repo',
            'run_id': 'batch_abc123',
            'ai_consent': True,
            'ai_consent_version': '2026-12-23',
            'ai_consent_at': '2026-12-23T00:00:00Z',
        }
        self.assertEqual(reject_unknown_fields(sample, allowed, allow_empty=False), sample)

    def test_backend_rejects_old_mismatched_keys(self):
        factory = APIRequestFactory()
        for bad_payload in (
            {'uid': 'u1', 'repo_fulls': ['local/demo-repo'], 'ai_consent': True, 'ai_consent_version': '2026-12-23'},
            {'repos': ['local/demo-repo'], 'ai_consent': True, 'ai_consent_version': '2026-12-23'},
        ):
            req = factory.post('/api/agents/repo-health/batch/run/', bad_payload, format='json')
            req.user_id = 'u1'
            with patch('apps.agents.views.enforce_rate_limit') as mock_rl:
                mock_rl.return_value.allowed = True
                mock_rl.return_value.headers = {}
                resp = agent_views.batch_run_health_agent_view(req)
            self.assertEqual(resp.status_code, 400)

    def test_list_user_repos_page_returns_fake_repo_locally_only(self):
        with patch.dict('os.environ', {'LOCAL_FAKE_GITHUB': '1', 'RENDER': ''}), self.settings(DEBUG=True):
            repos, etag, has_next, status = github_client.list_user_repos_page('tok', page=1)
            self.assertEqual(status, 200)
            self.assertFalse(has_next)
            self.assertEqual(len(repos), 1)
            self.assertEqual(repos[0]['full_name'], local_fake_github.FULL_NAME)
            self.assertIn('id', repos[0])
            empty, _, _, _ = github_client.list_user_repos_page('tok', page=2)
            self.assertEqual(empty, [])

        with patch.dict('os.environ', {'LOCAL_FAKE_GITHUB': '1', 'RENDER': 'true'}), \
             self.settings(DEBUG=True), \
             patch.object(github_client, 'get_session') as mock_sess:
            mock_resp = mock_sess.return_value.get.return_value
            mock_resp.status_code = 200
            mock_resp.headers = {}
            mock_resp.json.return_value = []
            github_client.list_user_repos_page('tok', page=1)
            mock_sess.return_value.get.assert_called_once()
