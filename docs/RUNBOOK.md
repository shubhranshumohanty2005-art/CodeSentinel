# CodeSentinel Production Operations Runbook

Operational procedures for operating, troubleshooting, and recovering the **CodeSentinel** production stack on free-tier infrastructure:
- **Frontend:** Vercel Hobby (`https://code-sentinel-seven.vercel.app`)
- **Backend:** Render Free (`CodeSentinel-1`, Singapore, Docker `GUNICORN_WORKERS=2`, `GUNICORN_THREADS=8`, `512 MB` RAM / `0.1 CPU`, `https://codesentinel-1-w52d.onrender.com`)
- **Cache / Rate Limits:** Upstash Redis (`ap-south-1` Mumbai, `rediss://`)
- **Auth & Data:** Firebase Spark (Firebase Auth GitHub OAuth, Cloud Firestore, Realtime Database)
- **AI Fallback Chain:** NVIDIA NIM → Google Gemini → Groq

> **Security Rule:** Never paste tokens, API keys, service-account JSON, or personal email addresses into GitHub issues, commit messages, logs, or chat transcripts.

---

## 1. Quick Diagnostic Endpoints

| Check | URL / Command | What It Verifies |
|-------|----------------|------------------|
| Shallow liveness | `curl -i -sS --max-time 65 https://codesentinel-1-w52d.onrender.com/api/health` | Process alive, zero DB/Redis/Firebase I/O |
| Deep dependency check | `curl -i -sS --max-time 65 "https://codesentinel-1-w52d.onrender.com/api/health?deep=true"` | Redis `ping` latency + Firebase `project_id`, `credential_source`, `private_key_id` (8-char prefix) |
| Public service status | `curl -sS https://codesentinel-1-w52d.onrender.com/api/status/` | `ai.enabled`, `ai.daily_used`, `ai.daily_budget`, `ai.quota_exhausted`, `ai.open_circuits`, daily counters |
| External status page | `https://stats.uptimerobot.com/hn7iVIOolF` | UptimeRobot 5-minute availability & history (`CodeSentinel Backend Health`, `CodeSentinel Backend Health (Keyword)`, `CodeSentinel Frontend (Vercel)`) |

---

## 2. Rollback Procedures

### 2.1 Render Free Backend (`CodeSentinel-1`)
1. Open **Render Dashboard** → `CodeSentinel-1` → **Deploys**.
2. Locate the most recent green deploy prior to the regression.
3. Click **Rollback to this deploy** (or **Redeploy** on that commit if image cache is clean).
4. Wait `~30–60s` for Gunicorn boot and run:
   ```bash
   curl -fsS --max-time 65 "https://codesentinel-1-w52d.onrender.com/api/health?deep=true"
   ```
5. Confirm `"status": "healthy"` and `"checks.redis.status": "ok"` and `"checks.firebase.status": "ok"`.

### 2.2 Vercel Hobby Frontend
1. Open **Vercel Dashboard** → CodeSentinel project → **Deployments**.
2. Locate the previous healthy **Production** deployment.
3. Click **`...`** → **Instant Rollback** (or **Promote to Production**).
4. Hard-reload `https://code-sentinel-seven.vercel.app` and verify browser console has no CSP/network errors and `GET /api/status/` succeeds.

### 2.3 Git Revert on `main` (Permanent Source Rollback)
Never rewrite or force-push `main`. Revert cleanly so Render and Vercel auto-deploy the fix:
```bash
git checkout main
git pull --ff-only origin main

# Standard commit:
git revert <bad-commit-sha>

# Merge commit (keep first-parent mainline):
git revert -m 1 <merge-commit-sha>

git push origin main
```

---

## 3. Safe Credential Rotation Procedures

Always deploy the **new** credential and verify health **before** revoking the old credential.

### 3.1 Firebase Admin Service Account (`FIREBASE_ADMIN_SDK_JSON`)
`backend/apps/core/firebase_auth.py` loads `FIREBASE_ADMIN_SDK_JSON_PATH` first, then `FIREBASE_ADMIN_SDK_JSON` (automatically normalizing escaped `\n` in `private_key`), and exposes the active 8-char `private_key_id` prefix on `/api/health?deep=true`.

1. **GCP Console** → **IAM & Admin** → **Service Accounts** → select the CodeSentinel service account → **Keys** → **Add Key** → **Create new key (JSON)**.
2. Note the first 8 characters of `private_key_id` in the downloaded JSON.
3. In **Render Dashboard** → `CodeSentinel-1` → **Environment**, replace `FIREBASE_ADMIN_SDK_JSON` with the new JSON contents. (Delete the local JSON file from disk once pasted.)
4. Save & trigger a **Manual Deploy** (or automatic restart).
5. Verify the new key is active:
   ```bash
   curl -sS --max-time 65 "https://codesentinel-1-w52d.onrender.com/api/health?deep=true"
   ```
   Confirm `checks.firebase.status == "ok"` and `checks.firebase.private_key_id` matches the **new** 8-char prefix.
6. Only after confirming the new prefix in production, return to **GCP Console** → **Keys** and **Delete** the old key.

### 3.2 Token Encryption Key (`FIELD_ENCRYPTION_KEY`) via `MultiFernet`
`backend/apps/core/firestore_client.py` (`_get_fernet()`) supports comma-separated Fernet keys via `cryptography.fernet.MultiFernet`. The **first** key encrypts new tokens; all keys in the list can decrypt existing tokens.

1. Generate a fresh 32-byte URL-safe base64 Fernet key locally:
   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
2. In **Render Dashboard** → `CodeSentinel-1` → **Environment**, prepend the new key before the existing key:
   ```text
   FIELD_ENCRYPTION_KEY=<NEW_FERNET_KEY>,<OLD_FERNET_KEY>
   ```
3. Redeploy Render. New sign-ins (`POST /api/auth/session/`) immediately encrypt with `<NEW_FERNET_KEY>`, while existing users' stored `githubTokenEncrypted` documents and Redis `gh_enc_tok:{uid}` entries still decrypt transparently via `<OLD_FERNET_KEY>`.
4. **Do not remove `<OLD_FERNET_KEY>`** until existing `githubTokenEncrypted` records have rotated on re-login (or been cleared). Removing `<OLD_FERNET_KEY>` early causes `decrypt_github_token` to fail and prompts affected users to re-sign in with GitHub.

### 3.3 GitHub OAuth Client Secret (`GITHUB_CLIENT_SECRET`)
1. Open **GitHub** → **Settings** → **Developer settings** → **OAuth Apps** → CodeSentinel → **Generate a new client secret** (keep the old secret active during cutover).
2. Update the client secret in **Firebase Console** → **Authentication** → **Sign-in method** → **GitHub**.
3. Update `GITHUB_CLIENT_SECRET` in **Render Dashboard** → `CodeSentinel-1` → **Environment** and redeploy.
4. Verify GitHub sign-in works end-to-end.
5. Delete the old client secret in GitHub OAuth App settings.

### 3.4 AI Provider Keys (`NVIDIA_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`)
Because `apps/ai/ai_client.py` cascades `NVIDIA NIM → Gemini → Groq` with a `60s` circuit breaker, rotate one provider at a time:
1. Generate a new key in the target provider console (NVIDIA NGC, Google AI Studio, or Groq Cloud).
2. Update the corresponding env var in Render (`NVIDIA_API_KEY`, `GEMINI_API_KEY`, or `GROQ_API_KEY`) and redeploy.
3. Run one analysis request and check `GET /api/status/` to confirm `ai.open_circuits` is empty (`[]`).
4. Revoke the old key in the provider console.

### 3.5 Upstash Redis Token (`REDIS_URL`)
`redis_client.py` enforces `rediss://` TLS (`certifi`) and fails open for `15s` cooldowns (`REDIS_FAIL_OPEN_COOLDOWN`) on connection or auth errors.
1. In **Upstash Console** → Redis database → **Details**, reset/rotate the password/token.
2. Immediately update `REDIS_URL` (`rediss://default:<NEW_TOKEN>@<HOST>.upstash.io:6379`) in Render and redeploy.
3. Verify `checks.redis.status == "ok"` on `/api/health?deep=true`. Expect brief cache misses (no `500` errors) during cutover.

---

## 4. Maintenance Mode & Access Control Modes

### 4.1 Emergency AI Pause / Maintenance Mode (`AI_KILL_SWITCH`)
Use this when AI quotas spike, an upstream provider leaks/misbehaves, or you need to shed AI load immediately without taking down the app:
1. Set `AI_KILL_SWITCH=true` in **Render Dashboard** → `CodeSentinel-1` → **Environment** and deploy/restart.
2. **Effects:**
   - All `ai_client.generate()` / `generate_json()` calls raise `AIServiceUnavailableError` (`503` / friendly pause notice with `Retry-After: 300`).
   - `GET /api/status/` reports `"ai": { "enabled": false, "quota_exhausted": true, ... }`.
   - Non-AI features remain operational: repository listing, Data & Privacy export/delete, deterministic Security Scanner (`include_ai: false` + OSV), Dependency Health deterministic checks, Coverage Gaps, and Breaking Changes.
3. To resume normal operation, set `AI_KILL_SWITCH=false` (or remove the variable) and restart.

### 4.2 Invite-Only / Allowlist Mode
> **Current Implementation Note:** CodeSentinel does **not** currently implement a runtime `ALLOWED_USER_UIDS` env var in `FirebaseAuthMiddleware` or `settings.py`. Use the free-tier controls below when restricting access:

- **Freeze New Sign-Ups (Zero Code Change):**
  1. Open **Firebase Console** → **Authentication** → **Settings** → **User actions**.
  2. Uncheck **Enable create (sign-up)**.
  3. Existing authenticated users continue working; new GitHub accounts are blocked at Firebase Auth.
- **Full Temporary Private Lockdown:**
  - Set `CORS_ALLOWED_ORIGINS` on Render to an internal staging origin only (blocks production browser requests), or enable `AI_KILL_SWITCH=true` while disabling new sign-ups above.
- **Code-Level Invite Allowlist (if permanent beta gating is needed):**
  - Add an `ALLOWED_USER_UIDS` comma-separated check in `backend/apps/core/firebase_auth.py` (`FirebaseAuthMiddleware`) returning HTTP `403` (`AUTH_INVITE_ONLY`) for non-allowlisted UIDs.

---

## 5. Troubleshooting Slow or Asleep Render Free Backend

Render Free spins down `CodeSentinel-1` after **15 minutes** of no inbound HTTP traffic. Cold start takes **~30–60s** (`~12.3s` Python/Gunicorn boot under `0.1 CPU` plus container allocation).

### Symptoms
- First request after idle returns `502`, `503`, `504`, or browser timeout.
- Frontend `withColdStartRetry` displays a `"Waking up backend..."` notice on Landing/Login/Dashboard.

### Verification Steps
1. Ping the zero-I/O liveness endpoint with a 65s timeout:
   ```bash
   curl -i -sS --max-time 65 https://codesentinel-1-w52d.onrender.com/api/health
   ```
2. Once HTTP `200` returns, run the deep dependency check:
   ```bash
   curl -i -sS --max-time 65 "https://codesentinel-1-w52d.onrender.com/api/health?deep=true"
   ```
3. Check **Render Dashboard → Logs** for:
   - `OOM / exit status 137` (`512 MB` ceiling exceeded — normal `2×8` Gunicorn peak is `~127–169 MiB`).
   - `Firebase Admin SDK not initialized` (check `FIREBASE_ADMIN_SDK_JSON` formatting and `FIREBASE_PROJECT_ID`).
   - `Redis fail-open triggered` (Upstash quota or TLS issue).
4. Verify keep-warm pingers:
   - **UptimeRobot Free** (5-minute primary HTTP + keyword monitors, public status page at `https://stats.uptimerobot.com/hn7iVIOolF`).
   - **GitHub Actions** `.github/workflows/keep-alive.yml` (secondary 5-minute cron; note GitHub Actions free-tier cron can lag during peak hours, so UptimeRobot is the primary wake keeper).

---

## 6. Free-Tier Limit Response Runbook

| Service | Free-Tier Ceiling | Symptom | Immediate Action |
|---------|-------------------|---------|------------------|
| **Render Free** | `512 MB` RAM, `0.1 CPU`, `750` instance-hrs/mo, `15m` idle sleep | `502`/`503` cold starts, OOM (`137`), or monthly hours near `750h` | Keep only 1 Render web service active (`CodeSentinel-1`; frontend stays on Vercel). Keep `GUNICORN_WORKERS=2`, `GUNICORN_THREADS=8`. If monthly hours are nearly exhausted, set GitHub repo variable `MIN_INSTANCES_ENABLED=true` to pause 5m `keep-alive.yml` pings (and pause UptimeRobot) so idle sleep conserves hours, or fail over to Cloud Run (`deploy-cloud-run.yml`). |
| **Upstash Redis Free** | Command & `256 MB` memory limits | `ERR max requests limit exceeded` in Render logs | **No outage:** `redis_client.py` enters a `15s` fail-open cooldown returning cache misses cleanly; `ResilientRateThrottle` & `consume_daily_quota` fall back to in-process memory. Check Upstash dashboard for hot keys, increase `REDIS_FAIL_OPEN_COOLDOWN=60` temporarily if noisy, or swap `REDIS_URL` at reset. |
| **Firebase Spark** | Firestore: `50k` reads, `20k` writes, `20k` deletes/day, `1 GiB`; RTDB: `100` concurrent connections, `10 GB/mo` | `429` / `RESOURCE_EXHAUSTED` from Firestore or RTDB cap | Check JSON logs (`fs_reads`, `fs_writes`) for abnormal spikes. SSE analysis routes already skip RTDB writes. Wait for midnight PT Spark quota reset; temporarily set `AI_KILL_SWITCH=true` or pause heavy usage if write quota is near exhaustion. |
| **Vercel Hobby** | `100 GB`/mo bandwidth, `100` deploys/day, non-commercial use | Deployment blocked or bandwidth alert | Confirm `frontend/vercel.json` `Cache-Control: public, max-age=31536000, immutable` on `/assets/*` is intact. Avoid rapid push loops triggering preview builds. Emergency fallback static config exists in `render.yaml` (`codesentinel-frontend`) if needed. |
| **AI Quotas (NVIDIA / Gemini / Groq)** | Free-tier RPM/RPD limits + app caps (`AI_DAILY_GLOBAL_BUDGET=400`, `AI_RATE_LIMIT_HOURLY=10/hour`, `AI_RATE_LIMIT_DAILY=25/day` in `settings.py`) | `ai.open_circuits` populated or `ai.quota_exhausted: true` on `/api/status/`; `429` `AI_RATE_LIMITED` / `AI_DAILY_BUDGET_EXCEEDED` | Single-provider exhaustion auto-fails over (`NVIDIA → Gemini → Groq`) and resets after `60s` (`AI_CIRCUIT_OPEN_SECONDS`). If global budget is exhausted or abused, tune `AI_DAILY_GLOBAL_BUDGET` / `AI_RATE_LIMIT_DAILY`, or set `AI_KILL_SWITCH=true` so deterministic scanners stay online (`include_ai: false`). |

---

## 7. Firebase Spark Backup Reality Check

**`.github/workflows/backup.yml` is intentionally omitted.**

### Why No Free, Secretless Automated Backup Exists on Spark
1. **No Native Scheduled Backups on Spark:** Managed Cloud Firestore scheduled backups and `gcloud firestore export gs://...` require upgrading to the **Firebase Blaze (pay-as-you-go)** plan (Cloud Storage bucket + export operation billing).
2. **Secretless CI Backups Are Impossible:** `infra/firestore.rules` enforces strict per-user isolation (`match /users/{uid}` requires `request.auth.uid == uid`; all other paths default-deny `allow read, write: if false`). Any automated cross-user export script requires a privileged `FIREBASE_ADMIN_SDK_JSON` service-account secret. Storing user Firestore dumps in GitHub Actions artifacts or third-party storage also violates data-minimization and user-deletion guarantees (deleted accounts would persist inside immutable CI artifacts).

### Data Loss Impact Assessment (Catastrophic Firestore Wipe)

| Data Category | Impact if Lost | Recoverability |
|---------------|---------------|----------------|
| **User Accounts & Auth** | Low | Users re-authenticate via GitHub OAuth (`Firebase Auth` + `POST /api/auth/session/` recreates `users/{uid}`). |
| **GitHub Source, PRs, Issues, Packages** | None | Canonical code and metadata live on GitHub, OSV.dev, npm, and PyPI. |
| **GitHub OAuth Tokens (`githubTokenEncrypted`)** | Low | Re-issued automatically when the user signs back in. |
| **Connected Repos & Consent Audit Records** | Medium (Lost) | Users must re-select connected repos and re-accept cookie/AI consent. |
| **Saved AI & Scanner Reports** (`pr_reviews`, `security_scans`, `dep_health`, `coverage_gaps`, `breaking_changes`, `docs`, `triage`, `tests`, `health_reports`) | **High (Irrecoverably Lost)** | Historical reports are not stored elsewhere; users can re-run scans on open PRs/repos, but past report history is permanently lost. |

> **Upgrade Path:** If durable point-in-time or scheduled backups become required, upgrade the Firebase project to **Blaze**, enable Cloud Firestore scheduled backups (`gcloud firestore backups schedules create`) or scheduled `gcloud firestore export` to a private, KMS-encrypted GCS bucket with strict retention lifecycle rules, and update the Privacy Policy retention disclosure accordingly.

---

## 8. Step-by-Step Incident Response Checklist

1. **Detect & Triage (0–5 min):**
   - Check **UptimeRobot** alert, the public status page (`https://stats.uptimerobot.com/hn7iVIOolF`), and **GitHub Issues** (`production-incident` label: `https://github.com/shubhranshumohanty2005-art/CodeSentinel/issues/new?labels=production-incident`).
   - Run `/api/health`, `/api/health?deep=true`, and `/api/status/` (Section 1).
   - Inspect **Render Logs**, **Vercel Logs**, **Sentry** (PII-scrubbed), and **Upstash / Firebase Console** usage graphs.
2. **Contain & Mitigate (5–15 min):**
   - Recent deploy regression → **Rollback** Render and/or Vercel (Section 2).
   - AI abuse / upstream outage → Set `AI_KILL_SWITCH=true` (Section 4.1).
   - Suspected credential exposure → **Rotate immediately** (Section 3), revoke exposed GitHub/provider keys, and check Render JSON logs (`uid_hash`, `request_id`) for anomalous requests.
   - Free-tier quota spike → Follow Section 6 for the affected service.
3. **Verify Recovery:**
   - Confirm `/api/health?deep=true` returns HTTP `200` (`"status": "healthy"`), `ai.open_circuits` is `[]` (unless `AI_KILL_SWITCH=true`), and UptimeRobot (`https://stats.uptimerobot.com/hn7iVIOolF`) returns `UP` for all three monitors.
   - Confirm core non-destructive flows work (landing page, `/status`, `/api/repos` read, deterministic scan).
4. **Document & Prevent:**
   - Open or update a GitHub Issue labeled `production-incident` with timeline (UTC), root cause, impact scope, mitigation taken, and follow-up action items (never include secrets, tokens, or user emails).
   - If a permanent source fix is required, ship via PR + CI (`ruff check`, `manage.py test`, `npm run lint`, `npm run build`, `docker compose build`, Firebase rules tests).
