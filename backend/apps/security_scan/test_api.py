# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit and API tests for apps.security_scan views, services, caching, throttling, and isolation."""
from datetime import datetime, timezone
import json
from unittest.mock import MagicMock, patch
from django.test import Client, TestCase
from apps.ai.ai_client import AIRateLimitError, AIServiceUnavailableError
from apps.core.throttling import AIGenerationDailyThrottle, AIGenerationHourlyThrottle, IPBurstRateThrottle
from apps.github_integration.github_client import GitHubPermissionError
from apps.security_scan import services


def _sample_scan_result(*, include_raw_leak_attempt=False):
    secret_entry = {
        'ruleId': 'github-pat',
        'label': 'GitHub Personal Access Token',
        'file': 'src/config.py',
        'line': 12,
        'severity': 'critical',
        'maskedPreview': 'ghp_****9999',
        'remediation': 'Revoke and move token to environment variables.',
    }
    if include_raw_leak_attempt:
        secret_entry['rawSecret'] = 'ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999'
        secret_entry['match'] = 'ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999'

    return {
        'riskScore': 82,
        'verdict': 'fail',
        'secretsCount': 1,
        'patternsCount': 1,
        'dependenciesCount': 1,
        'filesScanned': 2,
        'filesSkipped': 0,
        'scanTimeMs': 18,
        'truncated': False,
        'dependencyStatus': 'checked',
        'dependencyMessage': 'Checked 1 manifest.',
        'secrets': [secret_entry],
        'patterns': [
            {
                'ruleId': 'py-eval',
                'label': 'Dynamic eval() execution',
                'file': 'src/handler.py',
                'line': 27,
                'severity': 'high',
                'redactedSnippet': 'eval(user_input)',
                'cwe': 'CWE-95',
            }
        ],
        'dependencies': [
            {
                'package': 'urllib3',
                'version': '1.26.4',
                'ecosystem': 'PyPI',
                'vulnerabilities': [{'id': 'CVE-2023-43804', 'severity': 'HIGH'}],
            }
        ],
        'markdownReport': (
            '## CodeSentinel Security Scan\n'
            '- Secret: `ghp_****9999` in `src/config.py:12`\n'
            '- Pattern: Dynamic eval() execution in `src/handler.py:27`\n'
        ),
    }


class SecurityScanApiTests(TestCase):
    """Tests for /api/security-scan/ endpoints, caching, AI fallback, quota, and isolation."""

    def setUp(self):
        self.client = Client()
        services.reset_local_daily_counts()
        AIGenerationHourlyThrottle._fallback_history.clear()
        AIGenerationDailyThrottle._fallback_history.clear()
        IPBurstRateThrottle._fallback_history.clear()

    def _auth(self, uid='user-a'):
        return {'HTTP_AUTHORIZATION': f'Bearer tok-{uid}'}

    def _fake_verify(self, token, check_revoked=False):
        return {'uid': token.replace('tok-', '')}

    def test_unauthenticated_and_missing_token_return_401(self):
        with self.settings(DEBUG=False):
            unauth = self.client.post(
                '/api/security-scan/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 7, 'ai_consent': True}),
                content_type='application/json',
            )
            self.assertEqual(unauth.status_code, 401)

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value=None):
            no_gh = self.client.post(
                '/api/security-scan/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 7, 'ai_consent': True}),
                content_type='application/json',
                **self._auth('user-a'),
            )
        self.assertEqual(no_gh.status_code, 401)
        self.assertEqual(no_gh.json()['code'], 'GITHUB_TOKEN_MISSING')

    def test_consent_required_when_include_ai_true_and_skipped_when_false(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True):
            for payload in (
                {'repo': 'octo/app', 'pr_number': 1},
                {'repo': 'octo/app', 'pr_number': 1, 'include_ai': True, 'ai_consent': False},
                {'repo': 'octo/app', 'pr_number': 1, 'ai_consent': 'true'},
            ):
                resp = self.client.post(
                    '/api/security-scan/',
                    data=json.dumps(payload),
                    content_type='application/json',
                    **self._auth('user-a'),
                )
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json()['code'], 'CONSENT_REQUIRED')

        # Explicitly disabling AI skips consent and AI generation cleanly
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_security_scan', return_value=True), \
             patch('apps.security_scan.services.get_redis', return_value=None), \
             patch('apps.security_scan.services.cache_get_json', return_value=None), \
             patch('apps.security_scan.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={'title': 'No AI PR', 'html_url': 'https://github.com/octo/app/pull/1',
                               'head': {'sha': 'sha-no-ai'}},
             ), \
             patch(
                 'apps.github_integration.github_client.get_pr_diff',
                 return_value='diff --git a/a.py b/a.py\n+x=1',
             ), \
             patch('apps.security_scan.services.scan_pr_diff', return_value=_sample_scan_result()), \
             patch('apps.security_scan.services.generate_json') as mock_ai:
            resp = self.client.post(
                '/api/security-scan/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 1, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-a'),
            )

        self.assertEqual(resp.status_code, 200)
        report = resp.json()['report']
        self.assertEqual(report['aiStatus'], 'skipped')
        self.assertIsNone(report['aiSummary'])
        self.assertEqual(report['aiProvider'], 'none')
        self.assertEqual(report['secretsCount'], 1)
        mock_ai.assert_not_called()

    def test_invalid_repo_and_pr_number_return_400(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True):
            for body in (
                {'repo': '../etc/passwd', 'pr_number': 1, 'ai_consent': True},
                {'repo': 'noslash', 'pr_number': 1, 'ai_consent': True},
                {'repo': 'octo/app', 'pr_number': 0, 'ai_consent': True},
                {'repo': 'octo/app', 'pr_number': -5, 'ai_consent': True},
                {'repo': 'octo/app', 'pr_number': 'abc', 'ai_consent': True},
            ):
                resp = self.client.post(
                    '/api/security-scan/',
                    data=json.dumps(body),
                    content_type='application/json',
                    **self._auth('user-a'),
                )
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json()['code'], 'INVALID_INPUT')

    def test_ai_rate_limit_and_error_fallback_still_returns_200_with_findings(self):
        for exc in (
            AIRateLimitError('Quota exhausted', retry_after=120),
            AIServiceUnavailableError(),
            RuntimeError('All AI providers failed'),
        ):
            services.reset_local_daily_counts()
            with self.settings(DEBUG=False), \
                 patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
                 patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
                 patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
                 patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
                 patch('apps.core.firestore_client.update_job_status'), \
                 patch('apps.core.firestore_client.clear_job_status'), \
                 patch('apps.core.firestore_client.save_security_scan', return_value=True) as mock_save, \
                 patch('apps.security_scan.services.get_redis', return_value=None), \
                 patch('apps.security_scan.services.cache_get_json', return_value=None), \
                 patch('apps.security_scan.services.cache_set_json') as mock_cache_set, \
                 patch(
                     'apps.github_integration.github_client.get_pull_request',
                     return_value={'title': 'Fix auth', 'html_url': 'https://github.com/octo/app/pull/9',
                                   'head': {'sha': 'sha-fallback'}},
                 ), \
                 patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/x b/x'), \
                 patch('apps.security_scan.services.scan_pr_diff', return_value=_sample_scan_result()), \
                 patch('apps.security_scan.services.generate_json', side_effect=exc):
                resp = self.client.post(
                    '/api/security-scan/',
                    data=json.dumps({'repo': 'octo/app', 'pr_number': 9, 'ai_consent': True}),
                    content_type='application/json',
                    **self._auth('user-a'),
                )

            self.assertEqual(resp.status_code, 200)
            report = resp.json()['report']
            self.assertEqual(report['aiStatus'], 'unavailable')
            self.assertIsNone(report['aiSummary'])
            self.assertEqual(report['aiProvider'], 'none')
            self.assertIn('temporarily unavailable', report['aiMessage'])
            self.assertEqual(report['secretsCount'], 1)
            self.assertEqual(report['patternsCount'], 1)
            self.assertEqual(report['dependenciesCount'], 1)
            mock_save.assert_called_once()
            # Unavailable AI responses are not cached for 1h so recovery succeeds on retry
            mock_cache_set.assert_not_called()

    def test_cache_hit_by_uid_repo_pr_head_sha_and_no_raw_secrets_anywhere(self):
        cache_store = {}
        saved_records = []
        ai_prompts_seen = []

        def fake_cache_get(key):
            raw = cache_store.get(key)
            return json.loads(raw) if raw is not None else None

        def fake_cache_set(key, val, ttl):
            cache_store[key] = json.dumps(val)
            return True

        def fake_save(repo_id, pr_number, data, uid=None):
            saved_records.append((uid, repo_id, pr_number, json.dumps(data)))
            return True

        def fake_generate_json(prompt, system=None):
            ai_prompts_seen.append((system or '') + '\n' + (prompt or ''))
            return {
                'provider': 'nvidia',
                'data': {
                    'summary': 'One masked secret and one eval pattern found.',
                    'riskHighlights': ['Rotate exposed PAT'],
                    'remediationSteps': ['Revoke PAT and remove eval()'],
                    'mergeRecommendation': 'block',
                },
            }

        scan_payload = _sample_scan_result(include_raw_leak_attempt=True)

        with self.settings(DEBUG=False, SECURITY_SCAN_DAILY_LIMIT=1), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_security_scan', side_effect=fake_save), \
             patch('apps.security_scan.services.get_redis', return_value=None), \
             patch('apps.security_scan.services.cache_get_json', side_effect=fake_cache_get), \
             patch('apps.security_scan.services.cache_set_json', side_effect=fake_cache_set), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={'title': 'Add config', 'html_url': 'https://github.com/octo/app/pull/5',
                               'head': {'sha': 'deadbeef123'}},
             ), \
             patch(
                 'apps.github_integration.github_client.get_pr_diff',
                 return_value='+TOKEN = "ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999"',
             ) as mock_diff, \
             patch('apps.security_scan.services.scan_pr_diff', return_value=scan_payload) as mock_scan, \
             patch('apps.security_scan.services.generate_json', side_effect=fake_generate_json) as mock_ai, \
             self.assertLogs('apps', level='INFO') as log_cm:
            body = json.dumps({
                'repo': 'octo/app',
                'pr_number': 5,
                'ai_consent': True,
                'ai_consent_at': '2026-12-05T00:00:00Z',
                'ai_consent_version': '2026-12-04',
            })
            first = self.client.post('/api/security-scan/', data=body, content_type='application/json',
                                     **self._auth('user-a'))
            # Second call with same uid + head_sha hits cache and must NOT charge daily cap (limit=1)
            second = self.client.post('/api/security-scan/', data=body, content_type='application/json',
                                      **self._auth('user-a'))

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        mock_diff.assert_called_once()
        mock_scan.assert_called_once()
        mock_ai.assert_called_once()

        expected_key = 'ai_cache:security_scan:user-a:octo/app:5:deadbeef123:ai=1'
        self.assertIn(expected_key, cache_store)

        # Ensure raw secret never appears in cache, Firestore, response, logs, or AI prompt
        raw_secret = 'ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999'
        self.assertNotIn(raw_secret, cache_store[expected_key])
        self.assertNotIn(raw_secret, saved_records[0][3])
        self.assertNotIn(raw_secret, first.content.decode('utf-8'))
        self.assertNotIn(raw_secret, '\n'.join(log_cm.output))
        self.assertNotIn(raw_secret, ai_prompts_seen[0])
        self.assertIn('ghp_****9999', ai_prompts_seen[0])

        # Verify Firestore captured AI provider & consent metadata
        saved_dict = json.loads(saved_records[0][3])
        self.assertEqual(saved_dict['aiProvider'], 'nvidia')
        self.assertEqual(saved_dict['aiConsentAt'], '2026-12-05T00:00:00Z')
        self.assertEqual(saved_dict['aiConsentVersion'], '2026-12-04')

        # Verify AI prompt received ONLY sanitized keys
        prompt_text = ai_prompts_seen[0]
        self.assertIn('"maskedPreview": "ghp_****9999"', prompt_text)
        self.assertNotIn('"remediation"', prompt_text)
        self.assertNotIn('"cwe"', prompt_text)

    def test_cross_user_isolation_and_idor_on_report_job_and_post(self):
        saved_scans = {
            ('user-a', 'octo_private', 12): {
                'riskScore': 50,
                'markdownReport': '## Scan report',
            }
        }

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_b'), \
             patch(
                 'apps.core.firestore_client.get_security_scan',
                 side_effect=lambda rid, pr, uid=None: saved_scans.get((uid, rid, pr)),
             ), \
             patch(
                 'apps.core.firestore_client.get_job_status',
                 side_effect=lambda uid, rid, jid: {'status': 'done'} if uid == 'user-a' else None,
             ):
            r_a = self.client.get('/api/security-scan/report/octo_private/12/', **self._auth('user-a'))
            r_b = self.client.get('/api/security-scan/report/octo_private/12/', **self._auth('user-b'))
            j_a = self.client.get('/api/jobs/octo_private/sec_scan_12_abcd1234/', **self._auth('user-a'))
            j_b = self.client.get('/api/jobs/octo_private/sec_scan_12_abcd1234/', **self._auth('user-b'))
            post_b = self.client.post(
                '/api/security-scan/post-to-github/',
                data=json.dumps({'repo': 'octo/private', 'pr_number': 12}),
                content_type='application/json',
                **self._auth('user-b'),
            )

        self.assertEqual(r_a.status_code, 200)
        self.assertEqual(r_b.status_code, 404)
        self.assertEqual(j_a.status_code, 200)
        self.assertEqual(j_b.status_code, 404)
        self.assertEqual(post_b.status_code, 404)

    def test_daily_cap_returns_429_with_retry_after_and_uses_redis_pipeline(self):
        fake_redis = MagicMock()
        fake_pipe = MagicMock()
        fake_redis.pipeline.return_value = fake_pipe
        counts = {'n': 0}

        def fake_execute():
            counts['n'] += 1
            return [counts['n'], True]

        fake_pipe.execute.side_effect = fake_execute

        with self.settings(DEBUG=False, SECURITY_SCAN_DAILY_LIMIT=2), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_security_scan', return_value=True), \
             patch('apps.security_scan.services.get_redis', return_value=fake_redis), \
             patch('apps.security_scan.services.cache_get_json', return_value=None), \
             patch('apps.security_scan.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 side_effect=[
                     {'title': 'PR 1', 'head': {'sha': 'sha-1'}},
                     {'title': 'PR 2', 'head': {'sha': 'sha-2'}},
                     {'title': 'PR 3', 'head': {'sha': 'sha-3'}},
                 ],
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a b/a'), \
             patch('apps.security_scan.services.scan_pr_diff', return_value=_sample_scan_result()):
            r1 = self.client.post(
                '/api/security-scan/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 1, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )
            r2 = self.client.post(
                '/api/security-scan/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 2, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )
            r3 = self.client.post(
                '/api/security-scan/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 3, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 429)
        data = r3.json()
        self.assertEqual(data['code'], 'SECURITY_SCAN_DAILY_LIMIT_EXCEEDED')
        self.assertIn('retry_after', data)
        self.assertGreaterEqual(data['retry_after'], 1)
        self.assertLessEqual(data['retry_after'], 86400)
        self.assertIn('Retry-After', r3)
        self.assertIn('Daily security scan limit', data['error'])

        day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        expected_redis_key = f'sec_scan:daily:user-cap:{day}'
        fake_pipe.incr.assert_called_with(expected_redis_key)
        fake_pipe.expire.assert_called_with(expected_redis_key, 48 * 3600)

    def test_daily_cap_in_memory_fallback_enforces_limit_when_redis_unavailable(self):
        with self.settings(DEBUG=False, SECURITY_SCAN_DAILY_LIMIT=2), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_security_scan', return_value=True), \
             patch('apps.security_scan.services.get_redis', return_value=None), \
             patch('apps.security_scan.services.cache_get_json', return_value=None), \
             patch('apps.security_scan.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 side_effect=[
                     {'title': 'PR 1', 'head': {'sha': 'mem-1'}},
                     {'title': 'PR 2', 'head': {'sha': 'mem-2'}},
                     {'title': 'PR 3', 'head': {'sha': 'mem-3'}},
                 ],
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a b/a'), \
             patch('apps.security_scan.services.scan_pr_diff', return_value=_sample_scan_result()):
            for pr_num in (1, 2):
                ok = self.client.post(
                    '/api/security-scan/',
                    data=json.dumps({'repo': 'octo/app', 'pr_number': pr_num, 'include_ai': False}),
                    content_type='application/json',
                    **self._auth('user-mem'),
                )
                self.assertEqual(ok.status_code, 200)

            blocked = self.client.post(
                '/api/security-scan/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 3, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-mem'),
            )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn('retry_after', blocked.json())
        self.assertEqual(blocked.json()['code'], 'SECURITY_SCAN_DAILY_LIMIT_EXCEEDED')

    def test_daily_cap_fails_open_when_redis_errors(self):
        broken_redis = MagicMock()
        broken_pipe = MagicMock()
        broken_pipe.execute.side_effect = ConnectionError('Redis connection lost')
        broken_redis.pipeline.return_value = broken_pipe

        with self.settings(DEBUG=False, SECURITY_SCAN_DAILY_LIMIT=1), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_security_scan', return_value=True), \
             patch('apps.security_scan.services.get_redis', return_value=broken_redis), \
             patch('apps.security_scan.services.cache_get_json', return_value=None), \
             patch('apps.security_scan.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={'title': 'PR 1', 'head': {'sha': 'sha-err'}},
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a b/a'), \
             patch('apps.security_scan.services.scan_pr_diff', return_value=_sample_scan_result()):
            resp = self.client.post(
                '/api/security-scan/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 1, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-failopen'),
            )
        self.assertEqual(resp.status_code, 200)

    def test_post_to_github_enforces_write_access_and_posts_masked_markdown_only(self):
        saved_report = {
            'riskScore': 80,
            'markdownReport': '## Masked Scan Report\n- `ghp_****9999`',
        }

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.get_security_scan', return_value=saved_report):
            # 1) Repo permissions.push=False -> 403
            with patch(
                'apps.github_integration.github_client.get_repo',
                return_value={'permissions': {'pull': True, 'push': False, 'admin': False, 'maintain': False}},
            ), patch('apps.github_integration.github_client.post_pr_review') as mock_post:
                no_push = self.client.post(
                    '/api/security-scan/post-to-github/',
                    data=json.dumps({'repo': 'octo/app', 'pr_number': 7}),
                    content_type='application/json',
                    **self._auth('user-a'),
                )
            self.assertEqual(no_push.status_code, 403)
            self.assertEqual(
                no_push.json()['error'],
                'Insufficient GitHub permissions for this repository.',
            )
            mock_post.assert_not_called()

            # 2) GitHub returns 404/403 on post_pr_review -> 403 clear message
            with patch(
                'apps.github_integration.github_client.get_repo',
                return_value={'permissions': {'push': True}},
            ), patch(
                'apps.github_integration.github_client.post_pr_review',
                side_effect=GitHubPermissionError('Not Found', status_code=404),
            ):
                gh_404 = self.client.post(
                    '/api/security-scan/post-to-github/',
                    data=json.dumps({'repo': 'octo/app', 'pr_number': 7}),
                    content_type='application/json',
                    **self._auth('user-a'),
                )
            self.assertEqual(gh_404.status_code, 403)
            self.assertEqual(
                gh_404.json()['error'],
                'Insufficient GitHub permissions for this repository.',
            )

            # 3) Write access granted -> 200 posts ONLY markdownReport
            with patch(
                'apps.github_integration.github_client.get_repo',
                return_value={'permissions': {'push': True}},
            ), patch('apps.github_integration.github_client.post_pr_review', return_value={'id': 1}) as mock_post:
                ok = self.client.post(
                    '/api/security-scan/post-to-github/',
                    data=json.dumps({'repo': 'octo/app', 'pr_number': 7}),
                    content_type='application/json',
                    **self._auth('user-a'),
                )
            self.assertEqual(ok.status_code, 200)
            mock_post.assert_called_once_with(
                'gho_a', 'octo', 'app', 7, saved_report['markdownReport'], event='COMMENT'
            )

    def test_sse_stream_emits_progress_and_result(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.save_security_scan', return_value=True), \
             patch('apps.security_scan.services.get_redis', return_value=None), \
             patch('apps.security_scan.services.cache_get_json', return_value=None), \
             patch('apps.security_scan.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={'title': 'SSE PR', 'head': {'sha': 'sha-sse'}},
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a b/a'), \
             patch('apps.security_scan.services.scan_pr_diff', return_value=_sample_scan_result()), \
             patch(
                 'apps.security_scan.services.generate_json',
                 return_value={'provider': 'gemini', 'data': {'summary': 'OK'}},
             ):
            resp = self.client.post(
                '/api/security-scan/?stream=true',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 3, 'ai_consent': True}),
                content_type='application/json',
                **self._auth('user-sse'),
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp['Content-Type'].startswith('text/event-stream'))
            stream_text = b''.join(resp.streaming_content).decode('utf-8')
        self.assertIn('event: progress', stream_text)
        self.assertIn('event: result', stream_text)
        self.assertIn('"aiProvider": "gemini"', stream_text)

    def test_end_to_end_real_scanner_masks_secrets_before_ai_cache_and_firestore(self):
        fake_gh_token_in_diff = 'ghp_' + ('A1b2C3d4E5f6' * 3)
        diff_text = (
            'diff --git a/app/settings.py b/app/settings.py\n'
            '--- a/app/settings.py\n'
            '+++ b/app/settings.py\n'
            '@@ -1,1 +1,3 @@\n'
            ' DEBUG = False\n'
            f'+GITHUB_PAT = "{fake_gh_token_in_diff}"\n'
            '+result = eval(user_payload)\n'
        )
        cache_store = {}
        saved_records = []
        ai_prompts = []

        def fake_cache_set(k, v, ttl):
            cache_store[k] = json.dumps(v)
            return True

        def fake_save(repo_id, pr_number, data, uid=None):
            saved_records.append(json.dumps(data))
            return True

        def fake_ai(prompt, system=None):
            ai_prompts.append((system or '') + '\n' + (prompt or ''))
            return {'provider': 'groq', 'data': {'summary': 'Detected secret and eval.'}}

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_security_scan', side_effect=fake_save), \
             patch('apps.security_scan.services.get_redis', return_value=None), \
             patch('apps.security_scan.services.cache_get_json', return_value=None), \
             patch('apps.security_scan.services.cache_set_json', side_effect=fake_cache_set), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={'title': 'Real scan test', 'head': {'sha': 'sha-real'}},
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value=diff_text), \
             patch('apps.security_scan.services.generate_json', side_effect=fake_ai):
            resp = self.client.post(
                '/api/security-scan/',
                data=json.dumps({
                    'repo': 'octo/app',
                    'pr_number': 42,
                    'ai_consent': True,
                    'skip_dependency_check': True,
                }),
                content_type='application/json',
                **self._auth('user-real'),
            )

        self.assertEqual(resp.status_code, 200)
        body_text = resp.content.decode('utf-8')
        report = resp.json()['report']
        self.assertEqual(report['verdict'], 'Block')
        self.assertGreaterEqual(report['secretsCount'], 1)
        self.assertGreaterEqual(report['patternsCount'], 1)
        self.assertEqual(report['aiProvider'], 'groq')
        self.assertNotIn(fake_gh_token_in_diff, body_text)
        self.assertNotIn(fake_gh_token_in_diff, saved_records[0])
        self.assertNotIn(fake_gh_token_in_diff, ai_prompts[0])
        cache_key = 'ai_cache:security_scan:user-real:octo/app:42:sha-real:ai=1'
        self.assertNotIn(fake_gh_token_in_diff, cache_store[cache_key])
