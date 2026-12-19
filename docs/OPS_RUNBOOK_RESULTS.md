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
| `RENDER_API_KEY` / `RENDER_SERVICE_ID` | Used & cleared | Provided via gitignored `.env.ops`; resolved `CodeSentinel-1` service ID `srv-dc97svmq1p3s73cpkp00`; `RENDER_API_KEY` removed from `.env.ops` after completion (revoke `codesentinel-ops` in Render Dashboard) |
| `UPTIMEROBOT_API_KEY` | No | Missing from process, User, Machine env, and `.env` |
| `gcloud` CLI (GCP API-keys admin) | Yes | Google Cloud SDK `596.0.1` installed; authenticated as `shubhranshumohanty2005@gmail.com` on project `devlog-ai-a07cf` |
| `CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ZONE_ID` | No | Missing; API also runs on Render's default `onrender.com` hostname |
| `backend/firebase-service-account.json` | Yes | Gitignored local file matching live backend `private_key_id` prefix `2954cd55` |
| `VITE_FIREBASE_API_KEY` (public Web SDK key) | Yes | Present in `frontend/.env.production` and `.env` |
| `node` / `openssl` / `firebase` | Yes | Node `v26.15.0`, Git OpenSSL at `C:\Program Files\Git\usr\bin\openssl.exe`, `firebase` CLI |

---

## 2. Track Status Summary

| Track | Status | Evidence |
| --- | --- | --- |
| **Track 1 — Webhook secret (Render + GitHub)** | `done` | Executed `node scripts/finish-webhook.js`: set `GITHUB_WEBHOOK_SECRET` on Render service `srv-dc97svmq1p3s73cpkp00` via single-variable `PUT`, deployed `dep-dcj9972vcj2c73b28v2g` (`live`), confirmed `/api/health?deep=true` `200 healthy` and `20` Render env-var keys preserved (`RL_*=9`, `missing_core=[]`). Created GitHub webhook **`727180667`** (`pull_request`, `push`), verified `test-webhook.js` (`202` signed / `401` bad sig), ping deliveries returned **`202`**, and `test-rate-limit.js --allow-prod --assert` showed `WEBHOOK:probe 401` & `WEBHOOK:burst 401:29, 429:4` (first 429 `#30`). `RENDER_API_KEY` removed from `.env.ops` (revoke `codesentinel-ops` manually in Render Dashboard). |
| **Track 2 — 5-min uptime monitoring (no 3rd-party account)** | `done` | Added `.github/workflows/uptime.yml` (PR `#54`, merged `cf03f36`, cron `*/5 * * * *` + `workflow_dispatch`, checks `/api/health?deep=true` with `20s` timeout & `2` retries for `"healthy"`, opens/updates `outage` issue on `2` consecutive failed runs, auto-closes on recovery). Verified `workflow_dispatch` run `50496784862` passed (`success`). Existing 3 UptimeRobot monitors remain live at `https://stats.uptimerobot.com/hn7iVIOolF`. |
| **Track 3 — GCP Web API key restriction + Alert `#1`** | `done` | Enabled `apikeys.googleapis.com`, backed up prior restrictions (without `keyString`) to gitignored `.env.ops-gcp-rollback.json`, and restricted key `projects/871560129948/locations/global/keys/db8f94dc-6595-4635-80b8-207d547c4d3a` to referrers `https://code-sentinel-seven.vercel.app/*` & `http://localhost:5173/*` and APIs `identitytoolkit.googleapis.com`, `securetoken.googleapis.com`, `firebasedatabase.googleapis.com` (`--no-check-existing-usage`). Verified Vercel & localhost accepted (`400 INVALID_CUSTOM_TOKEN`), `evil.example` blocked (`403 PERMISSION_DENIED` on Identity Toolkit and `securetoken`), live `signInWithCustomToken` `200`, direct Firestore API call blocked (`403 PERMISSION_DENIED`). Dismissed GitHub Secret Scanning Alert `#1` (`used_in_tests`); **`0` open secret scanning alerts**. |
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

### 3.2 Production Rate-Limit Burst Test (Post-Webhook)

Command: `node scripts/test-rate-limit.js https://codesentinel-1-w52d.onrender.com --allow-prod --assert` (exit `0`):

| Tier | Endpoint | Sent | First 429 | Statuses | Headers Observed | Result |
| --- | --- | --- | --- | --- | --- | --- |
| `PUBLIC` | `GET /api/status` | 70 (c=10) | `#58` | `200:60, 429:10` | `Retry-After=61`, `Limit=60`, `Remaining=0` | PASS |
| `AUTH` | `POST /api/auth/session/` | 8 | `#6` | `400:5, 429:3` | `Retry-After=61`, `Limit=5`, `Remaining=0` | PASS |
| `WEBHOOK:probe` | `POST /api/github/webhook/` | 1 | none | `401:1` | `Limit=30`, `Remaining=29` | PROBE-OK |
| `WEBHOOK:burst` | `POST /api/github/webhook/` | 33 | `#30` | `401:29, 429:4` | `Retry-After=61`, `Limit=30`, `Remaining=0` | PASS |
| `GLOBAL:unauth` | `GET /api/auth/me/` | 1 | none | `401:1` | `Limit=100`, `Remaining=99` | 401-OK |
| `EXPENSIVE:unauth` | `POST /api/pr-review/analyze/` | 1 | none | `401:1` | `Limit=100`, `Remaining=98` | 401-OK |

### 3.2b GitHub Webhook Verification (`id=727180667`)

- Render service: `srv-dc97svmq1p3s73cpkp00` (`CodeSentinel-1`), deploy `dep-dcj9972vcj2c73b28v2g` (`live`)
- `GET /api/health?deep=true` post-deploy: `HTTP 200`, `status: "healthy"`, `redis: ok (83.8ms)`, `firebase: ok`
- Render env-var keys preserved: `20` total (`RL_*=9`, `missing_core=[]`)
- `scripts/test-webhook.js`: passed (`202` signed ping, `401` wrong signature)
- GitHub ping deliveries: `3860511089043177500` (`HTTP 202`), `3860511084444123000` (`HTTP 202`)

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

### 3.4 Firebase Web API Key Referrer & API Restriction Verification

Key restricted: `projects/871560129948/locations/global/keys/db8f94dc-6595-4635-80b8-207d547c4d3a` (`Browser key (auto created by Firebase)`):
- Allowed referrers: `https://code-sentinel-seven.vercel.app/*`, `http://localhost:5173/*`
- Allowed API targets: `identitytoolkit.googleapis.com`, `securetoken.googleapis.com`, `firebasedatabase.googleapis.com`
- Pre-change backup (without `keyString`): gitignored `.env.ops-gcp-rollback.json`

Post-restriction probes:
- Identity Toolkit `Referer: https://code-sentinel-seven.vercel.app/` -> `HTTP 400 INVALID_CUSTOM_TOKEN` (accepted, not referrer-blocked)
- Identity Toolkit `Referer: http://localhost:5173/` -> `HTTP 400 INVALID_CUSTOM_TOKEN` (accepted, not referrer-blocked)
- Identity Toolkit `Referer: https://evil.example/` -> `HTTP 403 PERMISSION_DENIED` (`ACCESS_DENIED`, blocked)
- Token Service (`securetoken`) `Referer: https://evil.example/` -> `HTTP 403 ACCESS_DENIED` (blocked)
- Live `signInWithCustomToken` (`Referer: https://code-sentinel-seven.vercel.app/`) -> `HTTP 200` (`key-check-bot` deleted via `accounts:delete` -> `HTTP 200`)
- Direct Firestore REST probe (`Referer: https://code-sentinel-seven.vercel.app/`) -> `HTTP 403 PERMISSION_DENIED` (blocked by API allowlist)
- Vercel `/login` -> `HTTP 200`, entry chunk `/assets/index-DXEYFMTm.js` -> `HTTP 200`

GitHub Secret Scanning Alert `#1` was resolved as `used_in_tests` at `2026-12-19T14:11:16Z`; open secret scanning alerts count: **`0`**.

---

## 4. Remaining Manual Hygiene

| Item | Action |
| --- | --- |
| Revoke `codesentinel-ops` Render API key | Render's public v1 API has no key self-revocation endpoint; revoke it in **Render Dashboard → Account Settings → API Keys**. (`RENDER_API_KEY` has already been removed from `.env.ops`; `GITHUB_WEBHOOK_SECRET` remains in gitignored `.env.ops` until you confirm deletion.) |
| Delete `.env.ops` & `.env.ops-gcp-rollback.json` | Delete both gitignored files once you confirm everything looks healthy in production. |

---

## 5. Rollback Commands Reference

- **GCP API key (rollback file saved at `.env.ops-gcp-rollback.json`, gitignored):** Restore prior `apiTargets` / unrestricted `browserKeyRestrictions` using `gcloud services api-keys update projects/871560129948/locations/global/keys/db8f94dc-6595-4635-80b8-207d547c4d3a --project=devlog-ai-a07cf --clear-restrictions` (or re-apply the exact `apiTargets` array from `.env.ops-gcp-rollback.json`).
- **GitHub Uptime workflow:** Disable or revert `.github/workflows/uptime.yml` (PR `#54`, commit `cf03f36`).
- **GitHub Webhook (`727180667`):** `gh api -X DELETE repos/shubhranshumohanty2005-art/CodeSentinel/hooks/727180667`
- **Render env var (`srv-dc97svmq1p3s73cpkp00`):** Remove `GITHUB_WEBHOOK_SECRET` in Render Dashboard or `DELETE /v1/services/srv-dc97svmq1p3s73cpkp00/env-vars/GITHUB_WEBHOOK_SECRET`, then redeploy.
