# CodeSentinel Platform Security & Hardening Guide

This document covers the edge, CORS, transport, Firebase, and platform security configuration for CodeSentinel's deployed architecture:

- **Frontend**: Static React + Vite SPA hosted on Vercel (`https://code-sentinel-seven.vercel.app`, configured via `frontend/vercel.json` and `frontend/vite.config.js`).
- **Backend**: Django 5.2 + DRF + Gunicorn in Docker on Render (`https://codesentinel-1-w52d.onrender.com`, configured via `backend/codesentinel/settings.py` and `render.yaml`).
- **Auth & Realtime State**: Firebase Auth (`signInWithPopup` GitHub OAuth), Firestore (server-mediated only via Firebase Admin SDK), and Firebase Realtime Database (`infra/firestore.rules`, `infra/database.rules.json`, `firebase.json`).

---

## 1. Static Vite SPA Security Headers & CSP Architecture (`frontend/vercel.json`)

### Why Static `vercel.json` Headers Instead of SSR Nonces
CodeSentinel's frontend is a **static React + Vite build (`dist/index.html`)**, not Next.js SSR. On Vercel Hobby, static HTML files are served directly from the edge CDN without per-request server rendering, so per-request CSP script nonces are not generated at HTML serve time.

Instead, we enforce strict static CSP without `'unsafe-inline'` or `'unsafe-eval'` in `script-src`:

- **Why `'unsafe-inline'` is removed from SPA `script-src`**: `frontend/index.html` and the built `dist/index.html` contain **zero inline `<script>` tags** — only external ES module scripts under `/assets/`. Removing `'unsafe-inline'` and `'unsafe-eval'` blocks injected inline script execution (XSS) across all SPA routes.
- **Why `style-src` retains `'unsafe-inline'`**: React inline `style={{ ... }}` attributes, Framer Motion runtime animations, Three.js canvas styling, and `kage.css` (`fonts.googleapis.com`) require inline style attributes / dynamic `<style>` injection.
- **Why `/landing-pages/kage.html` has a scoped header override**:
  - `frontend/src/components/landing/KageLanding.jsx` renders `/landing-pages/kage.html` inside a same-origin `<iframe>`.
  - `kage.html` is a static, unauthenticated WebGL landing page containing inline `<script>` and `<style>` blocks.
  - Therefore, `/(.*)` enforces `X-Frame-Options: DENY` and `frame-ancestors 'none'` and strict `script-src` (no `'unsafe-inline'`) across the entire authenticated app, while a later rule for `/landing-pages/kage.html` overrides **only** `X-Frame-Options: SAMEORIGIN` and its static CSP (`frame-ancestors 'self'`, `connect-src 'self'`, `form-action 'none'`) so the landing page iframe continues to work without weakening the app.
- **Why `Cross-Origin-Opener-Policy` is `same-origin-allow-popups` on Vercel**:
  - Firebase `signInWithPopup(auth, provider)` opens an OAuth popup (`https://<project>.firebaseapp.com/__/auth/handler`).
  - Setting `Cross-Origin-Opener-Policy: same-origin` on the frontend would sever `window.opener` between the SPA and the OAuth popup, breaking GitHub sign-in. `same-origin-allow-popups` preserves popup OAuth while isolating the page from untrusted openers.
- **Zero production source maps**:
  - `frontend/vite.config.js` sets `build.sourcemap = false` (changed from `'hidden'`, which still wrote `.js.map` files into `dist/assets/`).

---

## 2. Backend API Headers & CORS (`backend/codesentinel/settings.py` & `render.yaml`)

- **CORS origin allowlist**:
  - `_default_prod_cors_origins` in `backend/codesentinel/settings.py` and `CORS_ALLOWED_ORIGINS` in `render.yaml` are locked strictly to `https://code-sentinel-seven.vercel.app` when `DEBUG=False` (no `http://localhost:5173` or `http://127.0.0.1:5173` when `CORS_ALLOW_CREDENTIALS = True`).
  - Wildcard origins (`*`) in `CORS_ALLOWED_ORIGINS` and `DJANGO_ALLOWED_HOSTS` are stripped when `DEBUG=False`.
- **HSTS Preload**:
  - `SECURE_HSTS_SECONDS = 63072000` (2 years), `SECURE_HSTS_INCLUDE_SUBDOMAINS = True`, `SECURE_HSTS_PRELOAD = True`.
- **API Security Headers (`ApiSecurityHeadersMiddleware`)**:
  - `Content-Security-Policy`: `default-src 'none'; style-src 'self'; script-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`
  - `Cross-Origin-Opener-Policy`: `same-origin`
  - `Cross-Origin-Resource-Policy`: `cross-origin` on `/api/*` (required so the Vercel frontend origin can consume cross-origin API responses and SSE streams) and `same-origin` elsewhere.
  - `Permissions-Policy`: disables `camera`, `microphone`, `geolocation`, `payment`, `usb`, `magnetometer`, `gyroscope`, `accelerometer`, and `browsing-topics`.
  - `Referrer-Policy`: `strict-origin-when-cross-origin`
  - Preserves SSE streaming (`SSEAwareGZipMiddleware`, `SSEAwareConditionalGetMiddleware`).

---

## 3. Firebase Rules Hardening (`infra/`)

- **Firestore (`infra/firestore.rules`)**:
  - Frontend (`frontend/src/firebase.js`) never accesses Firestore directly; all Firestore operations go through Django using the Firebase Admin SDK (which bypasses Security Rules).
  - Direct client reads and writes are denied across all collections (`allow read, write: if false;`), preventing authenticated clients from reading encrypted token fields or tampering with consent/report documents directly.
- **Realtime Database (`infra/database.rules.json`)**:
  - Root default deny (`".read": false, ".write": false`).
  - `job_status/$uid/$repoId/$jobId`: UID-scoped `.read`, `.write: false` (server-written via Admin SDK).
  - `presence/$repoId/$uid`: UID-scoped `.read`/`.write` with `.validate` enforcing `{ online: boolean, lastActive: number }` (deletions via `set(ref, null)` / `onDisconnect().remove()` remain allowed).

---

## 4. Vercel Firewall / WAF (Hobby Free Tier)

Vercel Hobby includes basic DDoS mitigation and up to **3 custom Firewall rules** in the Vercel Dashboard (`Project → Security → Firewall`):

1. **Block high-risk automated scanners / bad paths**:
   - Condition: `Request Path` starts with `/wp-admin`, `/wp-login`, `/.env`, `/.git`, `/xmlrpc.php`, or `/phpmyadmin`.
   - Action: `Deny` (403).
2. **Challenge or rate-limit suspicious non-browser traffic on `/landing-pages/`**:
   - Action: `Challenge` if `User-Agent` is empty or matches common aggressive scraper patterns.
3. **IP / ASN Blocks**:
   - Add temporary `Deny` rules in the Firewall UI during active abuse spikes.

*(Note: Vercel Attack Challenge Mode can also be toggled on temporarily during active L7 floods on Hobby.)*

---

## 5. Bot Protection Options on Free Tiers

- **Vercel BotID**: Vercel BotID is built for Next.js / Vercel Functions (App Router / middleware integration) and is **not** applicable to a static Vite SPA talking directly to a Django backend on Render.
- **Recommended Free-Tier Option — Firebase App Check (reCAPTCHA v3)**:
  - **Free tier**: Up to **10,000 assessments/month** (or reCAPTCHA Enterprise free tier: 10,000/month) via Google reCAPTCHA v3 + Firebase App Check.
  - **Frontend**: Initialize `initializeAppCheck(app, { provider: new ReCaptchaV3Provider(VITE_RECAPTCHA_SITE_KEY), isTokenAutoRefreshEnabled: true })` in `frontend/src/firebase.js`. This protects Firebase Auth & RTDB automatically once enforced in Firebase Console.
  - **Backend (optional note for Agent B)**: Attach `X-Firebase-AppCheck` header from `getToken(appCheck)` on sensitive unauthenticated/expensive endpoints (`/api/auth/session/`, AI generation endpoints) and verify via `firebase_admin.app_check.verify_token(token)` in Django middleware/decorator, failing open in local dev (`DEBUG=True`) and enforcing in production once rolled out.
  - **CSP impact if enabled**: Add `https://www.google.com/recaptcha/` and `https://www.gstatic.com/recaptcha/` to `script-src` and `frame-src` in `frontend/vercel.json`.

---

## 6. Custom Domain DNS Hardening (CAA & DNSSEC)

If/when attaching a custom domain (e.g. `codesentinel.dev` / `api.codesentinel.dev`):

1. **CAA Records** (restrict which CAs may issue TLS certificates for your domain):
   - Vercel & Render both issue certificates via **Let's Encrypt** (`letsencrypt.org`), and Google/Firebase domains use `pki.goog` if needed:
     ```dns
     @   IN CAA 0 issue "letsencrypt.org"
     @   IN CAA 0 issuewild "letsencrypt.org"
     @   IN CAA 0 iodef "mailto:security@<your-domain>"
     ```
2. **DNSSEC**:
   - Enable DNSSEC at your DNS provider (e.g., Cloudflare DNS or Registrar) and publish the `DS` record at your domain registrar.
3. **Subdomain Isolation**:
   - Serve the SPA on the root/app domain (`app.<domain>`) and the Django API on a separate subdomain (`api.<domain>`), avoiding wildcard cookies across unrelated subdomains.

---

## 7. Render TLS, Free-Tier Constraints & Log Drains

- **TLS**: Render provisions and auto-renews Let's Encrypt TLS certificates for `.onrender.com` and custom domains, sitting behind Cloudflare edge TLS (TLS 1.2 / 1.3, HTTP/2 & HTTP/3).
- **HSTS Preload**: With `SECURE_HSTS_SECONDS = 63072000` and `SECURE_HSTS_PRELOAD = True` in `settings.py`, HTTPS is enforced for 2 years. Note that `.onrender.com` is a shared platform suffix; HSTS preload submission at `hstspreload.org` applies once using your own custom domain.
- **Log Drains**:
  - Render's native external log drains require a paid plan.
  - On the free tier, `backend/codesentinel/settings.py` outputs structured JSON logs (`LOG_FORMAT=json` when `DEBUG=False`) scrubbed by `SecretScrubbingFilter` (`scrub_log_text`) to `stdout` (retained briefly in Render Dashboard).
  - For persistent client/server error alerting on free tiers, configure `SENTRY_DSN` / `VITE_SENTRY_DSN` (Sentry Developer free tier) or periodically inspect Render logs for `codesentinel.security` warnings.
- **CSP Reporting (optional)**:
  - If `VITE_SENTRY_DSN` is enabled, Sentry provides a CSP report endpoint (`https://o<org>.ingest.sentry.io/api/<project>/security/?sentry_key=<key>`). Avoid adding `Reporting-Endpoints` / `report-to` until a live collector URL is configured.

---

## 8. Manual Dashboard & Repository Hardening Checklist

Run or verify these manual platform settings outside Git:

- [ ] **Render Dashboard (`CodeSentinel-1` → Environment)**:
  - Verify `CORS_ALLOWED_ORIGINS` is set to `https://code-sentinel-seven.vercel.app` (remove any previously synced `localhost:5173` / `127.0.0.1:5173` entries).
  - Verify `DJANGO_DEBUG=False`, `DJANGO_ALLOWED_HOSTS` has no `*`, and `DJANGO_SECRET_KEY`, `FIELD_ENCRYPTION_KEY`, `FIREBASE_ADMIN_SDK_JSON`, `REDIS_URL`, and AI/GitHub keys are set.
- [ ] **Firebase Console (`devlog-ai-a07cf`)**:
  - Deploy updated rules: `firebase deploy --only firestore:rules,database`
  - **Authentication → Settings → Authorized domains**: Restrict strictly to `code-sentinel-seven.vercel.app`, `devlog-ai-a07cf.firebaseapp.com`, and `localhost` (only if local dev requires it; remove unused preview/test domains).
  - **App Check** (optional): Register Web app with reCAPTCHA v3 and enforce on RTDB/Auth after verification.
- [ ] **Vercel Dashboard (`code-sentinel-seven`)**:
  - **Settings → Deployment Protection**: Enable *Vercel Authentication* (or *Standard Protection*) for Preview Deployments so unauthenticated preview URLs do not expose pre-release builds.
  - **Settings → Security → Firewall**: Add the 3 free-tier WAF rules (path scanner block, landing scraper challenge, emergency IP block).
  - **Settings → Git**: Ensure Production Branch is `main` and ignored build step / PR checks pass before deploy.
- [ ] **GitHub Repository Settings (`Branches → main`)**:
  - Require pull request reviews before merging (at least 1 approval).
  - Dismiss stale pull request approvals when new commits are pushed.
  - Require status checks to pass before merging (CI backend check/tests, frontend build, Ruff).
  - Block force pushes and branch deletions on `main`.
  - Enable Dependabot alerts & Secret Scanning + Push Protection (free for public repos).
