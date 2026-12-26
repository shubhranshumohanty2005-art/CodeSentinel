# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
# Proprietary and confidential. See LICENSE and TERMS.md.

"""
Django settings for CodeSentinel project.
"""
import logging
import os
from pathlib import Path
import re
import sys
from django.core.exceptions import RequestDataTooBig
from django.http import JsonResponse
from django.middleware.gzip import GZipMiddleware
from django.middleware.http import ConditionalGetMiddleware

BASE_DIR = Path(__file__).resolve().parent.parent
APP_VERSION = '1.4.2'

# Load environment variables from root project directory (local dev only; skipped in Docker/Render)
env_path = BASE_DIR.parent / '.env'
if env_path.is_file():
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=env_path)

SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'dev-secret-key-change-in-production')
DEBUG = os.getenv('DJANGO_DEBUG', 'False').lower() in ('true', '1', 'yes')
if not DEBUG and (not SECRET_KEY or SECRET_KEY == 'dev-secret-key-change-in-production'):
    logging.getLogger('codesentinel.security').warning(
        'DJANGO_SECRET_KEY is using the development fallback while DEBUG=False.'
    )

_raw_allowed_hosts = os.getenv('DJANGO_ALLOWED_HOSTS', '*' if DEBUG else 'localhost,127.0.0.1')
_parsed_hosts = [h.strip() for h in _raw_allowed_hosts.split(',') if h.strip()]
if not DEBUG:
    _safe_hosts = [h for h in _parsed_hosts if '*' not in h]
    if len(_safe_hosts) != len(_parsed_hosts):
        logging.getLogger('codesentinel.security').warning(
            'Wildcard entries in DJANGO_ALLOWED_HOSTS are disallowed when DEBUG=False and were stripped.'
        )
    ALLOWED_HOSTS = _safe_hosts or ['localhost', '127.0.0.1']
else:
    ALLOWED_HOSTS = _parsed_hosts or ['*']

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.auth',
    'rest_framework',
    'corsheaders',
    'apps.core',
    'apps.ai',
    'apps.agents',
    'apps.github_integration',
    'apps.pr_review',
    'apps.docs_generator',
    'apps.bug_triage',
    'apps.test_scaffolding',
    'apps.security_scan',
    'apps.dep_health',
    'apps.coverage_gap',
    'apps.breaking_change',
]

MIDDLEWARE = [
    'apps.core.timing.TimingMiddleware',
    'codesentinel.settings.SSEAwareGZipMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'codesentinel.settings.ApiSecurityHeadersMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'apps.core.origin_guard.EdgeOriginVerifyMiddleware',
    'django.middleware.common.CommonMiddleware',
    'codesentinel.settings.SSEAwareConditionalGetMiddleware',
    'codesentinel.settings.JsonErrorHardeningMiddleware',
    'apps.core.injection_guard.RequestInspectionMiddleware',
    'apps.core.firebase_auth.FirebaseAuthMiddleware',
    'apps.core.throttling.PublicEndpointRateLimitMiddleware',
    'apps.core.throttling.GlobalApiRateLimitMiddleware',
]


class SSEAwareGZipMiddleware(GZipMiddleware):
    """Compress non-streaming responses >= 200 bytes while preserving SSE streaming."""

    def process_response(self, request, response):
        if getattr(response, 'streaming', False) or (
            response.get('Content-Type', '').startswith('text/event-stream')
        ):
            return response
        return super().process_response(request, response)


class SSEAwareConditionalGetMiddleware(ConditionalGetMiddleware):
    """Bypass conditional GET/ETag handling on streaming SSE responses."""

    def process_response(self, request, response):
        if getattr(response, 'streaming', False) or (
            response.get('Content-Type', '').startswith('text/event-stream')
        ):
            return response
        return super().process_response(request, response)

def _env_int(name, default):
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def _env_bool(name, default):
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ('true', '1', 'yes')


TESTING = 'test' in sys.argv or _env_bool('DJANGO_TESTING', False)


# Security Headers (CSP, HSTS, X-Frame-Options, Cookies)
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SECURE_REFERRER_POLICY = 'strict-origin-when-cross-origin'
SECURE_CROSS_ORIGIN_OPENER_POLICY = 'same-origin'
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = 'Lax'
MAX_BODY_BYTES = _env_int('MAX_BODY_BYTES', 1024 * 1024)
DATA_UPLOAD_MAX_MEMORY_SIZE = _env_int('DATA_UPLOAD_MAX_MEMORY_SIZE', MAX_BODY_BYTES)
FILE_UPLOAD_MAX_MEMORY_SIZE = _env_int('FILE_UPLOAD_MAX_MEMORY_SIZE', MAX_BODY_BYTES)
if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_HSTS_SECONDS = 63072000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
# CSP for the API endpoints (mostly to prevent execution if someone opens an API URL in browser)
CSP_DEFAULT_SRC = ("'none'",)
CSP_STYLE_SRC = ("'self'",)
CSP_SCRIPT_SRC = ("'none'",)
PERMISSIONS_POLICY = (
    'camera=(), microphone=(), geolocation=(), payment=(), usb=(), '
    'magnetometer=(), gyroscope=(), accelerometer=()'
)


class ApiSecurityHeadersMiddleware:
    """Emit security headers (CSP, COOP, CORP, Permissions-Policy, Referrer-Policy) on responses."""

    def __init__(self, get_response):
        self.get_response = get_response
        self._csp_header = '; '.join([
            f"default-src {' '.join(CSP_DEFAULT_SRC)}",
            f"style-src {' '.join(CSP_STYLE_SRC)}",
            f"script-src {' '.join(CSP_SCRIPT_SRC)}",
            "frame-ancestors 'none'",
            "base-uri 'none'",
            "form-action 'none'",
        ])

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault('Content-Security-Policy', self._csp_header)
        response.setdefault('Cross-Origin-Opener-Policy', SECURE_CROSS_ORIGIN_OPENER_POLICY)
        response.setdefault(
            'Cross-Origin-Resource-Policy',
            'cross-origin' if request.path.startswith('/api/') else 'same-origin',
        )
        response.setdefault('Permissions-Policy', PERMISSIONS_POLICY)
        response.setdefault('Referrer-Policy', SECURE_REFERRER_POLICY)
        return response


class JsonErrorHardeningMiddleware:
    """Return safe JSON errors (no HTML or stack traces) for oversized payloads and unhandled errors."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        max_bytes = DATA_UPLOAD_MAX_MEMORY_SIZE
        if max_bytes is not None:
            content_length = request.META.get('CONTENT_LENGTH')
            if content_length:
                try:
                    if int(content_length) > max_bytes:
                        return JsonResponse(
                            {
                                'error': True,
                                'code': 'PAYLOAD_TOO_LARGE',
                                'message': 'Request payload exceeds maximum allowed size.',
                                'status_code': 413,
                            },
                            status=413,
                        )
                except (TypeError, ValueError):
                    pass

        response = self.get_response(request)
        from django.conf import settings as django_settings
        if (
            not django_settings.DEBUG
            and request.path.startswith('/api/')
            and response.status_code == 404
            and 'text/html' in response.get('Content-Type', '')
        ):
            return JsonResponse(
                {'error': True, 'message': 'Not found.', 'status_code': 404},
                status=404,
            )
        return response

    def process_exception(self, request, exception):
        if isinstance(exception, RequestDataTooBig):
            return JsonResponse(
                {
                    'error': True,
                    'code': 'PAYLOAD_TOO_LARGE',
                    'message': 'Request payload exceeds maximum allowed size.',
                    'status_code': 413,
                },
                status=413,
            )
        from django.conf import settings as django_settings
        if not django_settings.DEBUG:
            logging.getLogger('apps.core').exception(
                'Unhandled server exception on %s %s', request.method, request.path
            )
            return JsonResponse(
                {
                    'error': True,
                    'message': 'An internal server error occurred.',
                    'status_code': 500,
                },
                status=500,
            )
        return None

ROOT_URLCONF = 'codesentinel.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
            ],
        },
    },
]

WSGI_APPLICATION = 'codesentinel.wsgi.application'

# No traditional DB — using Firebase Firestore
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'db.sqlite3',
    }
}

# CORS — production defaults strictly to the deployed Vercel origin (never localhost)
_DEFAULT_ALLOWED_ORIGIN = 'https://code-sentinel-seven.vercel.app'
ALLOWED_ORIGIN = os.getenv('ALLOWED_ORIGIN', _DEFAULT_ALLOWED_ORIGIN).strip() or _DEFAULT_ALLOWED_ORIGIN
if not DEBUG and '*' in ALLOWED_ORIGIN:
    logging.getLogger('codesentinel.security').warning(
        'Wildcard ALLOWED_ORIGIN is disallowed when DEBUG=False and was reset to the default origin.'
    )
    ALLOWED_ORIGIN = _DEFAULT_ALLOWED_ORIGIN
_default_prod_cors_origins = [ALLOWED_ORIGIN]
_cors_origins_env = os.getenv('CORS_ALLOWED_ORIGINS', '').strip()
if _cors_origins_env:
    CORS_ALLOW_ALL_ORIGINS = False
    _parsed_cors = [o.strip() for o in _cors_origins_env.split(',') if o.strip()]
    if not DEBUG:
        _safe_cors = [o for o in _parsed_cors if '*' not in o]
        if len(_safe_cors) != len(_parsed_cors):
            logging.getLogger('codesentinel.security').warning(
                'Wildcard entries in CORS_ALLOWED_ORIGINS are disallowed when DEBUG=False and were stripped.'
            )
        if not _safe_cors:
            _safe_cors = list(_default_prod_cors_origins)
        elif ALLOWED_ORIGIN != _DEFAULT_ALLOWED_ORIGIN and ALLOWED_ORIGIN not in _safe_cors:
            _safe_cors.append(ALLOWED_ORIGIN)
        CORS_ALLOWED_ORIGINS = _safe_cors
    else:
        if '*' in _parsed_cors:
            CORS_ALLOW_ALL_ORIGINS = True
        CORS_ALLOWED_ORIGINS = [o for o in _parsed_cors if '*' not in o]
        if ALLOWED_ORIGIN != _DEFAULT_ALLOWED_ORIGIN and '*' not in ALLOWED_ORIGIN and (
            ALLOWED_ORIGIN not in CORS_ALLOWED_ORIGINS
        ):
            CORS_ALLOWED_ORIGINS.append(ALLOWED_ORIGIN)
elif DEBUG:
    CORS_ALLOW_ALL_ORIGINS = True
else:
    CORS_ALLOW_ALL_ORIGINS = False
    CORS_ALLOWED_ORIGINS = list(_default_prod_cors_origins)
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_HEADERS = [
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'if-none-match',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-integrity-token',
    'x-requested-with',
]
CORS_EXPOSE_HEADERS = [
    'Server-Timing',
    'X-Response-Time-Ms',
    'X-Cache-Status',
    'X-Request-ID',
    'Retry-After',
    'ETag',
    'X-RateLimit-Limit',
    'X-RateLimit-Remaining',
    'X-RateLimit-Reset',
    'X-Integrity-Token',
]
if not CORS_ALLOW_ALL_ORIGINS:
    CSRF_TRUSTED_ORIGINS = CORS_ALLOWED_ORIGINS

# Trusted edge/load-balancer proxy hops for client IP resolution (Cloudflare + Render = 3 hops in production)
try:
    THROTTLE_TRUSTED_PROXIES = max(0, int(os.getenv('THROTTLE_TRUSTED_PROXIES', '3' if not DEBUG else '0')))
except ValueError:
    THROTTLE_TRUSTED_PROXIES = 3 if not DEBUG else 0

# REST Framework
REST_FRAMEWORK = {
    'NUM_PROXIES': THROTTLE_TRUSTED_PROXIES or None,
    'DEFAULT_AUTHENTICATION_CLASSES': [],
    'DEFAULT_PERMISSION_CLASSES': [],
    'DEFAULT_THROTTLE_CLASSES': [
        'apps.core.throttling.IPBurstRateThrottle',
        'apps.core.throttling.UserBurstRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'ip_burst': os.getenv('API_IP_RATE_LIMIT', '120/min'),
        'user_burst': os.getenv('API_USER_RATE_LIMIT', '120/min'),
        'ai_hourly': os.getenv('AI_RATE_LIMIT_HOURLY', '10/hour'),
        'ai_daily': os.getenv('AI_RATE_LIMIT_DAILY', '25/day'),
    },
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ],
    'DEFAULT_PARSER_CLASSES': [
        'rest_framework.parsers.JSONParser',
    ],
    'EXCEPTION_HANDLER': 'apps.core.exceptions.custom_exception_handler',
}

# Redis and Caching
REDIS_URL = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
UPSTASH_REDIS_REST_URL = os.getenv('UPSTASH_REDIS_REST_URL', '')
UPSTASH_REDIS_REST_TOKEN = os.getenv('UPSTASH_REDIS_REST_TOKEN', '')

# Sliding-window rate-limit tiers
RL_GLOBAL_PER_MIN = _env_int('RL_GLOBAL_PER_MIN', 100)
RL_AUTH_PER_MIN = _env_int('RL_AUTH_PER_MIN', 5)
RL_EXPENSIVE_PER_MIN = _env_int('RL_EXPENSIVE_PER_MIN', 8)
RL_PUBLIC_PER_MIN = _env_int('RL_PUBLIC_PER_MIN', 60)
RL_WEBHOOK_PER_MIN = _env_int('RL_WEBHOOK_PER_MIN', 30)
RL_EXPENSIVE_DAILY_PER_USER = _env_int('RL_EXPENSIVE_DAILY_PER_USER', 100)
RL_BOT_EXPENSIVE_PER_MIN = _env_int('RL_BOT_EXPENSIVE_PER_MIN', 2)

# Anti-clone defenses (defaults enforce in production; unit tests override explicitly)
REQUIRE_CLIENT_INTEGRITY = _env_bool('REQUIRE_CLIENT_INTEGRITY', not TESTING)
CLIENT_INTEGRITY_TTL_SECONDS = _env_int('CLIENT_INTEGRITY_TTL_SECONDS', 15 * 60)
CLIENT_INTEGRITY_REFRESH_WINDOW_SECONDS = _env_int('CLIENT_INTEGRITY_REFRESH_WINDOW_SECONDS', 5 * 60)
CLIENT_INTEGRITY_SECRET = os.getenv('CLIENT_INTEGRITY_SECRET', '')
ENABLE_BOT_HEURISTICS = _env_bool('ENABLE_BOT_HEURISTICS', not TESTING)
ENABLE_OUTPUT_WATERMARK = _env_bool('ENABLE_OUTPUT_WATERMARK', not TESTING)
HONEYPOT_BAN_SECONDS = _env_int('HONEYPOT_BAN_SECONDS', 3600)
AI_OUTPUT_DAILY_CHARS_PER_USER = _env_int('AI_OUTPUT_DAILY_CHARS_PER_USER', 200000)

CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': REDIS_URL,
    }
}

# Firebase
FIREBASE_PROJECT_ID = os.getenv('FIREBASE_PROJECT_ID', '')
FIREBASE_ADMIN_SDK_JSON_PATH = os.getenv('FIREBASE_ADMIN_SDK_JSON_PATH', '')
FIREBASE_ADMIN_SDK_JSON = os.getenv('FIREBASE_ADMIN_SDK_JSON', '')  # Raw JSON string (for Render)
FIREBASE_RTDB_URL = os.getenv('FIREBASE_RTDB_URL', '')

# AI Provider Keys
NVIDIA_API_KEY = os.getenv('NVIDIA_API_KEY', '')
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
GROQ_API_KEY = os.getenv('GROQ_API_KEY', '')

# Per-provider daily AI quota caps
AI_CAP_NVIDIA_DAILY = _env_int('AI_CAP_NVIDIA_DAILY', 150)
AI_CAP_GEMINI_DAILY = _env_int('AI_CAP_GEMINI_DAILY', 150)
AI_CAP_GROQ_DAILY = _env_int('AI_CAP_GROQ_DAILY', 100)
try:
    _raw_warning_ratio = float(os.getenv('AI_QUOTA_WARNING_RATIO', '0.8'))
    AI_QUOTA_WARNING_RATIO = _raw_warning_ratio if 0.0 < _raw_warning_ratio <= 1.0 else 0.8
except (TypeError, ValueError):
    AI_QUOTA_WARNING_RATIO = 0.8

# GitHub
GITHUB_CLIENT_ID = os.getenv('GITHUB_CLIENT_ID', '')
GITHUB_CLIENT_SECRET = os.getenv('GITHUB_CLIENT_SECRET', '')
GITHUB_WEBHOOK_SECRET = os.getenv('GITHUB_WEBHOOK_SECRET', '')

# Encryption
FIELD_ENCRYPTION_KEY = os.getenv('FIELD_ENCRYPTION_KEY', '')

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_TZ = True
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
TEST_RUNNER = 'codesentinel.test_runner.CodeSentinelTestRunner'

_log_format = os.getenv('LOG_FORMAT', 'simple' if DEBUG else 'json').lower()
_default_formatter = 'json' if _log_format == 'json' else 'simple'

_FENCED_CODE_RE = re.compile(r'```[\s\S]*?```')
_DIFF_BLOCK_RE = re.compile(r'(?:^|\n)(?:diff --git[^\n]*|@@\s*-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s*@@)[\s\S]*')
_LABELED_CODE_RE = re.compile(
    r'((?:source_?code|code_?snippet|file_?content|raw_?code|patch|diff)\s*[:=]\s*)'
    r'(?:"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|"[^"\n]{15,}"|\'[^\'\n]{15,}\'|[^\n]{30,})',
    re.IGNORECASE,
)
_MULTILINE_CODE_RE = re.compile(
    r'(?:^[ \t]*(?:def\s+\w+\s*\(|async\s+def\s+|class\s+\w+|function\s+\w+\s*\(|'
    r'export\s+(?:default\s+)?(?:function|const|class)|import\s+[\w{},\s*]+\s+from\s+|'
    r'from\s+[\w.]+\s+import\s+)[^\n]*\n?){2,}',
    re.MULTILINE,
)
_URL_CREDS_RE = re.compile(r'((?:rediss?|https?|postgres(?:ql)?)://[^:\s/@]+:)([^@\s/]+)(@)', re.IGNORECASE)
_BEARER_RE = re.compile(r'\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{6,}', re.IGNORECASE)
_AUTH_HDR_RE = re.compile(
    r'\b(Authorization|X-Firebase-Token|X-GitHub-Token)\s*[:=]\s*[^\s,;}\]]+',
    re.IGNORECASE,
)
_GH_TOKEN_RE = re.compile(r'\b(?:github_pat_[A-Za-z0-9_]{10,}|gh[pousr]_[A-Za-z0-9._-]{8,})')
_API_KEY_RE = re.compile(
    r'\b(?:nvapi-[A-Za-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{16,}|gsk_[A-Za-z0-9]{12,}|'
    r'sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,})\b'
)
_KV_SECRET_RE = re.compile(
    r'((?:api_?key|secret_?key|access_?token|refresh_?token|github_?token|firebase_?token|'
    r'client_?secret|private_?key|password|passwd|field_encryption_key)\s*[:=]\s*[\'"]?)[^\s,\'"&}\]]+',
    re.IGNORECASE,
)
_JWT_RE = re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b')
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')


def scrub_log_text(text):
    """Redact tokens, API keys, emails, Bearer headers, URL credentials, and code snippets."""
    if not text:
        return text
    cleaned = str(text)
    cleaned = _FENCED_CODE_RE.sub('[CODE_REDACTED]', cleaned)
    cleaned = _DIFF_BLOCK_RE.sub('\n[CODE_REDACTED]', cleaned)
    cleaned = _LABELED_CODE_RE.sub(r'\1[CODE_REDACTED]', cleaned)
    cleaned = _MULTILINE_CODE_RE.sub('[CODE_REDACTED]\n', cleaned)
    cleaned = _URL_CREDS_RE.sub(r'\1[REDACTED]\3', cleaned)
    cleaned = _AUTH_HDR_RE.sub(r'\1: [REDACTED]', cleaned)
    cleaned = _BEARER_RE.sub(r'\1 [REDACTED]', cleaned)
    cleaned = _GH_TOKEN_RE.sub('[GH_TOKEN_REDACTED]', cleaned)
    cleaned = _API_KEY_RE.sub('[API_KEY_REDACTED]', cleaned)
    cleaned = _KV_SECRET_RE.sub(r'\1[REDACTED]', cleaned)
    cleaned = _JWT_RE.sub('[JWT_REDACTED]', cleaned)
    cleaned = _EMAIL_RE.sub('[EMAIL_REDACTED]', cleaned)
    return cleaned


class SecretScrubbingFilter(logging.Filter):
    """Python logging.Filter that scrubs secrets, PII, and code snippets before emission."""

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        record.msg = scrub_log_text(msg)
        record.args = ()
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = scrub_log_text(logging.Formatter().formatException(record.exc_info))
            except Exception:
                record.exc_text = None
        elif record.exc_text:
            record.exc_text = scrub_log_text(record.exc_text)
        path_val = getattr(record, 'path', None)
        if isinstance(path_val, str):
            record.path = scrub_log_text(path_val)
        return True


# Structured stdout logging so startup diagnostics (e.g. Firebase credential source)
# and per-request timing logs appear in Docker, Cloud Run, and Render container logs.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'secret_scrubber': {
            '()': 'codesentinel.settings.SecretScrubbingFilter',
        },
    },
    'formatters': {
        'simple': {
            'format': '%(levelname)s %(name)s: %(message)s',
        },
        'json': {
            '()': 'apps.core.logging_utils.JsonLogFormatter',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': _default_formatter,
            'filters': ['secret_scrubber'],
        },
    },
    'root': {
        'handlers': ['console'],
        'level': os.getenv('DJANGO_LOG_LEVEL', 'WARNING'),
        'filters': ['secret_scrubber'],
    },
    'loggers': {
        'apps': {
            'handlers': ['console'],
            'level': os.getenv('DJANGO_LOG_LEVEL', 'INFO'),
            'filters': ['secret_scrubber'],
            'propagate': False,
        },
        'codesentinel.timing': {
            'handlers': ['console'],
            'level': os.getenv('DJANGO_LOG_LEVEL', 'INFO'),
            'filters': ['secret_scrubber'],
            'propagate': False,
        },
        'codesentinel.security': {
            'handlers': ['console'],
            'level': os.getenv('DJANGO_LOG_LEVEL', 'INFO'),
            'filters': ['secret_scrubber'],
            'propagate': False,
        },
        'django': {
            'handlers': ['console'],
            'level': os.getenv('DJANGO_FRAMEWORK_LOG_LEVEL', 'WARNING'),
            'filters': ['secret_scrubber'],
            'propagate': False,
        },
    },
}
