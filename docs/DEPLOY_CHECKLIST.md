# CodeSentinel — Production Deploy & Rate-Limit Checklist

> Companion guide to [HARDENING_PLAN.md](HARDENING_PLAN.md) and [RUNBOOK.md](RUNBOOK.md).

## 1. Architecture Reminder

| Layer | Hosting / Plan | Public URL | Serves `/api/*`? |
| --- | --- | --- | --- |
| **Frontend SPA** | Vercel Hobby (React 18 + Vite 6 static build) | `https://code-sentinel-seven.vercel.app` | **No** — serves static assets + SPA rewrite to `/index.html` |
| **Backend API** | Render Free (Django 5.2 + DRF + Gunicorn `gthread`, 2×8) | `https://codesentinel-1-w52d.onrender.com` | **Yes** — all `/api/*` traffic hits Render (Cloudflare → Render LB → Gunicorn) |
| **Rate-Limit / Cache Store** | Upstash Redis Free (`ap-south-1`, Mumbai) | `rediss://...` (TLS) + optional REST URL | Yes — sliding-window counters + SWR cache |
| **Database & Auth** | Firebase Spark (`devlog-ai-a07cf`) | Server-mediated via Firebase Admin SDK | No (accessed by Django backend + client SDK) |

Keep this split in mind when configuring rules and env vars: **server secrets and `RL_*` limits belong on Render only**; **public `VITE_*` client config belongs on Vercel only**.

---

## 2. Render Environment Variables

**Path:** `Render Dashboard → Service CodeSentinel-1 → Environment`

### 2.1 Rate Limiting, Request Safety & Hardening (`docs/HARDENING_PLAN.md`)

| Variable | Default | Secret? | Notes / Purpose |
| --- | --- | --- | --- |
| `REDIS_URL` | `redis://localhost:6379/0` (local) | **Yes** | Upstash TLS connection string (`rediss://default:<token>@<endpoint>.upstash.io:6379`) |
| `UPSTASH_REDIS_REST_URL` | `""` | No | Optional Upstash REST endpoint for REST sliding-window mode |
| `UPSTASH_REDIS_REST_TOKEN` | `""` | **Yes** | Optional Upstash REST bearer token (pair with `UPSTASH_REDIS_REST_URL`) |
| `RL_GLOBAL_PER_MIN` | `100` | No | Global per-IP cap across `/api/*` (per-worker in-process across `GUNICORN_WORKERS`, default 2; rare Redis sync; fail-open) |
| `RL_AUTH_PER_MIN` | `5` | No | Per-IP (+ account/token hash) auth cap per minute (fail-closed) |
| `RL_EXPENSIVE_PER_MIN` | `8` | No | Per-IP/user cap per minute on AI/GitHub/OSV write & analysis routes (fail-closed) |
| `RL_PUBLIC_PER_MIN` | `60` | No | Per-IP public endpoint cap per minute (`/api/health`, `/api/status`, `/api/csp-report`; per-worker in-process across `GUNICORN_WORKERS`, default 2; fail-open) |
| `RL_WEBHOOK_PER_MIN` | `30` | No | Per-IP cap per minute on `POST /api/github/webhook/` (fail-open) |
| `RL_EXPENSIVE_DAILY_PER_USER` | `100` | No | Daily cap per authenticated user across expensive routes |
| `MAX_BODY_BYTES` | `1048576` | No | Default max request body size in bytes (`1 MiB`) |
| `ALLOWED_ORIGIN` | `https://code-sentinel-seven.vercel.app` | No | Primary allowed CORS origin (honored alongside `CORS_ALLOWED_ORIGINS`) |
| `GITHUB_WEBHOOK_SECRET` | `""` | **Yes** | HMAC-SHA256 secret for `POST /api/github/webhook/` (`401` bad/missing sig, `503` if unset) |

### 2.2 Core Runtime & Provider Variables (`render.yaml` / `settings.py`)

| Variable | Default / Production Value | Secret? | Notes / Purpose |
| --- | --- | --- | --- |
| `DJANGO_SECRET_KEY` | Auto-generated in Render | **Yes** | Django signing key (never use dev fallback in prod) |
| `DJANGO_DEBUG` | `False` | No | Must be `False` in production |
| `DJANGO_ALLOWED_HOSTS` | `.onrender.com` | No | Wildcards rejected when `DEBUG=False` |
| `CORS_ALLOWED_ORIGINS` | `https://code-sentinel-seven.vercel.app` | No | Explicit origins only; no `*` or `localhost` in prod |
| `GUNICORN_WORKERS` | `2` | No | Tuned for Render Free RAM |
| `GUNICORN_THREADS` | `8` | No | Threaded worker concurrency |
| `THROTTLE_TRUSTED_PROXIES` | `3` | No | Cloudflare + Render LB proxy hop count for client IP resolution |
| `FIREBASE_PROJECT_ID` | `devlog-ai-a07cf` | No | Firebase project identifier |
| `FIREBASE_ADMIN_SDK_JSON` | *(required)* | **Yes** | Raw service-account JSON string |
| `FIREBASE_RTDB_URL` | *(required)* | No | Firebase Realtime Database URL (ephemeral progress nodes) |
| `FIELD_ENCRYPTION_KEY` | *(required)* | **Yes** | Fernet / comma-separated MultiFernet key(s) for encrypted GitHub tokens |
| `GITHUB_CLIENT_ID` | *(required)* | No | GitHub OAuth app client ID |
| `GITHUB_CLIENT_SECRET` | *(required)* | **Yes** | GitHub OAuth app client secret |
| `NVIDIA_API_KEY` | *(required)* | **Yes** | Primary AI provider key |
| `GEMINI_API_KEY` | *(required)* | **Yes** | Fallback #1 AI provider key |
| `GROQ_API_KEY` | *(required)* | **Yes** | Fallback #2 AI provider key |
| `SENTRY_DSN` | `""` | No | Optional backend error reporting DSN |
| `AI_KILL_SWITCH` | `false` (unset) | No | Emergency knob — set `true` to pause AI generation (`503` + `Retry-After`) |

---

## 3. Vercel Environment Variables

**Path:** `Vercel Dashboard → Project → Settings → Environment Variables → Production / Preview`

> **CRITICAL:** Vite inlines every `VITE_*` variable into public client-side JavaScript bundles. **Never** add server secrets (`GITHUB_CLIENT_SECRET`, `FIELD_ENCRYPTION_KEY`, `UPSTASH_REDIS_REST_TOKEN`, `GITHUB_WEBHOOK_SECRET`, `FIREBASE_ADMIN_SDK_JSON`, or AI provider keys) to Vercel as `VITE_*`.

| Variable | Value (Production) | Secret? | Notes / Purpose |
| --- | --- | --- | --- |
| `VITE_API_BASE_URL` | `https://codesentinel-1-w52d.onrender.com/api` | No | Backend API base URL (no trailing slash) |
| `VITE_FIREBASE_API_KEY` | Firebase web config value | No | Public Firebase Web API key (enforced by Auth domains/rules) |
| `VITE_FIREBASE_AUTH_DOMAIN` | `devlog-ai-a07cf.firebaseapp.com` | No | Firebase Auth domain |
| `VITE_FIREBASE_PROJECT_ID` | `devlog-ai-a07cf` | No | Firebase project ID |
| `VITE_FIREBASE_STORAGE_BUCKET` | `<project-id>.firebasestorage.app` | No | Firebase Storage bucket |
| `VITE_FIREBASE_MESSAGING_SENDER_ID` | Firebase sender ID | No | Firebase messaging sender ID |
| `VITE_FIREBASE_APP_ID` | Firebase web app ID | No | Firebase web app ID |
| `VITE_FIREBASE_RTDB_URL` | Firebase RTDB URL | No | Ephemeral job progress listener |
| `VITE_GITHUB_CLIENT_ID` | GitHub OAuth client ID | No | Public OAuth client ID (secret stays on Render) |
| `VITE_SENTRY_DSN` | `""` (optional) | No | Optional frontend error tracking DSN |

Trigger a **Redeploy** on Vercel after adding or changing any `VITE_*` variable, because values are baked in at build time.

---

## 4. Upstash Redis Setup (`ap-south-1` Mumbai)

1. Sign in to the Upstash Console and click **Create Database**.
2. Set **Region** to `ap-south-1` (Mumbai, close to Render Singapore), **Type** to **Regional**, and select the **Free** tier.
3. Ensure **TLS** is enabled (default on Upstash).
4. From the database **Details** tab:
   - Copy the TLS connection string (`rediss://default:<password>@<endpoint>.upstash.io:6379`) into Render env var **`REDIS_URL`**.
   - *(Optional, REST sliding-window mode)* Copy **`UPSTASH_REDIS_REST_URL`** and **`UPSTASH_REDIS_REST_TOKEN`** into Render as well. Both must be set together; otherwise the backend falls back to the `REDIS_URL` connection pool.
5. **Free-tier check:** Confirm TLS (`rediss://`, not `redis://`) is used so traffic is encrypted, and periodically check the **Usage** tab to ensure command counts stay comfortably under the Upstash Free daily/monthly limit.

---

## 5. Edge Protection — Cloudflare in Front of Render (Recommended)

> **Why Option (b) Instead of a Vercel `/api/*` Rewrite:**
> CodeSentinel's React SPA calls `https://codesentinel-1-w52d.onrender.com/api/*` directly, so a Vercel Firewall rule on `/api/*` does **not** see backend traffic. Proxying `/api/*` through Vercel Hobby rewrites introduces tight edge timeouts and origin-transfer caps that interrupt/buffer long-running **Server-Sent Events (`text/event-stream`)** scans. Render already sits behind Cloudflare (`Server: cloudflare`, `CF-RAY`), so placing your own **Cloudflare Free** zone in front of Render protects `/api/*` at the edge without breaking SSE.

### 5a. Cloudflare Free Setup (Custom API Subdomain)
1. Add your domain to **Cloudflare** (Free plan) and create a **Proxied** (orange cloud) `CNAME` record:
   - **Name:** `api` (e.g., `api.yourdomain.com`)
   - **Target:** `codesentinel-1-w52d.onrender.com`
   - **Proxy status:** `Proxied` (orange cloud ON)
2. In **SSL/TLS → Overview**, set mode to **Full (strict)**.
3. In **Render Dashboard → `CodeSentinel-1` → Settings → Custom Domains**, add `api.yourdomain.com` and verify TLS.
4. Set **`VITE_API_BASE_URL=https://api.yourdomain.com/api`** on Vercel and update **`ALLOWED_ORIGIN`** / **`CORS_ALLOWED_ORIGINS`** on Render if needed (browser `Origin` stays `https://code-sentinel-seven.vercel.app`).

### 5b. Cloudflare Free Rate-Limit Rule (1 Free Rule)
**Click-path:** `Cloudflare Dashboard → Security → WAF → Rate limiting rules → Create rule`
- **Rule name:** `API Flood Protection`
- **When incoming requests match:** `URI Path` **starts with** `/api/`
- **With the same characteristics:** `IP`
- **When rate exceeds:** `100` requests per `10 seconds`
- **Then take action:** `Block` (returns HTTP `429 Too Many Requests`, or choose `Managed Challenge` for browser traffic)
- **Duration:** `10 seconds` (or `60 seconds` to cool down sustained floods)
- Click **Deploy**.

### 5c. Proxy-Hop Count (`THROTTLE_TRUSTED_PROXIES`) & Direct-Origin Protection
- **Default Render URL (`https://codesentinel-1-w52d.onrender.com`):** Client → Render Cloudflare Edge → Render LB → Gunicorn = **`THROTTLE_TRUSTED_PROXIES=3`** (already set in `render.yaml`).
- **Extra Cloudflare Free Custom Domain in front of Render:** adds 1 proxied hop — update **`THROTTLE_TRUSTED_PROXIES=4`** on Render so `get_client_ip()` resolves the real client IP via `CF-Connecting-IP` (when `CF-RAY` is present) or right-indexed `X-Forwarded-For` (`chain[-4]`).
- **Origin-only traffic:** Render Free does not support source-IP firewalling on `*.onrender.com`. To prevent bypassing your Cloudflare WAF rule, add a Cloudflare **Transform Rule → Modify Request Header** injecting a random shared header (e.g., `X-Origin-Verify: <secret>`), keep the direct `*.onrender.com` URL unadvertised, and validate that header in a lightweight middleware or Cloudflare Worker if you upgrade/enable custom-domain-only routing.

### 5d. GitHub Webhook Configuration
**Click-path:** `GitHub Repo → Settings → Webhooks → Add webhook`
- **Payload URL:** `https://codesentinel-1-w52d.onrender.com/api/github/webhook/` *(or `https://api.yourdomain.com/api/github/webhook/` after step 5a)*
- **Content type:** `application/json`
- **Secret:** exact same random string stored in Render env var **`GITHUB_WEBHOOK_SECRET`**
- **Events:** select only the events you need (e.g., `Pull requests`, `Push`).
- Without `GITHUB_WEBHOOK_SECRET` set on Render, the endpoint fails closed with HTTP `503`.

---

## 6. Optional Bot Protection

Consider adding bot verification if you observe credential stuffing, fake sign-ups, or scripted abuse on AI endpoints:

- **Vercel BotID** (for Vercel-hosted routes/proxies) or **Cloudflare Turnstile** (free tier, works cleanly with a React SPA + Django backend).
- Target high-value actions first: **`/login`** (session creation) and **expensive AI actions** (e.g., `/api/pr-review/analyze/`, `/api/docs/generate/`).
- Verify challenge tokens **server-side** in Django before creating sessions or invoking the AI fallback chain.
- If enabling Turnstile, add `https://challenges.cloudflare.com` to the `script-src` and `frame-src` directives in `frontend/vercel.json` CSP headers and redeploy Vercel.

---

## 7. Post-Deploy Verification

Run these checks after every Render or Vercel deploy:

```bash
# 1. Verify Vercel SPA serves 200 and security headers (HSTS, CSP, X-Frame-Options)
curl -sI https://code-sentinel-seven.vercel.app/

# 2. Verify Render deep health check (checks Redis + Firebase connectivity)
curl -s "https://codesentinel-1-w52d.onrender.com/api/health?deep=true"

# 3. Verify public status endpoint and cache/rate-limit headers
curl -sI https://codesentinel-1-w52d.onrender.com/api/status

# 4. Run full multi-tier rate-limit burst verification against local Docker
node scripts/test-rate-limit.js http://localhost:8000
```

Optional stronger local checks:

```bash
# Fail with exit code 1 if tier assertions fail (PUBLIC/GLOBAL 429 within 2x limit across 2 in-process workers;
# AUTH 429 at #limit+1 and fails on 503; WEBHOOK probe 401 unsigned / 202 signed, burst 429 near #30 or FAIL-OPEN(STORE);
# unauthenticated GLOBAL/EXPENSIVE probes 401)
node scripts/test-rate-limit.js http://localhost:8000 --assert

# Include signed WEBHOOK burst (pass secret via env var, never hardcode)
WEBHOOK_SECRET="<local-secret>" node scripts/test-rate-limit.js http://localhost:8000

# Include authenticated GLOBAL (+ optional EXPENSIVE) bursts
TEST_AUTH_TOKEN="<firebase-id-token>" node scripts/test-rate-limit.js http://localhost:8000 --include-expensive
```

> **Free-Tier Safety Guard:** `scripts/test-rate-limit.js` refuses to flood `codesentinel-1-w52d.onrender.com` or `code-sentinel-seven.vercel.app` unless `--allow-prod` is explicitly passed. Avoid running full bursts against production unless intentionally validating live limits.

---

## 8. Rollback & Emergency Knobs

| Scenario | Immediate Action | Verification |
| --- | --- | --- |
| **AI abuse / runaway provider quota** | Set `AI_KILL_SWITCH=true` on Render and redeploy/restart | AI routes return `503` with `Retry-After`; deterministic scanners stay online |
| **Traffic spike / scraping on `/api/*`** | Lower `RL_EXPENSIVE_PER_MIN` (e.g., `2`), `RL_EXPENSIVE_DAILY_PER_USER` (e.g., `20`), `RL_AUTH_PER_MIN` (e.g., `3`), or `RL_GLOBAL_PER_MIN` (e.g., `40`) on Render | Monitor `429` responses and `X-RateLimit-*` headers |
| **Upstash Free command cap / store outage** | Open Upstash Console → **Usage** to check command count and latency; confirm `REDIS_URL` (`rediss://...`) is valid. Remember fail-policy: **`PUBLIC` / `GLOBAL` / `WEBHOOK` fail open** (with warnings), **`AUTH` fails closed** (`503`), and authenticated `EXPENSIVE` requests enter **degraded mode** (strict 1 req/min per user in-process) while anonymous `EXPENSIVE` requests stay fail-closed. If `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN` are set but invalid, the limiter now falls back to `REDIS_URL` automatically | Check Render logs for `rate_limit_degraded_mode`, `backend='fail_closed'`, or `fail_open` entries; `/api/status` → `rate_limit.active`; `/api/health?deep=true` |
| **Bad deploy / regression** | **Render:** Service `CodeSentinel-1` → **Events** → select previous healthy deploy → **Rollback**. **Vercel:** Project → **Deployments** → previous healthy deploy → **Promote to Production** | Re-run the three `curl` checks in Section 7 |
| **Webhook secret compromise** | Rotate `GITHUB_WEBHOOK_SECRET` in both GitHub Repo Settings → Webhooks and Render Environment; redeploy Render | Unsigned probe returns `401`; newly signed GitHub ping returns `200` |
