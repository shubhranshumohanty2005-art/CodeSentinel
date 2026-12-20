# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""Security hardening tests for settings, rate limiting, upload limits, log scrubbing, and config audits."""
import json
import logging
import os
from pathlib import Path
import re
import runpy
from unittest.mock import patch

from django.core.exceptions import RequestDataTooBig
from django.test import Client, RequestFactory, TestCase

from apps.core.exceptions import custom_exception_handler
from apps.core.throttling import (
    AIGenerationDailyThrottle,
    AIGenerationHourlyThrottle,
    IPBurstRateThrottle,
    PublicEndpointRateLimitMiddleware,
    ResilientRateThrottle,
    UserBurstRateThrottle,
)
from codesentinel.settings import JsonErrorHardeningMiddleware, SecretScrubbingFilter, scrub_log_text


BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = BACKEND_DIR.parent
SETTINGS_PATH = BACKEND_DIR / 'codesentinel' / 'settings.py'
RENDER_YAML_PATH = REPO_ROOT / 'render.yaml'
ENV_EXAMPLE_PATH = REPO_ROOT / '.env.example'
DEPENDABOT_PATH = REPO_ROOT / '.github' / 'dependabot.yml'


def _load_yaml_or_none(path):
    try:
        import yaml
    except ImportError:
        return None
    with open(path, 'r', encoding='utf-8') as f:
        return yaml.safe_load(f)


class ProductionSettingsHardeningTests(TestCase):
    """Verify DEBUG defaults, wildcard rejection, cookie flags, upload limits, and error handling."""

    def test_django_debug_defaults_to_false_when_unset(self):
        env_clean = {k: v for k, v in os.environ.items() if k != 'DJANGO_DEBUG'}
        with patch.dict(os.environ, env_clean, clear=True), \
             patch('dotenv.load_dotenv', return_value=False):
            cfg = runpy.run_path(str(SETTINGS_PATH))
        self.assertFalse(cfg['DEBUG'])

    def test_allowed_hosts_disallows_wildcards_when_debug_false(self):
        with patch.dict(os.environ, {'DJANGO_DEBUG': 'False', 'DJANGO_ALLOWED_HOSTS': '*'}):
            cfg = runpy.run_path(str(SETTINGS_PATH))
        self.assertNotIn('*', cfg['ALLOWED_HOSTS'])
        self.assertEqual(cfg['ALLOWED_HOSTS'], ['localhost', '127.0.0.1'])

        with patch.dict(
            os.environ,
            {'DJANGO_DEBUG': 'False', 'DJANGO_ALLOWED_HOSTS': '.onrender.com,*,*.evil.com,api.example.com'},
        ):
            cfg_mixed = runpy.run_path(str(SETTINGS_PATH))
        self.assertEqual(cfg_mixed['ALLOWED_HOSTS'], ['.onrender.com', 'api.example.com'])
        self.assertTrue(all('*' not in h for h in cfg_mixed['ALLOWED_HOSTS']))

    def test_cors_allowed_origins_disallows_wildcards_when_debug_false(self):
        with patch.dict(os.environ, {'DJANGO_DEBUG': 'False', 'CORS_ALLOWED_ORIGINS': '*'}):
            cfg = runpy.run_path(str(SETTINGS_PATH))
        self.assertFalse(cfg['CORS_ALLOW_ALL_ORIGINS'])
        self.assertTrue(all('*' not in o for o in cfg['CORS_ALLOWED_ORIGINS']))
        self.assertIn('https://code-sentinel-seven.vercel.app', cfg['CORS_ALLOWED_ORIGINS'])

        with patch.dict(
            os.environ,
            {
                'DJANGO_DEBUG': 'False',
                'CORS_ALLOWED_ORIGINS': 'https://code-sentinel-seven.vercel.app,https://*.evil.com,*',
            },
        ):
            cfg_mixed = runpy.run_path(str(SETTINGS_PATH))
        self.assertFalse(cfg_mixed['CORS_ALLOW_ALL_ORIGINS'])
        self.assertEqual(cfg_mixed['CORS_ALLOWED_ORIGINS'], ['https://code-sentinel-seven.vercel.app'])
        self.assertEqual(cfg_mixed['CSRF_TRUSTED_ORIGINS'], ['https://code-sentinel-seven.vercel.app'])

    def test_production_cookies_and_upload_limits_enforced(self):
        with patch.dict(os.environ, {'DJANGO_DEBUG': 'False'}):
            cfg = runpy.run_path(str(SETTINGS_PATH))

        self.assertTrue(cfg['SESSION_COOKIE_SECURE'])
        self.assertTrue(cfg['CSRF_COOKIE_SECURE'])
        self.assertTrue(cfg['SESSION_COOKIE_HTTPONLY'])
        self.assertTrue(cfg['CSRF_COOKIE_HTTPONLY'])
        self.assertEqual(cfg['SESSION_COOKIE_SAMESITE'], 'Lax')
        self.assertEqual(cfg['CSRF_COOKIE_SAMESITE'], 'Lax')
        self.assertEqual(cfg['DATA_UPLOAD_MAX_MEMORY_SIZE'], 1024 * 1024)
        self.assertEqual(cfg['FILE_UPLOAD_MAX_MEMORY_SIZE'], 1024 * 1024)
        self.assertEqual(cfg['SECURE_HSTS_SECONDS'], 63072000)
        self.assertTrue(cfg['SECURE_HSTS_INCLUDE_SUBDOMAINS'])
        self.assertTrue(cfg['SECURE_HSTS_PRELOAD'])
        self.assertEqual(cfg['CORS_ALLOWED_ORIGINS'], ['https://code-sentinel-seven.vercel.app'])

    def test_drf_and_django_error_handling_never_leaks_tracebacks_when_debug_false(self):
        resp = custom_exception_handler(RuntimeError('secret internal db traceback /app/secret.py'), {})
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.data['error'], True)
        self.assertEqual(resp.data['message'], 'An internal server error occurred.')
        self.assertNotIn('secret internal', str(resp.data))
        self.assertNotIn('Traceback', str(resp.data))

        rf = RequestFactory()
        req = rf.post('/api/auth/session/')
        mw = JsonErrorHardeningMiddleware(lambda r: None)
        with self.settings(DEBUG=False):
            too_big = mw.process_exception(req, RequestDataTooBig('body > 2MB'))
            unhandled = mw.process_exception(req, RuntimeError('boom /internal/path.py'))

        self.assertEqual(too_big.status_code, 413)
        self.assertEqual(json.loads(too_big.content)['code'], 'PAYLOAD_TOO_LARGE')
        self.assertEqual(unhandled.status_code, 500)
        unhandled_body = json.loads(unhandled.content)
        self.assertEqual(unhandled_body['message'], 'An internal server error occurred.')
        self.assertNotIn('/internal/path.py', unhandled.content.decode('utf-8'))

        # Unknown /api/ 404 returns JSON instead of HTML when DEBUG=False
        with self.settings(DEBUG=False):
            not_found = Client().get('/api/nonexistent-security-probe/')
        self.assertEqual(not_found.status_code, 404)
        self.assertEqual(not_found.json()['status_code'], 404)
        self.assertNotIn('text/html', not_found.get('Content-Type', ''))

    def test_oversized_request_body_rejected_cleanly(self):
        oversized = b'{"x":"' + (b'a' * (2 * 1024 * 1024 + 64)) + b'"}'
        with self.settings(DEBUG=False):
            resp = Client().post(
                '/api/auth/session/',
                data=oversized,
                content_type='application/json',
                REMOTE_ADDR='10.99.0.50',
            )
        self.assertEqual(resp.status_code, 413)
        self.assertEqual(resp.json()['code'], 'PAYLOAD_TOO_LARGE')
        body = resp.content.decode('utf-8')
        self.assertNotIn('Traceback', body)
        self.assertNotIn('<html>', body.lower())


class RateLimitingHardeningTests(TestCase):
    """Verify per-IP, per-user, and unauthenticated endpoint rate limits with Redis fallback."""

    def setUp(self):
        IPBurstRateThrottle._fallback_history.clear()
        UserBurstRateThrottle._fallback_history.clear()
        ResilientRateThrottle._fallback_history.clear()
        AIGenerationHourlyThrottle._fallback_history.clear()
        AIGenerationDailyThrottle._fallback_history.clear()
        PublicEndpointRateLimitMiddleware.clear_fallback_history()

    def tearDown(self):
        self.setUp()

    def test_rest_framework_defaults_include_ip_and_user_burst_throttles(self):
        from django.conf import settings
        classes = settings.REST_FRAMEWORK['DEFAULT_THROTTLE_CLASSES']
        self.assertIn('apps.core.throttling.IPBurstRateThrottle', classes)
        self.assertIn('apps.core.throttling.UserBurstRateThrottle', classes)
        self.assertIn('ip_burst', settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'])
        self.assertIn('user_burst', settings.REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'])

    def test_ip_burst_throttle_enforces_limit_even_when_redis_unavailable(self):
        rf = RequestFactory()
        with patch.dict(os.environ, {'API_IP_RATE_LIMIT': '2/min'}), \
             patch('django.core.cache.cache.get', side_effect=ConnectionError('Redis down')):
            throttle = IPBurstRateThrottle()
            r1 = rf.get('/api/repos', REMOTE_ADDR='10.10.1.10')
            r1.user_id = 'user-1'
            r2 = rf.get('/api/repos', REMOTE_ADDR='10.10.1.10')
            r2.user_id = 'user-2'  # different user, same IP -> still shares IP burst bucket
            r3 = rf.get('/api/repos', REMOTE_ADDR='10.10.1.10')
            r3.user_id = 'user-3'
            r_other_ip = rf.get('/api/repos', REMOTE_ADDR='10.10.1.11')
            r_other_ip.user_id = 'user-3'

            self.assertTrue(throttle.allow_request(r1, None))
            self.assertTrue(throttle.allow_request(r2, None))
            self.assertFalse(throttle.allow_request(r3, None))
            self.assertTrue(throttle.allow_request(r_other_ip, None))

    def test_user_burst_throttle_keys_authenticated_users_and_skips_anonymous(self):
        rf = RequestFactory()
        with patch.dict(os.environ, {'API_USER_RATE_LIMIT': '2/min'}), \
             patch('django.core.cache.cache.get', side_effect=ConnectionError('Redis down')):
            throttle = UserBurstRateThrottle()
            anon = rf.get('/api/auth/me/', REMOTE_ADDR='10.10.2.1')
            anon.user_id = None
            self.assertTrue(throttle.allow_request(anon, None))
            self.assertIsNone(throttle.get_cache_key(anon, None))

            u1_a = rf.get('/api/auth/me/', REMOTE_ADDR='10.10.2.1')
            u1_a.user_id = 'uid-alpha'
            u1_b = rf.get('/api/auth/me/', REMOTE_ADDR='10.10.2.2')
            u1_b.user_id = 'uid-alpha'
            u1_c = rf.get('/api/auth/me/', REMOTE_ADDR='10.10.2.3')
            u1_c.user_id = 'uid-alpha'
            self.assertTrue(throttle.allow_request(u1_a, None))
            self.assertTrue(throttle.allow_request(u1_b, None))
            self.assertFalse(throttle.allow_request(u1_c, None))

    def test_unauthenticated_endpoints_rate_limited_with_429_and_retry_after(self):
        client = Client()
        with patch.dict(
            os.environ,
            {
                'AUTH_SESSION_RATE_LIMIT': '2/min',
                'PUBLIC_STATUS_RATE_LIMIT': '2/min',
                'HEALTH_RATE_LIMIT': '2/min',
                'HEALTH_DEEP_RATE_LIMIT': '1/min',
                'API_IP_RATE_LIMIT': '100/min',
            },
        ), patch('django.core.cache.cache.get', side_effect=ConnectionError('Redis down')):
            # /api/auth/session/
            s1 = client.post('/api/auth/session/', data='{}', content_type='application/json', REMOTE_ADDR='10.20.0.1')
            s2 = client.post('/api/auth/session/', data='{}', content_type='application/json', REMOTE_ADDR='10.20.0.1')
            s3 = client.post('/api/auth/session/', data='{}', content_type='application/json', REMOTE_ADDR='10.20.0.1')
            self.assertEqual(s1.status_code, 400)
            self.assertEqual(s2.status_code, 400)
            self.assertEqual(s3.status_code, 429)
            self.assertIn('Retry-After', s3)
            self.assertEqual(s3.json()['code'], 'RATE_LIMITED')

            # /api/status
            st1 = client.get('/api/status', REMOTE_ADDR='10.20.0.2')
            st2 = client.get('/api/status', REMOTE_ADDR='10.20.0.2')
            st3 = client.get('/api/status', REMOTE_ADDR='10.20.0.2')
            self.assertEqual(st1.status_code, 200)
            self.assertEqual(st2.status_code, 200)
            self.assertEqual(st3.status_code, 429)
            self.assertIn('Retry-After', st3)

            # /api/health and /api/health?deep=true
            h1 = client.get('/api/health', REMOTE_ADDR='10.20.0.3')
            h2 = client.get('/api/health', REMOTE_ADDR='10.20.0.3')
            h3 = client.get('/api/health', REMOTE_ADDR='10.20.0.3')
            self.assertEqual(h1.status_code, 200)
            self.assertEqual(h2.status_code, 200)
            self.assertEqual(h3.status_code, 429)

            with patch('apps.core.redis_client.get_redis', return_value=None), \
                 patch('apps.core.firebase_auth._get_firebase_app', return_value=None):
                hd1 = client.get('/api/health?deep=true', REMOTE_ADDR='10.20.0.4')
                hd2 = client.get('/api/health?deep=true', REMOTE_ADDR='10.20.0.4')
            self.assertEqual(hd1.status_code, 200)
            self.assertEqual(hd2.status_code, 429)
            self.assertIn('Retry-After', hd2)

    def test_authenticated_endpoint_enforces_per_ip_burst_limit(self):
        client = Client()
        with self.settings(DEBUG=False), \
             patch.dict(os.environ, {'API_IP_RATE_LIMIT': '2/min', 'API_USER_RATE_LIMIT': '100/min'}), \
             patch('django.core.cache.cache.get', side_effect=ConnectionError('Redis down')), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'burst-user'}), \
             patch('apps.core.firestore_client.get_user', return_value={'githubLogin': 'octo'}):
            r1 = client.get('/api/auth/me/', HTTP_AUTHORIZATION='Bearer tok-a', REMOTE_ADDR='10.30.0.1')
            r2 = client.get('/api/auth/me/', HTTP_AUTHORIZATION='Bearer tok-a', REMOTE_ADDR='10.30.0.1')
            r3 = client.get('/api/auth/me/', HTTP_AUTHORIZATION='Bearer tok-a', REMOTE_ADDR='10.30.0.1')
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 429)
        self.assertIn('Retry-After', r3)


class SecretScrubbingFilterTests(TestCase):
    """Verify SecretScrubbingFilter is installed across loggers and scrubs all sensitive patterns."""

    def test_logging_config_wires_secret_scrubber_across_handler_and_loggers(self):
        from django.conf import settings
        self.assertIn('secret_scrubber', settings.LOGGING['filters'])
        self.assertIn('secret_scrubber', settings.LOGGING['handlers']['console']['filters'])
        for logger_name in ('apps', 'codesentinel.timing', 'codesentinel.security', 'django'):
            self.assertIn('secret_scrubber', settings.LOGGING['loggers'][logger_name]['filters'])
        self.assertIn('secret_scrubber', settings.LOGGING['root']['filters'])

        console_handlers = logging.getLogger('apps').handlers
        self.assertTrue(console_handlers)
        self.assertTrue(
            any(isinstance(f, SecretScrubbingFilter) for h in console_handlers for f in h.filters)
        )

    def test_scrubs_tokens_api_keys_emails_bearer_headers_and_code_snippets(self):
        samples = [
            ('ghp_abc123SECRETtokenXYZ999', 'ghp_abc123'),
            ('github_pat_11ABCDEF0123456789_secret', 'github_pat_11ABCDEF'),
            ('nvapi-AbCdEf1234567890SecretKey', 'nvapi-AbCdEf'),
            ('AIzaSyD1234567890SecretGeminiKey123', 'AIzaSyD1234567890'),
            ('gsk_1234567890AbCdEfGhIj', 'gsk_1234567890'),
            ('sk-proj-1234567890AbCdEfGhIjKlMn', 'sk-proj-1234567890'),
            ('Authorization: Bearer eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig1234567890', 'eyJhbGciOi'),
            ('alice.developer@example.com failed auth', 'alice.developer@example.com'),
            ('rediss://default:superSecretRedisPass@mumbai.upstash.io:6379', 'superSecretRedisPass'),
            ('```python\nsecret_var = "do_not_log_code"\n```', 'do_not_log_code'),
            ('diff --git a/app.py b/app.py\n@@ -1,2 +1,2 @@\n-old_secret()\n+new_secret()', 'old_secret'),
            ('source_code="def leak(): return 42"', 'def leak()'),
        ]
        log_filter = SecretScrubbingFilter()
        for raw, leak_substr in samples:
            rec = logging.LogRecord('apps.core', logging.WARNING, __file__, 1, 'Err: %s', (raw,), None)
            self.assertTrue(log_filter.filter(rec))
            rendered = rec.getMessage()
            self.assertNotIn(leak_substr, rendered, f'Leaked {leak_substr!r} in {rendered!r}')

    def test_preserves_safe_structured_fields_and_scrubs_exc_text(self):
        safe = (
            '[TIMING] POST /api/status status=200 total=1.23ms '
            'request_id=req99 uid_hash=abc123 code=AUTH_TOKEN_EXPIRED'
        )
        self.assertEqual(scrub_log_text(safe), safe)

        log_filter = SecretScrubbingFilter()
        try:
            raise ValueError('Failed for user bob@example.com with ghp_secretToken12345')
        except ValueError:
            import sys
            exc_info = sys.exc_info()
            rec = logging.LogRecord('apps.core', logging.ERROR, __file__, 1, 'Crash', (), exc_info)

        log_filter.filter(rec)
        self.assertNotIn('bob@example.com', rec.exc_text)
        self.assertNotIn('ghp_secretToken12345', rec.exc_text)


class DeploymentConfigAuditTests(TestCase):
    """Audit render.yaml vs .env.example and validate .github/dependabot.yml."""

    def test_render_yaml_has_no_debug_true_or_wildcard_hosts(self):
        if not RENDER_YAML_PATH.is_file():
            self.skipTest('render.yaml not present inside backend container context')
        content = RENDER_YAML_PATH.read_text(encoding='utf-8')
        parsed = _load_yaml_or_none(RENDER_YAML_PATH)
        if parsed is not None:
            services = parsed.get('services', [])
            backend = next(s for s in services if s.get('name') == 'CodeSentinel-1')
            env_map = {e['key']: e for e in backend.get('envVars', [])}
            self.assertEqual(env_map['DJANGO_DEBUG'].get('value'), 'False')
            self.assertNotIn('*', env_map['DJANGO_ALLOWED_HOSTS'].get('value', ''))
            self.assertNotIn('*', env_map['CORS_ALLOWED_ORIGINS'].get('value', ''))
            self.assertTrue(env_map['DJANGO_SECRET_KEY'].get('generateValue'))
            for secret_key in (
                'FIREBASE_ADMIN_SDK_JSON', 'NVIDIA_API_KEY', 'GEMINI_API_KEY',
                'GROQ_API_KEY', 'FIELD_ENCRYPTION_KEY', 'GITHUB_CLIENT_SECRET', 'REDIS_URL',
            ):
                self.assertIs(env_map[secret_key].get('sync'), False)
        else:
            self.assertIn('DJANGO_DEBUG', content)
            self.assertIn('value: "False"', content)

    def test_render_yaml_env_names_against_env_example(self):
        if not RENDER_YAML_PATH.is_file() or not ENV_EXAMPLE_PATH.is_file():
            self.skipTest('repo-root env files not present inside backend container context')
        env_example_keys = set(
            re.findall(r'^#?\s*([A-Z][A-Z0-9_]+)=', ENV_EXAMPLE_PATH.read_text(encoding='utf-8'), re.MULTILINE)
        )
        render_keys = set(
            re.findall(r'-\s+key:\s+([A-Z][A-Z0-9_]+)', RENDER_YAML_PATH.read_text(encoding='utf-8'))
        )
        # Every secret/integration key in render.yaml (excluding Render runtime/CORS/Gunicorn keys)
        # must correspond to documented keys in .env.example.
        render_only_expected = {'CORS_ALLOWED_ORIGINS', 'GUNICORN_WORKERS', 'GUNICORN_THREADS', 'NODE_VERSION'}
        unexpected = render_keys - env_example_keys - render_only_expected
        self.assertEqual(unexpected, set())

    def test_dependabot_yaml_valid_and_ignores_semver_major(self):
        if not DEPENDABOT_PATH.is_file():
            self.skipTest('.github/dependabot.yml not present inside backend container context')
        raw = DEPENDABOT_PATH.read_text(encoding='utf-8')
        parsed = _load_yaml_or_none(DEPENDABOT_PATH)
        if parsed is not None:
            self.assertEqual(parsed.get('version'), 2)
            updates = parsed.get('updates', [])
            ecosystems_checked = set()
            for entry in updates:
                eco = entry.get('package-ecosystem')
                if eco in ('npm', 'pip', 'docker'):
                    ecosystems_checked.add((eco, entry.get('directory')))
                    ignores = entry.get('ignore', [])
                    self.assertTrue(
                        any(
                            ig.get('dependency-name') == '*'
                            and 'version-update:semver-major' in ig.get('update-types', [])
                            for ig in ignores
                        ),
                        f'Missing semver-major ignore rule for {eco}:{entry.get("directory")}',
                    )
            self.assertEqual(
                ecosystems_checked,
                {
                    ('npm', '/frontend'),
                    ('npm', '/infra'),
                    ('pip', '/backend'),
                    ('docker', '/backend'),
                    ('docker', '/frontend'),
                },
            )
        else:
            self.assertEqual(raw.count('version-update:semver-major'), 5)


class StrictApiValidationAuthThrottleAndRedactionTests(TestCase):
    """Verify strict schema validation, auth/ownership guards, rate limits, and error redaction."""

    def setUp(self):
        from apps.core.throttling import (
            AIGenerationIPHourlyThrottle,
            AuthDataIPThrottle,
            AuthDataUserThrottle,
        )
        IPBurstRateThrottle.clear_fallback_history()
        UserBurstRateThrottle.clear_fallback_history()
        ResilientRateThrottle.clear_fallback_history()
        AIGenerationHourlyThrottle.clear_fallback_history()
        AIGenerationDailyThrottle.clear_fallback_history()
        AIGenerationIPHourlyThrottle.clear_fallback_history()
        AuthDataUserThrottle.clear_fallback_history()
        AuthDataIPThrottle.clear_fallback_history()
        PublicEndpointRateLimitMiddleware.clear_fallback_history()

    def tearDown(self):
        self.setUp()

    def test_auth_data_endpoints_enforce_user_and_ip_throttles_when_redis_down(self):
        client = Client()
        with self.settings(DEBUG=False), \
             patch.dict(os.environ, {'AUTH_DATA_USER_RATE_LIMIT': '2/hour', 'AUTH_DATA_IP_RATE_LIMIT': '10/hour'}), \
             patch('django.core.cache.cache.get', side_effect=ConnectionError('Redis down')), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'data-u1'}), \
             patch('apps.core.firestore_client.save_consent_record', return_value=True):
            r1 = client.post(
                '/api/auth/data/consent/',
                data=json.dumps({'essential': True, 'functional': False, 'analytics': False}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-d1',
                REMOTE_ADDR='10.40.0.1',
            )
            r2 = client.post(
                '/api/auth/data/consent/',
                data=json.dumps({'essential': True, 'functional': True, 'analytics': False}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-d1',
                REMOTE_ADDR='10.40.0.1',
            )
            r3 = client.post(
                '/api/auth/data/consent/',
                data=json.dumps({'essential': True}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-d1',
                REMOTE_ADDR='10.40.0.1',
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r3.status_code, 429)
        self.assertEqual(r3.json()['code'], 'RATE_LIMITED')
        self.assertIn('Retry-After', r3)

    def test_ai_ip_hourly_throttle_blocks_multi_user_abuse_when_redis_down(self):
        client = Client()
        with self.settings(DEBUG=False), \
             patch.dict(
                 os.environ,
                 {
                     'AI_RATE_LIMIT_HOURLY': '100/hour',
                     'AI_RATE_LIMIT_DAILY': '100/day',
                     'AI_IP_RATE_LIMIT_HOURLY': '2/hour',
                 },
             ), \
             patch('django.core.cache.cache.get', side_effect=ConnectionError('Redis down')), \
             patch(
                 'apps.core.firebase_auth.verify_firebase_token',
                 side_effect=lambda tok, check_revoked=False: {'uid': tok},
             ), \
             patch('apps.core.firestore_client.get_github_token', return_value=None):
            for idx, uid in enumerate(('u-rot-1', 'u-rot-2', 'u-rot-3'), start=1):
                resp = client.post(
                    '/api/pr-review/analyze/',
                    data=json.dumps({'repo': 'octo/app', 'pr_number': idx, 'ai_consent': True}),
                    content_type='application/json',
                    HTTP_AUTHORIZATION=f'Bearer {uid}',
                    REMOTE_ADDR='10.41.0.99',
                )
                if idx < 3:
                    self.assertEqual(resp.status_code, 401)
                else:
                    self.assertEqual(resp.status_code, 429)
                    self.assertIn('Retry-After', resp)

    def test_resilient_throttle_fails_open_on_invalid_rate_config(self):
        rf = RequestFactory()
        req = rf.get('/api/auth/me/', REMOTE_ADDR='10.42.0.1')
        req.user_id = 'u-bad-rate'
        with patch.dict(os.environ, {'API_IP_RATE_LIMIT': 'not-a-rate'}), \
             patch('django.core.cache.cache.get', side_effect=ConnectionError('Redis down')):
            throttle = IPBurstRateThrottle()
            self.assertTrue(throttle.allow_request(req, None))

    def test_error_redaction_on_drf_500_health_deep_and_feature_views(self):
        from rest_framework.exceptions import APIException

        with self.settings(DEBUG=False):
            drf_500 = custom_exception_handler(APIException('secret /srv/backend/settings.py password=123'), {})
            self.assertEqual(drf_500.status_code, 500)
            self.assertEqual(drf_500.data['code'], 'INTERNAL_ERROR')
            self.assertEqual(drf_500.data['message'], 'An internal server error occurred.')
            self.assertNotIn('/srv/backend', str(drf_500.data))

        client = Client()
        broken_redis = type('BrokenRedis', (), {'ping': lambda self: (_ for _ in ()).throw(
            RuntimeError('rediss://default:superSecret@host:6379 failed')
        )})()
        with self.settings(DEBUG=False), \
             patch('apps.core.redis_client.get_redis', return_value=broken_redis), \
             patch('apps.core.firebase_auth._get_firebase_app', side_effect=RuntimeError('/etc/sa.json broken')):
            health_resp = client.get('/api/health?deep=true', REMOTE_ADDR='10.43.0.1')
        self.assertEqual(health_resp.status_code, 200)
        health_json = health_resp.json()
        self.assertEqual(health_json['status'], 'degraded')
        self.assertEqual(health_json['checks']['redis']['message'], 'Connectivity check failed.')
        self.assertEqual(health_json['checks']['firebase']['message'], 'Connectivity check failed.')
        self.assertNotIn('superSecret', health_resp.content.decode('utf-8'))
        self.assertNotIn('/etc/sa.json', health_resp.content.decode('utf-8'))

        # Feature view JSON & SSE 500 errors must redact internal trace/path strings when DEBUG=False
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value={'uid': 'u-err'}), \
             patch('apps.core.firestore_client.get_github_token', return_value='gho_ok'), \
             patch('apps.core.firestore_client.update_job_status') as mock_job_status, \
             patch(
                 'apps.pr_review.services.analyze_pr',
                 side_effect=RuntimeError('Internal crash in /app/secrets/key.pem token=ghp_secret123'),
             ):
            json_err = client.post(
                '/api/pr-review/analyze/',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 4, 'ai_consent': True}),
                content_type='application/json',
                HTTP_AUTHORIZATION='Bearer tok-err',
                REMOTE_ADDR='10.43.0.2',
            )
            sse_err = client.post(
                '/api/pr-review/analyze/?stream=true',
                data=json.dumps({'repo': 'octo/app', 'pr_number': 4, 'ai_consent': True}),
                content_type='application/json',
                HTTP_ACCEPT='text/event-stream, application/json',
                HTTP_AUTHORIZATION='Bearer tok-err',
                REMOTE_ADDR='10.43.0.2',
            )
        self.assertEqual(json_err.status_code, 500)
        self.assertEqual(json_err.json()['error'], 'An internal server error occurred.')
        self.assertNotIn('/app/secrets', json_err.content.decode('utf-8'))
        self.assertNotIn('ghp_secret123', json_err.content.decode('utf-8'))
        # Stored job error message must also be redacted
        last_status_call = mock_job_status.call_args_list[-1]
        self.assertNotIn('/app/secrets', str(last_status_call))
        self.assertNotIn('ghp_secret123', str(last_status_call))

        sse_body = b''.join(sse_err.streaming_content).decode('utf-8')
        self.assertIn('An internal server error occurred.', sse_body)
        self.assertNotIn('/app/secrets', sse_body)
        self.assertNotIn('ghp_secret123', sse_body)

    def test_create_session_fails_closed_when_firebase_unavailable_and_debug_false(self):
        client = Client()
        with self.settings(DEBUG=False), \
             patch('apps.core.firebase_auth.verify_firebase_token', return_value=None):
            resp = client.post(
                '/api/auth/session/',
                data=json.dumps({'firebase_token': 'some-token', 'github_token': 'gho_123'}),
                content_type='application/json',
                REMOTE_ADDR='10.44.0.1',
            )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()['code'], 'AUTH_UNAVAILABLE')

