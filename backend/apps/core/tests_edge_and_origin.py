# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Tests for EdgeOriginVerifyMiddleware and CF-Connecting-IP anti-spoofing."""
import json
import os
from unittest.mock import patch

from django.http import JsonResponse
from django.test import RequestFactory, TestCase

from apps.core.origin_guard import EdgeOriginVerifyMiddleware
from apps.core.throttling import get_client_ip


def _ok_view(request):
    return JsonResponse({'ok': True, 'edge_verified': getattr(request, '_edge_origin_verified', None)})


class EdgeOriginVerifyMiddlewareTests(TestCase):
    """Verify hidden-origin header enforcement, disable-when-unset behavior, and health exemptions."""

    def setUp(self):
        self.rf = RequestFactory()
        self.middleware = EdgeOriginVerifyMiddleware(_ok_view)

    def test_disabled_when_secret_unset_or_empty(self):
        for env_val in (None, '', '   '):
            env_patch = {} if env_val is None else {'EDGE_ORIGIN_SECRET': env_val}
            with patch.dict(os.environ, env_patch, clear=False):
                if env_val is None:
                    os.environ.pop('EDGE_ORIGIN_SECRET', None)
                req = self.rf.get('/api/repos/')
                resp = self.middleware(req)
                self.assertEqual(resp.status_code, 200)
                self.assertFalse(req._edge_origin_verified)

    def test_rejects_missing_or_wrong_secret_with_403_json(self):
        edge_val = 'test-edge-bbbb'
        with patch.dict(os.environ, {'EDGE_ORIGIN_SECRET': edge_val}, clear=False):
            with self.assertLogs('codesentinel.security', level='WARNING') as captured:
                missing_req = self.rf.get('/api/repos/')
                missing_resp = self.middleware(missing_req)
                wrong_req = self.rf.get('/api/repos/', HTTP_X_EDGE_SECRET='wrong-header')
                wrong_resp = self.middleware(wrong_req)
                unicode_req = self.rf.get('/api/repos/', HTTP_X_EDGE_SECRET='bad-\u00e9-token')
                unicode_resp = self.middleware(unicode_req)

        for resp in (missing_resp, wrong_resp, unicode_resp):
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(json.loads(resp.content)['code'], 'ORIGIN_ACCESS_DENIED')
            self.assertNotIn(edge_val, resp.content.decode('utf-8'))

        joined_logs = '\n'.join(captured.output)
        self.assertNotIn(edge_val, joined_logs)
        self.assertNotIn('wrong-header', joined_logs)

    def test_accepts_valid_secret_and_marks_verified(self):
        edge_val = 'test-edge-aaaa'
        with patch.dict(os.environ, {'EDGE_ORIGIN_SECRET': edge_val}, clear=False):
            req = self.rf.get('/api/repos/', HTTP_X_EDGE_SECRET=edge_val)
            resp = self.middleware(req)

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(req._edge_origin_verified)
        self.assertTrue(json.loads(resp.content)['edge_verified'])

    def test_exempts_health_paths_without_trusting_spoofed_secret(self):
        edge_val = 'test-edge-aaaa'
        with patch.dict(os.environ, {'EDGE_ORIGIN_SECRET': edge_val}, clear=False):
            for path in ('/api/health', '/api/health/'):
                req = self.rf.get(path)
                resp = self.middleware(req)
                self.assertEqual(resp.status_code, 200)
                self.assertFalse(req._edge_origin_verified)

                bad_req = self.rf.get(path, HTTP_X_EDGE_SECRET='wrong')
                bad_resp = self.middleware(bad_req)
                self.assertEqual(bad_resp.status_code, 200)
                self.assertFalse(bad_req._edge_origin_verified)

                good_req = self.rf.get(path, HTTP_X_EDGE_SECRET=edge_val)
                good_resp = self.middleware(good_req)
                self.assertEqual(good_resp.status_code, 200)
                self.assertTrue(good_req._edge_origin_verified)


class ClientIPAntiSpoofingTests(TestCase):
    """Verify CF-Connecting-IP is trusted ONLY when EDGE_ORIGIN_SECRET is verified."""

    def setUp(self):
        self.rf = RequestFactory()

    def test_trusts_cf_connecting_ip_only_when_edge_secret_verified(self):
        secret = 'verified-edge-secret'
        req = self.rf.get(
            '/api/status/',
            REMOTE_ADDR='10.226.1.10',
            HTTP_CF_CONNECTING_IP='203.0.113.42',
            HTTP_X_EDGE_SECRET=secret,
            HTTP_X_FORWARDED_FOR='1.1.1.1, 198.51.100.88, 172.71.0.1, 10.226.1.10',
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3), \
             patch.dict(os.environ, {'EDGE_ORIGIN_SECRET': secret}, clear=False):
            self.assertEqual(get_client_ip(req), '203.0.113.42')

    def test_trusts_cf_connecting_ip_when_middleware_flag_true(self):
        req = self.rf.get(
            '/api/status/',
            REMOTE_ADDR='10.226.1.10',
            HTTP_CF_CONNECTING_IP='203.0.113.55',
            HTTP_X_FORWARDED_FOR='1.1.1.1, 198.51.100.88, 172.71.0.1, 10.226.1.10',
        )
        req._edge_origin_verified = True
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3):
            self.assertEqual(get_client_ip(req), '203.0.113.55')

    def test_ignores_spoofed_cf_connecting_ip_and_leftmost_xff_without_valid_secret(self):
        secret = 'real-edge-secret'
        real_proxy_ip = '198.51.100.88'
        req_wrong_secret = self.rf.get(
            '/api/status/',
            REMOTE_ADDR='10.226.1.10',
            HTTP_CF_CONNECTING_IP='203.0.113.99',
            HTTP_CF_RAY='fake-ray-BOM',
            HTTP_X_EDGE_SECRET='wrong-secret',
            HTTP_X_FORWARDED_FOR=f'9.9.9.9, {real_proxy_ip}, 172.71.0.1, 10.226.1.10',
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3), \
             patch.dict(os.environ, {'EDGE_ORIGIN_SECRET': secret}, clear=False):
            self.assertEqual(get_client_ip(req_wrong_secret), real_proxy_ip)

        req_unset = self.rf.get(
            '/api/status/',
            REMOTE_ADDR='10.226.1.10',
            HTTP_CF_CONNECTING_IP='203.0.113.99',
            HTTP_CF_RAY='fake-ray-BOM',
            HTTP_X_FORWARDED_FOR=f'9.9.9.9, {real_proxy_ip}, 172.71.0.1, 10.226.1.10',
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3), \
             patch.dict(os.environ, {}, clear=False):
            os.environ.pop('EDGE_ORIGIN_SECRET', None)
            self.assertEqual(get_client_ip(req_unset), real_proxy_ip)

    def test_ignores_cf_connecting_ip_when_peer_untrusted_or_hops_zero(self):
        secret = 'real-edge-secret'
        untrusted_req = self.rf.get(
            '/api/status/',
            REMOTE_ADDR='192.0.2.50',
            HTTP_CF_CONNECTING_IP='203.0.113.99',
            HTTP_X_EDGE_SECRET=secret,
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=3), \
             patch.dict(os.environ, {'EDGE_ORIGIN_SECRET': secret}, clear=False):
            self.assertEqual(get_client_ip(untrusted_req), '192.0.2.50')

        zero_hop_req = self.rf.get(
            '/api/status/',
            REMOTE_ADDR='10.226.1.10',
            HTTP_CF_CONNECTING_IP='203.0.113.99',
            HTTP_X_EDGE_SECRET=secret,
        )
        with self.settings(DEBUG=False, THROTTLE_TRUSTED_PROXIES=0), \
             patch.dict(os.environ, {'EDGE_ORIGIN_SECRET': secret}, clear=False):
            self.assertEqual(get_client_ip(zero_hop_req), '10.226.1.10')
