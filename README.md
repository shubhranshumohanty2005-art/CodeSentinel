# 🛡️ CodeSentinel

[![CI](https://github.com/shubhranshumohanty2005-art/CodeSentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/shubhranshumohanty2005-art/CodeSentinel/actions/workflows/ci.yml)
[![License: Proprietary](https://img.shields.io/badge/License-Proprietary%20%E2%80%94%20All%20Rights%20Reserved-lightgrey.svg)](LICENSE)
[![Latest Release](https://img.shields.io/github/v/release/shubhranshumohanty2005-art/CodeSentinel)](https://github.com/shubhranshumohanty2005-art/CodeSentinel/releases/latest)
[![Status](https://img.shields.io/badge/Status-UptimeRobot-3bd671)](https://stats.uptimerobot.com/hn7iVIOolF)
[![Live App (Vercel)](https://img.shields.io/badge/Vercel-Live%20Demo-000000?logo=vercel)](https://code-sentinel-seven.vercel.app)

> AI co-pilot for software teams — PR reviews, secret & CVE scans, dependency health, coverage gaps, breaking-change detection, docs generation, bug triage, and test scaffolding powered by a triple-AI fallback chain.

> **100% Free-Tier Hosting & Cold Starts:** Deployed on **Vercel Hobby** + **Render Free (Singapore)** (`512 MB` RAM / `0.1 CPU`, sleeps after `15 min` idle with ~`50s` cold-start wake-up) + **Redis Cloud Free** (`30 MB`, `30` connections, `100 ops/sec`, ephemeral — replaced capped Upstash Free) + **Firebase Spark** + free AI quotas (`NVIDIA NIM → Google Gemini → Groq`). Zero paid APIs or billing accounts required.

---

## Live Deployment & Status

- **Live Demo (Frontend — Vercel Hobby):** [https://code-sentinel-seven.vercel.app](https://code-sentinel-seven.vercel.app)
- **Backend API (Render Free — Singapore):** [https://codesentinel-1-w52d.onrender.com](https://codesentinel-1-w52d.onrender.com)
- **Public Status Page (UptimeRobot):** [https://stats.uptimerobot.com/hn7iVIOolF](https://stats.uptimerobot.com/hn7iVIOolF)
- **In-App Status Page:** [`/status`](https://code-sentinel-seven.vercel.app/status)

On Landing and Login, the frontend sends a non-blocking health prefetch so Render begins waking before sign-in completes, and displays a wake-up notice during cold-start retries.

---

## Architecture

```mermaid
flowchart LR
    Client["React + Vite SPA (Vercel Hobby)"] -->|"HTTPS + SSE + X-Integrity-Token"| Edge["Cloudflare / Render TLS Edge"]
    Edge --> API["Django 5.2 + DRF + Gunicorn (Render Free)"]

    API --> Firebase["Firebase Auth, Firestore & RTDB (Spark)"]
    API --> Redis["Redis Cloud Free (30 MB Ephemeral Cache & Rate Limits)"]
    API --> GitHub["GitHub REST API & Webhooks"]
    API --> Registries["OSV.dev, npm Registry & PyPI"]
    API --> AI["AI Fallback Chain (NVIDIA NIM -> Gemini -> Groq)"]

    Client -.->|"Auth Popup & Ephemeral RTDB"| Firebase
```

---

## Features

| Feature | Route | Description |
|---------|-------|-------------|
| 🔍 **PR Review** | `/pr-review` | AI-powered line-level code review with risk score gauge and one-click GitHub posting |
| 📝 **Docs Generator** | `/docs` | Auto-generate README and changelog Markdown from repository content |
| 🐛 **Bug Triage** | `/bug-triage` | Smart label, severity, duplicate hints, and likely-owner suggestions for issues |
| 🧪 **Test Scaffolding** | `/test-scaffold` | Generate unit tests matching your project's existing test framework |
| 🤖 **Repo Health Agent** | `/dashboard` | Batch Repo Health runs across all open PRs & issues with resumable progress, Cancel/Continue, `Retry failed items only`, concurrency `2`, single `EXPENSIVE` start request, and GFM Markdown rendering |
| 🔐 **Security Scanner** | `/security-scan` | Deterministic secret masking, risky code pattern checks, OSV.dev CVEs, and redacted AI summary |
| 📦 **Dependency Health Report** | `/dependency-health` | Repo-wide manifest audit (OSV.dev CVEs, npm/PyPI versions, deprecation, staleness, license risks) with AI upgrade plan |
| 🎯 **Test Coverage Gap Finder** | `/coverage-gaps` | Cross-checks PR-changed functions/classes against test files and links uncovered gaps to Test Scaffolding |
| ⚠️ **Breaking Change Detector** | `/breaking-changes` | Detects removed symbols, signature changes, and route/schema breaks with caller cross-checks and semver guidance |

---

## How the AI Fallback Chain Works

All AI requests pass through a single unified backend client (`apps.ai.ai_client`) instead of calling providers directly:

1. **Fixed fallback order:** `NVIDIA NIM → Gemini → Groq`. If the active provider times out, hits a rate limit, or returns a server error, the request fails over automatically to the next healthy provider.
2. **Circuit breakers:** Failing providers trip a short-lived circuit breaker so subsequent requests skip straight to a healthy provider instead of stalling behind repeated timeouts.
3. **Daily caps & concurrency guards:** Global and per-provider daily quotas, bounded concurrency, and an emergency kill switch protect free-tier capacity from exhaustion.
4. **Secret redaction before provider calls:** Sensitive values are masked or stripped before diffs and code snippets leave the backend, and raw secrets are never stored, logged, or cached.
5. **Traceability:** Every saved analysis records which provider served the request (`aiProvider`).

---

## Screenshots

Public views captured headless at `1440×900` with zero personal data.

| View | Preview | Notes |
|------|---------|-------|
| Landing | ![CodeSentinel Landing](docs/screenshots/landing.png) | Public landing page |
| System Status | ![CodeSentinel Status](docs/screenshots/status.png) | Live backend health, Redis/Firebase latency, and anonymous usage |
| Terms of Use | ![CodeSentinel Terms](docs/screenshots/terms.png) | Proprietary license, anti-scraping, and anti-cloning terms |
| Docs (Signed-Out Gate) | ![CodeSentinel Docs Redirect](docs/screenshots/docs.png) | `/docs` redirects to `/login` when unauthenticated (protected route) |

> Authenticated tool screenshots (`pr-review`, `security-scan`, `dependency-health`) can be added to `docs/screenshots/` later using an anonymized demo repository.

---

## Tech Stack

- **Frontend:** React 18 + Vite 5 + TailwindCSS + Three.js + Framer Motion
- **Backend:** Django 5.2 + Django REST Framework + Gunicorn
- **Database & Auth:** Firebase (Auth + Firestore + Realtime Database, Spark free tier)
- **AI Chain:** NVIDIA NIM → Google Gemini → Groq (automatic fallback)
- **Cache & Throttling:** Redis 7 (local Docker) / Redis Cloud Free (`30 MB`, `30` connections, `100 ops/sec`, ephemeral — replaced capped Upstash Free)
- **Containerization:** Docker + Docker Compose

---

## Quick Start (Local Docker)

### Prerequisites

- Docker Desktop installed and running
- A Firebase project with:
  - GitHub auth provider enabled
  - Firestore database created
  - Realtime Database created
  - Service account JSON downloaded (never commit this file)

### Setup

1. **Clone the repository:**
   ```bash
   git clone https://github.com/shubhranshumohanty2005-art/CodeSentinel.git
   cd CodeSentinel
   ```

2. **Create your local environment file from the template:**
   ```bash
   cp .env.example .env
   # Populate .env locally with your own keys — never commit .env
   ```

3. **Place your Firebase service account JSON (local dev only):**
   ```bash
   # Download from Firebase Console → Project Settings → Service Accounts
   # Save to: backend/firebase-service-account.json
   ```

4. **Start all services:**
   ```bash
   docker compose up --build
   # Or: ./run.sh (Linux/macOS/Git Bash) | RUN.BAT (Windows)
   ```

5. **Open the app:**
   - Frontend: `http://localhost:5173`
   - Backend API: `http://localhost:8000/api`
   - Health check: `http://localhost:8000/api/health`

### Required Environment Variables (Template Reference)

See [`.env.example`](.env.example) for the complete template with safe placeholder values.

| Variable | Description | Source |
|----------|-------------|--------|
| `FIREBASE_PROJECT_ID` | Firebase project ID | Firebase Console |
| `FIREBASE_ADMIN_SDK_JSON_PATH` | Path to service account JSON (local Docker) | Firebase Console → Service Accounts |
| `FIREBASE_ADMIN_SDK_JSON` | Inline service account JSON (Render/cloud) | Firebase Console → Service Accounts |
| `FIREBASE_RTDB_URL` | Realtime Database URL | Firebase Console → Realtime Database |
| `GITHUB_CLIENT_ID` | GitHub OAuth App client ID | GitHub Developer Settings |
| `GITHUB_CLIENT_SECRET` | GitHub OAuth App client secret | GitHub Developer Settings |
| `NVIDIA_API_KEY` | NVIDIA NIM API key | build.nvidia.com |
| `GEMINI_API_KEY` | Google Gemini API key | aistudio.google.com |
| `GROQ_API_KEY` | Groq API key | console.groq.com |
| `DJANGO_SECRET_KEY` | Django cryptographic secret key | Generate a strong random string |
| `FIELD_ENCRYPTION_KEY` | Fernet key for encrypting stored OAuth tokens | Generate locally with `cryptography.fernet` |
| `REDIS_URL` | Redis connection URL (`redis://redis:6379/0` local; Redis Cloud Free in prod) | Local Docker / Redis Cloud Console |
| `CORS_ALLOWED_ORIGINS` | Explicit allowlist of frontend origins | Your frontend origin + local dev |
| `GITHUB_WEBHOOK_SECRET` | Secret for HMAC-SHA256 webhook verification | Generate a strong random string |
| `VITE_API_BASE_URL` | Backend API base URL for Vite frontend | Backend URL + `/api` |
| `VITE_FIREBASE_*` & `VITE_GITHUB_CLIENT_ID` | Public frontend Firebase & GitHub client config | Firebase Console / GitHub OAuth App |

Optional quota overrides include `SECURITY_SCAN_DAILY_LIMIT`, `DEP_HEALTH_DAILY_LIMIT`, `COVERAGE_GAP_DAILY_LIMIT`, `BREAKING_CHANGE_DAILY_LIMIT`, `AI_DAILY_GLOBAL_BUDGET`, and `AI_KILL_SWITCH`.

---

## Security Hardening Summary

CodeSentinel applies defense-in-depth across edge headers, API controls, anti-abuse checks, and CI verification:

- **Tiered sliding-window rate limiting** backed by **Redis Cloud Free** (`30 MB`, `30` connections, `100 ops/sec`, ephemeral) for `AUTH`/`EXPENSIVE` and pure in-process counters (0 Redis commands) for `PUBLIC`, `GLOBAL`, 429 abuse tracking, and bot-cadence checks, governed by a soft `RL_REDIS_DAILY_BUDGET=3000` budget and a global `EXPENSIVE` circuit breaker.
- **Redis outage resilience:** Authenticated `EXPENSIVE` requests enter **degraded mode** (`1 req/min/user` split per Gunicorn worker) instead of hard-failing, while anonymous traffic and `AUTH` remain fail-closed (`503`). Store cap errors trigger honest `store_capped` status with a `15m` cooldown (`max_requests_limit_exceeded` / `max_daily_request_limit_exceeded`), TCP keepalive, stale-pool disconnect, and exact error subtype classification.
- **GitHub-accurate repository validation:** `owner` accepts `1–39` chars (letters, digits, hyphens; no leading/trailing hyphen) and `repo` accepts `1–100` chars (letters, digits, `.`, `_`, `-`; trailing `-`/`.`/`_` allowed; `.`/`..` and `..` substrings rejected).
- **Client integrity verification (`X-Integrity-Token`)** protecting API requests against casual automated replay.
- **Bot heuristics** to detect and throttle abnormal automated traffic and scraping patterns (in-process cadence checks, 0 Redis commands).
- **Output watermarks** applied to generated responses for provenance and abuse tracing.
- **Honeypot endpoints** to trap and flag unauthorized automated scanners probing non-user paths.
- **Strict CSP & HSTS headers** on both Vercel (`frontend/vercel.json`) and Django (`ApiSecurityHeadersMiddleware`), with `script-src` disallowing `'unsafe-inline'`/`'unsafe-eval'` on the SPA, zero production source maps, `X-Robots-Tag: noai, noimageai`, and 2-year HSTS preload.
- **Encrypted tokens & locked-down Firebase rules:** GitHub OAuth tokens are encrypted at rest with Fernet and never returned to the browser; direct client Firestore access is denied (`infra/firestore.rules`) and RTDB rules are UID-scoped (`infra/database.rules.json`).
- **Proprietary license & legal terms:** Protected under [`LICENSE`](LICENSE) and [`TERMS.md`](TERMS.md) prohibiting cloning, scraping, reverse engineering, and AI/ML model training use.
- **Automated CI hardening gates:** Every push/PR runs `node scripts/check-dist.js` (dist hardening gate) and `node scripts/check-bundle-leaks.js` (bundle leak scanner) alongside Ruff, Django checks/tests, ESLint, Docker builds, and Firebase rules emulator tests.
- **Canary scanning:** Scheduled weekly workflow ([`.github/workflows/canary-scan.yml`](.github/workflows/canary-scan.yml)) checks external repositories for unauthorized copying of registered canary markers.

| Rate-Limit Tier | Default Limit | Store Failure Policy | Scope |
| --- | --- | --- | --- |
| `GLOBAL` | `100/min` | Pure in-process per-worker (`2` workers, 0 Redis commands); fail-open | Standard `/api/*` reads and batch continuations |
| `AUTH` | `5/min` | Fail-closed (`503`) | `/api/auth/session/`, `/api/auth/data/*` |
| `EXPENSIVE` | `8/min` + `100/day` UTC | Degraded mode (`1 req/min/user` per worker) for authenticated users; anonymous fails closed (`503`); `15m` `store_capped` cooldown | AI, scan, batch start/cancel, and GitHub-write routes (`60/min` global breaker) |
| `PUBLIC` | `60/min` (`15/min` deep health, `30/min` CSP) | Pure in-process per-worker (`2` workers, 0 Redis commands); fail-open | `/api/health`, `/api/status`, `/api/csp-report` |
| `WEBHOOK` | `30/min` | Fail-open (logged); secret fails closed (`503`) | `POST /api/github/webhook/` (`X-Hub-Signature-256`) |

### Verification Scripts (Node 20+, Zero Dependencies)

```bash
# Rate-limit burst test (refuses prod hosts without --allow-prod)
node scripts/test-rate-limit.js http://localhost:8000 --assert

# Authenticated smoke test
TEST_AUTH_TOKEN="<firebase-id-token>" SMOKE_TEST_REPO="owner/repo" node scripts/smoke-test.js https://codesentinel-1-w52d.onrender.com

# Webhook HMAC-SHA256 check
GITHUB_WEBHOOK_SECRET="<secret>" node scripts/test-webhook.js https://codesentinel-1-w52d.onrender.com/api/github/webhook/

# Safe light load test (public health/status endpoints only)
node scripts/load-test.js https://codesentinel-1-w52d.onrender.com
```

See [docs/HARDENING_PLAN.md](docs/HARDENING_PLAN.md), [docs/PLATFORM_SECURITY.md](docs/PLATFORM_SECURITY.md), [docs/DEPLOY_CHECKLIST.md](docs/DEPLOY_CHECKLIST.md), and [docs/SMOKE_TEST.md](docs/SMOKE_TEST.md) for operational details.

---

## Known Limits

CodeSentinel is intentionally operated at \$0/month on free tiers, which introduces a few transparent trade-offs:

- **Free shared AI quota (~`25` analyses/day per user):** Requests share free-tier quotas across `NVIDIA NIM → Google Gemini → Groq`, capped by default at `10/hour` and `25/day` per user (`400/day` global budget). Large batch Repo Health runs may pause cleanly with a live `Retry-After` countdown and can be resumed via **Continue** or **Retry failed items only**.
- **Render Free cold starts (~`50s` wake-up):** The Singapore backend (`512 MB` RAM / `0.1 CPU`, `2` Gunicorn workers × `8` threads) spins down after `15 min` idle. First-request wake-up typically takes ~`50s`; Landing and Login prefetch `/api/health` early and surface a wake-up notice during retries.
- **Redis Cloud Free ephemeral tier (`30 MB` / `30` connections / `100 ops/sec` / `5 GB/mo` bandwidth, non-HA):** Replaced the capped Upstash Free plan. A restart or flush resets ephemeral state (rate-limit windows, daily budget/usage/provider quota caches, SSE slots, and batch locks), while Firestore remains the durable system of record. `PUBLIC`, `GLOBAL`, 429 abuse, and bot-cadence counters run purely in-process (0 Redis commands), and `RL_REDIS_DAILY_BUDGET=3000` keeps Redis traffic soft-bounded.
- **Public repo transparency:** Source code is publicly visible on GitHub for review and portfolio transparency, while still governed by the proprietary license in [`LICENSE`](LICENSE) and [`TERMS.md`](TERMS.md). No production secrets are committed; all credentials are read from environment variables and checked by automated CI leak scanners.

---

## Project Structure

```text
CodeSentinel/
├── docker-compose.yml          # Local Docker orchestration
├── .env.example                # Environment variable template (no secrets)
├── render.yaml                 # Render Free deployment config
├── LICENSE                     # Proprietary — All Rights Reserved
├── TERMS.md                    # Terms of Use
├── frontend/                   # React 18 + Vite 5 + TailwindCSS + Three.js
│   ├── vercel.json             # SPA rewrites, CSP, HSTS, security headers
│   └── src/                    # Pages, components, hooks, API client
├── backend/                    # Django 5.2 + DRF + Gunicorn
│   ├── apps/core/              # Auth, Firestore, rate limits, integrity, watermarks, honeypots
│   ├── apps/ai/                # Unified AI fallback chain & guardrails
│   ├── apps/agents/            # Repo Health Agent
│   ├── apps/github_integration/# GitHub REST API wrapper & webhooks
│   ├── apps/pr_review/         # PR Review feature
│   ├── apps/security_scan/     # Security Scanner (secrets, patterns, OSV.dev)
│   ├── apps/dep_health/        # Dependency Health Report (OSV.dev, npm, PyPI)
│   ├── apps/coverage_gap/      # Test Coverage Gap Finder
│   ├── apps/breaking_change/   # Breaking Change Detector
│   ├── apps/docs_generator/    # Docs & Changelog Generator
│   ├── apps/bug_triage/        # Bug Triage feature
│   └── apps/test_scaffolding/  # Test Scaffolding feature
├── infra/                      # Firestore & RTDB security rules + emulator tests
├── scripts/                    # CI hardening gates, smoke/load/rate-limit checks
├── docs/                       # Demo script, social preview checklist, runbooks
└── .github/workflows/          # CI, security, canary scan, uptime & release workflows
```

---

## Documentation

- [Demo Script (3-Minute Walkthrough & Judge Q&A)](docs/DEMO_SCRIPT.md)
- [Social Preview Checklist (1280×640)](docs/SOCIAL_PREVIEW_CHECKLIST.md)
- [Architecture](ARCHITECTURE.md) & [Design Decisions](DECISIONS.md)
- [Platform Security](docs/PLATFORM_SECURITY.md) & [Security Policy](SECURITY.md)
- [Contributing Guide](CONTRIBUTING.md) & [Code of Conduct](CODE_OF_CONDUCT.md)
- [Changelog](CHANGELOG.md)

---

## License

**Proprietary — All Rights Reserved.** Copyright (c) 2026 Shubhranshu Mohanty.  
See [`LICENSE`](LICENSE) and [`TERMS.md`](TERMS.md) for full terms and restrictions.
