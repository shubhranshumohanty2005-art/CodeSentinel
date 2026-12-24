<!-- Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved. -->
<!-- Proprietary and confidential. See LICENSE and TERMS.md. -->

# CodeSentinel Observability & Alerting Guide

**Zero-cost, PII-safe observability** for the Django backend (Render) and React frontend (Vercel).

## 1. Optional Sentry Setup

Error tracking is **disabled by default** (zero network requests, zero SDK overhead, zero new frontend npm dependencies) unless the corresponding DSN environment variable is set.

### Environment Variables

| Variable | Service | Default | Purpose |
| --- | --- | --- | --- |
| `SENTRY_DSN` | Backend (Render) | *(unset — off)* | Enables `codesentinel/sentry_setup.py` when set. |
| `SENTRY_TRACES_SAMPLE_RATE` | Backend (Render) | `0.1` | Performance trace sample rate (clamped to `[0.0, 1.0]`). |
| `SENTRY_ENVIRONMENT` | Backend (Render) | `production` | Sentry environment tag. |
| `RENDER_GIT_COMMIT` | Backend (Render) | *(auto-injected)* | Preferred Sentry `release` identifier (falls back to `GIT_SHA`, then `APP_VERSION` / `1.4.2`). |
| `VITE_SENTRY_DSN` | Frontend (Vercel) | *(unset — off)* | Enables `frontend/src/utils/sentry.js` HTTPS envelope reporting. |
| `VITE_GIT_SHA` | Frontend (Vercel) | `1.4.2` | Sentry `release` identifier for frontend events. |
| `VITE_SENTRY_ENVIRONMENT` | Frontend (Vercel) | `MODE` / `production` | Sentry environment tag for frontend events. |

### Architecture Notes

- **Backend:** `backend/codesentinel/sentry_setup.py` is invoked safely from `backend/codesentinel/wsgi.py` on boot. It uses `send_default_pii=False`, gracefully skips initialization if `SENTRY_DSN` is empty or `sentry_sdk` is unavailable, and pins `sentry-sdk==3.0.2` in `backend/requirements.txt` (0 known CVEs; Django integration bundled).
- **Frontend:** `frontend/src/utils/sentry.js` posts minimal JSON envelopes directly to Sentry's HTTPS ingest endpoint (`https://<host>/api/<projectId>/envelope/`) with `fetch(..., { keepalive: true, credentials: 'omit' })` — keeping the initial entry bundle lean (~21.7 kB) with zero added npm dependencies.
- **Correlation:** `TimingMiddleware` assigns/echoes `X-Request-ID`. Both backend (`before_send` via thread-local/headers/`hint.request`) and frontend (`reportClientError(error, { requestId, component })`) attach `tags.request_id` so UI errors map cleanly to backend JSON log lines.
- **Free-Tier Budget:** Sentry Developer Free (`5,000` errors/mo, `5M` spans/mo, hard drop with no overage billing). Keep `SENTRY_TRACES_SAMPLE_RATE=0.1` (or lower to `0.05` during high traffic).
- **Redis Cloud Free Guardrails:** 30 MB RAM, 30 concurrent connections, 100 ops/sec, 5 GB/mo bandwidth, ephemeral (non-HA); rotate the default user password in Redis Cloud → update `REDIS_URL` on Render if exposed, and note a flush resets rate-limit windows, daily budget/usage/provider quota caches, SSE slots, and batch locks (Firestore stays the system of record).

> **Note:** `backend/apps/core/apps.py` still invokes the legacy `apps.core.logging_utils.init_sentry()` helper. After merging, point `apps.py` to `codesentinel.sentry_setup.init_sentry` and wire `reportClientError` inside the frontend `ErrorBoundary` to consolidate both paths.

## 2. PII & Secret Scrubbing Guarantees

Both backend (`scrub_sentry_event`) and frontend (`scrubSentryText` / `buildSentryEvent`) scrub payloads **before** anything leaves the process.

### Stripped / Redacted Fields

| Layer | Field / Pattern | Action |
| --- | --- | --- |
| Backend HTTP | `request.data`, `request.body`, `request.cookies` | Removed completely |
| Backend Headers | `Authorization`, `Proxy-Authorization`, `Cookie`, `Set-Cookie`, `X-Integrity-Token`, `X-Hub-Signature-256`, `X-API-Key`, `X-Firebase-Token`, `X-GitHub-Token`, `X-CSRFToken` | Replaced with `[REDACTED]` |
| Backend Env | Matching `HTTP_*` keys in `request.env` | Replaced with `[REDACTED]` |
| Backend URL | `request.url` | Query string and fragment stripped; text scrubbed |
| Backend User | `user.email`, `user.ip_address`, `user.username`, `user.name`, `user.geo` | Removed; only `sha256[:12]` hashed `user.id` retained |
| Backend & Frontend Text | `Bearer`/`Basic`/`Token` credentials, URL user:pass, JWTs (`eyJ...`) | Replaced with `[REDACTED]` / `[JWT_REDACTED]` |
| Backend & Frontend Text | Tokens: `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`, `sk-`, `gsk_`, `nvapi-`, `AIza`, `rnd_` | Replaced with `[TOKEN_REDACTED]` |
| Backend & Frontend Text | GitHub repo URLs (`https://github.com/...`, `git@github.com:...`) | Replaced with `[GITHUB_URL_REDACTED]` |
| Backend & Frontend Text | Email addresses | Replaced with `[EMAIL_REDACTED]` |
| Backend Structured Data | Exception values, stackframe `vars`, breadcrumbs, `extra`, `logentry`, tags | Recursively scrubbed; sensitive keys (`token`, `password`, `secret`, `api_key`, `cookie`, `body`, etc.) redacted |
| Frontend Transport | Cookies, auth headers, request bodies, query strings | Never attached (`credentials: 'omit'`, `request.url` = `origin + pathname` only) |

## 3. Exact Log Search Queries

Backend logs emit JSON lines when `LOG_FORMAT=json` (production default). In Render Logs, filter by the event name or human message below.

> **Important note on `JsonLogFormatter`:** `apps/core/logging_utils.py` includes `request_id`, `uid_hash`, `method`, `path`, `status`, `latency_ms`, `fs_reads`, `fs_writes`, and `breakdown` in the JSON payload. Each security/rate-limit event below passes `extra={'event': '...'}` and also writes a distinct message prefix, so searching the message string works in Render Logs even if a downstream formatter drops unknown `extra` keys.

| Event | Exact Render / Substring Query | Source | `jq` Query (JSON Logs) | What It Means & Action |
| --- | --- | --- | --- | --- |
| `rate_limit_fail_open` | `"failing open"` or `"rate_limit_fail_open"` | `apps/core/rate_limit.py` | `select((.event=="rate_limit_fail_open") or (.message\|contains("failing open")))` | Redis unavailable on a fail-open tier (`GLOBAL`/`PUBLIC`); requests allowed. Check Upstash status/quota. |
| `rate_limit_fail_closed` | `"failing closed"` or `"rate_limit_fail_closed"` | `apps/core/rate_limit.py` | `select((.event=="rate_limit_fail_closed") or (.message\|contains("failing closed")))` | Redis unavailable on a fail-closed tier (`AUTH`/`EXPENSIVE`); returning HTTP `503`. Investigate Upstash immediately. |
| `rate_limit_abuse_detected` | `"Repeated rate-limit abuse detected"` or `"rate_limit_abuse_detected"` | `apps/core/rate_limit.py` | `select((.event=="rate_limit_abuse_detected") or (.message\|contains("Repeated rate-limit abuse detected")))` | Actor exceeded repeated 429 threshold inside window. Review `actor_hash` pattern; consider tightening tier cap or IP block. |
| `expensive_circuit_breaker_open` | `"Global expensive circuit breaker open"` or `"expensive_circuit_breaker_open"` | `apps/core/rate_limit.py` | `select((.event=="expensive_circuit_breaker_open") or (.message\|contains("Global expensive circuit breaker open")))` | Global `EXPENSIVE` cap (`RL_EXPENSIVE_GLOBAL_PER_MIN`, default `60/min`) tripped; returning HTTP `503` + `Retry-After`. Inspect bot/spike traffic. |
| `rate_limit_degraded_mode` | `"degraded mode active"` or `"rate_limit_degraded_mode"` | `apps/core/rate_limit.py` | `select((.event=="rate_limit_degraded_mode") or (.message\|contains("degraded mode active")))` | Redis unreachable on an authenticated `EXPENSIVE` request: a strict in-process per-user limiter (1 req/min per user, split across Gunicorn workers) served the request instead of a hard `503`. Anonymous traffic and `AUTH` stay fail-closed. Check `/api/status` → `rate_limit.active` and Upstash health. |
| `clone_probe_detected` | `"Clone probe detected"` or `"clone_probe_detected"` | `apps/core/honeypot_views.py` | `select((.event=="clone_probe_detected") or (.message\|contains("Clone probe detected")))` | Caller hit a decoy honeypot route; auto-banned for `HONEYPOT_BAN_SECONDS` (default `3600s`). Review `ip_hash`/`uid_hash`/`path`. |
| `bot_heuristic_triggered` | `"Bot heuristic triggered"` or `"bot_heuristic_triggered"` | `apps/core/bot_heuristics.py` | `select((.event=="bot_heuristic_triggered") or (.message\|contains("Bot heuristic triggered")))` | Request met automated-client heuristic threshold (score/reasons logged). Monitor false positives vs. scraper throttling (`RL_BOT_EXPENSIVE_PER_MIN=2`). |
| `ai_quota_warning` | `"ai_quota_warning"` (plus `"AI_DAILY_BUDGET_EXCEEDED"` / `"protective mode"`) | `apps/core/usage.py` & `apps/ai/ai_client.py` | `select((.event=="ai_quota_warning") or (.message\|test("ai_quota_warning\|AI_DAILY_BUDGET_EXCEEDED\|daily.*quota"; "i")))` | **Current status:** `apps/core/usage.py` exposes the `>=80%` warning (`usage.warning=true`) and `>=95%` protective mode (`usage.protective_mode=true`) via `GET /api/status` without yet logging `event="ai_quota_warning"`. Monitor `/api/status` `usage.max_percent` and watch for `AI_DAILY_BUDGET_EXCEEDED`. |

### Quick CLI Recipes

```bash
# Search downloaded JSON logs for all 7 events
jq -c 'select(
  (.event // "" | test("rate_limit_fail_open|rate_limit_fail_closed|rate_limit_abuse_detected|expensive_circuit_breaker_open|clone_probe_detected|bot_heuristic_triggered|ai_quota_warning"))
  or (.message // "" | test("failing open|failing closed|Repeated rate-limit abuse detected|Global expensive circuit breaker open|Clone probe detected|Bot heuristic triggered|ai_quota_warning|AI_DAILY_BUDGET_EXCEEDED"))
)' render-logs.jsonl

# Check live AI quota warning / protective mode status
curl -sS https://codesentinel-1-w52d.onrender.com/api/status | jq '{version, usage: .usage | {max_percent, highest_metric, warning, protective_mode, message}}'
```

## 4. Automated Uptime Monitoring (`.github/workflows/uptime.yml`)

Runs every 5 minutes (`*/5 * * * *`) and via manual `workflow_dispatch` with least-privilege permissions (`contents: read`, `issues: write`, `actions: read`) and zero third-party marketplace actions (pure `python3` + `gh` CLI).

Checks (each with `20s` timeout and `2` retries / `3` total attempts):

1. **Backend Status:** `GET ${BACKEND_URL}/api/status` — HTTP `200` and valid JSON containing non-empty string `version`. Runs every 5 minutes.
2. **Backend Deep Health:** `GET ${BACKEND_URL}/api/health?deep=true` — HTTP `200` and body contains `"healthy"`. Runs at most every 30 minutes (only when the scheduled minute is divisible by 30) to keep Redis/Firebase round trips and Upstash command usage low.
3. **Frontend (Vercel):** `GET ${FRONTEND_URL}` (default `https://code-sentinel-seven.vercel.app`) — HTTP `200`.

**Outage Issue Lifecycle:**
- First failure: job fails and logs warning; waits for confirmation.
- Second consecutive failure: opens (or updates) GitHub issue labeled `outage` with the Markdown check table and workflow run link.
- Recovery (all 3 checks pass): comments recovery summary and closes the open `outage` issue.

## 5. Triage Checklist

1. **User reports an error:** grab `X-Request-ID` from browser DevTools or toast/error payload → search Render logs (`request_id=<id>`) and Sentry (`request_id:<id>`).
2. **Uptime outage issue opened:** inspect the failing row in the Markdown table (`Backend Deep Health`, `Backend Status`, or `Frontend (Vercel)`), then check Render / Upstash / Firebase / Vercel status pages.
3. **Quota approaching 80–95%:** check `GET /api/status` `usage.highest_metric`; apply levers in `docs/PRODUCTION.md` (lower `AI_RATE_LIMIT_DAILY`, shorten `AI_PROTECTIVE_MAX_TOKENS`, or set `AI_KILL_SWITCH=true`).
