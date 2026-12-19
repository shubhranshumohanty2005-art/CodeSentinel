# Authenticated Manual Smoke Test Checklist

Run this smoke test manually in Chrome/Edge DevTools after deploying security hardening or updating Render/Vercel/Firebase settings.

- **Frontend:** `https://code-sentinel-seven.vercel.app`
- **Backend:** `https://codesentinel-1-w52d.onrender.com`
- **Tip (Free Tier):** Wake Render first by opening `https://codesentinel-1-w52d.onrender.com/api/health` in a tab and waiting for `{"status":"healthy"}`.

Open **DevTools** (`F12`) → **Network** (`Preserve log` checked) and **Console** before starting.

---

## Step 1: GitHub Sign-In (`/login`)

1. Open `https://code-sentinel-seven.vercel.app/login`.
2. Choose **Public repos only (Recommended minimum)**, tick the consent checkbox, and click **Sign in with GitHub**.
3. Complete the GitHub OAuth popup.

- **Check in DevTools:**
  - **Console:** `0` Content Security Policy (`CSP`) errors and `0` uncaught JS errors.
  - **Network:** Document `GET /login` returns `200`; `identitytoolkit.googleapis.com` / `securetoken.googleapis.com` requests return `200`.
  - **Response Headers (`/login`):** `Cross-Origin-Opener-Policy: same-origin-allow-popups`, `X-Frame-Options: DENY`, `Strict-Transport-Security: max-age=63072000; includeSubDomains; preload`.
  - **Application → Cookies:** Check if Firebase Auth sets any domain cookies vs IndexedDB (`firebaseLocalStorageDb`); CodeSentinel does not store session auth tokens in `localStorage` and does not set backend auth cookies (backend API auth uses `Authorization: Bearer <Firebase ID Token>` per request). Any functional consent cookie is `Secure` / `SameSite=Lax`.
- **If it fails:**
  - **Popup immediately closes or hangs ("Unable to close window" / COOP error in Console):** Likely COOP changed away from `same-origin-allow-popups`. Check/revert `frontend/vercel.json` in `cdc6abe` (or `c3c4a5e`).
  - **CSP `frame-src` or `script-src` error on `apis.google.com` / `firebaseapp.com`:** Check/revert `Content-Security-Policy` in `frontend/vercel.json` (`cdc6abe`).
  - **Firebase `auth/unauthorized-domain` or `API key expired/blocked`:** Check Google Cloud HTTP referrer restrictions allow `https://code-sentinel-seven.vercel.app/*`.

---

## Step 2: Backend Session Creation (`POST /api/auth/session/`)

Automatically runs right after Step 1 popup sign-in succeeds, redirecting you to `/dashboard`.

- **Check in DevTools:**
  - **Network:** Look for `OPTIONS /api/auth/session/` (`200`) and `POST /api/auth/session/` (`200` on `https://codesentinel-1-w52d.onrender.com/api/auth/session/`).
  - **Request Headers:** `Origin: https://code-sentinel-seven.vercel.app`, `Authorization: Bearer <token>`.
  - **Response Headers:** `Access-Control-Allow-Origin: https://code-sentinel-seven.vercel.app`, `Access-Control-Allow-Credentials: true`.
  - **Response Body:** JSON profile with `uid`, `githubLogin`, and `oauthScope` — verify **no raw GitHub token** is returned.
- **If it fails:**
  - **Blocked by CORS / `No 'Access-Control-Allow-Origin' header`:** Check Render env var `CORS_ALLOWED_ORIGINS=https://code-sentinel-seven.vercel.app` (no trailing slash) and check `backend/codesentinel/settings.py` (`cdc6abe`).
  - **`400 INVALID_INPUT`:** Schema strict validation (`reject_unknown_fields` in `backend/apps/core/views.py`) rejected a payload field -> inspect request JSON keys; revert `fe87cfb` / `d76886c` if schema mismatched frontend.
  - **`401 AUTH_TOKEN_INVALID`:** Firebase token verification failed -> check `FIREBASE_ADMIN_SDK_JSON` on Render and system clock.
  - **`429 RATE_LIMITED`:** Exceeded `AUTH_SESSION_RATE_LIMIT` (`10/min` per IP+token or token-less IP, and `40/min` shared-NAT ceiling per IP) -> wait for the `Retry-After` header seconds shown in UI.

---

## Step 3: Loading Repositories (`GET /api/github/repos/` + `GET /api/repos`)

On `/dashboard` or any analyzer repo selector (`RepoSelect`), wait for repositories to populate.

- **Check in DevTools:**
  - **Network:** `GET /api/github/repos/` (or `/api/repos`) returns `200` (not `304` loop, not `500`), with `Access-Control-Allow-Origin: https://code-sentinel-seven.vercel.app`.
  - **Console:** `0` CSP or CORS errors; zero raw `gho_` / `ghp_` tokens logged or stored in `localStorage`.
  - **RTDB WebSocket (if `/dashboard` or analyzer job runs):** Look under **Network → WS** for `wss://*.firebaseio.com` or `wss://*.firebasedatabase.app` connecting cleanly (`101 Switching Protocols`) with zero `PERMISSION_DENIED` warnings when reading `job_status/{uid}/{repoId}/{jobId}`.
- **If it fails:**
  - **`401 GITHUB_TOKEN_MISSING` / `403`:** Encrypted GitHub token could not be decrypted (`FIELD_ENCRYPTION_KEY` mismatch on Render) or GitHub token revoked -> sign out and re-sign in at `/login`.
  - **`403 SSRF/host rejected`:** Outbound URL validation in `backend/apps/github_integration/url_safety.py` rejected a non-allowlisted host -> check Render logs or revert `3f19a4a` / `78d2e6a`.

---

## Step 4: One AI Action — PR Review (`POST /api/pr-review/analyze/`)

1. Navigate to `https://code-sentinel-seven.vercel.app/pr-review`.
2. Pick a repository with an open or merged PR, select a PR number, tick the AI consent checkbox, and click **Analyze PR**.

- **Check in DevTools:**
  - **Network:** `POST https://codesentinel-1-w52d.onrender.com/api/pr-review/analyze/` returns `200` (`application/json` or `text/event-stream` depending on tool).
  - **Consent Gate Check (optional quick check):** Untick the consent box and try submitting — verify **0 network calls** are sent and an inline `role="alert"` message appears.
  - **DOM & Rendering:** Rendered summary, risk score, and file comments appear properly formatted with zero clickable `javascript:` links and **no CSP violations** in Console.
  - **Rate Limit / Quota Fallback:** If free AI quotas are exhausted, the UI displays the friendly notice without a `500` HTML error or stack trace.
- **If it fails:**
  - **`400 INVALID_INPUT`:** Request schema mismatch between frontend and `validate_owner_repo` / `reject_unknown_fields` -> check exact request payload fields; inspect/revert `17b4afe` or `fe87cfb`.
  - **`403 AI_CONSENT_REQUIRED`:** Consent flag missing from request body (`ai_consent: true`).
  - **`502` / AI output validation error:** Model output failed strict JSON validation (`validate_ai_output` in `backend/apps/ai/guardrails.py`) -> check `backend/apps/ai/guardrails.py` (`71397ce`).

---

## Automated Authenticated Smoke Test (`scripts/smoke-test.js`)

Run this zero-dependency Node 20+ script after deploying backend changes to verify `/api/auth/me/`, cheap read/validation probes across all 5 core tools (no false `429`/`5xx`), and optional SSE completion + 3-stream concurrency capping (`429 CONCURRENT_STREAM_LIMIT`):

### 1. Get a Short-Lived Firebase ID Token (Never Commit or Share It)
1. Sign in at `https://code-sentinel-seven.vercel.app/login`.
2. Open DevTools (`F12`) → **Network**, filter by `codesentinel-1-w52d.onrender.com`, and reload `/dashboard`.
3. Click any authenticated API request (e.g. `GET /api/repos`) → **Headers** → copy the token value after `Authorization: Bearer `.
   *(Firebase ID tokens expire after ~1 hour; treat it like a password and close the terminal when done.)*

### 2. Run the Script
```bash
# PowerShell (Windows)
$env:TEST_AUTH_TOKEN="<paste-firebase-id-token>"
node scripts/smoke-test.js

# Optional: include SSE completion + 3-concurrent-stream cap check
$env:SMOKE_TEST_REPO="owner/repo"
node scripts/smoke-test.js

# Bash / macOS / Linux
TEST_AUTH_TOKEN="<paste-firebase-id-token>" node scripts/smoke-test.js
```

To verify GitHub webhook HMAC enforcement after setting `GITHUB_WEBHOOK_SECRET` on Render:
```bash
node scripts/setup-webhook.js                          # generates secret + prints GitHub settings
GITHUB_WEBHOOK_SECRET="<secret>" node scripts/test-webhook.js
```

---

## Emergency Rollback Quick Reference

If a production regression is isolated to PR #23 (`c3c4a5e`), revert only the offending merge/commit on a new branch:

```bash
git checkout -b fix/revert-sec-regression main
git revert -m 1 c3c4a5e   # or revert specific commit: cdc6abe (headers/CORS), d76886c (API auth/validation), 78d2e6a (GitHub/AI/XSS)
```
