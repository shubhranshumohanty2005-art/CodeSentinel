# Operations Automation Runbook Results

> **Sanitized Record:** No API keys, tokens, webhook secrets, private keys, or credentials are stored in this document.

- **Run Date:** `2026-12-19`
- **Target `main` Commit:** `385f22d`
- **Frontend:** `https://code-sentinel-seven.vercel.app` (Vercel Deployment `8688115819`)
- **Backend:** `https://codesentinel-1-w52d.onrender.com` (Render Deployment `8688112378`)
- **GCP / Firebase Project:** `devlog-ai-a07cf`
- **Public Status Page:** `https://stats.uptimerobot.com/hn7iVIOolF`

---

## 1. Preflight Credential & CLI Check (Presence Only)

| Requirement | Present | Notes |
| --- | --- | --- |
| `gh` CLI (authenticated) | Yes | Account `shubhranshumohanty2005-art` (scopes: `gist`, `read:org`, `read:packages`, `repo`, `workflow`) |
| `RENDER_API_KEY` / `RENDER_SERVICE_ID` | No | Missing from process, User, Machine env, and `.env` |
| `UPTIMEROBOT_API_KEY` | No | Missing from process, User, Machine env, and `.env` |
| `gcloud` CLI (GCP API-keys admin) | No | Not installed on host (`C:\Program Files*`, `%LOCALAPPDATA%`) |
| `CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ZONE_ID` | No | Missing; API also runs on Render's default `onrender.com` hostname |
| `backend/firebase-service-account.json` | Yes | Gitignored local file matching live backend `private_key_id` prefix `2954cd55` |
| `VITE_FIREBASE_API_KEY` (public Web SDK key) | Yes | Present in `frontend/.env.production` and `.env` |
| `node` / `openssl` / `firebase` | Yes | Node `v26.15.0`, Git OpenSSL at `C:\Program Files\Git\usr\bin\openssl.exe`, `firebase` CLI |

---

## 2. Track Status Summary

| Track | Status | Evidence |
| --- | --- | --- |
| **Track 1 — Webhook secret (Render + GitHub)** | `blocked` | `gh api repos/shubhranshumohanty2005-art/CodeSentinel/hooks` confirmed `0` webhooks exist. Live `POST /api/github/webhook/` returns `503` (fail-closed, no secret set). Did not create GitHub webhook without first setting `GITHUB_WEBHOOK_SECRET` on Render. |
| **Track 2 — 5-min uptime monitoring (no 3rd-party account)** | `done` | Added `.github/workflows/uptime.yml` (cron `*/5 * * * *` + `workflow_dispatch`, checks `/api/health?deep=true` with `20s` timeout & `2` retries for `"healthy"`, opens/updates issue labeled `outage` on `2` consecutive failed runs, auto-closes on recovery). Existing 3 UptimeRobot monitors remain live at `https://stats.uptimerobot.com/hn7iVIOolF`. |
| **Track 3 — GCP Web API key restriction + Alert `#1`** | `blocked` | `gcloud` CLI is not installed. Read-only Identity Toolkit probe confirmed the key is not yet HTTP-referrer-restricted (`vercel` and `evil` referers both returned `400 INVALID_CUSTOM_TOKEN`). GitHub Secret Scanning Alert `#1` was **kept `open`** (not dismissed). |
| **Track 4 — Cloudflare edge rate-limit rule** | `skipped` | No `CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ZONE_ID`, and the backend uses Render's shared `codesentinel-1-w52d.onrender.com` origin (`Server: cloudflare`, `CF-RAY` present, `x-render-origin-server: gunicorn`) rather than a user-owned Cloudflare-proxied zone. |
| **Step 5 — Live health, rate-limit & authenticated smoke tests** | `done` | `/api/health?deep=true` `200 healthy`; `scripts/test-rate-limit.js --allow-prod --assert` passed all checks; `scripts/smoke-test.js` passed all 6 auth/tool validation probes (SSE returned expected `401 GITHUB_TOKEN_MISSING` for synthetic `smoke-test-bot` with no GitHub token); test user cleaned up. |

---

## 3. Live Verification Evidence (`385f22d`)

### 3.1 Health & Status

- `GET /api/health?deep=true` -> **`200`**
  - `status`: `"healthy"`
  - `checks.redis`: `ok` (`62.4ms`)
  - `checks.firebase`: `ok` (`532.5ms`, `project_id: devlog-ai-a07cf`, `credential_source: env:FIREBASE_ADMIN_SDK_JSON`, `private_key_id: 2954cd55`)
- `GET /api/status` -> **`200`**
  - `status`: `"operational"`, `version`: `"1.4.2"`, `quota_exhausted`: `false`, `open_circuits`: `[]`

### 3.2 Production Rate-Limit Burst Test

Command: `node scripts/test-rate-limit.js https://codesentinel-1-w52d.onrender.com --allow-prod --assert` (exit `0`):

| Tier | Endpoint | Sent | First 429 | Statuses | Headers Observed | Result |
| --- | --- | --- | --- | --- | --- | --- |
| `PUBLIC` | `GET /api/status` | 70 (c=10) | `#56` | `200:60, 429:10` | `Retry-After=61`, `Limit=60`, `Remaining=0` | PASS |
| `AUTH` | `POST /api/auth/session/` | 8 | `#6` | `400:5, 429:3` | `Retry-After=61`, `Limit=5`, `Remaining=0` | PASS |
| `WEBHOOK:probe` | `POST /api/github/webhook/` | 1 | none | `503:1` | `Limit=30`, `Remaining=29` | PROBE-OK |
| `WEBHOOK:burst` | `POST /api/github/webhook/` | 33 | `#30` | `429:4, 503:29` | `Retry-After=61`, `Limit=30`, `Remaining=0` | PASS |
| `GLOBAL:unauth` | `GET /api/auth/me/` | 1 | none | `401:1` | `Limit=100`, `Remaining=89` | 401-OK |
| `EXPENSIVE:unauth` | `POST /api/pr-review/analyze/` | 1 | none | `401:1` | `Limit=100`, `Remaining=88` | 401-OK |

### 3.3 Authenticated Smoke Test (`uid=smoke-test-bot`, token redacted)

Custom token signed in-memory with `backend/firebase-service-account.json`, exchanged via Identity Toolkit `signInWithCustomToken`, passed only via child process env:

| Check | Endpoint | Status | Expected | Result | Note |
| --- | --- | --- | --- | --- | --- |
| Auth Me | `GET /api/auth/me/` | `404` | `200/404` | PASS | Firebase ID token verified; no profile doc yet |
| PR Review (read) | `GET /api/pr-review/report/...` | `404` | `200/404` | PASS | No false 429/5xx |
| Security Scan (read) | `GET /api/security-scan/report/...` | `404` | `200/404` | PASS | No false 429/5xx |
| Docs Gen (probe) | `POST /api/docs/generate/` | `400` | `400` | PASS | Schema validation active |
| Bug Triage (probe) | `POST /api/bug-triage/analyze/` | `400` | `400` | PASS | Schema validation active |
| Test Scaffold (probe) | `POST /api/test-scaffolding/generate/` | `400` | `400` | PASS | Schema validation active |
| SSE Single | `POST /api/dep-health/?stream=true` | `401` | `200+term` | Expected | `scan_utils.py:472` returns `401 GITHUB_TOKEN_MISSING` (bot has no GitHub OAuth token) |
| SSE 3x Cap | `3x POST /api/dep-health/?stream=true` | `401,401,401` | contains `429` | Expected | Same `GITHUB_TOKEN_MISSING` gate before SSE opens; run with a real GitHub-connected token to verify `429 CONCURRENT_STREAM_LIMIT` |

**Cleanup verified:**
- Firebase Auth `accounts:delete` for `smoke-test-bot` -> `HTTP 200`
- Firestore `users/smoke-test-bot` `GET` -> `HTTP 404` (nothing persisted)
- RTDB `job_status/smoke-test-bot` `GET` -> `HTTP 200`, `empty=true`

### 3.4 Firebase Web API Key Referrer Probe (Read-Only)

Sent an intentionally invalid token (`"probe-invalid"`) to `accounts:signInWithCustomToken`:
- `Origin/Referer: https://code-sentinel-seven.vercel.app` -> `HTTP 400 INVALID_CUSTOM_TOKEN`
- `Origin/Referer: https://evil.example` -> `HTTP 400 INVALID_CUSTOM_TOKEN` (not yet blocked by referrer restriction)

GitHub Secret Scanning Alert `#1` remains **`open`** (`google_api_key`, created `2026-09-30`) until restrictions are applied and verified.

---

## 4. Credentials Needed to Automate Remaining Tracks

| Track | Missing Credential / Tool | Where to Create (Minimum Scopes) |
| --- | --- | --- |
| Track 1 (Webhook) | `RENDER_API_KEY` and `RENDER_SERVICE_ID` | Render Dashboard -> **Account Settings** -> **API Keys** -> Create API key. Service ID (`srv-...`) is in the URL of service `CodeSentinel-1`. |
| Track 2 (UptimeRobot) | `UPTIMEROBOT_API_KEY` | UptimeRobot Dashboard -> **Integrations & API** -> **API** -> **Main API Key** (or monitor-specific API key). |
| Track 3 (GCP key restriction) | `gcloud` CLI + authenticated account | Install Google Cloud SDK (`winget install Google.CloudSDK`), run `gcloud auth login` and `gcloud config set project devlog-ai-a07cf` with an account holding `roles/serviceusage.apiKeysAdmin` (or restrict manually per `docs/FIREBASE_KEY_RESTRICTION.md`). |

---

## 5. Rollback Commands Reference

Once Tracks 1–3 are run:
- **GitHub Webhook:** `gh api -X DELETE repos/shubhranshumohanty2005-art/CodeSentinel/hooks/<hook_id>`
- **Render env var:** Remove or update `GITHUB_WEBHOOK_SECRET` via `PUT /v1/services/<serviceId>/env-vars` in Render Dashboard or API, then redeploy.
- **UptimeRobot monitor:** `POST https://api.uptimerobot.com/v2/deleteMonitor` with `api_key` and `id=<monitor_id>`.
- **GCP API key:** Restore saved pre-change JSON restrictions via `gcloud services api-keys update <key_name> --project devlog-ai-a07cf --allowed-referrers=... --api-target=...` (always back up `gcloud services api-keys describe` to a gitignored file before updating).
