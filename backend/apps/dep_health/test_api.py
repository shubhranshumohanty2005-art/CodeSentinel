# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit and API tests for apps.dep_health views, services, caching, throttling, and isolation."""
from datetime import datetime, timezone
import json
from unittest.mock import MagicMock, patch
from django.test import Client, TestCase
from apps.ai.ai_client import AIRateLimitError, AIServiceUnavailableError
from apps.core.throttling import AIGenerationDailyThrottle, AIGenerationHourlyThrottle, IPBurstRateThrottle
from apps.dep_health import services


def _sample_dep_health_result(*, include_raw_leak_attempt=False):
    pkg = {
        'name': 'urllib3',
        'ecosystem': 'PyPI',
        'manifest': 'requirements.txt',
        'currentVersion': '1.26.4',
        'latestVersion': '2.2.3',
        'outdated': True,
        'updateType': 'major',
        'license': 'MIT',
        'vulnerabilities': [
            {
                'id': 'CVE-2023-43804',
                'severity': 'HIGH',
                'summary': 'Cookie header leak across redirects',
                'fixedVersion': '1.26.17',
            }
        ],
    }
    if include_raw_leak_attempt:
        pkg['rawSecret'] = 'ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999'
        pkg['registryUrl'] = 'https://user:ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999@pypi.example.com/simple'

    return {
        'healthScore': 64,
        'grade': 'C',
        'verdict': 'warn',
        'manifestsScanned': 1,
        'totalDependencies': 12,
        'outdatedCount': 4,
        'vulnerableCount': 1,
        'licenseRiskCount': 0,
        'packages': [pkg],
        'ecosystems': ['PyPI'],
    }


class DepHealthApiTests(TestCase):
    """Tests for /api/dep-health/ endpoints, caching, AI fallback, quota, and isolation."""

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
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'ai_consent': True}),
                content_type='application/json',
            )
            self.assertEqual(unauth.status_code, 401)

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value=None):
            no_gh = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'ai_consent': True}),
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
                {'repo': 'octo/app'},
                {'repo': 'octo/app', 'include_ai': True, 'ai_consent': False},
                {'repo': 'octo/app', 'ai_consent': 'true'},
            ):
                resp = self.client.post(
                    '/api/dep-health/',
                    data=json.dumps(payload),
                    content_type='application/json',
                    **self._auth('user-a'),
                )
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(resp.json()['code'], 'CONSENT_REQUIRED')

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_dep_health_report', return_value=True), \
             patch('apps.dep_health.services.get_redis', return_value=None), \
             patch('apps.dep_health.services.cache_get_json', return_value=None), \
             patch('apps.dep_health.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_repo',
                 return_value={'default_branch': 'develop'},
             ) as mock_repo, \
             patch(
                 'apps.github_integration.github_client.get_repo_tree',
                 return_value={'sha': 'tree-sha-1', 'tree': [{'path': 'requirements.txt', 'type': 'blob'}]},
             ), \
             patch(
                 'apps.github_integration.github_client.get_file_content',
                 return_value={'decoded_content': 'urllib3==1.26.4\n'},
             ), \
             patch('apps.dep_health.services.select_manifest_paths', return_value=['requirements.txt']), \
             patch('apps.dep_health.services.analyze_repo_dependencies', return_value=_sample_dep_health_result()), \
             patch('apps.dep_health.services.generate_json') as mock_ai:
            resp = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-a'),
            )

        self.assertEqual(resp.status_code, 200)
        mock_repo.assert_called_once_with('gho_a', 'octo', 'app')
        report = resp.json()['report']
        self.assertEqual(report['branch'], 'develop')
        self.assertEqual(report['headSha'], 'tree-sha-1')
        self.assertEqual(report['aiStatus'], 'skipped')
        self.assertIsNone(report['aiSummary'])
        self.assertEqual(report['aiProvider'], 'none')
        mock_ai.assert_not_called()

    def test_invalid_repo_and_branch_return_400(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True):
            for body in (
                {'repo': '../etc/passwd', 'ai_consent': True},
                {'repo': 'noslash', 'ai_consent': True},
                {'repo': 'octo/app', 'branch': '../secret', 'ai_consent': True},
                {'repo': 'octo/app', 'branch': 'main;rm -rf', 'ai_consent': True},
                {'repo': 'octo/app', 'branch': 'a' * 121, 'ai_consent': True},
                {'repo': 'octo/app', 'branch': ['main'], 'ai_consent': True},
            ):
                resp = self.client.post(
                    '/api/dep-health/',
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
                 patch('apps.core.firestore_client.save_dep_health_report', return_value=True) as mock_save, \
                 patch('apps.dep_health.services.get_redis', return_value=None), \
                 patch('apps.dep_health.services.cache_get_json', return_value=None), \
                 patch('apps.dep_health.services.cache_set_json') as mock_cache_set, \
                 patch(
                     'apps.github_integration.github_client.get_repo_tree',
                     return_value={'sha': 'sha-fallback', 'tree': [{'path': 'requirements.txt', 'type': 'blob'}]},
                 ), \
                 patch(
                     'apps.github_integration.github_client.get_file_content',
                     return_value={'decoded_content': 'urllib3==1.26.4\n'},
                 ), \
                 patch('apps.dep_health.services.select_manifest_paths', return_value=['requirements.txt']), \
                 patch(
                     'apps.dep_health.services.analyze_repo_dependencies',
                     return_value=_sample_dep_health_result(),
                 ), \
                 patch('apps.dep_health.services.generate_json', side_effect=exc):
                resp = self.client.post(
                    '/api/dep-health/',
                    data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'ai_consent': True}),
                    content_type='application/json',
                    **self._auth('user-a'),
                )

            self.assertEqual(resp.status_code, 200)
            report = resp.json()['report']
            self.assertEqual(report['aiStatus'], 'unavailable')
            self.assertIsNone(report['aiSummary'])
            self.assertEqual(report['aiProvider'], 'none')
            self.assertIn('temporarily unavailable', report['aiMessage'])
            self.assertEqual(report['healthScore'], 64)
            self.assertEqual(report['vulnerableCount'], 1)
            mock_save.assert_called_once()
            mock_cache_set.assert_not_called()

    def test_cache_hit_by_uid_repo_branch_head_sha_and_no_raw_secrets_anywhere(self):
        cache_store = {}
        saved_records = []
        ai_prompts_seen = []

        def fake_cache_get(key):
            raw = cache_store.get(key)
            return json.loads(raw) if raw is not None else None

        def fake_cache_set(key, val, ttl):
            cache_store[key] = json.dumps(val)
            return True

        def fake_save(repo_id, data, uid=None):
            saved_records.append((uid, repo_id, json.dumps(data)))
            return True

        def fake_generate_json(prompt, system=None):
            ai_prompts_seen.append((system or '') + '\n' + (prompt or ''))
            return {
                'provider': 'nvidia',
                'data': {
                    'overview': 'One vulnerable dependency needs an upgrade.',
                    'topActions': ['Upgrade urllib3 to 1.26.17+', '2', '3', '4', '5', '6'],
                },
            }

        raw_secret = 'ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999'
        manifest_content = f'--index-url https://user:{raw_secret}@pypi.example.com/simple\nurllib3==1.26.4\n'
        analysis_payload = _sample_dep_health_result(include_raw_leak_attempt=True)

        with self.settings(DEBUG=False, DEP_HEALTH_DAILY_LIMIT=1), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_dep_health_report', side_effect=fake_save), \
             patch('apps.dep_health.services.get_redis', return_value=None), \
             patch('apps.dep_health.services.cache_get_json', side_effect=fake_cache_get), \
             patch('apps.dep_health.services.cache_set_json', side_effect=fake_cache_set), \
             patch(
                 'apps.github_integration.github_client.get_repo_tree',
                 return_value={'sha': 'deadbeef123', 'tree': [{'path': 'requirements.txt', 'type': 'blob'}]},
             ), \
             patch(
                 'apps.github_integration.github_client.get_file_content',
                 return_value={'decoded_content': manifest_content},
             ) as mock_file, \
             patch(
                 'apps.dep_health.services.select_manifest_paths',
                 return_value=(['requirements.txt'], False),
             ), \
             patch(
                 'apps.dep_health.services.analyze_repo_dependencies',
                 return_value=analysis_payload,
             ) as mock_analyze, \
             patch('apps.dep_health.services.generate_json', side_effect=fake_generate_json) as mock_ai, \
             self.assertLogs('apps', level='INFO') as log_cm:
            body = json.dumps({
                'repo': 'octo/app',
                'branch': 'main',
                'ai_consent': True,
                'ai_consent_at': '2026-12-05T00:00:00Z',
                'ai_consent_version': '2026-12-04',
            })
            first = self.client.post('/api/dep-health/', data=body, content_type='application/json',
                                     **self._auth('user-a'))
            second = self.client.post('/api/dep-health/', data=body, content_type='application/json',
                                      **self._auth('user-a'))

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        mock_file.assert_called_once()
        mock_analyze.assert_called_once()
        mock_ai.assert_called_once()

        expected_key = 'ai_cache:dep_health:user-a:octo/app:main:deadbeef123:ai=1'
        self.assertIn(expected_key, cache_store)

        self.assertNotIn(raw_secret, cache_store[expected_key])
        self.assertNotIn(raw_secret, saved_records[0][2])
        self.assertNotIn(raw_secret, first.content.decode('utf-8'))
        self.assertNotIn(raw_secret, '\n'.join(log_cm.output))
        self.assertNotIn(raw_secret, ai_prompts_seen[0])

        report = first.json()['report']
        self.assertEqual(report['aiProvider'], 'nvidia')
        self.assertEqual(len(report['aiSummary']['topActions']), 5)

    def test_cross_user_isolation_and_idor_on_report_and_job(self):
        saved_reports = {
            ('user-a', 'octo_private'): {'healthScore': 90, 'branch': 'main'},
        }
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch(
                 'apps.core.firestore_client.get_dep_health_report',
                 side_effect=lambda rid, uid=None: saved_reports.get((uid, rid)),
             ), \
             patch(
                 'apps.core.firestore_client.get_job_status',
                 side_effect=lambda uid, rid, jid: {'status': 'done'} if uid == 'user-a' else None,
             ):
            r_a = self.client.get('/api/dep-health/report/octo_private/', **self._auth('user-a'))
            r_b = self.client.get('/api/dep-health/report/octo_private/', **self._auth('user-b'))
            j_a = self.client.get('/api/jobs/octo_private/dep_health_abcd1234/', **self._auth('user-a'))
            j_b = self.client.get('/api/jobs/octo_private/dep_health_abcd1234/', **self._auth('user-b'))

        self.assertEqual(r_a.status_code, 200)
        self.assertEqual(r_b.status_code, 404)
        self.assertEqual(j_a.status_code, 200)
        self.assertEqual(j_b.status_code, 404)

    def test_daily_cap_returns_429_with_retry_after_and_uses_redis_pipeline(self):
        fake_redis = MagicMock()
        fake_pipe = MagicMock()
        fake_redis.pipeline.return_value = fake_pipe
        counts = {'n': 0}

        def fake_execute():
            counts['n'] += 1
            return [counts['n'], True]

        fake_pipe.execute.side_effect = fake_execute

        with self.settings(DEBUG=False, DEP_HEALTH_DAILY_LIMIT=2), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_dep_health_report', return_value=True), \
             patch('apps.dep_health.services.get_redis', return_value=fake_redis), \
             patch('apps.dep_health.services.cache_get_json', return_value=None), \
             patch('apps.dep_health.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_repo_tree',
                 side_effect=[
                     {'sha': 'sha-1', 'tree': []},
                     {'sha': 'sha-2', 'tree': []},
                     {'sha': 'sha-3', 'tree': []},
                 ],
             ), \
             patch('apps.dep_health.services.select_manifest_paths', return_value=[]), \
             patch('apps.dep_health.services.analyze_repo_dependencies', return_value=_sample_dep_health_result()):
            r1 = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )
            r2 = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )
            r3 = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 429)
        data = r3.json()
        self.assertEqual(data['code'], 'DEP_HEALTH_DAILY_LIMIT_EXCEEDED')
        self.assertIn('retry_after', data)
        self.assertIn('Retry-After', r3)

        day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        expected_redis_key = f'dep_health:daily:user-cap:{day}'
        fake_pipe.incr.assert_called_with(expected_redis_key)
        fake_pipe.expire.assert_called_with(expected_redis_key, 48 * 3600)

    def test_daily_cap_in_memory_fallback_and_redis_fail_open(self):
        with self.settings(DEBUG=False, DEP_HEALTH_DAILY_LIMIT=1), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_dep_health_report', return_value=True), \
             patch('apps.dep_health.services.get_redis', return_value=None), \
             patch('apps.dep_health.services.cache_get_json', return_value=None), \
             patch('apps.dep_health.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_repo_tree',
                 side_effect=[{'sha': 'm1', 'tree': []}, {'sha': 'm2', 'tree': []}],
             ), \
             patch('apps.dep_health.services.select_manifest_paths', return_value=[]), \
             patch('apps.dep_health.services.analyze_repo_dependencies', return_value=_sample_dep_health_result()):
            ok = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-mem'),
            )
            blocked = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-mem'),
            )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(blocked.status_code, 429)

        broken_redis = MagicMock()
        broken_pipe = MagicMock()
        broken_pipe.execute.side_effect = ConnectionError('Redis down')
        broken_redis.pipeline.return_value = broken_pipe
        with self.settings(DEBUG=False, DEP_HEALTH_DAILY_LIMIT=1), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_dep_health_report', return_value=True), \
             patch('apps.dep_health.services.get_redis', return_value=broken_redis), \
             patch('apps.dep_health.services.cache_get_json', return_value=None), \
             patch('apps.dep_health.services.cache_set_json', return_value=True), \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'sha': 'err1', 'tree': []}), \
             patch('apps.dep_health.services.select_manifest_paths', return_value=[]), \
             patch('apps.dep_health.services.analyze_repo_dependencies', return_value=_sample_dep_health_result()):
            failopen = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-failopen'),
            )
        self.assertEqual(failopen.status_code, 200)

    def test_sse_stream_and_download_my_data_export(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.save_dep_health_report', return_value=True), \
             patch('apps.dep_health.services.get_redis', return_value=None), \
             patch('apps.dep_health.services.cache_get_json', return_value=None), \
             patch('apps.dep_health.services.cache_set_json', return_value=True), \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'sha': 'sse1', 'tree': []}), \
             patch('apps.dep_health.services.select_manifest_paths', return_value=[]), \
             patch('apps.dep_health.services.analyze_repo_dependencies', return_value=_sample_dep_health_result()), \
             patch(
                 'apps.dep_health.services.generate_json',
                 return_value={'provider': 'gemini', 'data': {'overview': 'OK', 'topActions': ['Upgrade']}},
             ):
            resp = self.client.post(
                '/api/dep-health/?stream=true',
                data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'ai_consent': True}),
                content_type='application/json',
                **self._auth('user-sse'),
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp['Content-Type'].startswith('text/event-stream'))
            stream_text = b''.join(resp.streaming_content).decode('utf-8')
        self.assertIn('event: progress', stream_text)
        self.assertIn('event: result', stream_text)
        self.assertIn('"aiProvider": "gemini"', stream_text)

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_user', return_value={'uid': 'user-a'}), \
             patch('apps.core.firestore_client.get_user_repos', return_value=[]), \
             patch('apps.core.firestore_client.get_consent_records', return_value=[]), \
             patch('apps.core.firestore_client.get_user_security_scans', return_value=[]), \
             patch('apps.core.firestore_client.get_user_dep_health_reports', return_value=[{'repoId': 'octo_app'}]), \
             patch('apps.core.firestore_client.get_user_coverage_gap_reports', return_value=[{'prNumber': '1'}]), \
             patch('apps.core.firestore_client.get_user_breaking_change_reports', return_value=[{'prNumber': '2'}]):
            dl = self.client.get('/api/auth/data/download/', **self._auth('user-a'))
        self.assertEqual(dl.status_code, 200)
        body = dl.json()
        self.assertEqual(body['depHealthReports'], [{'repoId': 'octo_app'}])
        self.assertEqual(body['coverageGapReports'], [{'prNumber': '1'}])
        self.assertEqual(body['breakingChangeReports'], [{'prNumber': '2'}])

    def test_end_to_end_real_analyzer_unpacks_tuple_and_masks_secrets(self):
        fake_secret = 'ghp_' + ('A1b2C3d4E5f6' * 3)
        manifest_text = (
            f'--extra-index-url https://ci:{fake_secret}@pypi.internal.local/simple\n'
            'urllib3==1.26.4\n'
        )
        cache_store = {}
        saved_records = []
        ai_prompts = []

        def fake_cache_set(k, v, ttl):
            cache_store[k] = json.dumps(v)
            return True

        def fake_save(repo_id, data, uid=None):
            saved_records.append(json.dumps(data))
            return True

        def fake_ai(prompt, system=None):
            ai_prompts.append((system or '') + '\n' + (prompt or ''))
            return {
                'provider': 'groq',
                'data': {'overview': 'Upgrade urllib3.', 'topActions': ['Bump urllib3']},
            }

        fake_registry = {
            'status': 'ok',
            'latestVersion': '2.2.3',
            'latestReleaseDate': '2026-10-01T00:00:00Z',
            'deprecated': False,
            'license': 'MIT',
        }
        fake_osv = (
            [{'ecosystem': 'PyPI', 'package': 'urllib3', 'version': '1.26.4',
              'id': 'CVE-2023-43804', 'severity': 'high', 'summary': 'Leak', 'fixedVersion': '1.26.17',
              'aliases': []}],
            'ok',
            None,
        )

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_dep_health_report', side_effect=fake_save), \
             patch('apps.dep_health.services.get_redis', return_value=None), \
             patch('apps.dep_health.services.cache_get_json', return_value=None), \
             patch('apps.dep_health.services.cache_set_json', side_effect=fake_cache_set), \
             patch('apps.dep_health.analyzer.get_redis', return_value=None), \
             patch('apps.dep_health.analyzer._fetch_registry_metadata', return_value=fake_registry), \
             patch('apps.dep_health.analyzer.query_osv_batch', return_value=fake_osv), \
             patch(
                 'apps.github_integration.github_client.get_repo_tree',
                 return_value={
                     'sha': 'sha-real-dep',
                     'tree': [
                         {'path': 'requirements.txt', 'type': 'blob'},
                         {'path': 'node_modules/ignored/package.json', 'type': 'blob'},
                     ],
                 },
             ), \
             patch(
                 'apps.github_integration.github_client.get_file_content',
                 return_value={'decoded_content': manifest_text},
             ), \
             patch('apps.dep_health.services.generate_json', side_effect=fake_ai):
            resp = self.client.post(
                '/api/dep-health/',
                data=json.dumps({'repo': 'octo/app', 'branch': 'main', 'ai_consent': True}),
                content_type='application/json',
                **self._auth('user-real'),
            )

        self.assertEqual(resp.status_code, 200)
        report = resp.json()['report']
        self.assertEqual(report['manifestsAnalyzed'], 1)
        self.assertFalse(report['manifestsCapped'])
        self.assertEqual(report['counts']['vulnerableCount'], 1)
        self.assertEqual(report['aiProvider'], 'groq')
        self.assertNotIn(fake_secret, resp.content.decode('utf-8'))
        self.assertNotIn(fake_secret, saved_records[0])
        self.assertNotIn(fake_secret, ai_prompts[0])
        cache_key = 'ai_cache:dep_health:user-real:octo/app:main:sha-real-dep:ai=1'
        self.assertNotIn(fake_secret, cache_store[cache_key])
