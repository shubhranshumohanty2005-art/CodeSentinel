# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for hardened SSE streaming, middleware bypass, JSON safety, and job-store recovery across all 4 scanners."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import time
from unittest.mock import patch

from django.test import Client, TestCase

from apps.core.scan_utils import get_job_record, reset_local_job_records
from apps.core.streaming import make_json_safe, sse_job_response
from apps.core.throttling import AIGenerationDailyThrottle, AIGenerationHourlyThrottle, IPBurstRateThrottle


@dataclass
class _DummyFinding:
    tags: set
    created_at: datetime


def _parse_sse_stream(resp):
    raw = b''.join(resp.streaming_content).decode('utf-8')
    frames = []
    comments = []
    for block in raw.split('\n\n'):
        stripped = block.strip()
        if not stripped:
            continue
        if stripped.startswith(':'):
            comments.append(stripped)
            continue
        ev_type = 'message'
        data_lines = []
        for line in stripped.split('\n'):
            if line.startswith('event:'):
                ev_type = line[6:].strip()
            elif line.startswith('data:'):
                data_lines.append(line[5:].strip())
        if data_lines:
            frames.append((ev_type, json.loads('\n'.join(data_lines))))
    return frames, comments


class StreamingAndJobRecoveryTests(TestCase):
    """Cross-scanner tests for SSE reliability, JSON serialization, heartbeats, headers, and polling recovery."""

    def setUp(self):
        self.client = Client()
        reset_local_job_records()
        AIGenerationHourlyThrottle._fallback_history.clear()
        AIGenerationDailyThrottle._fallback_history.clear()
        IPBurstRateThrottle._fallback_history.clear()

    def _auth(self, uid='user-sse'):
        return {'HTTP_AUTHORIZATION': f'Bearer tok-{uid}'}

    def _fake_verify(self, token, check_revoked=False):
        return {'uid': token.replace('tok-', '')}

    def test_make_json_safe_handles_sets_tuples_datetimes_and_dataclasses(self):
        dt = datetime(2026, 12, 5, 7, 0, tzinfo=timezone.utc)
        obj = {
            'tags': {'b', 'a'},
            'coords': ('file.py', 42),
            'when': dt,
            'dc': _DummyFinding(tags={'c', 'd'}, created_at=dt),
        }
        safe = make_json_safe(obj)
        encoded = json.dumps(safe)
        decoded = json.loads(encoded)
        self.assertEqual(decoded['tags'], ['a', 'b'])
        self.assertEqual(decoded['coords'], ['file.py', 42])
        self.assertEqual(decoded['when'], dt.isoformat())
        self.assertEqual(decoded['dc']['tags'], ['c', 'd'])

    def test_sse_job_response_headers_heartbeat_and_guaranteed_terminal_error(self):
        def slow_empty_worker(emit):
            emit('progress', {'job_id': 'j1', 'status': 'working', 'percent': 10, 'message': 'Working...'})
            time.sleep(0.08)
            # Exits silently without calling emit('result', ...) or emit('error', ...)

        resp = sse_job_response(slow_empty_worker, heartbeat_seconds=0.02)
        self.assertEqual(resp['Content-Type'], 'text/event-stream')
        self.assertEqual(resp['Cache-Control'], 'no-cache, no-transform')
        self.assertEqual(resp['X-Accel-Buffering'], 'no')
        self.assertEqual(resp['Connection'], 'keep-alive')

        frames, comments = _parse_sse_stream(resp)
        self.assertTrue(any(c == ': keep-alive' for c in comments))
        self.assertEqual(frames[-1][0], 'error')
        self.assertEqual(frames[-1][1]['code'], 'STREAM_ABORTED')

        def crashing_worker(emit):
            raise RuntimeError('boom with token=ghp_1234567890abcdefghij1234567890')

        crash_resp = sse_job_response(crashing_worker, heartbeat_seconds=0.5)
        crash_frames, _ = _parse_sse_stream(crash_resp)
        self.assertEqual(len(crash_frames), 1)
        self.assertEqual(crash_frames[0][0], 'error')
        self.assertNotIn('ghp_1234567890', json.dumps(crash_frames))

    def test_middleware_bypasses_gzip_and_conditional_get_on_sse(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_tok'), \
             patch('apps.dep_health.services.analyze_repo', return_value={'healthScore': 95, 'packages': []}):
            resp = self.client.post(
                '/api/dep-health/?stream=true',
                data=json.dumps({'repo': 'octo/app', 'include_ai': False}),
                content_type='application/json',
                HTTP_ACCEPT='text/event-stream, application/json',
                HTTP_ACCEPT_ENCODING='gzip, deflate',
                **self._auth('user-mw'),
            )

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.streaming)
        self.assertEqual(resp['Content-Type'], 'text/event-stream')
        self.assertEqual(resp['Cache-Control'], 'no-cache, no-transform')
        self.assertEqual(resp['X-Accel-Buffering'], 'no')
        self.assertFalse(resp.has_header('Content-Encoding'))
        self.assertFalse(resp.has_header('ETag'))

    def test_all_four_scanners_sse_error_recovery_and_non_serializable_result(self):
        endpoints = [
            (
                '/api/dep-health/?stream=true',
                {'repo': 'octo/app', 'include_ai': False},
                'apps.dep_health.services.analyze_repo',
            ),
            (
                '/api/security-scan/?stream=true',
                {'repo': 'octo/app', 'pr_number': 5, 'include_ai': False},
                'apps.security_scan.services.scan_pr',
            ),
            (
                '/api/coverage-gaps/?stream=true',
                {'repo': 'octo/app', 'pr_number': 5, 'include_ai': False},
                'apps.coverage_gap.services.analyze_pr',
            ),
            (
                '/api/breaking-changes/?stream=true',
                {'repo': 'octo/app', 'pr_number': 5, 'include_ai': False},
                'apps.breaking_change.services.analyze_pr',
            ),
        ]

        for url, body, runner_target in endpoints:
            # 1. Success writes job store before result and normalizes set/tuple/datetime cleanly
            payload_with_weird_types = {
                'score': 88,
                'tags': {'one', 'two'},
                'coords': ('a.py', 10),
                'generatedAt': datetime(2026, 12, 5, tzinfo=timezone.utc),
            }
            with self.settings(DEBUG=False), \
                 patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
                 patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
                 patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
                 patch('apps.core.firestore_client.get_github_token', return_value='gho_tok'), \
                 patch(runner_target, return_value=payload_with_weird_types):
                resp = self.client.post(
                    url,
                    data=json.dumps(body),
                    content_type='application/json',
                    HTTP_ACCEPT='text/event-stream, application/json',
                    **self._auth('user-owner'),
                )
                self.assertEqual(resp.status_code, 200, url)
                frames, _ = _parse_sse_stream(resp)
            self.assertEqual(frames[-1][0], 'result', url)
            job_id = frames[-1][1]['job_id']
            result_report = frames[-1][1]['report']
            self.assertEqual(result_report['tags'], ['one', 'two'])

            # Polling GET /api/jobs/octo_app/<job_id>/ recovers stored result for owner, 404 for other uid
            with self.settings(DEBUG=False), \
                 patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify):
                poll_owner = self.client.get(f'/api/jobs/octo_app/{job_id}/', **self._auth('user-owner'))
                poll_other = self.client.get(f'/api/jobs/octo_app/{job_id}/', **self._auth('user-intruder'))
            self.assertEqual(poll_owner.status_code, 200)
            self.assertEqual(poll_owner.json()['job']['status'], 'done')
            self.assertEqual(poll_owner.json()['job']['report']['score'], 88)
            self.assertEqual(poll_other.status_code, 404)

            # 2. Mid-scan exception emits terminal error event and persists error in job store
            with self.settings(DEBUG=False), \
                 patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
                 patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
                 patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
                 patch('apps.core.firestore_client.get_github_token', return_value='gho_tok'), \
                 patch(runner_target, side_effect=RuntimeError('Simulated mid-scan crash')):
                err_resp = self.client.post(
                    url,
                    data=json.dumps(body),
                    content_type='application/json',
                    HTTP_ACCEPT='text/event-stream, application/json',
                    **self._auth('user-owner'),
                )
                err_frames, _ = _parse_sse_stream(err_resp)
            self.assertEqual(err_frames[-1][0], 'error', url)
            err_job_id = err_frames[-1][1]['job_id']
            stored = get_job_record('user-owner', 'octo_app', err_job_id)
            self.assertIsNotNone(stored)
            self.assertEqual(stored['status'], 'error')
            self.assertEqual(stored['code'], 'INTERNAL_ERROR')
            self.assertEqual(stored['error'], 'An internal server error occurred.')
            self.assertNotIn('Simulated mid-scan crash', stored['error'])

    def test_all_four_scanners_sse_emit_result_when_ai_fails_and_redact_secrets(self):
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
             patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
             patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_tok'), \
             patch('apps.core.firestore_client.update_job_status'), \
             patch('apps.core.firestore_client.clear_job_status'), \
             patch('apps.core.firestore_client.save_dep_health_report', return_value=True), \
             patch('apps.core.firestore_client.save_security_scan', return_value=True), \
             patch('apps.core.firestore_client.save_coverage_gap_report', return_value=True), \
             patch('apps.core.firestore_client.save_breaking_change_report', return_value=True), \
             patch('apps.github_integration.github_client.get_repo', return_value={'default_branch': 'main'}), \
             patch('apps.github_integration.github_client.get_repo_tree', return_value={'sha': 's1', 'tree': []}), \
             patch(
                 'apps.github_integration.github_client.get_pull_request',
                 return_value={'title': 'Test PR', 'html_url': 'https://github.com/octo/app/pull/5',
                               'head': {'sha': 's1'}, 'base': {'sha': 'b1'}},
             ), \
             patch(
                 'apps.github_integration.github_client.get_pr_diff',
                 return_value='diff --git a/a.py b/a.py\n+x=1\n',
             ), \
             patch('apps.dep_health.services.generate_json', side_effect=RuntimeError('AI quota exhausted')), \
             patch('apps.security_scan.services.generate_json', side_effect=RuntimeError('AI quota exhausted')), \
             patch('apps.coverage_gap.services.generate_json', side_effect=RuntimeError('AI quota exhausted')), \
             patch('apps.breaking_change.services.generate_json', side_effect=RuntimeError('AI quota exhausted')):
            for url, body in (
                ('/api/dep-health/?stream=true', {'repo': 'octo/app', 'include_ai': True, 'ai_consent': True}),
                (
                    '/api/security-scan/?stream=true',
                    {'repo': 'octo/app', 'pr_number': 5, 'include_ai': True, 'ai_consent': True},
                ),
                (
                    '/api/coverage-gaps/?stream=true',
                    {'repo': 'octo/app', 'pr_number': 5, 'include_ai': True, 'ai_consent': True},
                ),
                (
                    '/api/breaking-changes/?stream=true',
                    {'repo': 'octo/app', 'pr_number': 5, 'include_ai': True, 'ai_consent': True},
                ),
            ):
                resp = self.client.post(
                    url,
                    data=json.dumps(body),
                    content_type='application/json',
                    HTTP_ACCEPT='text/event-stream, application/json',
                    **self._auth('user-ai-fail'),
                )
                self.assertEqual(resp.status_code, 200, url)
                frames, _ = _parse_sse_stream(resp)
                self.assertEqual(frames[-1][0], 'result', url)
                report = frames[-1][1]['report']
                self.assertEqual(report['aiStatus'], 'unavailable', url)
                self.assertIn('unavailable', (report.get('aiMessage') or '').lower(), url)

    def test_github_http_errors_emit_structured_sse_error_and_store_job_error(self):
        from apps.github_integration.github_client import (
            GitHubAPIError,
            GitHubPermissionError,
            GitHubRateLimitError,
            GitHubTokenExpiredError,
        )

        scanners = (
            ('/api/security-scan/?stream=true', {'repo': 'octo/app', 'pr_number': 5, 'include_ai': False}),
            ('/api/coverage-gaps/?stream=true', {'repo': 'octo/app', 'pr_number': 5, 'include_ai': False}),
            ('/api/breaking-changes/?stream=true', {'repo': 'octo/app', 'pr_number': 5, 'include_ai': False}),
        )
        errors = (
            (GitHubTokenExpiredError(), 401, 'GITHUB_TOKEN_EXPIRED'),
            (GitHubRateLimitError(retry_after=90, reset_at=1800000000), 429, 'GITHUB_RATE_LIMIT'),
            (
                GitHubPermissionError('Repository or resource not found', status_code=404),
                404,
                'GITHUB_PERMISSION_ERROR',
            ),
            (
                GitHubAPIError(
                    'Pull request diff is too large on GitHub.',
                    status_code=422,
                    code='GITHUB_UNPROCESSABLE',
                ),
                422,
                'GITHUB_UNPROCESSABLE',
            ),
        )
        for url, body in scanners:
            for exc, expected_status, expected_code in errors:
                with self.settings(DEBUG=False), \
                     patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
                     patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
                     patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
                     patch('apps.core.firestore_client.get_github_token', return_value='gho_tok'), \
                     patch('apps.github_integration.github_client.get_pull_request', side_effect=exc):
                    resp = self.client.post(
                        url,
                        data=json.dumps(body),
                        content_type='application/json',
                        HTTP_ACCEPT='text/event-stream, application/json',
                        **self._auth('user-gh-err'),
                    )
                    self.assertEqual(resp.status_code, 200, f'{url} / {expected_code}')
                    frames, _ = _parse_sse_stream(resp)
                self.assertEqual(frames[-1][0], 'error', f'{url} / {expected_code}')
                err_payload = frames[-1][1]
                self.assertEqual(err_payload['status_code'], expected_status, url)
                self.assertEqual(err_payload['code'], expected_code, url)
                stored = get_job_record('user-gh-err', 'octo_app', err_payload['job_id'])
                self.assertIsNotNone(stored)
                self.assertEqual(stored['status'], 'error')

    def test_empty_closed_noncode_garbage_ai_and_redis_fail_open_across_scanners(self):
        broken_redis = type(
            'BrokenRedis',
            (),
            {'pipeline': lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('Redis down'))},
        )()
        diff_cases = (
            ('empty', ''),
            ('noncode_only', 'diff --git a/README.md b/README.md\n+++ b/README.md\n@@ -1 +1 @@\n+hello\n'),
        )
        endpoints = (
            (
                '/api/security-scan/?stream=true',
                'apps.security_scan.services.generate_json',
                'apps.security_scan.views.enforce_rate_limit',
            ),
            (
                '/api/coverage-gaps/?stream=true',
                'apps.coverage_gap.services.generate_json',
                'apps.coverage_gap.views.enforce_rate_limit',
            ),
            (
                '/api/breaking-changes/?stream=true',
                'apps.breaking_change.services.generate_json',
                'apps.breaking_change.views.enforce_rate_limit',
            ),
        )
        from apps.core.rate_limit import RateLimitResult
        _allowed_rl = RateLimitResult(
            allowed=True, limit=8, remaining=7, reset=2000000000, retry_after=0, tier='EXPENSIVE', backend='test'
        )
        for case_name, diff_text in diff_cases:
            for url, ai_target, rl_target in endpoints:
                with self.settings(DEBUG=False), \
                     patch(rl_target, return_value=_allowed_rl), \
                     patch('apps.core.firebase_auth.verify_firebase_token', side_effect=self._fake_verify), \
                     patch('apps.core.throttling.AIGenerationHourlyThrottle.allow_request', return_value=True), \
                     patch('apps.core.throttling.AIGenerationDailyThrottle.allow_request', return_value=True), \
                     patch('apps.core.firestore_client.get_github_token', return_value='gho_tok'), \
                     patch('apps.core.firestore_client.update_job_status'), \
                     patch('apps.core.firestore_client.clear_job_status'), \
                     patch('apps.core.firestore_client.save_security_scan', return_value=True), \
                     patch('apps.core.firestore_client.save_coverage_gap_report', return_value=True), \
                     patch('apps.core.firestore_client.save_breaking_change_report', return_value=True), \
                     patch('apps.core.redis_client.get_redis', return_value=broken_redis), \
                     patch(
                         'apps.github_integration.github_client.get_pull_request',
                         return_value={
                             'title': f'Closed PR ({case_name})',
                             'state': 'closed',
                             'merged': True,
                             'html_url': 'https://github.com/octo/app/pull/5',
                             'head': {'sha': f's-{case_name}'},
                             'base': {'sha': 'b1'},
                         },
                     ), \
                     patch('apps.github_integration.github_client.get_pr_diff', return_value=diff_text), \
                     patch('apps.github_integration.github_client.get_repo_tree', return_value={'tree': []}), \
                     patch(ai_target, return_value=None):
                    resp = self.client.post(
                        url,
                        data=json.dumps({'repo': 'octo/app', 'pr_number': 5, 'include_ai': True, 'ai_consent': True}),
                        content_type='application/json',
                        HTTP_ACCEPT='text/event-stream, application/json',
                        **self._auth('user-edge'),
                    )
                    self.assertEqual(resp.status_code, 200, f'{url} / {case_name}')
                    frames, _ = _parse_sse_stream(resp)
                self.assertEqual(frames[-1][0], 'result', f'{url} / {case_name}')
                report = frames[-1][1]['report']
                self.assertIn('aiStatus', report, url)

    def test_sse_max_duration_emits_timeout_error_and_releases_slot(self):
        import threading
        from apps.core.streaming import reset_local_stream_counts, sse_job_response

        reset_local_stream_counts()
        release = threading.Event()

        def hanging_worker(emit):
            release.wait(timeout=2.0)
            emit('result', {'ok': True})

        with patch('apps.core.redis_client.get_redis', return_value=None):
            resp = sse_job_response(
                hanging_worker,
                heartbeat_seconds=0.05,
                uid='stream-timeout-user',
                max_duration_seconds=0.1,
                max_concurrent_per_user=1,
            )
            self.assertEqual(resp.status_code, 200)
            frames, _ = _parse_sse_stream(resp)
        release.set()

        self.assertEqual(frames[-1][0], 'error')
        self.assertEqual(frames[-1][1]['code'], 'STREAM_TIMEOUT')
        self.assertEqual(frames[-1][1]['status_code'], 504)

    def test_sse_per_user_concurrent_stream_cap_enforced_via_redis(self):
        import threading
        from apps.core.streaming import reset_local_stream_counts, sse_job_response

        reset_local_stream_counts()
        counts = {}
        lock = threading.Lock()

        class _CounterRedis:
            def incr(self, k):
                with lock:
                    counts[k] = counts.get(k, 0) + 1
                    return counts[k]

            def decr(self, k):
                with lock:
                    counts[k] = counts.get(k, 0) - 1
                    return counts[k]

            def expire(self, k, ttl):
                return True

            def delete(self, k):
                with lock:
                    counts.pop(k, None)

        fake_r = _CounterRedis()
        gate = threading.Event()

        def held_worker(emit):
            gate.wait(timeout=2.0)
            emit('result', {'ok': True})

        with patch('apps.core.redis_client.get_redis', return_value=fake_r):
            r1 = sse_job_response(held_worker, heartbeat_seconds=0.1, uid='user-sse-cap', max_concurrent_per_user=2)
            r2 = sse_job_response(held_worker, heartbeat_seconds=0.1, uid='user-sse-cap', max_concurrent_per_user=2)
            r3 = sse_job_response(held_worker, heartbeat_seconds=0.1, uid='user-sse-cap', max_concurrent_per_user=2)
            r_other = sse_job_response(held_worker, heartbeat_seconds=0.1, uid='user-other', max_concurrent_per_user=2)

            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r3.status_code, 429)
            self.assertEqual(json.loads(r3.content)['code'], 'CONCURRENT_STREAM_LIMIT')
            self.assertIn('Retry-After', r3)
            self.assertEqual(r_other.status_code, 200)

            gate.set()
            _parse_sse_stream(r1)
            _parse_sse_stream(r2)
            _parse_sse_stream(r_other)

            # Slot released after completion -> user can stream again
            r4 = sse_job_response(
                lambda emit: emit('result', {'ok': True}),
                heartbeat_seconds=0.1,
                uid='user-sse-cap',
                max_concurrent_per_user=2,
            )
            self.assertEqual(r4.status_code, 200)
            _parse_sse_stream(r4)

    def test_gunicorn_config_hardening_limits(self):
        import pathlib
        import runpy

        conf_path = pathlib.Path(__file__).resolve().parents[2] / 'gunicorn.conf.py'
        cfg = runpy.run_path(str(conf_path))
        self.assertLessEqual(cfg['timeout'], 90)
        self.assertGreaterEqual(cfg['keepalive'], 1)
        self.assertGreaterEqual(cfg['max_requests'], 100)
        self.assertGreaterEqual(cfg['max_requests_jitter'], 10)
        self.assertLessEqual(cfg['limit_request_line'], 4094)
        self.assertLessEqual(cfg['limit_request_fields'], 100)
        self.assertLessEqual(cfg['limit_request_field_size'], 8190)
