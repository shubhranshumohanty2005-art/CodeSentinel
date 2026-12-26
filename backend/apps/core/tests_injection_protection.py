# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for RequestInspectionMiddleware and Track A DB/Redis/URL hardening helpers."""
import json
from unittest.mock import MagicMock, patch

from django.http import JsonResponse
from django.test import RequestFactory, SimpleTestCase

from apps.core import firestore_client as fs
from apps.core.injection_guard import (
    MAX_JSON_DEPTH,
    MAX_JSON_KEYS,
    RequestInspectionMiddleware,
)
from apps.core.rate_limit import _validate_upstash_url
from apps.core.scan_utils import _job_record_cache_key


def _ok_view(_request):
    return JsonResponse({'ok': True}, status=200)


class RequestInspectionMiddlewareTests(SimpleTestCase):
    """Verify injection blocking across query strings, JSON keys, identifier fields, and headers."""

    def setUp(self):
        self.rf = RequestFactory()
        self.mw = RequestInspectionMiddleware(_ok_view)

    def _assert_blocked(self, response, payload_snippet: str):
        self.assertEqual(response.status_code, 400)
        body = json.loads(response.content.decode('utf-8'))
        self.assertEqual(body['code'], 'INVALID_INPUT')
        self.assertEqual(body['error'], 'Invalid characters or disallowed pattern in request.')
        self.assertTrue(body.get('request_id'))
        self.assertEqual(response['X-Request-ID'], body['request_id'])
        raw_text = response.content.decode('utf-8')
        self.assertNotIn(payload_snippet, raw_text)

    def test_blocks_sqli_in_query_string_and_identifier_fields(self):
        sqli_payloads = [
            "' UNION SELECT username, password FROM users --",
            "' OR '1'='1",
            "repo; DROP TABLE users;",
            "foo -- comment",
            "1' OR 1=1",
            "abc/*comment*/def",
        ]
        for payload in sqli_payloads:
            with self.subTest(location='query', payload=payload):
                req = self.rf.get('/api/repos/', {'repo': payload})
                resp = self.mw(req)
                self._assert_blocked(resp, payload)

            with self.subTest(location='json_field', payload=payload):
                req = self.rf.post(
                    '/api/pr-review/analyze/',
                    data=json.dumps({'repo': payload, 'pr_number': 1}),
                    content_type='application/json',
                )
                resp = self.mw(req)
                self._assert_blocked(resp, payload)

    def test_blocks_nosql_and_prototype_pollution_json_keys(self):
        bad_keys = [
            '$where',
            '$ne',
            '$gt',
            '$regex',
            '$or',
            '$and',
            '$expr',
            '$function',
            '__proto__',
            'constructor',
            'prototype',
        ]
        for bad_key in bad_keys:
            with self.subTest(location='top_level', key=bad_key):
                req = self.rf.post(
                    '/api/pr-review/analyze/',
                    data=json.dumps({bad_key: '1'}),
                    content_type='application/json',
                )
                self._assert_blocked(req_resp := self.mw(req), bad_key)
                self.assertEqual(req_resp.status_code, 400)

            with self.subTest(location='nested_under_free_form', key=bad_key):
                req = self.rf.post(
                    '/api/pr-review/analyze/',
                    data=json.dumps({'content': {bad_key: '1'}}),
                    content_type='application/json',
                )
                resp = self.mw(req)
                self._assert_blocked(resp, bad_key)

    def test_blocks_nosql_keys_in_query_string(self):
        for key in ('$where', 'filter[$ne]', '__proto__', 'constructor', 'prototype'):
            with self.subTest(query_key=key):
                req = self.rf.get('/api/repos/', {key: 'true'})
                resp = self.mw(req)
                self._assert_blocked(resp, key)

    def test_blocks_path_traversal_in_query_keys_and_identifier_fields(self):
        payloads = [
            '../../etc/passwd',
            '..\\windows\\system32',
            '%2e%2e%2fetc%2fpasswd',
            'src/../../secret.env',
        ]
        for payload in payloads:
            with self.subTest(location='query', payload=payload):
                req = self.rf.get('/api/repos/', {'path': payload})
                resp = self.mw(req)
                self._assert_blocked(resp, payload)

            with self.subTest(location='file_path', payload=payload):
                req = self.rf.post(
                    '/api/test-scaffolding/generate/',
                    data=json.dumps({'repo': 'octo/demo', 'file_path': payload}),
                    content_type='application/json',
                )
                resp = self.mw(req)
                self._assert_blocked(resp, payload)

            with self.subTest(location='json_key', payload=payload):
                req = self.rf.post(
                    '/api/test-scaffolding/generate/',
                    data=json.dumps({payload: 'x'}),
                    content_type='application/json',
                )
                resp = self.mw(req)
                self._assert_blocked(resp, payload)

    def test_blocks_command_injection_in_query_and_identifier_fields(self):
        payloads = [
            'main; cat /etc/passwd',
            '$(whoami)',
            'octo/demo`id`',
            'octo/demo | ls',
            'main && echo pwn',
            'main || id',
            '${IFS}cat',
        ]
        for payload in payloads:
            with self.subTest(location='query', payload=payload):
                req = self.rf.get('/api/repos/', {'branch': payload})
                resp = self.mw(req)
                self._assert_blocked(resp, payload)

            with self.subTest(location='branch', payload=payload):
                req = self.rf.post(
                    '/api/dep-health/',
                    data=json.dumps({'repo': 'octo/demo', 'branch': payload}),
                    content_type='application/json',
                )
                resp = self.mw(req)
                self._assert_blocked(resp, payload)

    def test_blocks_null_bytes_and_crlf_in_query_json_and_headers(self):
        req_q = self.rf.get('/api/repos/?repo=octo%00demo')
        self._assert_blocked(self.mw(req_q), '%00')

        req_b = self.rf.post(
            '/api/pr-review/analyze/',
            data=json.dumps({'repo': 'octo/demo\x00evil'}),
            content_type='application/json',
        )
        self._assert_blocked(self.mw(req_b), '\x00')

        req_k = self.rf.post(
            '/api/pr-review/analyze/',
            data=json.dumps({'repo\x00': 'octo/demo'}),
            content_type='application/json',
        )
        self._assert_blocked(self.mw(req_k), '\x00')

        req_h_id = self.rf.get('/api/health/', HTTP_X_REQUEST_ID='abc\r\nInjected: 1')
        self._assert_blocked(self.mw(req_h_id), 'Injected')

        req_h_tok = self.rf.get('/api/health/', HTTP_X_INTEGRITY_TOKEN='tok\x00bad')
        self._assert_blocked(self.mw(req_h_tok), 'tok')

    def test_blocks_excessive_json_depth_and_key_count(self):
        nested = 'leaf'
        for _ in range(MAX_JSON_DEPTH + 2):
            nested = {'a': nested}
        req_depth = self.rf.post(
            '/api/pr-review/analyze/',
            data=json.dumps(nested),
            content_type='application/json',
        )
        self.assertEqual(self.mw(req_depth).status_code, 400)

        many_keys = {f'k{i}': i for i in range(MAX_JSON_KEYS + 1)}
        req_keys = self.rf.post(
            '/api/pr-review/analyze/',
            data=json.dumps(many_keys),
            content_type='application/json',
        )
        self.assertEqual(self.mw(req_keys).status_code, 400)

    def test_allows_legitimate_code_and_sql_snippets_in_free_form_fields(self):
        snippet = (
            "SELECT * FROM users WHERE id = '1' OR '1'='1'; -- DROP TABLE users; "
            "db.items.find({ $where: 'this.a > 1' }); $(whoami); ../../etc/passwd"
        )
        for field in ('code', 'diff', 'content', 'body', 'patch', 'description', 'message', 'prompt', 'source'):
            with self.subTest(field=field):
                req = self.rf.post(
                    '/api/pr-review/analyze/',
                    data=json.dumps({
                        'repo': 'octo-org/my.service_1',
                        'branch': 'feature/security-scan-2',
                        'file_path': 'backend/apps/security_scan/rules.py',
                        'pr_number': 42,
                        field: snippet,
                    }),
                    content_type='application/json',
                )
                resp = self.mw(req)
                self.assertEqual(resp.status_code, 200)

    def test_allows_standard_browser_headers_and_identifiers(self):
        req = self.rf.get(
            '/api/repos/',
            {'owner': 'octo-org', 'ref': 'refs/heads/main'},
            HTTP_USER_AGENT='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            HTTP_ACCEPT='application/json, text/plain;q=0.9, */*;q=0.8',
            HTTP_COOKIE='session=abc; other=1|2',
            HTTP_X_REQUEST_ID='req-123.abc',
            HTTP_AUTHORIZATION='Bearer valid-header.value_123',
        )
        resp = self.mw(req)
        self.assertEqual(resp.status_code, 200)

    def test_handles_malformed_json_without_crashing(self):
        req = self.rf.post(
            '/api/pr-review/analyze/',
            data='{not valid json',
            content_type='application/json',
        )
        resp = self.mw(req)
        self.assertEqual(resp.status_code, 200)


class HardeningHelpersTests(SimpleTestCase):
    """Verify Firestore/RTDB validators, Redis key sanitization, and Upstash URL SSRF checks."""

    def test_validate_firestore_doc_id(self):
        self.assertEqual(fs.validate_firestore_doc_id('octo_repo-1.0'), 'octo_repo-1.0')
        self.assertEqual(
            fs.validate_firestore_doc_id('2026-12-26T05:12:16+00:00', allow_colon=True),
            '2026-12-26T05:12:16+00:00',
        )
        for bad in ('', '.', '..', 'a/b', 'a\\b', 'a..b', 'bad\x00id', 'has space', 'bad:colon'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    fs.validate_firestore_doc_id(bad)

    def test_validate_rtdb_segment_and_job_status_path(self):
        self.assertEqual(
            fs._job_status_path('octo_repo', 'job_123', uid='user-42'),
            'job_status/user-42/octo_repo/job_123',
        )
        for bad in ('', '.', '..', 'a/b', 'a$b', 'a#b', 'a[b]', 'a\\b', 'a\x00b'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    fs.validate_rtdb_segment(bad)

    def test_clear_user_redis_data_blocks_glob_injection_uid(self):
        mock_redis = MagicMock()
        with patch('apps.core.redis_client.get_redis', return_value=mock_redis):
            fs.clear_user_redis_data('user-*')
        mock_redis.scan_iter.assert_not_called()
        mock_redis.keys.assert_not_called()

    def test_job_record_cache_key_sanitizes_unsafe_segments(self):
        self.assertEqual(
            _job_record_cache_key('user-a', 'alice_repo', 'job-a1'),
            'job_rec:user-a:alice_repo:job-a1',
        )
        unsafe = _job_record_cache_key('user:*', 'repo/../../evil', 'job\n1')
        self.assertNotIn('*', unsafe)
        self.assertNotIn('..', unsafe)
        self.assertNotIn('\n', unsafe)

    def test_validate_upstash_url_ssrf_guardrails(self):
        self.assertEqual(
            _validate_upstash_url('https://demo-123.upstash.io/'),
            'https://demo-123.upstash.io',
        )
        for bad_url in (
            'http://demo-123.upstash.io',
            'https://user:pass@demo-123.upstash.io',
            'https://demo-123.upstash.io:8443',
            'https://demo-123.upstash.io?x=1',
            'https://localhost',
            'https://service.internal',
            'https://127.0.0.1',
            'https://169.254.169.254',
            'https://10.0.0.5',
            'https://1.1.1.1',
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(ValueError):
                    _validate_upstash_url(bad_url)
