# CodeSentinel — Production Rate Limiting & Abuse Protection Plan

## 1. Detected Architecture & Runtime Stack

| Layer | Technology | Hosting | Serves `/api/*`? |
| --- | --- | --- | --- |
| **Frontend SPA** | React 18 + Vite 6 + Tailwind CSS | Vercel Hobby (`https://code-sentinel-seven.vercel.app`) | **No** (`frontend/api/` and `/api/` do not exist; Vercel only serves static SPA assets + `/landing-pages/*` and rewrites routes to `/index.html`) |
| **Backend API** | Django 5.2 + DRF 3.18 + Gunicorn (`gthread`, 2×8 workers) | Render Free (`https://codesentinel-1-w52d.onrender.com`, Cloudflare → Render LB → Gunicorn) | **Yes** — all `/api/*` routes live in `backend/codesentinel/urls.py` |
| **State / Cache / Rate Limit Store** | Upstash Redis (`REDIS_URL` TLS `rediss://...`, optional REST `UPSTASH_REDIS_REST_URL` + `UPSTASH_REDIS_REST_TOKEN`) | Upstash Free (`ap-south-1`) | Yes (sliding window + atomic counters + SWR cache) |
| **Database & Auth** | Firebase Admin SDK (Firestore + RTDB + Firebase Auth `devlog-ai-a07cf`) | Firebase Spark | Server-mediated via Django |
| **External Expensive Resources** | AI chain (`NVIDIA NIM → Gemini → Groq`), GitHub REST API, OSV.dev, npm/PyPI registries | Free tiers | Called by Django backend only |

> **Stack Adaptation Note:** Because the API is served by **Django/DRF on Render** (not Next.js / Vercel Serverless), the shared contract is implemented as the Python module `backend/apps/core/rate_limit.py` (with camelCase aliases exported alongside snake_case Python names). Existing `frontend/vercel.json` headers and `backend/apps/core/throttling.py` trusted-proxy client-IP logic are preserved without regressing prior hardening (`PR #30`–`#46`).

---

## 2. Complete API Route Inventory & Tier Assignment

| # | Route | Method(s) | Handler | Expensive Dependencies | Tier | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `/api/health`, `/api/health/` | `GET`, `HEAD` | `apps.core.views.health_check` | Optional Redis/Firebase on `?deep=true` | `PUBLIC` | `?deep=true` keeps stricter `15/min` cap |
| 2 | `/api/status`, `/api/status/` | `GET`, `HEAD` | `apps.core.views.public_status` | Redis aggregate counters | `PUBLIC` | Cached `max-age=30` |
| 3 | `/api/csp-report`, `/api/csp-report/` | `POST` | `apps.core.views.csp_report_view` | Log write only | `PUBLIC` | Stricter `30/min` & `16 KB` body cap |
| 4 | `/api/jobs/<repo_id>/<job_id>/` | `GET` | `apps.core.views.get_job_status_view` | Redis / Firestore read | `GLOBAL` | Authenticated, uid-scoped |
| 5 | `/api/repos`, `/api/repos/` | `GET` | `apps.github_integration.views.list_repos` | GitHub REST API + SWR Redis | `GLOBAL` | Authenticated, ETag cached |
| 6 | `/api/auth/session/` | `POST` | `apps.core.views.create_session` | Firebase Admin verify, Firestore write, Fernet encrypt, async repo warm | `AUTH` | Per-IP + token/login hash (`RL_AUTH_PER_MIN=5`); keeps `40/min` shared-NAT ceiling |
| 7 | `/api/auth/me/` | `GET` | `apps.core.views.get_current_user` | Firestore L1-cached read | `GLOBAL` | Authenticated |
| 8 | `/api/auth/data/download/` | `GET` | `apps.core.data_views.download_my_data` | 12× parallel Firestore reads | `AUTH` | Sensitive export (`check_revoked=True`) |
| 9 | `/api/auth/data/delete/` | `DELETE` | `apps.core.data_views.delete_my_account` | Firestore + Redis delete + Firebase Auth delete | `AUTH` | Destructive (`check_revoked=True`) |
| 10 | `/api/auth/data/disconnect-github/` | `POST` | `apps.core.data_views.disconnect_github` | Firestore write + cache invalidation | `AUTH` | Sensitive (`check_revoked=True`) |
| 11 | `/api/auth/data/consent/` | `POST` | `apps.core.data_views.save_consent` | Firestore write | `AUTH` | Sensitive, `64 KB` body cap |
| 12 | `/api/pr-review/analyze/` | `POST` | `apps.pr_review.views.analyze_pr_view` | GitHub API + AI chain + Firestore/RTDB | `EXPENSIVE` | AI consent required + daily user cap |
| 13 | `/api/pr-review/post-to-github/` | `POST` | `apps.pr_review.views.post_to_github_view` | GitHub write API | `EXPENSIVE` | `check_revoked=True` |
| 14 | `/api/pr-review/report/<repo_id>/<pr_number>/` | `GET` | `apps.pr_review.views.get_report_view` | Firestore read | `GLOBAL` | Authenticated, uid-scoped |
| 15 | `/api/docs/generate/` | `POST` | `apps.docs_generator.views.generate_docs_view` | GitHub API + AI chain + Firestore/RTDB | `EXPENSIVE` | AI consent required + daily user cap |
| 16 | `/api/docs/commit/` | `POST` | `apps.docs_generator.views.commit_docs_view` | GitHub write API | `EXPENSIVE` | `check_revoked=True` |
| 17 | `/api/bug-triage/analyze/` | `POST` | `apps.bug_triage.views.analyze_issue_view` | GitHub API + AI chain + Firestore/RTDB | `EXPENSIVE` | AI consent required + daily user cap |
| 18 | `/api/bug-triage/apply-labels/` | `POST` | `apps.bug_triage.views.apply_labels_view` | GitHub write API | `EXPENSIVE` | `check_revoked=True` |
| 19 | `/api/test-scaffolding/generate/` | `POST` | `apps.test_scaffolding.views.generate_tests_view` | GitHub API + AI chain + Firestore/RTDB | `EXPENSIVE` | AI consent required + daily user cap |
| 20 | `/api/test-scaffolding/commit/` | `POST` | `apps.test_scaffolding.views.commit_test_view` | GitHub write API | `EXPENSIVE` | `check_revoked=True` |
| 21 | `/api/security-scan/` | `POST` | `apps.security_scan.views.scan_pr_view` | GitHub API + OSV.dev + optional AI | `EXPENSIVE` | Daily feature cap + daily user cap |
| 22 | `/api/security-scan/post-to-github/` | `POST` | `apps.security_scan.views.post_to_github_view` | GitHub write API | `EXPENSIVE` | `check_revoked=True` |
| 23 | `/api/security-scan/report/<repo_id>/<pr_number>/` | `GET` | `apps.security_scan.views.get_report_view` | Firestore read | `GLOBAL` | Authenticated, uid-scoped |
| 24 | `/api/dep-health/` | `POST` | `apps.dep_health.views.analyze_dep_health_view` | GitHub Tree API + OSV + npm/PyPI + optional AI | `EXPENSIVE` | Daily feature cap + daily user cap |
| 25 | `/api/dep-health/report/<repo_id>/` | `GET` | `apps.dep_health.views.get_report_view` | Firestore read | `GLOBAL` | Authenticated, uid-scoped |
| 26 | `/api/coverage-gaps/` | `POST` | `apps.coverage_gap.views.analyze_coverage_gaps_view` | GitHub PR diff + Tree API + optional AI | `EXPENSIVE` | Daily feature cap + daily user cap |
| 27 | `/api/coverage-gaps/report/<repo_id>/<pr_number>/` | `GET` | `apps.coverage_gap.views.get_report_view` | Firestore read | `GLOBAL` | Authenticated, uid-scoped |
| 28 | `/api/breaking-changes/` | `POST` | `apps.breaking_change.views.analyze_breaking_changes_view` | GitHub PR diff + caller files + optional AI | `EXPENSIVE` | Daily feature cap + daily user cap |
| 29 | `/api/breaking-changes/report/<repo_id>/<pr_number>/` | `GET` | `apps.breaking_change.views.get_report_view` | Firestore read | `GLOBAL` | Authenticated, uid-scoped |
| 30 | `/api/github/repos/` | `GET` | `apps.github_integration.views.list_repos` | GitHub API + SWR Redis | `GLOBAL` | Alias of `/api/repos/` |
| 31 | `/api/github/repos/connect/` | `POST` | `apps.github_integration.views.connect_repo` | Firestore write | `GLOBAL` | `check_revoked=True`, `64 KB` cap |
| 32 | `/api/github/repos/disconnect/` | `POST` | `apps.github_integration.views.disconnect_repo` | Firestore write | `GLOBAL` | `check_revoked=True`, `64 KB` cap |
| 33 | `/api/github/webhook/` *(new)* | `POST` | `apps.github_integration.webhook_views.github_webhook_view` | HMAC-SHA256 verification | `WEBHOOK` | Public path, fail-closed signature verification (`401` missing/bad, `503` unconfigured secret) |
| 34 | `/api/agents/repo-health/run/` | `POST` | `apps.agents.views.run_health_agent_view` | GitHub API + AI chain + Firestore/RTDB | `EXPENSIVE` | AI consent required + daily user cap |
| 35 | `/api/agents/repo-health/report/<repo_id>/` | `GET` | `apps.agents.views.get_health_report_view` | Firestore read | `GLOBAL` | Authenticated, uid-scoped |

---

## 3. Shared Contract (`backend/apps/core/rate_limit.py`)

All parallel agents code against this exact interface:

### Environment Variables

| Env Var | Default | Purpose |
| --- | --- | --- |
| `UPSTASH_REDIS_REST_URL` | `""` | Optional Upstash Redis REST endpoint (used for serverless/REST sliding window when both URL and token are set; otherwise falls back to `REDIS_URL` pool) |
| `UPSTASH_REDIS_REST_TOKEN` | `""` | Optional Upstash Redis REST bearer token |
| `RL_GLOBAL_PER_MIN` | `100` | Global per-IP sliding-window cap across `/api/*` |
| `RL_AUTH_PER_MIN` | `5` | Per-IP (+ account/token hash) auth cap per minute |
| `RL_EXPENSIVE_PER_MIN` | `8` | Per-IP/user expensive endpoint cap per minute |
| `RL_PUBLIC_PER_MIN` | `60` | Per-IP public endpoint cap per minute |
| `RL_WEBHOOK_PER_MIN` | `30` | Per-IP webhook endpoint cap per minute |
| `RL_EXPENSIVE_DAILY_PER_USER` | `100` | Daily cap per authenticated user across expensive routes |
| `MAX_BODY_BYTES` | `1048576` | Default maximum request body size in bytes (`1 MiB`) |
| `ALLOWED_ORIGIN` | `https://code-sentinel-seven.vercel.app` | Primary allowed CORS origin (honored alongside `CORS_ALLOWED_ORIGINS`) |
| `GITHUB_WEBHOOK_SECRET` | `""` | HMAC-SHA256 secret for `POST /api/github/webhook/` |

### Module Exports (`apps.core.rate_limit`)

```python
@dataclass(frozen=True)
class TierConfig:
    name: str              # 'GLOBAL' | 'AUTH' | 'EXPENSIVE' | 'PUBLIC' | 'WEBHOOK'
    limit: int             # max requests per window
    window_seconds: int    # sliding window size (60s for minute tiers, 86400s for daily)
    fail_closed: bool      # True for AUTH & EXPENSIVE; False (fail-open) for PUBLIC, GLOBAL, WEBHOOK
    daily_user_limit: int | None = None

@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    reset: int             # Unix epoch seconds when window resets
    retry_after: int       # Seconds until caller may retry (>= 1 when blocked)
    tier: str
    backend: str           # 'upstash_rest' | 'redis' | 'local_fallback' | 'fail_open' | 'fail_closed'
    error_response: JsonResponse | None = None  # populated when allowed=False

# Config map keyed by tier name ('GLOBAL', 'AUTH', 'EXPENSIVE', 'PUBLIC', 'WEBHOOK')
LIMITER_CONFIGS: dict[str, TierConfig]
get_tier_config(tier: str) -> TierConfig

# Client IP resolution (reuses trusted proxy hop resolver from apps.core.throttling.get_client_ip)
get_client_ip(request) -> str
getClientIp = get_client_ip

# Enforce sliding-window rate limit for a request & tier.
# If blocked (or fail-closed backend failure), result.allowed is False and result.error_response is ready to return.
enforce_rate_limit(
    request,
    tier: str,
    key_prefix: str = '',
    *,
    extra_key: str | None = None,
    user_id: str | None = None,
    limit_override: int | None = None,
) -> RateLimitResult
enforceRateLimit = enforce_rate_limit

# Build standard 429 JSON response:
#   body: {"error": "Too many requests", "retryAfter": <seconds>}
#   headers: Retry-After, X-RateLimit-Limit, X-RateLimit-Remaining, X-RateLimit-Reset
rate_limit_response(
    retry_after: int,
    limit: int,
    remaining: int,
    reset: int,
    *,
    message: str = 'Too many requests',
    status_code: int = 429,
) -> JsonResponse
rateLimitResponse = rate_limit_response

# Attach X-RateLimit-Limit, X-RateLimit-Remaining, X-RateLimit-Reset onto any HttpResponse / DRF Response
apply_rate_limit_headers(response, result: RateLimitResult)
```

### Fail-Open vs Fail-Closed Policy

- **`PUBLIC`, `GLOBAL`, `WEBHOOK`:** Fail-open with `logger.warning(...)` if Redis / Upstash REST is unreachable (so health/status/read routes stay available).
- **In-process cheap tiers (`PUBLIC`, `GLOBAL`):** Enforced by per-worker in-process fixed-window counters (split across `GUNICORN_WORKERS`, default `2`) with rare Redis sync, using zero Redis commands on steady-state reads. Multi-worker verification (`scripts/test-rate-limit.js --assert`) therefore expects a `429` within `2×` the reported or configured limit rather than at an exact global `#limit+1`.
- **`AUTH`, `EXPENSIVE`:** Fail-closed if Redis / Upstash REST fails (`logger.error(...)` and reject with `503 Service Unavailable` JSON when `backend='fail_closed'`, or `429` if rate limit exceeded) — never blindly allow unlimited unthrottled auth or paid/quota-limited AI traffic during a store outage.
- **Degraded mode (`EXPENSIVE` only):** When Redis is unreachable and the caller is authenticated with a passed integrity check, a strict in-process limiter (`1` request/min per user, split across Gunicorn workers) serves the request instead of a hard `503` (`backend='degraded'`, event `rate_limit_degraded_mode`). Anonymous traffic and the `AUTH` tier remain fail-closed. Degraded state is exposed at `/api/status` → `rate_limit`.

---

## 4. Parallel Agent Ownership Matrix (Zero File Overlap)

| Agent | Branch / Worktree | Owned Files |
| --- | --- | --- |
| **Agent A — Rate-limit core** | `rl/core` (`ws-rl-a`) | `backend/apps/core/rate_limit.py`, `backend/apps/core/throttling.py`, `backend/apps/core/test_rate_limit.py`, `backend/codesentinel/settings.py`, `.env.example` |
| **Agent B — Route integration** | `rl/routes` (`ws-rl-b`) | `backend/apps/core/views.py`, `backend/apps/core/data_views.py`, `backend/apps/agents/views.py`, `backend/apps/breaking_change/views.py`, `backend/apps/bug_triage/views.py`, `backend/apps/coverage_gap/views.py`, `backend/apps/dep_health/views.py`, `backend/apps/docs_generator/views.py`, `backend/apps/github_integration/views.py`, `backend/apps/pr_review/views.py`, `backend/apps/security_scan/views.py`, `backend/apps/test_scaffolding/views.py` |
| **Agent C — Validation & resource safety** | `rl/validation` (`ws-rl-c`) | `backend/apps/core/validation.py`, `backend/apps/core/http_safety.py`, `backend/apps/core/in_flight.py`, `backend/apps/core/test_resource_safety.py`, `backend/apps/ai/ai_client.py`, `backend/apps/github_integration/github_client.py` |
| **Agent D — Webhook & headers** | `rl/webhook-headers` (`ws-rl-d`) | `backend/apps/github_integration/webhooks.py`, `backend/apps/github_integration/webhook_views.py`, `backend/apps/github_integration/urls.py`, `backend/apps/github_integration/test_webhooks.py`, `backend/apps/core/firebase_auth.py`, `frontend/vercel.json`, `render.yaml` |
| **Agent E — Verification & docs** | `rl/verify-docs` (`ws-rl-e`) | `scripts/test-rate-limit.js`, `docs/DEPLOY_CHECKLIST.md` |
