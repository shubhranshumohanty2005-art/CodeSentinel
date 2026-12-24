# Security Policy

## Supported Versions

Security fixes are applied to `main` and the latest tagged release:

| Version | Supported |
| --- | --- |
| `1.4.x` (Latest) | ✅ Supported |
| `main` branch | ✅ Supported |
| `< 1.4.0` | ❌ Unsupported |

---

## Reporting a Vulnerability

**Please do NOT open public GitHub issues for security vulnerabilities.**

Report vulnerabilities privately using GitHub's **Private Vulnerability Reporting** form (preferred):

- https://github.com/shubhranshumohanty2005-art/CodeSentinel/security/advisories/new

If you are unable to use GitHub Private Vulnerability Reporting, you may send a private report to the published legal contact email listed in [`LICENSE`](LICENSE) and [`TERMS.md`](TERMS.md): `shubhranshumohanty2005@gmail.com`.

### What to Include

- Affected component, route, or file path (e.g., `/api/security-scan/`, `backend/apps/core/firebase_auth.py`, `infra/firestore.rules`)
- Clear reproduction steps or a minimal proof-of-concept (PoC)
- Security impact assessment (e.g., auth bypass, cross-user IDOR, token/secret exposure, XSS/CSRF/CSP bypass)
- Any suggested remediation if known

Do **not** include live user credentials, real GitHub OAuth tokens, or Firebase service account keys in your report.

---

## Response Targets

Target initial response is within **7 days** of receiving a private report:

| Severity | Initial Acknowledgment | Target Fix / Advisory |
| --- | --- | --- |
| Critical | Within 7 days | Within 7 days |
| High | Within 7 days | Within 14 days |
| Medium | Within 7 days | Within 30 days |
| Low | Within 7 days | Within 60 days |

---

## Scope

In scope:
- Frontend web application (`frontend/` hosted on Vercel Hobby)
- Backend Django REST API (`backend/` hosted on Render Free)
- All 9 CodeSentinel analyzer & AI features, SSE streaming/job status endpoints, and caching layers
- Firestore & Realtime Database security rules (`infra/firestore.rules`, `infra/database.rules.json`)

Out of scope:
- Volumetric/DoS traffic or brute-force exhaustion against hosted free-tier infrastructure (Render Free `512 MB` / `0.1 CPU`, Redis Cloud Free / Upstash Free Redis, Vercel Hobby, Firebase Spark, or free AI provider quotas)
- Social engineering, phishing, or physical attacks
- Vulnerabilities in third-party services outside CodeSentinel's repository code (report those upstream to the respective vendor)

---

## Safe Harbor

We support good-faith security research conducted responsibly against local setups or non-destructive verification paths:

- Keep testing focused on demonstrating impact without accessing, modifying, or exfiltrating other users' data.
- Avoid automated high-rate scanning against live free-tier deployments.
- Allow reasonable time for triage and remediation before public disclosure.

Researchers following these guidelines will not face legal action from project maintainers for good-faith reports made privately through GitHub Security Advisories.

---

## How Secrets & Tokens Are Handled

- **User GitHub OAuth Tokens:** Encrypted at rest in Firestore and Redis using `FIELD_ENCRYPTION_KEY` (`Fernet` / `MultiFernet` rotation) and never returned to frontend JavaScript.
- **Firebase Admin Credentials:** Loaded from environment secrets (`FIREBASE_ADMIN_SDK_JSON` or read-only Docker mount) and never committed to git.
- **PR Secret Scanner Guarantee:** Secrets matched in PR diffs are masked in memory immediately to their first 4 and last 2 characters (e.g., `AKIA******XY`). Raw secret values are never cached in Redis, stored in Firestore, written to logs, returned in API/SSE payloads, posted to GitHub comments, or sent to AI providers.

---

## Architecture Threat Model & Trust Boundaries

CodeSentinel separates untrusted browser clients, authenticated API execution, user-isolated storage, and external AI/SCM providers across four trust boundaries:

```text
[Zone 1: Browser SPA (Vercel Hobby)]
   |  HTTPS + Firebase ID Token (Bearer) + CSP / HSTS / CORS
   v
[Zone 2: Django REST API (Render Free / Gunicorn)]
   |  FirebaseAuthMiddleware -> request.user_id (never trusts client UID)
   |  Validation + Rate Limiting + Secret Scrubbing + Fernet Decryption
   +----------------------+------------------------+
   |                      |                        |
   v                      v                        v
[Zone 3: Persistence]  [Zone 3: Ephemeral]   [Zone 4: External HTTPS APIs]
Firestore (/users/uid) Redis TLS + RTDB      GitHub API, NVIDIA NIM,
(Owner-only rules)     (Client RTDB RO)      Gemini, Groq (via ai_client)
```

### Trust Boundaries & Key Threats

| Boundary | Untrusted Input / Actor | Primary Threats | Controls in Place |
| --- | --- | --- | --- |
| **Browser → Vercel / Django API** | Unauthenticated internet traffic, malicious PRs/repos rendered in UI | XSS, clickjacking, CSRF, oversized payloads, API flooding | Strict CSP/HSTS/XFO in `frontend/vercel.json`; `CORS_ALLOWED_ORIGINS` (no wildcards when `DEBUG=False`); `2 MiB` upload cap (`DATA_UPLOAD_MAX_MEMORY_SIZE`); `IPBurstRateThrottle` & `PublicEndpointRateLimitMiddleware` |
| **Django Middleware → Views/Services** | Forged Firebase ID tokens, revoked sessions, cross-user `repo_id` / UID tampering | Auth bypass, cross-user IDOR, path traversal | `FirebaseAuthMiddleware` (`backend/apps/core/firebase_auth.py`) enforces token verification on all `/api/*` except `PUBLIC_PATHS` (`/api/auth/session/`, `/api/health`, `/api/status`), enforces `check_revoked=True` on `SENSITIVE_PATHS`, and binds `request.user_id` server-side; `backend/apps/core/validation.py` validates `owner/repo`, git refs, job IDs, and repo-relative paths |
| **Client → Firebase Firestore / RTDB** | Direct Firebase SDK reads/writes from browser | Cross-tenant data access, tampering with backend job status | `infra/firestore.rules` restricts reads/writes strictly to `/users/{uid}/**` where `request.auth.uid == uid` and denies `/repos` + all other paths; `infra/database.rules.json` sets `job_status` client `.write: false` and isolates `presence` per `$uid`; verified in CI via Firebase Emulator (`infra/rules.test.mjs`) |
| **Backend → GitHub / AI Providers** | PR diffs, source files, repo metadata, AI provider responses | Secret leakage in logs/prompts/cache, prompt-borne raw secrets, SSRF/untrusted URLs, quota exhaustion | `require_ai_consent()` before AI dispatch; centralized `apps.ai.ai_client` (`NVIDIA NIM → Gemini → Groq`) with circuit breakers & daily/hourly throttles; `SecretScrubbingFilter` (`backend/codesentinel/settings.py`) redacts tokens, JWTs, URL credentials, emails, and code snippets from logs |

---

## Security Controls Summary

| Domain | Control / Mechanism | Implementation Reference |
| --- | --- | --- |
| **Secrets & Encryption** | `Fernet` / `MultiFernet` encryption for stored GitHub OAuth tokens; `SecretScrubbingFilter` log redaction; pre-commit hook + CI Gitleaks scan | `FIELD_ENCRYPTION_KEY`, `backend/codesentinel/settings.py`, `.githooks/pre-commit`, `.github/workflows/security.yml` |
| **Authentication & Session** | Firebase ID token verification per request with short SHA-256 token cache; mandatory revocation checks (`check_revoked=True`) on destructive/commit endpoints | `backend/apps/core/firebase_auth.py` (`FirebaseAuthMiddleware`, `SENSITIVE_PATHS`) |
| **Authorization & Data Isolation** | Server-side `request.user_id` scoping; Firestore `/users/{uid}/**` isolation and RTDB `.write: false` on `job_status` | `infra/firestore.rules`, `infra/database.rules.json`, `infra/rules.test.mjs` |
| **Input & AI Controls** | Regex/bounds validation for repo names, paths, refs, and job IDs; explicit `ai_consent: true` check; centralized AI fallback chain with circuit breakers & rate throttles | `backend/apps/core/validation.py`, `backend/apps/core/throttling.py`, `apps.ai.ai_client` |
| **HTTP Headers, CORS & Errors** | HSTS (`preload`), `nosniff`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, strict API CSP (`default-src 'none'; script-src 'none'`), wildcard stripping when `DEBUG=False`, JSON-only error responses (`JsonErrorHardeningMiddleware`) | `frontend/vercel.json`, `backend/codesentinel/settings.py` |
| **CI/CD & Supply Chain** | Least-privilege `GITHUB_TOKEN` (`contents: read` default), CodeQL SAST (`python`, `javascript-typescript`), Gitleaks secret scan, `pip-audit`, `npm audit`, Ruff security lint, weekly Dependabot PRs. Dependabot scans `frontend/`, `infra/`, `backend/` (pip + docker), GitHub Actions, and Docker; all 32 historical alerts are `fixed`, 0 `open`, 0 `dismissed` (verified via GitHub API). | `.github/workflows/ci.yml`, `.github/workflows/security.yml`, `.github/dependabot.yml` |

| **External Audit** | Mozilla HTTP Observatory v2 scan of `code-sentinel-seven.vercel.app`: grade **A+**, score **135**, tests_passed **12**, tests_failed **0**, scan id **140440929** (verified via `observatory-api.mdn.mozilla.net/api/v2/scan`, POST). | `observatory-api.mdn.mozilla.net` | |

---

## Remaining Free-Tier Risks & Assumptions

1. **Single-Region Free Hosting & Cold Starts (Render Free / Vercel Hobby):** Render Free instances (`512 MB` RAM, `0.1 CPU`) sleep after ~15 minutes of idle time. `/api/auth/session/` and `/api/csp-report/` use atomic fixed-window Redis counters (`cache.add` + `cache.incr`); if Redis (`REDIS_URL`) is temporarily unreachable, `_AtomicFixedWindowCounter` and `ResilientRateThrottle` fall back to in-process per-worker counters (never failing open for `/api/auth/session/`), which are per-worker rather than globally synchronized. Client IP is resolved by a single trusted resolver (`get_client_ip` in `backend/apps/core/throttling.py`) shared by all throttles: it returns `CF-Connecting-IP` only when `CF-RAY` is present and the immediate peer is a trusted internal proxy (provably via Cloudflare), otherwise indexes `X-Forwarded-For` strictly from the right (`-THROTTLE_TRUSTED_PROXIES`). A client-supplied leftmost `X-Forwarded-For` value never changes the rate-limit key. `THROTTLE_TRUSTED_PROXIES` is configurable by env var (default `3` in production, `0` in debug; set in `render.yaml` and `backend/codesentinel/settings.py`). If Render or Cloudflare changes the proxy chain (adds/removes a hop), adjust `THROTTLE_TRUSTED_PROXIES` accordingly and re-run the live throttle verification (`POST /api/auth/session/` 11th attempt = 429; 70-request parallel burst to `/api/csp-report/` = 30 x 204 + 40 x 429 with `Retry-After`).
2. **Shared Free-Tier AI Quotas:** Backend AI features share project-wide NVIDIA NIM, Gemini, and Groq free-tier API keys. `AIGenerationHourlyThrottle` / `AIGenerationDailyThrottle` mitigate single-user abuse, but coordinated multi-account traffic can still exhaust upstream provider quotas.
3. **Public Repository & Public CI Logs:** CodeSentinel is a public GitHub repository; workflow logs are publicly readable. Workflows must never echo environment secrets, and `gitleaks/gitleaks-action@v2` relies on personal-repo free usage (if transferred to a GitHub Organization, configure `GITLEAKS_LICENSE` or switch to the `zricethezav/gitleaks` CLI binary).
4. **COOP `same-origin-allow-popups` Exception (GitHub OAuth Popup):** `frontend/vercel.json` sets `Cross-Origin-Opener-Policy: same-origin-allow-popups` on the SPA instead of `same-origin` because Firebase's `signInWithPopup(auth, GithubAuthProvider)` relies on cross-origin popup window status (`window.closed` / opener checks) during GitHub OAuth sign-in. The Django API (`backend/codesentinel/settings.py`) enforces strict `Cross-Origin-Opener-Policy: same-origin`.
5. **Landing Iframe Framing & Style Exceptions (`frontend/vercel.json`):** `script-src 'unsafe-inline'` has been removed from the main SPA (`script-src 'self' https://apis.google.com https://www.gstatic.com`, `X-Frame-Options: DENY`, `frame-ancestors 'none'`, `Cross-Origin-Resource-Policy: same-origin`). Only `/landing-pages/kage.html` relaxes `X-Frame-Options: SAMEORIGIN` and `frame-ancestors 'self'` (plus legacy landing inline script/style) so the `/` homepage `<iframe>` can embed it cleanly; no other frontend route permits framing. Both main and landing CSP headers send violations via `report-uri` and `Reporting-Endpoints` (`report-to csp-endpoint`) to our rate-limited `POST /api/csp-report/` collector (`30/min` per IP, `16 KB` cap, stripped URLs only). Residual style `'unsafe-inline'` remains for React Three/Framer/Tailwind compatibility, and `frontend/.env.production` holds the public Firebase Web SDK `VITE_FIREBASE_API_KEY` (protected via GCP HTTP-referrer/API restrictions and locked-down Firestore/RTDB rules).
6. **Direct RTDB Access Outside `job_status`:** All durable Firestore access is strictly server-mediated via the Django Admin SDK. `infra/firestore.rules` sets `allow read, write: if false` for all documents (default deny); RTDB (`infra/database.rules.json`) sets top-level `.read: false` / `.write: false`, clients read `job_status/$uid/$repoId/$jobId` only, and no `presence` path exists. The rules were deployed to live `devlog-ai-a07cf` on 2026-12-13 and the live rules now match `main` exactly (verified 2026-12-13: empty diff for both RTDB and Firestore). An unauthenticated read of `/.json`, `/job_status.json`, `/job_status/anyuid.json` or `/presence.json` returns `401 Permission denied`, and a Firestore REST read returns `403`. The frontend only reads `job_status/{uid}/{repoId}/{jobId}`.
7. **Action Tag Pinning & Advisory Ruff Rules:** Existing workflows reference major action tags (e.g., `@v7`, `@v3`, `@v2`) managed via Dependabot rather than immutable commit SHAs. Additionally, `ruff check --select S backend` is currently split in CI into a blocking critical-rule gate (`S102,S103,S104,S108,S113,S301,S307,S501,S506,S602,S603,S605,S608,S701`) and an advisory full-`S` report covering existing `S110`, `S105`, and `S324` findings.

---

## Rotate-Secrets Checklist

Follow this order whenever a credential is suspected exposed or during scheduled key rotation:

1. **`FIELD_ENCRYPTION_KEY` (Zero-Downtime `MultiFernet` Rotation):**
   - Generate a new 32-byte URL-safe base64 key (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`).
   - Set `FIELD_ENCRYPTION_KEY="<NEW_KEY>,<OLD_KEY>"` in Render / Cloud Run Secret Manager so new writes encrypt with `<NEW_KEY>` while existing records decrypt with `<OLD_KEY>`.
   - Re-save/re-encrypt stored user GitHub tokens (or prompt users to reconnect GitHub), then remove `<OLD_KEY>` after migration.
2. **`DJANGO_SECRET_KEY`:**
   - Generate a fresh 50+ character random string and update Render / Secret Manager; redeploy backend.
3. **`GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET`:**
   - Rotate the OAuth App client secret in GitHub Developer Settings (`Settings → Developer settings → OAuth Apps`), update Render / Secret Manager, and revoke compromised user OAuth tokens if needed.
4. **`FIREBASE_ADMIN_SDK_JSON`:**
   - Create a new service account key in Google Cloud IAM, deploy it to Render / Secret Manager, verify `/api/health?deep=true`, and **delete/disable the old key** in GCP IAM.
5. **AI Provider Keys (`NVIDIA_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`):**
   - Generate replacement keys in each provider console, update Render / Secret Manager, and revoke the old keys immediately.
6. **`REDIS_URL` (Redis Cloud Free active store / Upstash fallback):**
   - For Redis Cloud Free (active store: `30 MB` RAM, `30` connections, `100` ops/sec, `5 GB/mo` bandwidth, ephemeral), regenerate the default user password in Redis Cloud, update `REDIS_URL` in Render / Secret Manager (removing `UPSTASH_REDIS_REST_*` if set), and redeploy.
   - If using Upstash Redis, rotate the Upstash Redis password/token, update `REDIS_URL` (`rediss://...`) in Render / Secret Manager, and redeploy.
   - Flushing Redis resets rate-limit windows, daily budget/usage/provider quota caches, SSE slots, batch locks, and L2 caches only (Firestore remains the system of record).
7. **Post-Rotation Verification:**
   - Run `GET /api/health?deep=true` and confirm `redis: ok` and `firebase: ok`.
   - Trigger `.github/workflows/prod-monitor.yml` via `workflow_dispatch` to confirm end-to-end health.

---

## Completed Manual Steps (Verified / Reported 2026-12-13)

- **Render Environment (`backend/`):** Confirmed `CORS_ALLOWED_ORIGINS=https://code-sentinel-seven.vercel.app` and `DJANGO_DEBUG=False` behavior live (`CORS` exact origin match, `404` JSON without stack traces, `localhost` blocked). *(Exact Render dashboard values remain dashboard-private.)*
- **Google Cloud / Firebase API Key Restrictions:** Completed by owner on 2026-12-13 in Google Cloud Console (`https://code-sentinel-seven.vercel.app/*` HTTP referrer + Firebase API restrictions).
- **GitHub Secret Scanning & Dependabot:** Confirmed enabled via GitHub API on 2026-12-13 (`secret_scanning`, `secret_scanning_push_protection`, Dependabot `vulnerability-alerts`, and `dependabot_security_updates`).
- **GitHub `main` Branch Ruleset (Complete):** Active ruleset `"Protect main"` (id 28809479) enforces deletion and non-fast-forward blocks plus `required_linear_history` (linear history added 2026-12-24), requires pull requests (`required_approving_review_count: 0`, `dismiss_stale_reviews_on_push: true`, `required_review_thread_resolution: true`, `bypass_actors: []`), and requires all 8 CI/Security status checks with strict policy (`backend`, `frontend`, `firebase-rules`, `docker`, `Secret Scan (Gitleaks)`, `Dependency & Static Security Audit`, `CodeQL SAST (python)`, `CodeQL SAST (javascript-typescript)`).
- **Vercel Dashboard & Account 2FA/Passkeys:** Deployment Protection, Vercel Firewall, Vercel Web Analytics, and hardware/app 2FA across GitHub, Vercel, Render, Firebase/GCP, and Upstash completed by owner on 2026-12-13.
- **Authenticated Smoke Test (GitHub sign-in → session → repo load → PR Review):** Verified works, manually, by the owner on 2026-12-13. Automated re-runs require a throwaway `TEST_GITHUB_USER` / `TEST_GITHUB_PASSWORD` account, which is not stored in the repo.
- **Frontend and authenticated flow manually verified by owner on 2026-12-13, main c4a8479.**

## Kage Landing Iframe Sandbox

`/landing-pages/kage.html` is embedded by `frontend/src/components/landing/KageLanding.jsx` with
`sandbox="allow-downloads allow-forms allow-modals allow-popups allow-scripts"` and **no** `allow-same-origin`.
The frame therefore runs in an opaque origin: it cannot read `window.parent`, `contentDocument` injection from
the React page is impossible, and all of its images are cross-origin (hence `Cross-Origin-Resource-Policy: cross-origin`
for `/landing-pages/*` and `crossOrigin='anonymous'` image loads). The CTA ("Begin the walk") navigates the app via
`parent.postMessage({ type: 'kage:cta' }, '*')`, which `KageLanding` accepts only when
`event.source === frame.contentWindow` and routes to `/dashboard`. `allow-same-origin` is deliberately not combined
with `allow-scripts`: that combination lets a frame remove its own sandbox and escalate to the parent document.
`/landing-pages/kage.html` alone keeps `frame-ancestors 'self'` + `X-Frame-Options: SAMEORIGIN` so the homepage can
embed it while other sites cannot.

## Periodic Maintenance

- **Monthly dependency review:** Review Dependabot alerts and security advisories; bump direct dependencies and add overrides/constraints for transitive ones as needed. Regenerate lockfiles.
- **Rotate secrets every 90 days:** Follow the Rotate-Secrets Checklist above for `FIELD_ENCRYPTION_KEY`, `DJANGO_SECRET_KEY`, OAuth secrets, Firebase Admin credentials, AI provider keys, and `REDIS_URL`.
- **Re-run Observatory and live throttle checks after any infra change:** After Render, Cloudflare, or Vercel changes, re-run `curl -sI` header checks, Mozilla HTTP Observatory, and the live throttle verification (session 429 on attempt 11; CSP burst 30 x 204 + 40 x 429).
- **Re-test the OAuth popup if COOP changes:** If `Cross-Origin-Opener-Policy` is changed from `same-origin-allow-popups`, re-test Firebase `signInWithPopup` with GitHub OAuth provider.
