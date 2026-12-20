# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for GitHub webhook receiver, signature verification, metadata sanitization, and auth bypass."""
import hashlib
import hmac
import json
import os
import sys
import types
from unittest.mock import patch

from django.http import JsonResponse
from django.test import Client, RequestFactory, TestCase, override_settings

from apps.core.firebase_auth import PUBLIC_PATHS
from apps.github_integration.webhook_views import github_webhook_view
from apps.github_integration.webhooks import extract_webhook_metadata

TEST_SECRET = 'whsec_test_codesentinel_secret_12345'


def _sign(body: bytes, secret: str = TEST_SECRET) -> str:
    digest = hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()
    return f'sha256={digest}'


class WebhookMetadataTests(TestCase):
    """Tests for `extract_webhook_metadata` bounded header sanitization."""

    def test_valid_headers_case_insensitive(self):
        meta = extract_webhook_metadata({
            'x-github-event': 'pull_request',
            'X-GITHUB-DELIVERY': '72d3162e-cc78-11e3-81ab-4c9367dc0958',
        })
        self.assertEqual(meta, {
            'event': 'pull_request',
            'delivery': '72d3162e-cc78-11e3-81ab-4c9367dc0958',
        })

    def test_invalid_or_overlong_headers_are_sanitized(self):
        meta = extract_webhook_metadata({
            'X-GitHub-Event': 'push\r\nX-Injected: evil',
            'X-GitHub-Delivery': 'a' * 65,
        })
        self.assertEqual(meta, {'event': '', 'delivery': ''})

        meta_trailing_nl = extract_webhook_metadata({
            'X-GitHub-Event': 'push\n',
            'X-GitHub-Delivery': 'bad value with spaces',
        })
        self.assertEqual(meta_trailing_nl, {'event': '', 'delivery': ''})

        self.assertEqual(extract_webhook_metadata({}), {'event': '', 'delivery': ''})
        self.assertEqual(extract_webhook_metadata(None), {'event': '', 'delivery': ''})


class GitHubWebhookViewTests(TestCase):
    """Tests for POST /api/github/webhook/ security and contract guarantees."""

    def setUp(self):
        self.client = Client()

    def test_public_paths_includes_github_webhook(self):
        self.assertIn('/api/github/webhook', PUBLIC_PATHS)

    def test_missing_secret_fails_closed_with_503(self):
        body = json.dumps({'action': 'opened'}).encode('utf-8')
        with override_settings(GITHUB_WEBHOOK_SECRET=''), \
             patch.dict(os.environ, {'GITHUB_WEBHOOK_SECRET': ''}):
            resp = self.client.post(
                '/api/github/webhook/',
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(body),
                HTTP_X_GITHUB_EVENT='pull_request',
                HTTP_X_GITHUB_DELIVERY='deliv-1',
            )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json(), {
            'error': 'Webhook receiver is not configured.',
            'code': 'WEBHOOK_NOT_CONFIGURED',
        })

    def test_missing_signature_returns_401(self):
        body = json.dumps({'action': 'opened'}).encode('utf-8')
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
            resp = self.client.post(
                '/api/github/webhook/',
                data=body,
                content_type='application/json',
                HTTP_X_GITHUB_EVENT='push',
                HTTP_X_GITHUB_DELIVERY='deliv-2',
            )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {
            'error': 'Invalid or missing webhook signature.',
            'code': 'INVALID_SIGNATURE',
        })

    def test_wrong_signature_returns_401_before_json_parsing(self):
        malformed_body = b'{not valid json at all'
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
            resp = self.client.post(
                '/api/github/webhook/',
                data=malformed_body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256='sha256=' + ('0' * 64),
                HTTP_X_GITHUB_EVENT='push',
                HTTP_X_GITHUB_DELIVERY='deliv-3',
            )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()['code'], 'INVALID_SIGNATURE')

    def test_tampered_payload_returns_401(self):
        original = b'{"action":"opened","number":1}'
        tampered = b'{"action":"opened","number":2}'
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
            resp = self.client.post(
                '/api/github/webhook/',
                data=tampered,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(original),
            )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()['code'], 'INVALID_SIGNATURE')

    def test_valid_signature_returns_202_with_sanitized_metadata(self):
        body = json.dumps({'action': 'synchronize', 'number': 42}).encode('utf-8')
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET, DEBUG=False):
            resp = self.client.post(
                '/api/github/webhook/',
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(body),
                HTTP_X_GITHUB_EVENT='pull_request',
                HTTP_X_GITHUB_DELIVERY='abc-123_def.456',
                HTTP_AUTHORIZATION='Bearer invalid-not-checked',
            )
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.json(), {
            'received': True,
            'event': 'pull_request',
            'delivery': 'abc-123_def.456',
        })

    def test_noslash_route_resolves_without_firebase_auth(self):
        body = json.dumps({'zen': 'Keep it logically awesome.'}).encode('utf-8')
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET, DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token') as mock_verify:
            resp = self.client.post(
                '/api/github/webhook',
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(body),
                HTTP_X_GITHUB_EVENT='ping',
                HTTP_X_GITHUB_DELIVERY='ping-001',
            )
        mock_verify.assert_not_called()
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.json(), {
            'received': True,
            'event': 'ping',
            'delivery': 'ping-001',
        })

    def test_unsafe_metadata_headers_sanitized_in_202_response(self):
        body = json.dumps({'action': 'opened'}).encode('utf-8')
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
            resp = self.client.post(
                '/api/github/webhook/',
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(body),
                HTTP_X_GITHUB_EVENT='push; rm -rf /',
                HTTP_X_GITHUB_DELIVERY='x' * 100,
            )
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.json(), {
            'received': True,
            'event': '',
            'delivery': '',
        })

    def test_oversized_payload_returns_413(self):
        body = b'{"data":"' + (b'a' * 200) + b'"}'
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET, MAX_BODY_BYTES=64):
            resp = self.client.post(
                '/api/github/webhook/',
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(body),
            )
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(resp.json()['code'], 'PAYLOAD_TOO_LARGE')

    def test_oversized_body_without_content_length_returns_413(self):
        body = b'{"data":"' + (b'b' * 200) + b'"}'
        request = RequestFactory().post(
            '/api/github/webhook/',
            data=body,
            content_type='application/json',
            HTTP_X_HUB_SIGNATURE_256=_sign(body),
        )
        request.META.pop('CONTENT_LENGTH', None)
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET, MAX_BODY_BYTES=64):
            resp = github_webhook_view(request)
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(json.loads(resp.content)['code'], 'PAYLOAD_TOO_LARGE')

    def test_invalid_json_with_valid_signature_returns_400(self):
        bad_json = b'{invalid json'
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
            resp = self.client.post(
                '/api/github/webhook/',
                data=bad_json,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(bad_json),
            )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()['code'], 'INVALID_JSON')

    def test_invalid_utf8_with_valid_signature_returns_400(self):
        bad_utf8 = b'\xff\xfe'
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
            resp = self.client.post(
                '/api/github/webhook/',
                data=bad_utf8,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(bad_utf8),
            )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()['code'], 'INVALID_JSON')

    def test_non_object_and_nan_json_with_valid_signature_return_400(self):
        for payload in (b'[1,2,3]', b'"just-a-string"', b'{"x": NaN}'):
            with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
                resp = self.client.post(
                    '/api/github/webhook/',
                    data=payload,
                    content_type='application/json',
                    HTTP_X_HUB_SIGNATURE_256=_sign(payload),
                )
            self.assertEqual(resp.status_code, 400, f'Expected 400 for {payload!r}')

    def test_non_post_methods_return_405(self):
        for method in ('get', 'put', 'delete', 'patch'):
            resp = getattr(self.client, method)('/api/github/webhook/')
            self.assertEqual(resp.status_code, 405, f'Expected 405 for {method.upper()}')
            self.assertEqual(resp.json()['code'], 'METHOD_NOT_ALLOWED')
            self.assertEqual(resp['Allow'], 'POST')

    def test_rate_limit_blocked_returns_429_and_headers_attached_when_allowed(self):
        fake_rl = types.ModuleType('apps.core.rate_limit')
        blocked_result = types.SimpleNamespace(
            allowed=False,
            error_response=JsonResponse({'error': 'Too many requests', 'retryAfter': 10}, status=429),
        )
        fake_rl.enforce_rate_limit = lambda request, tier, key_prefix='': blocked_result
        fake_rl.apply_rate_limit_headers = lambda response, result: None

        body = json.dumps({'action': 'opened'}).encode('utf-8')
        with patch.dict(sys.modules, {'apps.core.rate_limit': fake_rl}), \
             override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
            resp = self.client.post(
                '/api/github/webhook/',
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(body),
            )
        self.assertEqual(resp.status_code, 429)

        allowed_result = types.SimpleNamespace(allowed=True, error_response=None)

        def _attach(response, result):
            response['X-RateLimit-Limit'] = '30'

        fake_rl.enforce_rate_limit = lambda request, tier, key_prefix='': allowed_result
        fake_rl.apply_rate_limit_headers = _attach
        with patch.dict(sys.modules, {'apps.core.rate_limit': fake_rl}), \
             override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET):
            ok_resp = self.client.post(
                '/api/github/webhook/',
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(body),
                HTTP_X_GITHUB_EVENT='push',
                HTTP_X_GITHUB_DELIVERY='rl-ok-1',
            )
        self.assertEqual(ok_resp.status_code, 202)
        self.assertEqual(ok_resp['X-RateLimit-Limit'], '30')

    def test_unhandled_exception_returns_generic_500_without_leaking_details(self):
        body = json.dumps({'action': 'opened'}).encode('utf-8')
        with override_settings(GITHUB_WEBHOOK_SECRET=TEST_SECRET), \
             patch(
                 'apps.github_integration.webhook_views.verify_github_webhook_signature',
                 side_effect=RuntimeError('boom_secret_detail'),
             ):
            resp = self.client.post(
                '/api/github/webhook/',
                data=body,
                content_type='application/json',
                HTTP_X_HUB_SIGNATURE_256=_sign(body),
            )
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json(), {
            'error': 'Internal server error.',
            'code': 'INTERNAL_ERROR',
        })
        self.assertNotIn('boom_secret_detail', resp.content.decode('utf-8'))
