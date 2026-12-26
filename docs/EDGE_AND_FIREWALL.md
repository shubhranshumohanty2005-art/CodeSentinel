# Edge Proxy (Cloudflare Worker) & Firewall Setup Guide

This guide covers deploying CodeSentinel's optional Cloudflare Worker edge proxy (`infra/edge-worker/`), configuring the hidden-origin secret (`EDGE_ORIGIN_SECRET`) on Render, hardening Vercel Hobby Firewall rules, and rolling back cleanly in one step.

> **Important:** Vercel rewrites/proxying are intentionally **NOT** used for `/api/*` (to preserve zero-buffer SSE streaming and avoid Vercel Hobby serverless limits/latency). Until the Worker is deployed and switched on, the live Vercel frontend continues calling `https://codesentinel-1-w52d.onrender.com/api` directly.

---

## 1. Verified Free-Tier Limits

| Layer | Plan | Key Free Limits |
| :--- | :--- | :--- |
| **Cloudflare Workers** | Free | **100,000 req/day** (resets 00:00 UTC), **10 ms CPU/req** (I/O wait excluded), **128 MB RAM**/isolate, **50 subrequests/req**, 64 MiB script size, up to 100 Workers |
| **Cloudflare WAF** (with custom domain zone) | Free | **5 custom WAF rules** + **1 rate-limiting rule** per zone |
| **Vercel Firewall** | Hobby | **3 custom firewall rules** total per project (max **1 WAF rate-limit rule**), fixed windows **10s–10m**, IP or TLS fingerprint (JA4) counting key, **1,000,000 allowed rate-limit req/month**, DDoS mitigation & Attack Challenge Mode |
| **Bot Protection** | Free | **Vercel BotID** targets Next.js / Vercel Functions and does **not** apply to a static Vite SPA calling Render or a Worker. Recommended free alternative: **Firebase App Check (reCAPTCHA v3)** (10,000 assessments/month free) |

> **Honest note on Worker rate limiting:** The in-isolate sliding counter in `infra/edge-worker/src/index.js` (default `120 req/min` per IP) lives in ephemeral PoP isolate memory and resets when isolates recycle. It provides cheap first-line burst shedding before Render wakes up. Authoritative global rate limiting continues to be enforced by Django + Redis at the origin (plus Cloudflare's 1 free zone-level rate-limit rule if you later attach a custom domain).

---

## 2. What the Edge Worker Handles

Located at `infra/edge-worker/`:

- **Path scoping:** Only proxies `/api/*`; returns `404` JSON for all other paths.
- **Health caching (30s):** Caches `GET /api/health` and `GET /api/health/` (excluding `?deep=true`) via `caches.default` with `X-Cache-Status: HIT/MISS`.
- **Idempotent retry:** Retries **once** on timeout or `5xx` for `GET`/`HEAD` only. Never retries `POST`/`PUT`/`PATCH`/`DELETE`.
- **Request ID:** Propagates valid `X-Request-ID` (`[a-zA-Z0-9._-]{8,64}`) or generates a fresh UUID and echoes it on every response.
- **SSE passthrough:** Streams `text/event-stream` directly from `upstream.body` with zero buffering (`X-Accel-Buffering: no`, `Cache-Control: no-cache`). Upstream header timeout is cleared immediately once response headers arrive so long streams are never aborted mid-flight.
- **CORS:** Strictly allows `ALLOWED_ORIGINS` (`https://code-sentinel-seven.vercel.app`), answers preflight `OPTIONS` with `204` (rejects unknown origins with `403`), and exposes `X-RateLimit-Limit, X-RateLimit-Remaining, X-RateLimit-Reset, Retry-After, X-Request-ID, X-Integrity-Token`.
- **Wake-up / timeout JSON:** Returns clean `503` JSON with `Retry-After: 15` (never HTML, including when Render returns an HTML `502`/`503`).
- **Firewall rules:**
  - Blocks known scanner User-Agents (`sqlmap`, `nikto`, `nmap`, `masscan`, `zgrab`, `dirbuster`, `acunetix`) and **empty UAs** on `/api/*` (`403` JSON).
  - Blocks obvious traversal/injection patterns (`../`, `%2e%2e`, `\0`, `%00`, `union+select`, `union%20select`, `<script`) in path and query string (`400` JSON).
  - Blocks oversized request bodies (`Content-Length > 2 MB`) before reaching Render (`413` JSON).
  - Loose per-IP sliding window (`EDGE_RATE_LIMIT_PER_MIN`, default `120`, `429` JSON + `Retry-After`).
  - Geo & ASN blocks (`BLOCKED_COUNTRIES`, `BLOCKED_ASNS`) are **OFF by default**.
- **Hidden-origin secret:** Strips any client-supplied `X-Edge-Secret`, injects `env.EDGE_ORIGIN_SECRET` when bound, and forwards `CF-Connecting-IP`.

---

## 3. Deploy the Cloudflare Worker

Run these commands locally (never paste tokens into chat or commit them):

```bash
# 1. Authenticate with Cloudflare
npx wrangler login

# 2. Enter the worker directory
cd infra/edge-worker

# 3. Store the shared origin secret (generate e.g. with: openssl rand -hex 32)
npx wrangler secret put EDGE_ORIGIN_SECRET

# 4. Run unit tests locally before deploying
npm test

# 5. Deploy to *.workers.dev
npx wrangler deploy
```

Note the deployed URL printed by Wrangler, e.g. `https://codesentinel-edge.<your-subdomain>.workers.dev`.

---

## 4. Enable Hidden-Origin Check on Render (After Worker Cutover)

1. **Integrator wiring note (`backend/codesentinel/settings.py`):**
   Add `'apps.core.origin_guard.EdgeOriginVerifyMiddleware',` to `MIDDLEWARE` right after `'corsheaders.middleware.CorsMiddleware'` (and before `'apps.core.firebase_auth.FirebaseAuthMiddleware'` and `'apps.core.throttling.PublicEndpointRateLimitMiddleware'`).
2. **Safe rollout order:**
   - **Step A:** Deploy backend with `EDGE_ORIGIN_SECRET` **unset** on Render. The middleware is completely disabled while unset, so direct Render traffic continues working normally.
   - **Step B:** Switch the frontend env var in Vercel:
     Set `VITE_API_BASE_URL=https://codesentinel-edge.<your-subdomain>.workers.dev/api` and redeploy Vercel (`frontend/vercel.json` already allows `https://*.workers.dev` in `connect-src`).
   - **Step C:** Verify live login, `/api/health`, `/api/repos/`, and an SSE analysis stream through the Worker URL.
   - **Step D:** Set `EDGE_ORIGIN_SECRET` on Render to the exact same value uploaded via `wrangler secret put EDGE_ORIGIN_SECRET`. Render now rejects direct non-health requests lacking a valid `X-Edge-Secret` with `403` JSON (`ORIGIN_ACCESS_DENIED`), while `/api/health` and `/api/health/` remain exempt for Render/UptimeRobot probes.

**Anti-spoofing guarantee (`backend/apps/core/throttling.py`):**
`get_client_ip(request)` trusts `CF-Connecting-IP` **only** when `EDGE_ORIGIN_SECRET` is configured and verified on the request via `hmac.compare_digest`. Otherwise it ignores `CF-Connecting-IP` (even with `CF-RAY`) and uses rightmost-minus-`THROTTLE_TRUSTED_PROXIES` from `X-Forwarded-For`, so spoofed headers cannot bypass rate limits.

---

## 5. Vercel Hobby Firewall Dashboard Setup (3 Rules)

In **Vercel Dashboard → Project (`code-sentinel`) → Security → Firewall → Configure**:

1. **Rule 1 — Rate-limit `/login` (consumes the 1 free WAF rate-limit rule on Hobby):**
   - **If:** `Request Path` equals `/login` (or starts with `/login`)
   - **Then:** `Rate Limit` — Fixed Window (e.g., `20` requests per `60` seconds), keyed by **IP Address** (or JA4), action `429 Too Many Requests` (or `Challenge`).
2. **Rule 2 — Rate-limit / protect root `/` burst (or challenge suspicious bots):**
   - *Note:* Hobby permits **1 rate-limiting rule** across the project, so if Rule 1 uses the rate-limit slot, configure Rule 2 as a **Challenge** or **Deny** custom rule targeting `/` when `User-Agent` is empty or matches known scrapers (e.g., `sqlmap`, `nikto`, `nmap`, `masscan`, `zgrab`, `dirbuster`, `acunetix`).
3. **Rule 3 — Block common scanner paths:**
   - **If:** `Request Path` starts with `/wp-admin` OR `/.env` OR `/.git` (optionally also `/wp-login`, `/xmlrpc.php`, `/phpmyadmin`)
   - **Then:** `Deny` (`403`).

---

## 6. Instant Rollback Procedure

1. **Frontend (1-line revert):** Set `VITE_API_BASE_URL` (or `VITE_API_URL`) in Vercel back to `https://codesentinel-1-w52d.onrender.com/api` (or unset it to fall back to `DEFAULT_PROD_API` in `frontend/src/api/client.js`) and redeploy Vercel.
2. **Backend:** Unset or clear `EDGE_ORIGIN_SECRET` on Render. `EdgeOriginVerifyMiddleware` immediately disables itself and `get_client_ip()` falls back to rightmost-minus-`THROTTLE_TRUSTED_PROXIES` `X-Forwarded-For`.
3. **Worker (optional):** Remove or pause the Worker deployment in Cloudflare Dashboard or leave it idle (no traffic hits it once Vercel points back to Render).
