# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Unit and API tests for apps.coverage_gap views, services, caching, throttling, and isolation."""
from datetime import datetime, timezone
import json
from unittest.mock import MagicMock, patch
from django.test import Client, TestCase
from apps.ai.ai_client import AIRateLimitError, AIServiceUnavailableError
from apps.core.throttling import AIGenerationDailyThrottle, AIGenerationHourlyThrottle, IPBurstRateThrottle
from apps.coverage_gap import services


def _sample_coverage_gap_result(*, include_raw_leak_attempt=False):
    uncovered = []
    for idx in range(1, 7):
        entry = {
            'file': f'src/module_{idx}.py',
            'function': f'process_item_{idx}',
            'line': 10 + idx,
            'risk': 'high' if idx <= 2 else 'medium',
            'reason': 'No matching test case calls this function',
            'redactedSnippet': f'def process_item_{idx}(x):\n    return x * {idx}',
        }
        if include_raw_leak_attempt and idx == 1:
            entry['rawSecret'] = 'ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999'
            entry['redactedSnippet'] = (
                'TOKEN = "ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999"\n'
                'def process_item_1(x): return x'
            )
        uncovered.append(entry)

    return {
        'coveragePercent': 40,
        'changedFunctionsCount': 10,
        'coveredCount': 4,
        'uncoveredCount': 6,
        'verdict': 'warn',
        'uncoveredFunctions': uncovered,
    }


class CoverageGapApiTests(TestCase):
    """Tests for /api/coverage-gaps/ endpoints, caching, AI fallback, quota, and isolation."""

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
                '/api/coverage-gaps/',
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
                '/api/coverage-gaps/',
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
                    '/api/coverage-gaps/',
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
             patch('apps.core.firestore_client.save_coverage_gap_report', return_value=True), \
             patch('apps.coverage_gap.services.get_redis', return_value=None), \
             patch('apps.coverage_gap.services.cache_get_json', return_value=None), \
             patch('apps.coverage_gap.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={
                     'title': 'Add handler',
                     'html_url': 'https://github.com/octo/app/pull/1',
                     'head': {'sha': 'sha-no-ai'},
                     'base': {'sha': 'base-sha-1'},
                 },
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a.py b/a.py'), \
             patch(
                 'apps.github_integration.github_client.get_repo_tree',
                 side_effect=RuntimeError('Tree temporarily unavailable'),
             ), \
             patch(
                 'apps.coverage_gap.services.analyze_pr_coverage_gaps',
                 return_value=_sample_coverage_gap_result(),
             ), \
             patch('apps.coverage_gap.services.generate_json') as mock_ai:
            resp = self.client.post(
                '/api/coverage-gaps/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 1, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-a'),
            )

        self.assertEqual(resp.status_code, 200)
        report = resp.json()['report']
        self.assertEqual(report['aiStatus'], 'skipped')
        self.assertIsNone(report['aiSummary'])
        self.assertEqual(report['aiProvider'], 'none')
        self.assertEqual(report['uncoveredCount'], 6)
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
                    '/api/coverage-gaps/',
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
                 patch('apps.core.firestore_client.save_coverage_gap_report', return_value=True) as mock_save, \
                 patch('apps.coverage_gap.services.get_redis', return_value=None), \
                 patch('apps.coverage_gap.services.cache_get_json', return_value=None), \
                 patch('apps.coverage_gap.services.cache_set_json') as mock_cache_set, \
                 patch(
                     'apps.github_integration.github_client.get_pull_request',
                     return_value={'title': 'Fix auth', 'html_url': 'https://github.com/octo/app/pull/9',
                                   'head': {'sha': 'sha-fallback'}},
                 ), \
                 patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/x b/x'), \
                 patch('apps.github_integration.github_client.get_repo_tree', return_value={'tree': []}), \
                 patch(
                     'apps.coverage_gap.services.analyze_pr_coverage_gaps',
                     return_value=_sample_coverage_gap_result(),
                 ), \
                 patch('apps.coverage_gap.services.generate_json', side_effect=exc):
                resp = self.client.post(
                    '/api/coverage-gaps/',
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
            self.assertEqual(report['uncoveredCount'], 6)
            mock_save.assert_called_once()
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
                    'overview': 'Six changed functions lack unit tests.',
                    'suggestedTests': [
                        {'file': 'tests/test_module_1.py', 'function': 'process_item_1', 'outline': 'Test happy path'}
                    ],
                },
            }

        raw_secret = 'ghp_REAL_RAW_SECRET_DO_NOT_LEAK_9999'
        gap_payload = _sample_coverage_gap_result(include_raw_leak_attempt=True)

        with self.settings(DEBUG=False, COVERAGE_GAP_DAILY_LIMIT=1), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_coverage_gap_report', side_effect=fake_save), \
             patch('apps.coverage_gap.services.get_redis', return_value=None), \
             patch('apps.coverage_gap.services.cache_get_json', side_effect=fake_cache_get), \
             patch('apps.coverage_gap.services.cache_set_json', side_effect=fake_cache_set), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={'title': 'Add logic', 'html_url': 'https://github.com/octo/app/pull/5',
                               'head': {'sha': 'deadbeef123'}},
             ), \
             patch(
                 'apps.github_integration.github_client.get_pr_diff',
                 return_value=f'+TOKEN = "{raw_secret}"',
             ) as mock_diff, \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'tree': []}), \
             patch('apps.coverage_gap.services.analyze_pr_coverage_gaps', return_value=gap_payload) as mock_analyze, \
             patch('apps.coverage_gap.services.generate_json', side_effect=fake_generate_json) as mock_ai, \
             self.assertLogs('apps', level='INFO') as log_cm:
            body = json.dumps({'repo': 'octo/app', 'pr_number': 5, 'ai_consent': True})
            first = self.client.post('/api/coverage-gaps/', data=body, content_type='application/json',
                                     **self._auth('user-a'))
            second = self.client.post('/api/coverage-gaps/', data=body, content_type='application/json',
                                      **self._auth('user-a'))

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        mock_diff.assert_called_once()
        mock_analyze.assert_called_once()
        mock_ai.assert_called_once()

        expected_key = 'ai_cache:coverage_gap:user-a:octo/app:5:deadbeef123:ai=1'
        self.assertIn(expected_key, cache_store)

        self.assertNotIn(raw_secret, cache_store[expected_key])
        self.assertNotIn(raw_secret, saved_records[0][3])
        self.assertNotIn(raw_secret, first.content.decode('utf-8'))
        self.assertNotIn(raw_secret, '\n'.join(log_cm.output))
        self.assertNotIn(raw_secret, ai_prompts_seen[0])
        # Only top 5 uncovered functions sent to AI
        self.assertIn('process_item_5', ai_prompts_seen[0])
        self.assertNotIn('process_item_6', ai_prompts_seen[0])

    def test_cross_user_isolation_and_idor_on_report_and_job(self):
        saved_reports = {('user-a', 'octo_private', 12): {'coveragePercent': 80}}

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch(
                 'apps.core.firestore_client.get_coverage_gap_report',
                 side_effect=lambda rid, pr, uid=None: saved_reports.get((uid, rid, pr)),
             ), \
             patch(
                 'apps.core.firestore_client.get_job_status',
                 side_effect=lambda uid, rid, jid: {'status': 'done'} if uid == 'user-a' else None,
             ):
            r_a = self.client.get('/api/coverage-gaps/report/octo_private/12/', **self._auth('user-a'))
            r_b = self.client.get('/api/coverage-gaps/report/octo_private/12/', **self._auth('user-b'))
            j_a = self.client.get('/api/jobs/octo_private/coverage_gap_12_abcd1234/', **self._auth('user-a'))
            j_b = self.client.get('/api/jobs/octo_private/coverage_gap_12_abcd1234/', **self._auth('user-b'))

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

        with self.settings(DEBUG=False, COVERAGE_GAP_DAILY_LIMIT=2), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_coverage_gap_report', return_value=True), \
             patch('apps.coverage_gap.services.get_redis', return_value=fake_redis), \
             patch('apps.coverage_gap.services.cache_get_json', return_value=None), \
             patch('apps.coverage_gap.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 side_effect=[
                     {'title': 'PR 1', 'head': {'sha': 'sha-1'}},
                     {'title': 'PR 2', 'head': {'sha': 'sha-2'}},
                     {'title': 'PR 3', 'head': {'sha': 'sha-3'}},
                 ],
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a b/a'), \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'tree': []}), \
             patch('apps.coverage_gap.services.analyze_pr_coverage_gaps', return_value=_sample_coverage_gap_result()):
            r1 = self.client.post(
                '/api/coverage-gaps/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 1, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )
            r2 = self.client.post(
                '/api/coverage-gaps/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 2, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )
            r3 = self.client.post(
                '/api/coverage-gaps/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 3, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-cap'),
            )

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 429)
        data = r3.json()
        self.assertEqual(data['code'], 'COVERAGE_GAP_DAILY_LIMIT_EXCEEDED')
        self.assertIn('retry_after', data)
        self.assertIn('Retry-After', r3)

        day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        expected_redis_key = f'coverage_gap:daily:user-cap:{day}'
        fake_pipe.incr.assert_called_with(expected_redis_key)
        fake_pipe.expire.assert_called_with(expected_redis_key, 48 * 3600)

    def test_daily_cap_in_memory_fallback_and_redis_fail_open(self):
        with self.settings(DEBUG=False, COVERAGE_GAP_DAILY_LIMIT=1), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_coverage_gap_report', return_value=True), \
             patch('apps.coverage_gap.services.get_redis', return_value=None), \
             patch('apps.coverage_gap.services.cache_get_json', return_value=None), \
             patch('apps.coverage_gap.services.cache_set_json', return_value=True), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 side_effect=[{'title': 'PR 1', 'head': {'sha': 'm1'}}, {'title': 'PR 2', 'head': {'sha': 'm2'}}],
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a b/a'), \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'tree': []}), \
             patch('apps.coverage_gap.services.analyze_pr_coverage_gaps', return_value=_sample_coverage_gap_result()):
            ok = self.client.post(
                '/api/coverage-gaps/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 1, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-mem'),
            )
            blocked = self.client.post(
                '/api/coverage-gaps/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 2, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-mem'),
            )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(blocked.status_code, 429)

        broken_redis = MagicMock()
        broken_pipe = MagicMock()
        broken_pipe.execute.side_effect = ConnectionError('Redis down')
        broken_redis.pipeline.return_value = broken_pipe
        with self.settings(DEBUG=False, COVERAGE_GAP_DAILY_LIMIT=1), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_coverage_gap_report', return_value=True), \
             patch('apps.coverage_gap.services.get_redis', return_value=broken_redis), \
             patch('apps.coverage_gap.services.cache_get_json', return_value=None), \
             patch('apps.coverage_gap.services.cache_set_json', return_value=True), \
             patch('apps.github_integration.github_client.get_pull_request',
                   return_value={'title': 'PR 1', 'head': {'sha': 'err1'}}), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a b/a'), \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'tree': []}), \
             patch('apps.coverage_gap.services.analyze_pr_coverage_gaps', return_value=_sample_coverage_gap_result()):
            failopen = self.client.post(
                '/api/coverage-gaps/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 1, 'include_ai': False}),
                content_type='application/json',
                **self._auth('user-failopen'),
            )
        self.assertEqual(failopen.status_code, 200)

    def test_sse_stream_emits_progress_and_result(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.save_coverage_gap_report', return_value=True), \
             patch('apps.coverage_gap.services.get_redis', return_value=None), \
             patch('apps.coverage_gap.services.cache_get_json', return_value=None), \
             patch('apps.coverage_gap.services.cache_set_json', return_value=True), \
             patch('apps.github_integration.github_client.get_pull_request',
                   return_value={'title': 'SSE PR', 'head': {'sha': 'sha-sse'}}), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value='diff --git a/a b/a'), \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'tree': []}), \
             patch('apps.coverage_gap.services.analyze_pr_coverage_gaps', return_value=_sample_coverage_gap_result()), \
             patch(
                 'apps.coverage_gap.services.generate_json',
                 return_value={'provider': 'groq', 'data': {'overview': 'OK', 'suggestedTests': []}},
             ):
            resp = self.client.post(
                '/api/coverage-gaps/?stream=true',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 3, 'ai_consent': True}),
                content_type='application/json',
                **self._auth('user-sse'),
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp['Content-Type'].startswith('text/event-stream'))
            stream_text = b''.join(resp.streaming_content).decode('utf-8')
        self.assertIn('event: progress', stream_text)
        self.assertIn('event: result', stream_text)
        self.assertIn('"aiProvider": "groq"', stream_text)

    def test_end_to_end_real_analyzer_masks_secrets_before_ai_cache_and_firestore(self):
        fake_secret = 'ghp_' + ('A1b2C3d4E5f6' * 3)
        diff_text = (
            'diff --git a/app/auth.py b/app/auth.py\n'
            '--- a/app/auth.py\n'
            '+++ b/app/auth.py\n'
            '@@ -0,0 +1,4 @@\n'
            '+def verify_token(token):\n'
            f'+    fallback = "{fake_secret}"\n'
            '+    if not token:\n'
            '+        return False\n'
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
            return {
                'provider': 'groq',
                'data': {
                    'overview': 'verify_token lacks unit tests.',
                    'suggestedTests': [
                        {'file': 'tests/test_auth.py', 'function': 'verify_token', 'outline': 'Test empty'},
                    ],
                },
            }

        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_a'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_coverage_gap_report', side_effect=fake_save), \
             patch('apps.coverage_gap.services.get_redis', return_value=None), \
             patch('apps.coverage_gap.services.cache_get_json', return_value=None), \
             patch('apps.coverage_gap.services.cache_set_json', side_effect=fake_cache_set), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={'title': 'Real coverage test', 'head': {'sha': 'sha-real-cov'}},
             ), \
             patch('apps.github_integration.github_client.get_pr_diff', return_value=diff_text), \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'tree': []}), \
             patch('apps.coverage_gap.services.generate_json', side_effect=fake_ai):
            resp = self.client.post(
                '/api/coverage-gaps/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 42, 'ai_consent': True}),
                content_type='application/json',
                **self._auth('user-real'),
            )

        self.assertEqual(resp.status_code, 200)
        report = resp.json()['report']
        self.assertGreaterEqual(report['uncoveredCount'], 1)
        self.assertEqual(report['aiProvider'], 'groq')
        self.assertNotIn(fake_secret, resp.content.decode('utf-8'))
        self.assertNotIn(fake_secret, saved_records[0])
        self.assertNotIn(fake_secret, ai_prompts[0])
        cache_key = 'ai_cache:coverage_gap:user-real:octo/app:42:sha-real-cov:ai=1'
        self.assertNotIn(fake_secret, cache_store[cache_key])
