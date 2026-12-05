# CodeSentinel Architecture

## Overview

CodeSentinel is an AI co-pilot for software teams, built as a monorepo with a
React frontend and Django backend, using Firebase for data persistence and
authentication, and a triple-provider AI fallback chain for reliability.

## System Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                         Docker Compose                              │
│                                                                     │
│  ┌──────────────┐    ┌──────────────┐    ┌──────────────┐          │
│  │   Frontend    │    │   Backend    │    │    Redis     │          │
│  │  React/Vite   │───▶│ Django/DRF   │───▶│   Cache     │          │
│  │  :5173        │    │  :8000       │    │  :6379       │          │
│  └──────┬───────┘    └──────┬───────┘    └──────────────┘          │
│         │                    │                                       │
└─────────┼────────────────────┼───────────────────────────────────────┘
          │                    │
          ▼                    ▼
┌──────────────┐    ┌──────────────────────────────────────┐
│  Firebase     │    │         External APIs                │
│  ┌──────────┐ │    │  ┌────────┐ ┌────────┐ ┌────────┐  │
│  │ Auth     │ │    │  │ GitHub │ │ NVIDIA │ │ Gemini │  │
│  │ (GitHub) │ │    │  │ REST   │ │  NIM   │ │  API   │  │
│  ├──────────┤ │    │  │  API   │ │        │ │        │  │
│  │Firestore │ │    │  └────────┘ └────────┘ └────────┘  │
│  │ (Data)   │ │    │                         ┌────────┐  │
│  ├──────────┤ │    │                         │  Groq  │  │
│  │ Realtime │ │    │                         │  API   │  │
│  │   DB     │ │    │                         └────────┘  │
│  │ (Live UI)│ │    └──────────────────────────────────────┘
│  └──────────┘ │
└──────────────┘
```

## Technology Stack

| Layer | Technology | Purpose |
|-------|-----------|---------|
| Frontend | React 18 + Vite 5 | SPA framework with `React.lazy` route splitting & `manualChunks` |
| UI | TailwindCSS + Framer Motion | Styling and animations |
| 3D / WebGL | Ray-marched WebGL (`BlackHoleBackground`) & Three.js | Deferred after first paint; skipped on mobile/low-power/`prefers-reduced-motion` |
| Backend | Django 5.2 LTS + DRF | REST API + SSE (`StreamingHttpResponse`), `TimingMiddleware` (`Server-Timing`, `X-Request-ID`), Redis throttling, input validation, structured Firebase auth errors |
| Server | Gunicorn (`gthread`, `preload_app`) | Hosted on Render Singapore (`CodeSentinel-1`, Docker `1×12` gthread); Docker load-tested at `2×8` |
| Auth | Firebase Auth (GitHub OAuth) | Identity and authentication (L1+L2 cached ID token verification) |
| Database | Cloud Firestore | System-of-record data store + composite indexes (`infra/firestore.indexes.json`) |
| Live Data | Firebase Realtime Database | Ephemeral job progress and presence (alongside SSE streaming) |
| Cache | Redis 7 / Upstash Mumbai (`ap-south-1`, `rediss://`) | Repo list SWR + ETag 304 cache, auth/token caches, AI result caches, circuit breakers, DRF throttles |
| AI (Primary) | NVIDIA NIM API | Code analysis and generation (10s timeout + circuit breaker) |
| AI (Fallback 1) | Google Gemini API | Planning and summarization (10s timeout + circuit breaker) |
| AI (Fallback 2) | Groq API | Fast last-resort fallback (10s timeout + circuit breaker) |
| Vulnerability DB | OSV.dev (`api.osv.dev/v1/querybatch`) | Free dependency CVE/GHSA advisory lookup (24h Redis cache, fail-open) |
| Package Registries | npm (`registry.npmjs.org`) & PyPI (`pypi.org/pypi/<name>/json`) | Free public package version, deprecation, release date, and license lookup (24h Redis cache, fail-open) |
| Container | Docker + Docker Compose | Development and deployment |

## Data Model (Firestore)

```
users/{uid}
├── githubLogin: string
├── githubTokenEncrypted: string
├── oauthScope: "public_repo" | "repo"
├── createdAt: string
├── updatedAt: string
├── repos/{repoId}
│   ├── fullName: string
│   └── connectedAt: string
├── consent_records/{timestamp}
│   └── essential, functional, analytics, policyVersion
└── repo_data/{repoId}
    ├── pr_reviews/{prNumber}
    ├── security_scans/{prNumber}
    ├── dep_health/{reportId}
    ├── coverage_gaps/{prNumber}
    ├── breaking_changes/{prNumber}
    ├── docs/{docId}
    ├── triage/{issueNumber}
    ├── tests/{testId}
    └── health_reports/{reportId}
```

> **Multi-User Isolation Guarantee:** All analysis reports (`pr_reviews`, `security_scans`, `dep_health`, `coverage_gaps`, `breaking_changes`, `docs`, `triage`, `tests`, `health_reports`), Firestore rules (`users/{uid}/**` only; `/repos/**` denied to clients), RTDB `job_status/{uid}/{repoId}/{jobId}`, Redis keys (`fb_tok:{hash}`, `gh_enc_tok:{uid}`, `repos_swr:{uid}`, `ai_cache:*:{uid}:*`, `gh_cache:{sha256(token)[:16]}:*`), and GitHub REST calls are strictly isolated per authenticated caller `uid`. Account deletion deletes Firestore subtrees, RTDB nodes, Redis caches, browser `localStorage`, and Firebase Auth user records.

## Realtime Database (Ephemeral)

```
job_status/{uid}/{repoId}/{jobId}
├── status: "queued" | "fetching_diff" | "calling_ai" | "saving" | "done" | "error"
├── percent: number (0-100)
├── message: string
└── updatedAt: timestamp

presence/{repoId}/{uid}
├── online: boolean
└── lastActive: timestamp
```

## Request Flows

### PR Review Flow

```
User → Frontend (PRReview.jsx)
  → POST /api/pr-review/analyze/ {repo, pr_number}
    → Backend verifies Firebase ID token
    → Loads user's GitHub token from Firestore
    → Updates RTDB: job_status → "fetching_diff"
    → Fetches PR diff via GitHub REST API (cached in Redis)
    → Updates RTDB: job_status → "calling_ai"
    → Invokes github-diff-summarizer skill
    → Chunks diff per file
    → Calls ai_client.generate() per chunk (NVIDIA → Gemini → Groq)
    → Aggregates comments and risk score
    → Updates RTDB: job_status → "saving"
    → Saves report to Firestore: users/{uid}/repo_data/{repoId}/pr_reviews/{prNumber}
    → Updates RTDB: job_status → "done", then clears
    → Returns report to frontend
  → Frontend shows risk gauge + inline comments
  → User clicks "Post to GitHub"
    → POST /api/pr-review/post-to-github/
    → Backend posts review via GitHub Reviews API
```

### Security Scanner Flow (`/security-scan`)

```
User → Frontend (SecurityScan.jsx)
  → POST /api/security-scan/ {repo, pr_number, ai_consent, ...} (supports SSE ?stream=true)
    → Backend verifies Firebase ID token & checks SECURITY_SCAN_DAILY_LIMIT (default 20/day)
    → Fetches PR diff & changed dependency manifests via GitHub REST API
    → Pure-Python deterministic scan (2.0s time budget, capped findings for 512 MB / 0.1 CPU):
      ├── Secret scanner checks added lines → masks matches IMMEDIATELY to first 4 + last 2 chars
      ├── Pattern scanner checks added lines for risky constructs (e.g., eval(), shell=True)
      └── Dependency parser extracts (ecosystem, name, version) from package.json, package-lock.json,
          requirements.txt, pyproject.toml, poetry.lock
    → OSV.dev batch check (POST https://api.osv.dev/v1/querybatch):
      ├── Reads/writes 24h Redis cache (TTL 86400s) keyed by package ecosystem/name/version
      └── Fails open on OSV/network timeout (dependencyStatus: "unavailable", findings still returned)
    → Optional AI risk summary via ai_client.generate_json() (NVIDIA → Gemini → Groq):
      ├── Receives ONLY masked/redacted snippets & structured finding summaries (never raw secrets)
      └── Fails open on AI unavailability (aiStatus: "unavailable", deterministic findings still returned)
    → Saves masked-only report to Firestore: users/{uid}/repo_data/{repoId}/security_scans/{prNumber}
    → Returns riskScore, verdict, masked secrets, patterns, dependency CVEs, and status banners
  → User can Copy report or explicitly toggle opt-in to "Post to GitHub" (default OFF)
    → POST /api/security-scan/post-to-github/ {repo, pr_number} (posts masked summary comment)
  → GET /api/security-scan/report/<repo_id>/<pr_number>/ retrieves the stored masked report
```

> **Zero-Raw-Secret Privacy Guarantee:** Raw secret values are masked in memory immediately upon detection (first 4 + last 2 characters, e.g., `AKIA******XY`) and are **never** written to logs, Redis caches, Firestore documents, SSE streams, API responses, GitHub PR comments, or third-party AI prompts.

### Dependency Health Report Flow (`/dependency-health`)

```
User → Frontend (DependencyHealth.jsx)
  → POST /api/dep-health/ {repo, ai_consent, ...} (supports SSE ?stream=true)
    → Backend verifies Firebase ID token & checks DEP_HEALTH_DAILY_LIMIT (default 10/day)
    → Discovers & parses up to 30 manifests (capped at 150 packages) via GitHub REST API
    → Enforces 25s global budget, 4s per-request timeout, and 8 concurrent workers:
      ├── OSV.dev batch query (https://api.osv.dev/v1/querybatch)
      ├── npm public registry (https://registry.npmjs.org/<pkg>)
      └── PyPI public JSON API (https://pypi.org/pypi/<name>/json)
    → Reads/writes 24h Redis cache (TTL 86400s) keyed by (ecosystem, package, version); fails open on errors
    → Computes deterministic healthScore (0–100), grade (A–F), outdated/major/deprecated/unmaintained/license flags
    → Optional AI top-action summary via ai_client.generate_json() (NVIDIA → Gemini → Groq; redacted metadata only)
    → Saves summaries and counts scoped by uid to Firestore
    → Returns healthScore, grade, counts, package table, and aiSummary
  → GET /api/dep-health/report/<repo_id>/ retrieves the stored summary report
```

### Test Coverage Gap Finder Flow (`/coverage-gaps`)

```
User → Frontend (CoverageGaps.jsx)
  → POST /api/coverage-gaps/ {repo, pr_number, ai_consent, ...} (supports SSE ?stream=true)
    → Backend verifies Firebase ID token & checks COVERAGE_GAP_DAILY_LIMIT (default 20/day)
    → Fetches PR diff via GitHub REST API (2.0s deterministic diff budget)
    → Extracts added/modified functions/classes and cross-checks up to 10 repo test files
    → Classifies symbols as Covered / Possibly covered / Uncovered with deterministic risk hints
    → Optional AI test-outline suggestions via ai_client.generate_json() (short redacted snippets only; secrets masked/removed)
    → Saves summaries and counts scoped by uid to Firestore
    → Returns gapScore, counts, symbol gap findings, and AI suggested test outlines
  → Clicking "Generate tests" navigates to /test-scaffold?repo=...&file=...&function=...
  → GET /api/coverage-gaps/report/<repo_id>/<pr_number>/ retrieves the stored summary report
```

### Breaking Change Detector Flow (`/breaking-changes`)

```
User → Frontend (BreakingChanges.jsx)
  → POST /api/breaking-changes/ {repo, pr_number, ai_consent, ...} (supports SSE ?stream=true)
    → Backend verifies Firebase ID token & checks BREAKING_CHANGE_DAILY_LIMIT (default 20/day)
    → Fetches PR diff via GitHub REST API (2.0s deterministic diff budget)
    → Detects removed symbols, exported signature changes, and route/schema modifications
    → Cross-checks up to 10 repo files for callers (stillReferenced & affected file list)
    → Redacts/masks secrets before building before/after snippets & migration notes
    → Optional AI migration summary & semver recommendedBump via ai_client.generate_json() (short redacted snippets only)
    → Saves summaries and counts scoped by uid to Firestore
    → Returns verdict ("Safe" / "Caution" / "Likely breaking"), counts, redacted snippets, affected callers, and aiSummary
  → GET /api/breaking-changes/report/<repo_id>/<pr_number>/ retrieves the stored summary report
```

### Docs & Changelog Flow

```
User → DocsGenerator.jsx
  → POST /api/docs/generate/ {repo, mode, base_ref?, head_ref?}
    → Fetch repo tree / commits via GitHub API
    → Call ai_client.generate() with prompt template
    → Save to Firestore: users/{uid}/repo_data/{repoId}/docs/{docId}
    → Return generated Markdown
  → Frontend shows Markdown preview
  → User can Copy or "Commit to repo via GitHub API"
```

### Bug Triage Flow

```
User → BugTriage.jsx
  → POST /api/bug-triage/analyze/ {repo, issue_number}
    → Fetch issue body from GitHub
    → Extract file paths from stack traces
    → Find recent commit authors for those files
    → Run keyword-based duplicate check against open issues
    → Call ai_client.generate_json() for label/severity/owner
    → Save to Firestore: users/{uid}/repo_data/{repoId}/triage/{issueNumber}
    → Return triage results
  → Frontend shows severity, labels, owner, duplicates
  → User clicks "Apply labels to GitHub issue"
```

### Test Scaffolding Flow

```
User → TestScaffolding.jsx
  → POST /api/test-scaffolding/generate/ {repo, file_path, function_name?}
    → Detect language from file extension
    → Detect test framework from repo config
    → Fetch source file content from GitHub
    → Call ai_client.generate() with test generation prompt
    → Save to Firestore: users/{uid}/repo_data/{repoId}/tests/{testId}
    → Return generated test code
  → Frontend shows syntax-highlighted test code
  → User can Copy or "Create file via GitHub API"
```

### Repo Health Agent Flow

```
Trigger (API or scheduled) → repo_health_agent.run(repo_id)
  → Fetch all open PRs via GitHub API
  → For each PR (up to 5):
    → Invoke github-diff-summarizer skill
    → Collect summary, risk level, change type
  → Fetch all open issues via GitHub API
  → Collect issue summaries
  → Call ai_client.generate() for overall health summary
  → Save to Firestore: users/{uid}/repo_data/{repoId}/health_reports/{reportId}
  → Return comprehensive health report
```

## AI Fallback Chain

```
Request → ai_client.generate() (10s per-provider timeout, Redis+memory circuit breaker)
  ├── Try: NVIDIA NIM API (nvidia/nemotron-3.5-bolt-e4b)
  │   ├── Success → reset circuit, return {content, provider: "nvidia"}
  │   └── Fail (timeout/429/5xx) → trip circuit (60s) & fail fast
  ├── Try: Google Gemini API (gemini-2.5-flash)
  │   ├── Success → reset circuit, return {content, provider: "gemini"}
  │   └── Fail → trip circuit (60s) & fail fast
  ├── Try: Groq API (qwen/qwen3.8-27b)
  │   ├── Success → reset circuit, return {content, provider: "groq"}
  │   └── Fail → trip circuit (60s), raise RuntimeError
  └── All failed → RuntimeError("All AI providers failed")
```

Every AI-generated result stored in Firestore records which provider produced it
via the `aiProvider` field.

## Caching & Performance Architecture

- **Repo List (`GET /api/repos`)**:
  - Fetches GitHub `/user/repos?per_page=100&sort=updated` page 1 in parallel with Firestore `users/{uid}/repos` connected IDs (`ThreadPoolExecutor`, L1 cached for `120s` per uid), projecting only `{id, full_name, private, default_branch, updated_at, connected}`.
  - Remaining pages (pages 2+) are fetched in a background thread and merged into Redis.
  - Stored in Redis (`repos_swr:{uid}`) with a 5-minute fresh window and 30-minute stale-while-revalidate window, using `If-None-Match` / `ETag` conditional requests (304s refresh TTL without consuming rate limit) and a distributed Redis lock (`repos_lock:{uid}`) to prevent stampedes.
  - **Redis Fail-Open Cooldown**: On Upstash quota exhaustion (`ERR max requests limit exceeded`) or transient network/Redis failure, `redis_client.py` triggers a `15s` fail-open cooldown returning cache misses cleanly instead of HTTP `500`, and pipelines batch operations (`cache_mget_json`, `cache_delete_many`).
  - Warmed asynchronously right after login (`POST /api/auth/session/`) and prefetched on the frontend right after Firebase auth resolves.
  - Frontend uses one shared TanStack React Query store (`queryClient.js` + `useRepos`) with request deduplication and `localStorage` persistence (5m `staleTime`, 30m `gcTime`) across Dashboard, PR Review, Docs, Bug Triage, Test Generator, and Connect Repo.
- **Auth, Firestore L1 & Token Caching**:
  - Firebase ID tokens are verified once per request via `verify_firebase_token()` and cached by SHA-256 token hash in L1 process LRU + L2 Redis (`fb_tok:{hash}`, 60s TTL capped at token `exp`).
  - `get_user` (`60s` L1 LRU) and `get_user_repos` (`120s` L1 LRU) cache Firestore reads in memory and evict immediately on writes; `delete_user_data` uses `400`-operation `db.batch()` deletes across Firestore subcollections plus RTDB/Redis cleanup.
  - Sensitive mutating routes (`/api/auth/data/delete/`, `/api/auth/data/disconnect-github/`, `/api/pr-review/post-to-github/`, `/api/docs/commit/`, `/api/test-scaffolding/commit/`) enforce `verify_id_token(token, check_revoked=True)` bypassing cache.
  - Firebase Admin credentials load from `FIREBASE_ADMIN_SDK_JSON_PATH` (if present on disk) with fallback to `FIREBASE_ADMIN_SDK_JSON` (with escaped `\n` normalization), logging `project_id` and `credential_source` without secrets. Error classification returns distinct codes (`AUTH_TOKEN_EXPIRED`, `AUTH_TOKEN_REVOKED`, `AUTH_WRONG_PROJECT`, `AUTH_CLOCK_SKEW`, `AUTH_TOKEN_MALFORMED`) and `verify_id_token` allows 10s clock skew.
  - Decrypted GitHub tokens are cached in L1 process LRU (`_gh_token_cache`) and encrypted payloads in L2 Redis (`gh_enc_tok:{uid}`, 5m TTL, `rediss://` TLS verified via `certifi`) with explicit invalidation on login/disconnect/delete and comma-separated `MultiFernet` key rotation support in `FIELD_ENCRYPTION_KEY`.
- **Security Scanner, Dependency Health, Coverage Gap & Breaking Change Guardrails:**
  - Daily per-user Redis caps return HTTP `429` with `Retry-After`: `SECURITY_SCAN_DAILY_LIMIT=20`, `DEP_HEALTH_DAILY_LIMIT=10`, `COVERAGE_GAP_DAILY_LIMIT=20`, and `BREAKING_CHANGE_DAILY_LIMIT=20`.
  - **External Free-Tier APIs & Caching:** OSV.dev batch API (`https://api.osv.dev/v1/querybatch`), public npm registry (`https://registry.npmjs.org`), and PyPI JSON API (`https://pypi.org/pypi/<name>/json`) require zero API keys/billing and share a `24h` (`TTL 86400s`) Redis cache per `(ecosystem, package, version)` to minimize upstream calls and fail open when unreachable.
  - **Execution Budgets & Caps (Render Free `512 MB` / `0.1 CPU`):**
    - **Dependency Health:** fetches slim npm `/latest` metadata (`~2–5 KB` per package), enforces `MAX_REGISTRY_RESPONSE_BYTES` (`4 MB` streaming ceiling per registry response), and caps at `30` manifests, `150` packages, `15s` global budget, `4s` per external request, and `3` concurrent workers (returning `partial: true` with partial counts when truncated).
    - **PR Scanners (`security_scan`, `coverage_gap`, `breaking_change`):** enforce a `2 MB` streaming cap on `get_pr_diff()` (`github_client.py`), `1 MB` (`MAX_DIFF_CHARS = 1,000,000`) diff analysis cap (`partial: true` / `truncated: true` when hit), `50` changed files / `100` findings or extracted functions / `2.0s` deterministic budget per PR, and map GitHub `422` oversized-diff responses to HTTP `422` (`GITHUB_UNPROCESSABLE`).
    - **Repository Cross-Checks & OSV Caps:** Coverage Gap Finder indexes loaded test files (`<= 10` files, capped at `MAX_TEST_FILE_CHARS = 500,000` chars per file) via single-pass O(N) identifier token sets rather than nested regex scans; Breaking Change Detector caps fetched caller files (`<= 10` files) at `MAX_CALLER_FILE_CHARS = 250,000` chars per file; Security Scanner OSV lookups chunk misses into batches of `MAX_OSV_BATCH_SIZE = 500`, cap at `MAX_OSV_QUERY_PACKAGES = 1,000` packages (`dependencyStatus: "partial"` beyond `1,000`), and cap OSV responses at `MAX_OSV_RESPONSE_BYTES = 4 MB` (`dependencyStatus: "unavailable"` fail-open).
  - **SSE Event Contract & Recovery Flow (`/api/jobs/<repo_id>/<job_id>/`):** All 4 scanner POST routes share `execute_analysis_request()` (`apps/core/scan_utils.py`) and `sse_job_response()` (`apps/core/streaming.py`). Streams emit `event: progress` (with `job_id`), `: keep-alive` comments every `10s`, reverse-proxy bypass headers (`Content-Type: text/event-stream`, `Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`, `Connection: keep-alive`), bypass both `SSEAwareGZipMiddleware` and `SSEAwareConditionalGetMiddleware`, normalize non-JSON types (`make_json_safe`), write the sanitized result/error to the uid-scoped Redis/LRU job store (`job_rec:{uid}:{repo_id}:{job_id}`, `900s` TTL) **before** emitting, and always emit a single terminal `event: result` or `event: error`. On premature stream EOF/drop, `sseStream.js` automatically flushes trailing buffers, polls `GET /api/jobs/<repo_id>/<job_id>/` (`2s -> 4s` backoff up to `60s`), and `"Try again"` forces a fresh Firebase token (`getIdToken(true)`) without persisting errors.
  - **Known Heuristic & Language Limits:** Regex/heuristic symbol & manifest parsing targets Python and JavaScript/TypeScript conventions (plus standard lockfiles/manifests); dynamic reflection, monorepo workspace hoisting aliases, and indirect/runtime test dispatch outside the `10`-file cross-check window may be flagged as `Possibly covered` or missed without full AST/coverage-tool execution.
- **AI Analysis Result Caching, Diff Filtering & Zero-RTDB SSE**:
  - Lockfiles, binaries, sourcemaps, and minified bundles are stripped and large files truncated before calling AI (`apps/ai/diff_utils.py`).
  - PR Review results are cached in Redis by `(uid, repo, pr_number, head_sha)`; Docs by `(uid, repo, mode, tree_sha|refs)`; Bug Triage by `(uid, repo, issue_number, updated_at)`; Test Scaffolding by `(uid, repo, file_path, file_sha, function_name)`.
  - AI endpoints stream progress over SSE (`?stream=true` / `Accept: text/event-stream`) skipping Firebase RTDB `job_status` writes completely, while `useJobStatus` only opens an RTDB listener during non-streaming fallback (`loading && !streamStatus`).
- **Free-Tier Quotas, 512 MB Tuning, Cold-Start UX & Observability**:
  - Per-user Redis throttles on AI endpoints (`AI_RATE_LIMIT_HOURLY=10/hour`, `AI_RATE_LIMIT_DAILY=25/day`), per-IP burst throttle (`API_IP_RATE_LIMIT=120/min`, exempting `/api/health` and `/api/status`), bounded AI concurrency (`AI_MAX_CONCURRENT=8`), global daily free budget (`AI_DAILY_GLOBAL_BUDGET=400`, exposed via `ai.quota_exhausted` on `/api/status`), friendly retry-after responses, and emergency kill switch (`AI_KILL_SWITCH`).
  - Gunicorn defaults to `GUNICORN_WORKERS=2`, `GUNICORN_THREADS=8`, `max_requests=1000`, `max_requests_jitter=100` (chosen from `0.1 CPU / 512 MB` benchmarks: best 200-user p95 with `127.0–161.5 MiB` peak container RAM, `<32%` of Render Free's `512 MB` limit).
  - Security headers (`Content-Security-Policy`, `Strict-Transport-Security`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Cross-Origin-Opener-Policy`) enforced on both Vercel (`frontend/vercel.json`) and Django (`SecurityMiddleware`, `ApiSecurityHeadersMiddleware`, `XFrameOptionsMiddleware`), with `HttpOnly`/`SameSite=Lax`/`Secure` cookie flags.
  - Cold starts (~`30–60s` after `15m` Render idle): UptimeRobot Free (`5m` primary monitor) + GitHub Actions secondary cron ping lightweight `GET /api/health` (zero DB/Redis I/O), Landing and Login issue non-blocking `GET /health` prefetches, and `withColdStartRetry` surfaces a wake notice on `502`/`503`/`504`/network timeouts.
  - GitHub REST client (`github_client.py`) maps `401` -> clears stored token (`GITHUB_TOKEN_EXPIRED` reconnect prompt), `403` org OAuth block -> `GITHUB_ORG_APPROVAL_REQUIRED` with org approval link, and `403`/`429` rate limit -> `429` with `Retry-After` and halts background pagination.
  - **Frontend Delivery & Offline Resilience**: Entry bundle `21.35 kB` (`7.06 kB` gz) with lazy route chunks (`DependencyHealth` `13.48 kB` / `4.33 kB` gz, `CoverageGaps` `12.06 kB` / `4.14 kB` gz, `BreakingChanges` `10.91 kB` / `3.79 kB` gz, `SecurityScan` `14.00 kB` / `4.54 kB` gz), Latin-subset `@fontsource` CSS (`31.98 kB` / `6.47 kB` gz), `/robots.txt`, Render `preconnect`, immediate `CookieBanner` LCP rendering, and offline `localStorage` repository snapshot rendering with stale/offline banner (`useRepos.js` + `RepoSelect.jsx`).
  - **Backend Compression & Conditional GET**: `SSEAwareGZipMiddleware` (bypasses streaming SSE responses) + `ConditionalGetMiddleware` (`ETag` + `304 Not Modified`) + shallow `/api/health` timing fast-path (`JsonResponse`) + lazy AI/SDK imports (`12.31s` cold boot under `0.1 CPU`).
  - Structured JSON logging (`request_id`, `uid_hash`, `fs_reads`, `fs_writes`, latency, breakdown), PII-scrubbed Sentry error tracking (`SENTRY_DSN` / `VITE_SENTRY_DSN`, `SENTRY_TRACES_SAMPLE_RATE=0.05`), non-secret `credential_source` + 8-char `private_key_id` prefix in `/api/health?deep=true`, and anonymous daily counters exposed at `GET /api/status/` (`Cache-Control: public, max-age=30`; dynamic `timestamp` generates a fresh `ETag` per response).
