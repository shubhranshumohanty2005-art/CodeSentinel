# CodeSentinel — 3-Minute Demo Script & Judge Q&A

**Live Demo:** `https://code-sentinel-seven.vercel.app`  
**Backend API:** `https://codesentinel-1-w52d.onrender.com`  
**Status Page:** `https://stats.uptimerobot.com/hn7iVIOolF`

> **Pre-Demo Prep (2 minutes before presenting):**
> 1. Open `https://code-sentinel-seven.vercel.app/login` once so the non-blocking health prefetch wakes the Render Free instance before judges watch.
> 2. Pick a public demo repository you control that has:
>    - At least one open or recent Pull Request with real code changes.
>    - Dependency manifest files (e.g. `package.json` or `requirements.txt`).
>    - Zero real secrets (use a clearly fake test token if demonstrating secret masking).
> 3. Keep browser zoom at `100%`–`110%` and close unrelated tabs.

---

## 3-Minute Live Demo Flow

### 1. Login — `0:00–0:25` (25s)

- **Click Path:**
  1. Open `https://code-sentinel-seven.vercel.app` → navigate to `/login`.
  2. Keep **`public_repo`** selected under *Choose GitHub access level* (show least-privilege scope choice).
  3. Tick the **Terms & Conditions and Privacy Policy** consent checkbox.
  4. Click **Sign in with GitHub** and complete the OAuth popup.
- **Expected Output:**
  - Redirects smoothly to `/dashboard`.
  - GitHub avatar/name appears in the top navbar; no tokens are exposed in the browser (tokens are encrypted at rest in Firestore via Fernet).
- **Talking Point:** *"Users start with least-privilege `public_repo` scope, explicit consent before any AI call, and our backend pre-warms automatically on the login screen."*

---

### 2. Connect Repository — `0:25–0:45` (20s)

- **Click Path:**
  1. Open **Repositories** (`/connect-repo`) from the dashboard or navigation menu.
  2. Locate your demo repository card.
  3. Click **Connect** (button toggles to **Disconnect** once connected).
- **Expected Output:**
  - Repository list renders in a responsive card grid showing language badge and privacy indicator if applicable.
  - Button switches to **Disconnect**, confirming the repo is connected and saved in Firestore.
- **Talking Point:** *"Connecting a repo stores only metadata scoped to the authenticated user's UID—direct client reads/writes to Firestore are blocked by security rules."*

---

### 3. PR Review — `0:45–1:30` (45s)

- **Click Path:**
  1. Click **PR Review** in the navbar (`/pr-review`).
  2. Select the connected demo repository from the **Repository** dropdown.
  3. Enter the **PR Number** (e.g. `#12`).
  4. Tick the **AI consent** checkbox.
  5. Click **Analyze PR**.
- **Expected Output:**
  - Live progress bar streams updates (`queued` → analyzing → done) over SSE (with RTDB fallback).
  - Displays the **Risk Score Gauge (`0–100`)**, summary metrics, and line-level code review comments categorized by severity.
  - Optional action: mention **Post to GitHub** (only executes when explicitly clicked).
- **Talking Point:** *"Reviews stream live progress and route through our triple-AI fallback chain (`NVIDIA NIM → Gemini → Groq`) with circuit breakers so a single provider outage never breaks the flow."*

---

### 4. Security Scanner — `1:30–2:15` (45s)

- **Click Path:**
  1. Click **Security Scan** in the navbar (`/security-scan`).
  2. Select the same repository and enter the **PR Number**.
  3. Keep **Include AI summary & fix suggestions** checked (and confirm AI consent is ticked).
  4. Click **Scan PR**.
- **Expected Output:**
  - Displays overall **Risk Score**, **Verdict badge** (`Pass` / `Warn` / `Block`), and scan duration.
  - Shows findings grouped by severity across **masked secrets** (first 4 + last 2 chars only), **risky code patterns**, and **OSV.dev dependency CVEs**.
  - Shows the redacted AI overview, top risks, and remediation steps (plus **Copy Markdown** and opt-in **Post to GitHub**, disabled by default).
- **Talking Point:** *"Raw secrets are masked immediately before they are ever stored, logged, cached, or sent to any AI model. Deterministic checks finish within a strict time budget even on free-tier compute."*

---

### 5. Dependency Health Report — `2:15–3:00` (45s)

- **Click Path:**
  1. Click **Dep Health** in the navbar (`/dependency-health`).
  2. Select the demo repository (leave **Branch** blank for default branch).
  3. Keep **Include AI top actions summary** checked (AI consent ticked).
  4. Click **Check Dependencies**.
- **Expected Output:**
  - Displays the **Health Score Gauge (`0–100`)** and **Letter Grade (`A–F`)**.
  - Summary counts for **Vulnerable**, **Outdated**, **Deprecated**, **Unmaintained**, and **License** issues.
  - Risk-sorted per-package table with behind badges (`Major` / `Minor` / `Patch`) and actionable AI upgrade priorities.
  - Point out **Copy Report** and briefly mention the other 4 built-in tools in the navbar (**Coverage Gaps**, **Breaking Changes**, **Docs & Changelog**, **Bug Triage**, **Test Generator**).
- **Talking Point:** *"We combine live OSV.dev CVE checks with npm and PyPI metadata—cached for 24 hours in Redis Cloud Free—so teams get a complete repo-wide health grade without a single paid API."*

> **Bonus Tip (Batch Repo Health on `/dashboard`):** If asked about auditing an entire repository, highlight the **Batch Repo Health** flow—it scans all open PRs & issues with resumable progress (concurrency `2`), **Cancel / Continue**, **Retry failed items only**, a single `EXPENSIVE` start request (`GLOBAL` continuations), live `Retry-After` countdowns, and GitHub-accurate owner/repo validation (up to `100` chars, allowing trailing `-`, `.`, `_`).

---

## 5-Question Judge Q&A Cheat Sheet

### 1. Security — *How do you protect user code, tokens, and the platform itself?*
- **OAuth & data isolation:** GitHub tokens are encrypted at rest with Fernet and never returned to the browser. Firebase Firestore rules deny all direct client reads/writes; everything goes through Django with verified Firebase ID tokens and UID-scoped queries.
- **Secret protection:** Secrets detected in diffs are masked immediately before logging, caching, Firestore storage, or outbound AI calls.
- **Edge & API defense-in-depth:** Tiered Redis sliding-window rate limits (`GLOBAL`, `AUTH`, `EXPENSIVE`, `PUBLIC`, `WEBHOOK`), `X-Integrity-Token` checks, bot heuristics, output watermarks, honeypots, HMAC-SHA256 webhook verification, strict CSP/HSTS headers, zero production source maps, automated CI dist/bundle-leak gates, and scheduled canary scanning.

### 2. Scale — *Can this handle traffic spikes beyond a hackathon demo?*
- **Current free-tier design:** Runs smoothly on Render Free (`2` Gunicorn workers, `8` threads) with bounded concurrency, SSE max duration and per-user stream caps, 24h Redis caching for OSV/npm/PyPI lookups, and short-TTL response caching.
- **Redis & abuse resilience:** `PUBLIC`, `GLOBAL`, 429 abuse, and bot-cadence checks run purely in-process (0 Redis commands) under a soft `RL_REDIS_DAILY_BUDGET=3000` cap. On Redis outages, authenticated `EXPENSIVE` requests enter degraded mode (`1 req/min/user` per worker) while `AUTH`/anonymous stay fail-closed (`503`), and store cap errors trigger honest `store_capped` status with a `15m` cooldown.
- **Horizontal path:** Because Django is stateless and durable state lives in Firebase Firestore/RTDB (with Redis Cloud Free for ephemeral cache/rate limits), scaling up is simply adding compute/workers and raising quota env vars—zero architectural rewrite needed.

### 3. Cost — *How much does it cost to operate right now?*
- **\$0/month in production.** Every layer runs on free tiers:
  - **Vercel Hobby** for the static React/Vite SPA.
  - **Render Free (Singapore)** (`512 MB` RAM / `0.1 CPU`, ~`50s` cold-start wake-up after `15m` idle) for the Dockerized Django API.
  - **Redis Cloud Free** (`30 MB`, `30` connections, `100 ops/sec`, ephemeral — replaced capped Upstash Free) for caching and rate limiting.
  - **Firebase Spark** for Auth, Firestore, and RTDB.
  - **Free AI quotas** across `NVIDIA NIM → Google Gemini → Groq` (~`25` analyses/day per user, `400/day` global cap), plus free public APIs (**OSV.dev**, **npm Registry**, **PyPI**).
- Daily per-user quotas and a global AI daily budget cap ensure usage stays predictable and never triggers surprise bills.

### 4. AI Accuracy & Hallucinations — *How do you keep outputs trustworthy?*
- **Deterministic first, AI second:** Secret detection, risky pattern rules, CVE matching (OSV.dev), version freshness (npm/PyPI), diff symbol parsing, coverage cross-checks, and breaking-change checks all run **deterministically in Python** first.
- **Grounded summaries & explicit disclaimers:** AI is used to synthesize and prioritize concrete findings rather than invent CVEs or line numbers. Every tool enforces explicit user consent, shows the verdict/score alongside raw findings, and reminds teams to verify outputs before merging.
- **Resilience:** Fixed `NVIDIA NIM → Gemini → Groq` fallback with circuit breakers prevents partial outages from producing broken responses, and `aiProvider` is tracked on every saved report.

### 5. Roadmap — *What comes next after the hackathon?*
- **CI/CD & PR automation:** Deepen GitHub App / webhook automation for zero-click PR checks on push, inline review threads, and configurable pass/warn/block thresholds.
- **Team & enterprise features:** Organization dashboards, historical security/dependency trend tracking, custom policy packs, and SSO/audit exports.
- **Expanded ecosystems & performance:** Support additional package registries beyond npm/PyPI, always-on backend compute to eliminate cold starts, and deeper repository-wide static analysis.
