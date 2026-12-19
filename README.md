# 🛡️ CodeSentinel

[![CI](https://github.com/shubhranshumohanty2005-art/CodeSentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/shubhranshumohanty2005-art/CodeSentinel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Latest Release](https://img.shields.io/github/v/release/shubhranshumohanty2005-art/CodeSentinel)](https://github.com/shubhranshumohanty2005-art/CodeSentinel/releases/latest)
[![Status](https://img.shields.io/badge/Status-UptimeRobot-3bd671)](https://stats.uptimerobot.com/hn7iVIOolF)
[![Live App (Vercel)](https://img.shields.io/badge/Vercel-Live%20Demo-000000?logo=vercel)](https://code-sentinel-seven.vercel.app)

> AI co-pilot for software teams — PR reviews, secret & CVE scans, dependency health, coverage gaps, breaking-change detection, docs generation, bug triage, and test scaffolding powered by a triple-AI fallback chain.

> **100% Free-Tier Hosting & Cold Starts:** Deployed on **Vercel Hobby** + **Render Free** (`512 MB` RAM / `0.1 CPU`, sleeps after `15 min` idle with ~`30–60s` first-request wake time) + **Upstash Redis Free** + **Firebase Spark** + free AI quotas (`NVIDIA NIM -> Google Gemini -> Groq`). Zero paid APIs or billing accounts required.

---

## Features

| Feature | Description |
|---------|-------------|
| 🔍 **PR Reviewer** | AI-powered line-level code review with risk scoring |
| 🛡️ **Security Scanner** | Secret detection (masked immediately), risky code patterns, OSV.dev dependency CVEs, and redacted AI risk summary |
| 📦 **Dependency Health Report** | Repo-wide manifest audit (OSV.dev CVEs, npm/PyPI versions, deprecation, staleness, license risks) with AI upgrade plan |
| 🎯 **Test Coverage Gap Finder** | Cross-checks PR-changed functions/classes against test files and links uncovered gaps directly to Test Generator |
| ⚠️ **Breaking Change Detector** | Detects removed symbols, signature changes, and route/schema breaks with caller cross-checks and semver bump guidance |
| 📝 **Docs & Changelog** | Auto-generate README and changelog from repo content |
| 🐛 **Bug Triage** | Smart label, severity, and owner suggestions for issues |
| 🧪 **Test Generator** | Generate unit tests in your project's existing framework |
| 🤖 **Repo Health Agent** | Autonomous multi-step agent for comprehensive repo analysis |

## Tech Stack

- **Frontend**: React 18 + Vite 5 + TailwindCSS + Three.js + Framer Motion
- **Backend**: Django 5.2 + Django REST Framework + Gunicorn
- **Database**: Firebase (Firestore + Realtime Database + Auth)
- **AI Chain**: NVIDIA NIM → Google Gemini → Groq (automatic fallback)
- **Cache**: Redis 7 (local Docker) / Upstash Redis Free Mumbai (`ap-south-1`, `rediss://` TLS)
- **Container**: Docker + Docker Compose

- **Hosting & Free-Tier Deployment**:
  - Frontend on **Vercel Hobby** (`https://code-sentinel-seven.vercel.app`); Backend API on **Render Free Singapore** (`CodeSentinel-1` / `https://codesentinel-1-w52d.onrender.com`, `512 MB` RAM, `0.1 CPU`, sleeps after `15 min` idle; worst-case wake-up latency after sleep is ~`30–60s`); Redis cache on **Upstash Free Mumbai** (`ap-south-1`); Auth/Firestore/RTDB on **Firebase Spark**.
  - On Landing and Login, the frontend issues a non-blocking health prefetch so Render begins waking before sign-in completes, and surfaces a wake-up notice during cold-start retries.
  - **Status and uptime:** View live uptime and 24h/7d/30d monitor history on the [CodeSentinel Public Status Page](https://stats.uptimerobot.com/hn7iVIOolF) or the in-app [`/status`](https://code-sentinel-seven.vercel.app/status) page.

## Quick Start

### Prerequisites

- Docker Desktop installed and running
- A Firebase project with:
  - GitHub auth provider enabled
  - Firestore database created
  - Realtime Database created
  - Service account JSON downloaded

### Setup

1. **Clone the repo:**
   ```bash
   git clone <repo-url>
   cd codesentinel
   ```

2. **Configure environment:**
   ```bash
   cp .env.example .env
   # Edit .env with your API keys
   ```

3. **Add Firebase service account:**
   ```bash
   # Download from Firebase Console → Project Settings → Service Accounts
   # Save to: backend/firebase-service-account.json
   ```

4. **Start the app:**
   ```bash
   docker compose up --build
   # Or: ./run.sh (Linux/macOS/Git Bash) | RUN.BAT (Windows)
   ```

5. **Access:**
   - Frontend: http://localhost:5173
   - Backend API: http://localhost:8000/api

### Required Environment Variables

| Variable | Description | Where to get |
|----------|-------------|-------------|
| `FIREBASE_PROJECT_ID` | Firebase project ID | Firebase Console |
| `FIREBASE_ADMIN_SDK_JSON_PATH` | Path to service account JSON (local Docker) | Firebase Console → Service Accounts |
| `FIREBASE_ADMIN_SDK_JSON` | Inline service account JSON (Render/cloud) | Firebase Console → Service Accounts |
| `FIREBASE_RTDB_URL` | Realtime Database URL | Firebase Console → Realtime Database |
| `GITHUB_CLIENT_ID` | GitHub OAuth App client ID | GitHub Developer Settings |
| `GITHUB_CLIENT_SECRET` | GitHub OAuth App secret | GitHub Developer Settings |
| `NVIDIA_API_KEY` | NVIDIA NIM API key | build.nvidia.com |
| `GEMINI_API_KEY` | Google Gemini API key | aistudio.google.com |
| `GROQ_API_KEY` | Groq API key | console.groq.com |
| `DJANGO_SECRET_KEY` | Django secret key | Generate a random string |
| `FIELD_ENCRYPTION_KEY` | Fernet key for token encryption | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `REDIS_URL` | Redis URL (`redis://redis:6379/0` local; `rediss://...` Upstash prod) | Local Docker / Upstash Console |
| `CORS_ALLOWED_ORIGINS` | Allowed frontend origins for CORS | Your Vercel URL + `http://localhost:5173` |
| `SECURITY_SCAN_DAILY_LIMIT` | Per-user daily Security Scanner quota (default `20`, optional) | Optional env override |
| `DEP_HEALTH_DAILY_LIMIT` | Per-user daily Dependency Health Report quota (default `10`, optional) | Optional env override |
| `COVERAGE_GAP_DAILY_LIMIT` | Per-user daily Test Coverage Gap Finder quota (default `20`, optional) | Optional env override |
| `BREAKING_CHANGE_DAILY_LIMIT` | Per-user daily Breaking Change Detector quota (default `20`, optional) | Optional env override |
| `VITE_API_BASE_URL` | Backend API base URL for Vite frontend | Render service URL + `/api` |
| `VITE_FIREBASE_*` & `VITE_GITHUB_CLIENT_ID` | Public frontend Firebase & GitHub client config | Firebase Console / GitHub OAuth App |

## Deployment (Render Singapore + Vercel Hobby)

1. **Upstash Redis (`ap-south-1` Mumbai, Free):**
   - Create a TLS-enabled Redis database in Upstash and copy its `rediss://` URL for `REDIS_URL`.

2. **Backend on Render Free (`singapore`, via [render.yaml](render.yaml)):**
   - Create a Web Service from this repo using `render.yaml` (`name: CodeSentinel-1`, `runtime: docker`, `region: singapore`, `plan: free`, `dockerfilePath: ./backend/Dockerfile`, `healthCheckPath: /api/health`, `GUNICORN_WORKERS=1`, `GUNICORN_THREADS=12`).
   - Set the secret env vars (`FIREBASE_PROJECT_ID`, `FIREBASE_ADMIN_SDK_JSON`, `FIREBASE_RTDB_URL`, `FIELD_ENCRYPTION_KEY`, `REDIS_URL`, `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `NVIDIA_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`) and verify `CORS_ALLOWED_ORIGINS` includes your Vercel domain.
   - Verify `/api/health` and `/api/health?deep=true` return HTTP `200` (`redis: ok`, `firebase: ok`).

3. **Frontend on Vercel Hobby (`frontend/`):**
   - Import the repo in Vercel with **Root Directory** set to `frontend`, framework preset **Vite** (`npm run build`, output `dist`). SPA rewrites and immutable asset cache headers are configured in [frontend/vercel.json](frontend/vercel.json).
   - Set `VITE_API_BASE_URL` to `https://<your-render-service>.onrender.com/api` (defaults to `https://codesentinel-1-w52d.onrender.com/api` in [frontend/.env.production](frontend/.env.production)), plus `VITE_FIREBASE_*` and `VITE_GITHUB_CLIENT_ID`.
   - Add the Vercel domain to Firebase Auth **Authorized domains** and the GitHub OAuth App callback URL (`https://<firebase-auth-domain>/__/auth/handler`).

4. **Keep-Alive (Optional for Render Free):**
   - Configure a 5-minute `GET /api/health` monitor on UptimeRobot or cron-job.org (see [scripts/keepalive-external.md](scripts/keepalive-external.md)); [.github/workflows/keep-alive.yml](.github/workflows/keep-alive.yml) provides a secondary smoke check.

## Demo Each Feature (< 2 minutes)

### 1. PR Review
1. Sign in with GitHub → Dashboard → PR Reviewer
2. Enter a repo (e.g., `your-user/your-repo`) and PR number
3. Click "Analyze PR" → Wait for progress bar → See risk score + comments
4. Click "Post to GitHub" to publish the review

### 2. Docs & Changelog
1. Go to Docs & Changelog
2. Enter a repo, select "README" or "Changelog" mode
3. Click "Generate" → See Markdown preview
4. Click "Copy" or "Commit to Repo"

### 3. Bug Triage
1. Go to Bug Triage
2. Enter a repo and issue number
3. Click "Triage Issue" → See severity, labels, likely owner, duplicates
4. Click "Apply labels to GitHub issue"

### 4. Test Generator
1. Go to Test Generator
2. Enter a repo and file path (e.g., `src/utils.py`)
3. Click "Generate Tests" → See generated test code
4. Click "Copy" or "Create File in Repo"

### 5. Repo Health Agent
1. Dashboard → Click "Run Health Check"
2. Enter a repo → Agent autonomously reviews PRs and triages issues
3. See the health summary with PR reviews and issue counts

### 6. Security Scanner (`/security-scan`)
1. Go to **Security Scanner** (`/security-scan`), select a repository and PR number, and tick AI consent
2. Click **"Scan PR"** (`POST /api/security-scan/`)
3. Review risk score, verdict (`Pass`/`Warn`/`Block`), masked secret findings (first 4 + last 2 chars only, e.g. `AKIA******XY`—raw secrets are never stored, logged, cached, or sent to AI), risky code patterns, and **OSV.dev** (`https://api.osv.dev/v1/querybatch`, 24h Redis cache `TTL 86400s`, fail-open) dependency CVEs
4. Copy the Markdown report or explicitly opt in to **"Post to GitHub"** (`POST /api/security-scan/post-to-github/`, disabled by default); previously saved reports can be fetched via `GET /api/security-scan/report/<repo_id>/<pr_number>/`
   - **Quotas & Free-Tier Guardrails:** Per-user `SECURITY_SCAN_DAILY_LIMIT` (default `20`/day), pure-Python deterministic rule engine with a `2.0s` time budget and findings cap tailored for Render Free (`512 MB` / `0.1 CPU`), and `0` paid APIs.

### 7. Dependency Health Report (`/dependency-health`)
1. Go to **Dependency Health Report** (`/dependency-health`), select a repository, and tick AI consent
2. Click **"Check Dependencies"** (`POST /api/dep-health/`)
3. Review health score (`0–100`), letter grade (`A–F`), vulnerability/outdated/deprecated/unmaintained/license counts, per-package table, and AI upgrade priorities; saved reports can be retrieved via `GET /api/dep-health/report/<repo_id>/`
   - **Quotas & Guardrails:** `DEP_HEALTH_DAILY_LIMIT=10`/day, capped at `30` manifests, `150` packages, `25s` global budget, `4s` per external request, and `8` concurrent workers. Queries **OSV.dev** batch API, **npm Registry** (`https://registry.npmjs.org`), and **PyPI** (`https://pypi.org/pypi/<name>/json`) using public package names/versions only, with a `24h` Redis cache per `(ecosystem, package, version)`.

### 8. Test Coverage Gap Finder (`/coverage-gaps`)
1. Go to **Test Coverage Gap Finder** (`/coverage-gaps`), select a repository and PR number, and tick AI consent
2. Click **"Find Coverage Gaps"** (`POST /api/coverage-gaps/`)
3. Review `gapScore`, `Covered` / `Possibly covered` / `Uncovered` symbol statuses, risk hints, and AI-suggested test outlines; click **"Generate tests"** on any gap to jump to `/test-scaffold?repo=...&file=...&function=...` pre-filled. Saved reports can be fetched via `GET /api/coverage-gaps/report/<repo_id>/<pr_number>/`
   - **Quotas & Guardrails:** `COVERAGE_GAP_DAILY_LIMIT=20`/day, `2.0s` deterministic diff parsing budget, and max `10` repository test files scanned for symbol cross-checks. Only short redacted snippets (secrets masked/removed) are sent to AI providers.

### 9. Breaking Change Detector (`/breaking-changes`)
1. Go to **Breaking Change Detector** (`/breaking-changes`), select a repository and PR number, and tick AI consent
2. Click **"Detect Breaking Changes"** (`POST /api/breaking-changes/`)
3. Review the verdict (`Safe` / `Caution` / `Likely breaking`), counts, redacted before/after snippets, `stillReferenced` caller cross-checks, migration notes, and AI `recommendedBump` (`patch`/`minor`/`major`); saved reports can be fetched via `GET /api/breaking-changes/report/<repo_id>/<pr_number>/`
   - **Quotas & Guardrails:** `BREAKING_CHANGE_DAILY_LIMIT=20`/day, `2.0s` deterministic diff budget, and max `10` repository files fetched for reference cross-checks. Raw secrets are redacted before AI requests, and only summaries/counts are stored in Firestore scoped by `uid`.

## Project Structure

```
codesentinel/
├── docker-compose.yml          # Docker orchestration
├── .env.example                # Environment template
├── run.sh                      # Linux/macOS/Git Bash launcher
├── RUN.BAT                     # Windows launcher
├── ARCHITECTURE.md             # System architecture doc
├── AGENTS.md                   # Agent rules / constitution
├── AGENTS_AND_SKILLS.md        # Custom agent & skill docs
├── DECISIONS.md                # Design decisions log
├── frontend/                   # React + Vite + Three.js
│   ├── src/pages/              # Route pages (Dashboard, PRReview, SecurityScan, DependencyHealth, CoverageGaps, BreakingChanges, Docs, Triage, Tests, Legal, Status)
│   ├── src/components/         # Layout + landing + shared
│   ├── src/hooks/              # Auth, repos, job status, presence
│   └── src/api/client.js       # Axios API client
├── backend/                    # Django + DRF
│   ├── apps/core/              # Firebase auth + Firestore
│   ├── apps/ai/                # AI fallback chain + skills
│   ├── apps/agents/            # Repo Health Agent
│   ├── apps/github_integration/# GitHub REST API wrapper
│   ├── apps/pr_review/         # PR analysis feature
│   ├── apps/security_scan/     # PR secret/pattern/OSV.dev security scanner
│   ├── apps/dep_health/        # Repo-wide dependency health report (OSV.dev, npm, PyPI)
│   ├── apps/coverage_gap/      # PR test coverage gap finder
│   ├── apps/breaking_change/   # PR breaking change detector
│   ├── apps/docs_generator/    # Docs/changelog feature
│   ├── apps/bug_triage/        # Issue triage feature
│   └── apps/test_scaffolding/  # Test generation feature
├── infra/                      # Firebase security rules
└── .github/workflows/ci.yml    # CI/CD pipeline
```

## Security Hardening & Rate Limiting

CodeSentinel protects all 35 Django/DRF API endpoints with tiered sliding-window rate limiting backed by Upstash Redis (`REDIS_URL` TLS pool or optional `UPSTASH_REDIS_REST_URL` + `UPSTASH_REDIS_REST_TOKEN` HTTPS pipeline), trusted-proxy client-IP resolution (`THROTTLE_TRUSTED_PROXIES`), bounded Gunicorn limits (`timeout=90`, slow-loris header caps), SSE max duration (`85s`) + per-user concurrency caps (`2`), a global `EXPENSIVE` circuit breaker, and constant-time HMAC-SHA256 GitHub webhook verification.

| Tier | Default Limit | Env Var | Store Failure Policy | Scope |
| --- | --- | --- | --- | --- |
| `GLOBAL` | `100/min` | `RL_GLOBAL_PER_MIN` | Fail-open (logged) | All `/api/*` reads & non-dedicated routes |
| `AUTH` | `5/min` | `RL_AUTH_PER_MIN` | Fail-closed (`503`) | `/api/auth/session/`, `/api/auth/data/*` (keeps `40/min` shared-NAT ceiling) |
| `EXPENSIVE` | `8/min` + `100/day` UTC | `RL_EXPENSIVE_PER_MIN`, `RL_EXPENSIVE_DAILY_PER_USER` | Fail-closed (`503`) | AI, scan, and GitHub-write routes (`RL_EXPENSIVE_GLOBAL_PER_MIN=60` global circuit breaker) |
| `PUBLIC` | `60/min` (`15/min` deep health, `30/min` CSP) | `RL_PUBLIC_PER_MIN` | Fail-open (logged) | `/api/health`, `/api/status`, `/api/csp-report` |
| `WEBHOOK` | `30/min` | `RL_WEBHOOK_PER_MIN` | Fail-open (logged); secret fails closed (`503`) | `POST /api/github/webhook/` (`X-Hub-Signature-256`) |

Additional hardening env vars: `MAX_BODY_BYTES` (`1048576`), `ALLOWED_ORIGIN` (`https://code-sentinel-seven.vercel.app`), `THROTTLE_TRUSTED_PROXIES` (`3` on Render; `4` with an extra Cloudflare proxy hop), `RL_ABUSE_ALERT_THRESHOLD` (`20` / `10 min`), `RL_ABUSE_ALERT_WINDOW_SECONDS` (`600`), `GITHUB_WEBHOOK_SECRET`, `AI_CHAIN_TIMEOUT` (`25.0`), `GITHUB_REQUEST_TIMEOUT` (`15.0`).

### Verification Scripts (Node 20+, Zero Dependencies)

```bash
# 1. Rate-limit burst test (refuses prod hosts without --allow-prod)
node scripts/test-rate-limit.js http://localhost:8000 --assert

# 2. Authenticated smoke test (reads, 5 tool probes, optional SSE + 3-stream cap)
TEST_AUTH_TOKEN="<firebase-id-token>" SMOKE_TEST_REPO="owner/repo" node scripts/smoke-test.js https://codesentinel-1-w52d.onrender.com

# 3. GitHub webhook setup & HMAC-SHA256 verification (202 valid / 401 invalid)
node scripts/setup-webhook.js
GITHUB_WEBHOOK_SECRET="<secret>" node scripts/test-webhook.js https://codesentinel-1-w52d.onrender.com/api/github/webhook/

# 4. Safe light load test (20 concurrent, 30s, /api/status + /api/health only, auto-stops > 5% 5xx/net errors)
node scripts/load-test.js https://codesentinel-1-w52d.onrender.com
```

See [docs/HARDENING_PLAN.md](docs/HARDENING_PLAN.md), [docs/DEPLOY_CHECKLIST.md](docs/DEPLOY_CHECKLIST.md), and [docs/SMOKE_TEST.md](docs/SMOKE_TEST.md) for full details.

## Community, Security & Documentation

- [Contributing Guide](CONTRIBUTING.md) — Local Docker setup, checks, adding scanners, and cutting releases
- [Security Policy](SECURITY.md) — Supported versions, private vulnerability reporting, and secret masking guarantees
- [Code of Conduct](CODE_OF_CONDUCT.md) — Contributor Covenant v2.1
- [Changelog](CHANGELOG.md) — Release history and measured benchmarks
- [Architecture](ARCHITECTURE.md) & [Design Decisions](DECISIONS.md)

## License

Licensed under the [MIT License](LICENSE).
