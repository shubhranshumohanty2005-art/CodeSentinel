# Contributing to CodeSentinel

Thank you for helping improve **CodeSentinel**! Every contribution must keep CodeSentinel reliable, privacy-respecting, and **100% free-tier compatible** (zero paid APIs, no billing upgrades).

---

## Local Development Setup

### Prerequisites
- Docker Desktop & Docker Compose (recommended full stack)
- Or local runtimes: Python `3.11+` (`3.12` in Docker/CI) and Node.js `20+`
- A free Firebase Spark project (GitHub Auth enabled, Firestore, Realtime Database, and Service Account JSON)
- Free-tier API keys for NVIDIA NIM, Google Gemini, Groq, and a GitHub OAuth App

### Running the Full Stack with Docker Compose

1. Copy the environment template:
   ```bash
   cp .env.example .env
   ```
2. Fill in `.env` with your local/development values (`FIREBASE_*`, `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `NVIDIA_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `DJANGO_SECRET_KEY`, `FIELD_ENCRYPTION_KEY`, `VITE_*`).
3. Download your Firebase service account JSON from **Firebase Console → Project Settings → Service Accounts** and save it at:
   ```text
   backend/firebase-service-account.json
   ```
   [`docker-compose.yml`](docker-compose.yml) mounts it read-only at `/run/secrets/firebase-service-account.json:ro` (`FIREBASE_ADMIN_SDK_JSON_PATH=/run/secrets/firebase-service-account.json`).
4. Build and start Redis, Django/Gunicorn backend, and Vite/Nginx frontend:
   ```bash
   ./run.sh
   # Or directly: docker compose up --build (Windows: RUN.BAT)
   ```
   - Frontend: `http://localhost:5173`
   - Backend API: `http://localhost:8000/api`
   - Health check: `http://localhost:8000/api/health`

> **NEVER commit secrets or credentials:** `.env`, `backend/firebase-service-account.json`, `auth.json`, API keys, GitHub tokens, or live Firebase credentials must never be committed, logged, or pasted in issues/PRs.

---

## Project Structure

```text
├── frontend/                     # React 18 + Vite 5 + TailwindCSS + Three.js
│   ├── src/pages/                # Lazy-loaded routes (PRReview, SecurityScan, DependencyHealth, CoverageGaps, BreakingChanges, Docs, Triage, Tests, Status, Legal)
│   ├── src/components/           # Shared UI (PageShell, GlassCard, RepoSelect, ConsentCheckbox, Navbar, Footer)
│   ├── src/hooks/                # Auth, React Query useRepos, useAiConsent, useJobStatus
│   ├── src/api/client.js         # Axios API client, token refresh, cold-start retry, SSE streamPost
│   └── src/utils/                # sseStream.js recovery, errorMessages, securityScan/feature helpers & unit tests
├── backend/                      # Django 5.2 + DRF + Gunicorn (2x8 workers/threads for 512 MB / 0.1 CPU)
│   ├── codesentinel/             # Settings, middleware (Timing, SSEAwareGZip, SSEAwareConditionalGet), root URLs
│   └── apps/
│       ├── core/                 # Firebase auth, Fernet token crypto, Firestore/RTDB clients, SSE streaming & scan_utils
│       ├── ai/                   # Triple-AI fallback chain (NVIDIA NIM -> Gemini -> Groq) & prompt templates
│       ├── github_integration/   # Bounded HTTPS GitHub client + SWR /api/repos cache
│       ├── agents/               # Autonomous Repo Health Agent
│       ├── pr_review/            # PR Reviewer
│       ├── security_scan/        # Secret (masked), pattern, & OSV.dev PR security scanner
│       ├── dep_health/           # Repo-wide dependency health report (OSV.dev, npm, PyPI)
│       ├── coverage_gap/         # Test coverage gap finder
│       ├── breaking_change/      # PR breaking change detector
│       ├── docs_generator/       # Docs & Changelog generator
│       ├── bug_triage/           # Issue triage assistant
│       └── test_scaffolding/     # Unit test generator
├── infra/                        # Firestore & RTDB security rules + Firebase Emulator tests
├── scripts/                      # Mocked Playwright E2E scripts & load tests
└── .github/workflows/            # CI, release automation, and keep-alive workflows
```

---

## Running Checks & Tests

Run all checks locally before opening a pull request:

```bash
# Backend lint & tests
python -m ruff check backend
python backend/manage.py check
python backend/manage.py test apps

# Frontend lint, unit tests & production build
npm --prefix frontend run lint
node --test frontend/src/utils/*.test.mjs
npm --prefix frontend run build

# Firebase security rules (requires Java 21 + Node 20+)
npm --prefix infra ci
npx --yes firebase-tools emulators:exec --only firestore,database --project demo-codesentinel "node --test --test-force-exit --test-timeout=20000 infra/rules.test.mjs"

# Full Docker stack + Mocked Playwright E2E suites (no live sign-in required)
docker compose up --build -d
node scripts/e2e-consent.mjs --url http://localhost:5173
node scripts/e2e-failures.mjs --url http://localhost:5173
node scripts/e2e-5ai-mock.mjs --url http://localhost:5173
node scripts/e2e-security-scan.mjs --url http://localhost:5173
node scripts/e2e-dep-health.mjs --url http://localhost:5173
node scripts/e2e-coverage-gap.mjs --url http://localhost:5173
node scripts/e2e-breaking-change.mjs --url http://localhost:5173
docker compose down
```

---

## Branch & Commit Conventions

- Create short-lived feature/fix branches off `main` (e.g., `feat/my-scanner`, `fix/sse-retry`).
- Keep commits small, focused, and formatted as **Conventional Commits**:
  - `type(scope): description`
  - **Types:** `feat`, `fix`, `docs`, `style`, `refactor`, `test`, `chore`, `ci`, `perf`, `security`
  - **Scopes:** `frontend`, `backend`, `infra`, `docs`, `ai`, `agents`, `e2e`, `security`

---

## Adding a New Scanner or AI Feature

1. **Backend (`backend/apps/<feature_name>/`)**
   - Add `__init__.py`, `apps.py`, `services.py`, `urls.py`, `views.py`, plus deterministic analyzer modules and unit/API tests (`test_*.py`).
   - Reuse the shared pipeline in [`apps/core/scan_utils.py`](backend/apps/core/scan_utils.py) (`execute_analysis_request`, `consume_daily_quota`, `require_ai_consent`, `run_optional_ai_summary`, `sanitize_report_secrets`) and [`apps/core/streaming.py`](backend/apps/core/streaming.py) (`sse_job_response`).
   - Run deterministic rule logic first with bounded diff/file/OSV limits (`2.0s` diff budget, streaming byte caps, `partial: true` on truncation). Redact/mask secrets before caching, persisting, logging, or calling `apps.ai.ai_client.generate_json()`.
   - Register the app in `INSTALLED_APPS` (`backend/codesentinel/settings.py`) and wire URLs in `backend/codesentinel/urls.py`.
2. **Frontend (`frontend/src/`)**
   - Add a lazy-loaded page in `frontend/src/pages/<PageName>.jsx` wrapped in `PageShell` and `GlassCard`, reusing `RepoSelect`, `useRepos`, and `ConsentCheckbox`.
   - Use `streamPost()` / `sseStream.js` recovery (which automatically polls `GET /api/jobs/<repo_id>/<job_id>/` on stream drops) and add the route/nav link cleanly.
3. **Verification**
   - Add backend unit + two-user IDOR/cap/failure tests, frontend helper tests, and a mocked Playwright E2E script in `scripts/`.

---

## Free-Tier Guardrails

CodeSentinel runs strictly on free tiers (**Render Free `512 MB` / `0.1 CPU`**, **Upstash Redis Free**, **Vercel Hobby**, **Firebase Spark**, **OSV.dev / npm / PyPI public APIs**, and **free AI tiers**). Pull requests must NOT introduce paid dependencies, background queues requiring extra containers, uncached Firestore/Redis chatter on `/api/health`, or unbounded memory usage.

---

## Releases & How to Cut a Release

Releases follow [Semantic Versioning](https://semver.org/) and are automated via [`.github/workflows/release.yml`](.github/workflows/release.yml).

1. Update the single backend version constant `APP_VERSION` in `backend/codesentinel/settings.py` (served by `GET /api/status` and displayed on `/status`) and `"version"` in `frontend/package.json`.
2. Move release notes from `## [Unreleased]` into a dated `## [X.Y.Z] - YYYY-MM-DD` section in [`CHANGELOG.md`](CHANGELOG.md) following Keep a Changelog sections (`Added`, `Changed`, `Fixed`, `Security`).
3. Commit the release bump (`chore(release): prepare vX.Y.Z`) and verify all local checks pass and CI is green on `main`.
4. Create an annotated Git tag and push:
   ```bash
   git tag -a vX.Y.Z -m "Release vX.Y.Z"
   git -c http.sslBackend=openssl push origin --tags
   ```
5. Pushing `v*.*.*` triggers `.github/workflows/release.yml`, which re-runs backend/frontend CI checks and creates the GitHub Release using `CHANGELOG.md` notes via `GITHUB_TOKEN`.

---

## Pull Request Checklist

- [ ] Code conforms to `AGENTS.md` (Python 3.11+ PEP 8 `<= 120` chars, functional React components with hooks).
- [ ] `python -m ruff check backend` and `npm --prefix frontend run lint` pass cleanly.
- [ ] `python backend/manage.py test apps`, `node --test frontend/src/utils/*.test.mjs`, and `npm --prefix frontend run build` pass.
- [ ] No hardcoded secrets, personal emails, or service account files; all tokens read from env vars or Fernet-encrypted storage.
- [ ] New AI/scanner features enforce `require_ai_consent()`, `uid` isolation, daily quotas, and fail-open behavior on Redis/OSV/AI outages.
- [ ] Free-tier memory (`512 MB`) and CPU (`0.1 CPU`) constraints respected.
