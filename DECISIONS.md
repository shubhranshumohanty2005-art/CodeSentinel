# CodeSentinel Decisions Log

## Assumptions & Decisions

### Architecture Decisions

| Decision | Choice | Rationale |
|---|---|---|
| AI primary model (NVIDIA) | `nvidia/nemotron-3.5-bolt-e4b` | Active sub-second NVIDIA NIM model (`454 ms` verified live) |
| AI fallback 1 (Gemini) | `gemini-2.5-flash` | Fast, reliable active Gemini Flash model (`1.8 s` verified live) |
| AI fallback 2 (Groq) | `qwen/qwen3.8-27b` | Ultra-fast Groq inference fallback (`396 ms` verified live) |
| Accent color | Electric blue `#00D4FF` | High contrast on dark navy, matches tech/code aesthetic |
| Duplicate detection | Keyword/Jaccard similarity | Simple but effective for hackathon; documented where embedding search would go |
| GitHub token encryption | Fernet + `MultiFernet` | Industry standard; supports comma-separated `FIELD_ENCRYPTION_KEY` keys for zero-downtime key rotation |
| Redis cache TTL | 5m fresh + 30m SWR (`repos_swr`), 1h AI result caches | Balances freshness, stampede protection, and instant UI loads |
| RTDB cleanup | Backend deletes job_status after Firestore write | Ensures RTDB stays ephemeral per spec |
| WSGI concurrency | Gunicorn `gthread` (`2` workers × `8` threads, `preload_app=True`) | Supports 16 concurrent I/O handlers per container without gRPC/Firestore monkey-patching issues; matches Cloud Run `--concurrency=16` |
| Redis pool sizing | `max_connections=32` per container (`REDIS_MAX_CONNECTIONS`) | Covers 16 request threads + background pagination/warm threads with headroom across up to 10 Cloud Run instances |
| Multi-user isolation | `users/{uid}/repo_data/**` + `job_status/{uid}/**` + `uid` Redis prefixes | Prevents cross-user IDOR across Firestore, RTDB, Redis, and GitHub tokens; ensures full account deletion removes all user data |
| Shared AI protection | DRF `10/hour`, `50/day`, `AI_MAX_CONCURRENT=16`, `AI_DAILY_GLOBAL_BUDGET=5000`, `AI_KILL_SWITCH` | Protects shared NVIDIA/Gemini/Groq keys from abuse or single-user exhaustion; returns `429` + `Retry-After` |
| OAuth scope choice | Default `read:user` + `public_repo`; opt-in `repo` | Follows least privilege for public repos while allowing private repo opt-in with explicit consent explanation |
| Capacity & load test (Docker) | `scripts/loadtest.mjs` (`50` & `200` concurrent users against `2×8` Gunicorn + Redis) | 50 users (300 reqs in 0.51s, 590.7 req/s): `GET /status` p50 101.4ms / p95 312.6ms (`200`), zero 5xx. 200 users (1,200 reqs in 1.32s, 908.6 req/s): `GET /status` p50 216.4ms / p95 331.3ms (`200`), zero 5xx, rate-limited endpoints safely returned `429` |
| AI timeouts & circuit breaker | 10s per-provider timeout (`AI_PROVIDER_TIMEOUT`), 60s circuit breaker | Fails fast to Gemini/Groq instead of hanging up to 170s per provider |
| Repo list endpoint | Single `GET /api/repos` (with `/api/github/repos/` alias) + `If-None-Match` ETag | Eliminates per-page duplicate requests, bulky JSON payloads, and rate-limit burn |
| Frontend bundle splitting | `React.lazy` per route, `manualChunks`, deferred WebGL background | Cuts initial JS chunk from 870 kB to ~18.5 kB entry + deferred vendor/firebase/webgl |
| Security Scanner engine | Pure-Python deterministic secret/pattern rules (`2.0s` budget) + OSV.dev batch API (`TTL 86400s`) + masked-only AI summary | Zero paid APIs, fits `512 MB` / `0.1 CPU` free tier, masks secrets to first 4 + last 2 chars immediately, fails open on AI/OSV outages, `SECURITY_SCAN_DAILY_LIMIT=20` |
| Dependency Health Report engine | Deterministic manifest parser + OSV.dev / npm / PyPI public APIs (`TTL 86400s`, `30` manifests / `150` pkgs / `25s` global / `4s` per-req / `8` workers) + redacted AI summary | Zero paid APIs, `24h` Redis cache per `(ecosystem, package, version)` minimizes registry calls, `DEP_HEALTH_DAILY_LIMIT=10`, stores summaries/counts scoped by `uid` |
| Coverage Gap Finder engine | Heuristic diff symbol extraction (`2.0s` budget) + `10`-file test cross-check + redacted AI test outlines + `/test-scaffold` pre-fill link | Runs within `0.1 CPU` free tier without executing user code/test runners, `COVERAGE_GAP_DAILY_LIMIT=20`, short redacted snippets only sent to AI |
| Breaking Change Detector engine | Heuristic signature/symbol/route/schema diff (`2.0s` budget) + `10`-file caller cross-check + redacted snippets + AI `recommendedBump` | Zero AST/compiler daemon overhead on `512 MB` RAM, `BREAKING_CHANGE_DAILY_LIMIT=20`, masks secrets before AI/persistence, stores summaries/counts scoped by `uid` |

### Hosting & Region Strategy (Updated 2026-12-04)

- **Cutover completed (2026-12-04):** Migrated off Render Free Oregon (`codesentinel-backend-nk87` + `codesentinel-redis`, both deleted) to **Render Free Singapore (`CodeSentinel-1` / `https://codesentinel-1-w52d.onrender.com`, hardened Docker container, `1×12` gthread)** + **Upstash Redis Free Mumbai (`ap-south-1`, `rediss://` TLS)** + **Vercel (`https://code-sentinel-seven.vercel.app`)**.
- **Measured live `/api/health` latency comparison (`bench.mjs --runs 20` from India):**
  - Previous Render Oregon (`us-west`): cold sleep **35,362 ms** (post-opt first **1,077.1 ms**), warm `p50` **328.7 ms**, `p95` **809.5 ms**.
  - Current Render Singapore (`ap-southeast-1`) + Upstash Mumbai (`ap-south-1`): first **376.0 ms**, warm `p50` **141.7 ms**, `p95` **155.4 ms**, min **127.3 ms** (`Server-Timing` `0.41–0.60 ms`; `/api/health?deep=true` `redis: ok 79.7 ms`, `firebase: ok`).
- **Keep-alive strategy:** **UptimeRobot** HTTP(s) monitor hitting `/api/health` every **5 minutes** acts as the primary keep-alive so the Render Free service avoids 15-minute idle sleep; `.github/workflows/keep-alive.yml` acts as a secondary check (`BACKEND_HEALTH_URL` set to Singapore).
- **Render Free & Upstash Free capacity limits & upgrade triggers:**
  - **Render Free (`$0/mo`, no card):** 512 MB RAM, 0.1 shared CPU, 1 container instance (no horizontal autoscale), 750 free instance-hours/month workspace quota (~720h/mo with one 24/7 service — do not run a second active Render web service). **Upgrade trigger:** Move to **Render Starter (`$7/mo`: 0.5 CPU, 512 MB, no spin-down)** or **Cloud Run Mumbai (`asia-south1`, `--min-instances=1 --max-instances=10`, requires GCP billing)** once concurrent traffic exceeds 1 container / 0.1 CPU or approaches 750h/mo.
  - **Upstash Redis Free (`$0/mo`, `ap-south-1`):** 10,000 commands/day (~200 active user analyses or ~1,500 `/api/repos` SWR requests/day with L1 LRU absorbing repeat checks). **Upgrade trigger:** Switch to **Upstash Pay-as-you-go (`\$0.20 / 100K commands`)** when daily commands approach 10K.
  - **Vercel Hobby (`$0/mo`):** Personal/non-commercial projects only (100 GB bandwidth/mo). Upgrade to **Vercel Pro (`\$20/seat/mo`)** before commercial launch.
- Live Vercel (`https://code-sentinel-seven.vercel.app`) verified on 2026-12-04: entry JS **~18.9 kB** (`6.3 kB` gz, Brotli served with `Cache-Control: public, max-age=31536000, immutable`), CORS `Access-Control-Expose-Headers: Server-Timing, X-Response-Time-Ms, X-Cache-Status, X-Request-ID, Retry-After`, `/login`, `/status`, `/privacy`, `/terms` verified with **0 console errors**.

### Tool Substitutions

| Specified | Used | Reason |
|---|---|---|
| Antigravity SDK task/agent-manager APIs | Standard Antigravity IDE tools (file creation, terminal commands) | Task/agent-manager APIs not directly available; used IDE's native capabilities instead |
| Antigravity SDK browser-preview | Manual verification via Docker | Browser preview used when available; Docker serves as verification fallback |
| Antigravity SDK terminal execution | Antigravity IDE `run_command` tool | Direct equivalent |

### Authentication Flow

- Firebase Auth GitHub OAuth is used for sign-in (popup flow)
- The GitHub OAuth access token from `GithubAuthProvider.credentialFromResult()` is sent to the backend
- Backend encrypts the token with Fernet and stores in Firestore
- All subsequent GitHub API calls use this stored token
- Firebase ID token is used for API authentication (Bearer header)
- **Note**: The Firebase Admin SDK service account JSON must be downloaded from Firebase Console and placed at `backend/firebase-service-account.json` (or the path specified by `FIREBASE_ADMIN_SDK_JSON_PATH`)

### Database Design

- Firestore is the system of record for all durable data
- Realtime Database is used ONLY for ephemeral live-UI data (job progress, presence)
- RTDB nodes are cleaned up after job completion — never holds durable copies
- Firestore security rules allow authenticated users to access repo data (simplified for hackathon; production would cross-reference repo connections)

### Frontend Design

- Glassmorphism throughout: `backdrop-blur-xl`, `bg-white/5`, `border border-white/10`
- Dark theme with navy background (`#0B0E1A` to `#12162B`)
- Electric blue accent (`#00D4FF`) for CTAs, active states, gauges
- Three.js hero uses a particle network mesh with floating torus rings
- Framer Motion for page transitions and card hover effects
- Responsive mobile nav via animated drawer

### Security Considerations

- API keys are NEVER hardcoded — all read from environment variables
- `.env` file is in `.gitignore`
- GitHub tokens encrypted at rest in Firestore
- Firebase ID tokens verified on every backend request
- `.env.example` contains placeholder templates only; real `.env` and `backend/firebase-service-account.json` are excluded via `.gitignore` and have zero commits in git history.

### CI/CD

- GitHub Actions workflow runs on push/PR to `main`
- Uses dummy env vars for CI so no real credentials needed
- Three jobs: backend (Django check + tests), frontend (npm build), Docker (compose build)
- Redis service container provided for backend tests

### Known Limitations

1. Duplicate detection uses simple Jaccard similarity — a production system would use embedding-based semantic search
2. The Repo Health Agent processes up to 5 PRs and 10 issues per run to stay within rate limits
3. Diff chunking uses character count, not token count — may occasionally exceed token limits for very dense code
4. Firebase Admin SDK requires a service account JSON file that must be manually downloaded from Firebase Console
5. FIELD_ENCRYPTION_KEY must be a valid Fernet key — if empty, tokens are stored in plaintext (dev mode only)
6. **Dependency Health heuristic & registry limits:** Manifest discovery is capped at `30` files and `150` packages (`25s` global budget / `4s` per request / `8` workers); unauthenticated public npm (`registry.npmjs.org`) and PyPI (`pypi.org/pypi/<name>/json`) metadata may omit custom/private registry packages or transitive lockfile resolution
7. **Coverage Gap & Breaking Change heuristic/language limits:** Both tools rely on pure-Python regex/heuristic diff parsing (`2.0s` diff budget) and cross-check at most `10` repository files primarily for Python and JavaScript/TypeScript. They do not execute test suites or full compilers, so dynamic dispatch, macros/decorators, re-exported aliases, and callers outside the `10`-file sample may produce conservative `Possibly covered` / `Caution` results.

---

## Free-Tier Audit & Capacity Model (Checked 2026-12-04)

All production services run exclusively on free plans with zero paid add-ons or billing accounts:

| Service | Plan | Hard Free Limits (Official Docs, 2026-12-04) | Mitigation in Code / Infra |
|---|---|---|---|
| **Render** | Free Web Service | `512 MB` RAM, `0.1 CPU`, `1` instance, sleeps after `15m` idle (~`30–60s` cold wake), `750h/month` workspace cap (`31d = 744h` covers 1 24/7 service) | Deleted duplicate Oregon web service so only Singapore `CodeSentinel-1` uses workspace hours (`GUNICORN_WORKERS=1`, `GUNICORN_THREADS=12`, peak Docker load `161.5 MiB`); UptimeRobot Free `5m` monitor + Landing/Login `GET /health` prefetch + UI wake banner |
| **Upstash Redis** | Free | `500,000` commands/month (~`16,666/day`), `250 MB` storage, `10 GB/mo` bandwidth | SWR repo caching in single JSON key + L1 `user`/`repos`/`token` caches + `15s` fail-open cooldown on quota/connection errors |
| **Vercel** | Hobby | `100 GB/mo` Fast Data Transfer, `100` deploys/day & hour, `1` concurrent build, non-commercial personal use | Route code-splitting (`18.99 kB` entry / `6.29 kB` gz), `staleTime` React Query persistence |
| **Firebase Spark** | Free | Firestore: `50,000` reads/day, `20,000` writes/day, `20,000` deletes/day, `1 GiB`; RTDB: `100` concurrent conns, `1 GB`, `10 GB/mo`; Auth: `50,000` MAU | `60s` L1 `_user_doc_cache` & `_gh_token_cache`, `120s` L1 `_user_repos_cache`, `400`-op batched deletes, SSE streaming skips RTDB `job_status` writes completely |
| **GitHub Actions** | Free | Unlimited minutes on public repos (`2,000/mo` applies only to private repos) | Primary keep-alive moved to UptimeRobot Free (`5m`); GitHub cron left secondary only |
| **UptimeRobot** | Free | `5`-minute HTTP(S) check interval, up to `50` monitors | Single monitor pinging `https://codesentinel-1-w52d.onrender.com/api/health` (0 Redis/Firestore ops) |
| **AI Providers** | Free Tiers | **NVIDIA NIM**: ~`40 RPM` soft baseline; **Google Gemini (`gemini-2.5-flash`)**: `10 RPM`, `250–500 RPD`, `250K TPM`; **Groq**: `30 RPM`, `1,000 RPD`, `8K TPM` | Chain NVIDIA → Gemini → Groq with `60s` circuit breakers, `AI_MAX_CONCURRENT=8`, `AI_RATE_LIMIT_DAILY=25/day`, `AI_DAILY_GLOBAL_BUDGET=400`, `/status` `quota_exhausted` banner |
| **OSV.dev** | Free (Public API) | Unauthenticated batch queries (`POST https://api.osv.dev/v1/querybatch`), zero paid tier | `24h` (`TTL 86400s`) Redis cache per `(ecosystem, package, version)` + fail-open (`dependencyStatus: "unavailable"`) on timeout/error |
| **npm Registry & PyPI** | Free (Public APIs) | Unauthenticated JSON metadata (`https://registry.npmjs.org/<pkg>`, `https://pypi.org/pypi/<name>/json`), subject to upstream fair-use/rate limits | `24h` (`TTL 86400s`) Redis cache per `(ecosystem, package, version)`, `150`-package / `30`-manifest / `4s`-per-request / `25s`-global caps, `8` workers, `DEP_HEALTH_DAILY_LIMIT=10`, fail-open on timeout/429 |
| **Sentry** | Developer Free | `5,000` errors/mo, `5M` spans/mo, `50` replays/mo (drops excess cleanly, zero overage billing) | `SENTRY_TRACES_SAMPLE_RATE=0.05`, strict PII/token scrubbing before send |

### Per-Session Usage & DAU Bottleneck

- **Typical session (`login` + `/api/repos` + 1 PR review via SSE)**:
  - **Redis commands:** ~`20–25` commands on cache miss (`~11–14` on warm L1 hits) → supports ~`300–660 DAU` inside `16,666/day` avg.
  - **Firestore I/O:** ~`4–8` reads + `2` writes → supports `~6,250+ DAU`.
  - **RTDB connections:** `0` writes on SSE; max `100` concurrent presence tabs on Spark.
  - **AI calls:** `1` call per PR review/docs/triage (`2–7` for Repo Health Agent).
- **First limit hit:** **AI Free-Tier Daily / Burst Quotas** (`AI_DAILY_GLOBAL_BUDGET=400`, ~`10–40 RPM`) at **~200–400 DAU** (1–2 AI calls/user/day), followed by RTDB `100` concurrent presence connections / Render `0.1 CPU`, then Upstash `500K/mo` commands.
- **Zero-cost levers when full:** lower `AI_RATE_LIMIT_DAILY` (`25` -> `10/day`) and `AI_DAILY_GLOBAL_BUDGET`, enable invite-only UID allowlist mode, or add an optional Bring-Your-Own-Key (BYOK) flow.

### Singapore Migration, `0.1 CPU` Gunicorn Choice, Latency & Security Verification (`2026-12-04`)

- **Region & Latency Breakdown:** Live Render backend moved from Oregon (`cold 35,362 ms`, `warm p50 328.7 ms`, `p95 809.5 ms`) to Singapore (`https://codesentinel-1-w52d.onrender.com/api`, `/api/health` warm `p50 153.5 ms`, `p95 165.1 ms`). Socket timing on fresh vs reused connections proved `GET /api/health` server execution takes **`0.47–1.16 ms`** (zero DB/Redis/Firebase calls), while cold requests (`348–423 ms`, or `1,082.3 ms` worst-case) reflect DNS+TCP+TLS (`~201–266 ms`) + RTT (`~141–177 ms`) rather than backend stalls. Keep-alive CI history showed scheduled cron gaps up to `13.08h` (`784.77 min`), confirming UptimeRobot Free (`5m`) as primary warmer.
- **Gunicorn `0.1 CPU` / `512 MB` Benchmark Choice (`2x8`, `max_requests=1000`, `max_requests_jitter=100`):**
  - Unconstrained Docker load tests: `2x8` reached `647.2 req/s` (`50u`, `158.9 MiB`) and `924.0 req/s` (`200u`, `161.5 MiB`, `0` 5xx) vs `1x8` `424.9` / `268.4 req/s` (`122.1 MiB`).
  - Throttled `--cpus=0.1 --memory=512m` load tests (`200` concurrent users x 2 rounds):
    - `2x4`: `GET /status` `p95=7599.2ms`, `GET /repos` `p95=7598.1ms`, peak `147.3 MiB`, `0` 5xx.
    - `2x8`: `GET /status` `p95=6897.4ms`, `GET /repos` `p95=7100.7ms`, `POST /pr-review/analyze/` `p95=6504.7ms`, peak **`127.0 MiB` (`24.81%` of 512 MiB)**, `0` OOM, `0` 5xx.
    - `1x8`: `GET /status` `p95=6496.4ms`, `GET /repos` `p95=8294.7ms`, `POST /pr-review/analyze/` `p95=10693.9ms`, peak `81.67 MiB`, `0` 5xx.
  - Chosen **`GUNICORN_WORKERS=2`, `GUNICORN_THREADS=8`** in [gunicorn.conf.py](file:///d:/PROJECT/DevLog%20AI2/backend/gunicorn.conf.py) & [render.yaml](file:///d:/PROJECT/DevLog%20AI2/render.yaml): best 200-user p95 across routes while fitting comfortably inside `512 MB` (`~25–32%` RAM).
- **Firebase & Security Verification (`2026-12-04`):** Firestore Admin REST confirmed all **5/5** composite indexes (`docs`, `health_reports`, `consent_records`, `triage`, `pr_reviews`) are **`READY`**; Identity Toolkit Admin REST confirmed `code-sentinel-seven.vercel.app` is in `authorizedDomains`. Added `Content-Security-Policy`, `Referrer-Policy`, `Permissions-Policy`, `Cross-Origin-Opener-Policy: same-origin-allow-popups` in [vercel.json](file:///d:/PROJECT/DevLog%20AI2/frontend/vercel.json), `ApiSecurityHeadersMiddleware` + `XFrameOptionsMiddleware` + `HttpOnly`/`Lax`/`Secure` cookie flags in [settings.py](file:///d:/PROJECT/DevLog%20AI2/backend/codesentinel/settings.py), and explicit `public_repo` vs `repo` trade-off consent wording.
- **Security & Lint Sweeps (`2026-12-04`):** `npm audit --omit=dev` `0` vulnerabilities (`frontend` & `infra`); `pip-audit` `No known vulnerabilities found`; Docker Scout `0C 0H 1M 29L` (`0` fixable Critical/High); `ruff check` `All checks passed!`; `eslint .` **`0` errors, `0` warnings** (eliminated all 9 `react-refresh` warnings); Firebase Emulator rules `2/2` pass; backend **`55/55` tests** pass (`1.565s` inside Docker).
- **0.1-CPU Middleware & Cold-Start Win (`2026-12-04`):** Added `SSEAwareGZipMiddleware` (skips streaming SSE), `ConditionalGetMiddleware` (`ETag` + `304`), compact JSON on `/api/repos`, `Cache-Control: public, max-age=30` on `/api/status`, shallow `/api/health` fast-path, and deferred `requests` import in `ai_client`. Under `--cpus=0.1 --memory=512m`: container cold boot to `/api/health` 200 took **`12.31 s`**, WSGI+URLs startup dropped `1,709 ms -> 1,355 ms`, peak RSS dropped **`127.0 MiB -> 123.4 MiB`** (`24.11%` of 512M, `0` 5xx), while small JSON responses showed slightly higher 200-user CPU p95 (`6.9s -> 8.3s`) due to gzip/ETag hashing in exchange for bandwidth + `304` savings.
- **Lighthouse & Resilience Polish (`2026-12-04`):** Live `/login` scores improved on Desktop (`Perf 100, A11y 92->100, BP 100, SEO 91->100`, LCP `0.6s -> 0.5s`) and Mobile (`Perf 95, A11y 92->100, BP 100, SEO 91->100`, LCP `2.9s -> 2.8s`, CSS bundle `75.33 kB -> 29.12 kB` raw / `5.99 kB` gz, entry `19.87 kB` / `6.65 kB` gz). Full Docker [e2e-failures.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-failures.mjs) verified **7/7** failure modes (cold wake, Upstash fail-open, AI 429 retry-after, revoked 401, org OAuth 403, offline cached repos stale banner, per-user AI 429 countdown).
- **Service Account Key Rotation & Phase 2 Verification (`2026-12-04`):**
  - Added non-secret 8-char `private_key_id` prefix telemetry to `/api/health?deep=true`, confirmed live Render used `c859212e`, minted replacement key `2954cd558c0c` into gitignored `backend/firebase-service-account.json`, verified Render switched to `private_key_id: "2954cd55"`, and deleted `c859212ef032` via GCP IAM REST API (verified absent; only `2954cd558c0c` `USER_MANAGED` + two `SYSTEM_MANAGED` keys remain).
  - **Workstreams A–D Final Run (`2026-12-04`):**
    - **A (Live Unauthenticated):** `/api/health` (20 runs): first `611.4 ms`, warm p50 `149.6 ms`, warm p95 `321.7 ms`, min `128.9 ms`, max `611.4 ms`, `0` cold-starts. `/api/status`: `200`, `Cache-Control: public, max-age=30`, `ETag` present (`If-None-Match` returns `200` because payload contains per-request `timestamp`), `open_circuits: []`. `/api/health?deep=true`: `redis ok (78.1 ms)`, `firebase ok (1081.6 ms, private_key_id: "2954cd55")`. Lighthouse `/login`: Mobile `Perf 93, A11y 100, BP 100, SEO 91` (`FCP 1.6s, LCP 2.7s, CLS 0.068, TBT 0ms`); Desktop `Perf 99, A11y 100, BP 100, SEO 100` (`FCP 0.5s, LCP 0.9s, CLS 0.01, TBT 0ms`). Security headers & CORS confirmed on both Vercel and Render (`evil.example` denied `Access-Control-Allow-Origin`). `keep-alive.yml` last 100 runs: `100/100` `success`, longest scheduled gap `784.77 min` (`13.08 h`; no scheduled runs since `2026-12-01T12:18:13Z`, underscoring need for external UptimeRobot Free).
    - **B (CI & Code Health):** `ruff` clean, `eslint` clean, `frontend` unit tests `10/10`, `vite build` (`index-Dz_K3ciY.js` `19,892 B` / `6,637 B .gz`, `index-BLVCgPZQ.css` `29,118 B` / `5,960 B .gz`), isolated Docker Django check & tests `55/55` (`12.729 s`), Firebase rules `2/2`, `npm audit --omit=dev` `0` vulns, `pip-audit` `No known vulnerabilities found`; `git log --all` secret scan found `1` expected hit (`98cb5167` `frontend/.env.production` public Firebase Web `google_api_key`), `0` private/PAT/AI keys.
    - **C (Mocked E2E & Load Tests):** Docker Compose (`http://localhost:5173`): [e2e-consent.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-consent.mjs) `5/5`, [e2e-failures.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-failures.mjs) `7/7`, [e2e-5ai-mock.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-5ai-mock.mjs) `5/5` (`pageErrors=0`). Load tests (`http://127.0.0.1:8000/api`): `50u` `822.2 req/s` (`GET /status p50=70.0 ms, p95=109.0 ms`), `200u` `932.8 req/s` (`GET /status p50=210.1 ms, p95=472.8 ms`), `0` 5xx, `0` network errors; container RSS: backend `85.27 MiB`, Redis `9.195 MiB`, frontend `16.68 MiB`.
    - **D (Cleanup & Hygiene):** Deleted `10` stale `%TEMP%\cs-*` dirs, verified `auth.json` absent and `.env` / `backend/firebase-service-account.json` gitignored & untracked. Live GitHub-authenticated checks (`/api/repos` live timings, dropdown cold vs warm, and 5 live AI tools) were **Not tested (skipped by owner)**.

### Security Scanner Architecture & Free-Tier Impact

- **Endpoints & UI Route:** Frontend route `/security-scan` backed by `POST /api/security-scan/`, `POST /api/security-scan/post-to-github/` (strictly gated behind a default-OFF user opt-in toggle), and `GET /api/security-scan/report/<repo_id>/<pr_number>/`.
- **Zero-Raw-Secret Privacy Guarantee:** Raw secrets matched on added PR diff lines are masked immediately in memory to their first 4 and last 2 characters (e.g., `AKIA******XY`) before Redis caching, Firestore persistence (`users/{uid}/repo_data/{repoId}/security_scans/{prNumber}`), server logs, SSE/JSON responses, GitHub comments, or AI prompt construction. Only masked/redacted snippets are ever sent to AI providers.
- **OSV.dev Batch Advisory Lookup:** Extracts changed dependency names/versions from `package.json`, `package-lock.json`, `requirements.txt`, `pyproject.toml`, and `poetry.lock`, sends public `(ecosystem, name, version)` queries only to `https://api.osv.dev/v1/querybatch`, caches results in Redis for `24h` (`TTL 86400s`), and fails open (`dependencyStatus: "unavailable"`) if OSV.dev is unreachable.
- **Free-Tier Impact (`0` Paid APIs, `512 MB` / `0.1 CPU`):** Pure-Python secret and risky-pattern rules require no extra containers or native binaries, enforce a `2.0s` execution time budget and findings cap to prevent CPU/RAM spikes on Render Free, apply a per-user `SECURITY_SCAN_DAILY_LIMIT` (default `20`/day), and degrade gracefully when either AI (`aiStatus: "unavailable"`) or OSV.dev (`dependencyStatus: "unavailable"`) is unavailable.
- **Security Scanner Verification (`2026-12-05`, mocked/offline suites only):**
  - Backend: `85/85` tests passing inside Docker (`2.125s`), including `18` tests in [test_scanner.py](file:///d:/PROJECT/DevLog%20AI2/backend/apps/security_scan/test_scanner.py) and `12` tests in [test_api.py](file:///d:/PROJECT/DevLog%20AI2/backend/apps/security_scan/test_api.py); `python -m ruff check backend` clean.
  - Large-diff benchmark (`10,000` added lines, `skip_dependency_check=True`): `491.05 ms` standalone (`20` files, peak traced `2,085.1 KB`), `1,702.13 ms` inside Docker container (`2,157.0 KB` traced peak), container stats `165.9 MiB` backend / `9.176 MiB` Redis / `17.78 MiB` frontend.
  - Frontend: `eslint .` clean (`0` errors/warnings), `15/15` unit tests passing (`5/5` in [securityScan.test.mjs](file:///d:/PROJECT/DevLog%20AI2/frontend/src/utils/securityScan.test.mjs)), Vite entry `index-D20yKnoO.js` `20.21 kB` (`6.74 kB` gz), lazy `SecurityScan-DpfPLpoT.js` `22.35 kB` (`6.78 kB` gz), `index-BNImphnz.css` `30.47 kB` (`6.20 kB` gz).
  - Security & E2E: `npm --prefix frontend audit --omit=dev` (`0` vulns), `pip-audit` (`No known vulnerabilities found`), Firebase rules `2/2`, mocked Docker E2E [e2e-security-scan.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-security-scan.mjs) `4/4`, [e2e-consent.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-consent.mjs) `5/5`, [e2e-failures.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-failures.mjs) `7/7`, [e2e-5ai-mock.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-5ai-mock.mjs) `5/5`. Live GitHub-authenticated Security Scanner runs were **Not tested (skipped by owner)**.

### Dependency Health, Coverage Gap & Breaking Change Architecture & Verification (`2026-12-05`)

- **Endpoints & Lazy UI Routes:**
  - **Dependency Health Report (`/dependency-health`, `apps/dep_health`):** `POST /api/dep-health/` & `GET /api/dep-health/report/<repo_id>/` (`DEP_HEALTH_DAILY_LIMIT=10`). Scans up to `30` manifests and `150` unique packages within a `25s` global budget (`4s` timeout per request, `8` concurrent workers) across OSV.dev (`querybatch`), npm (`registry.npmjs.org`), and PyPI (`pypi.org/pypi/<name>/json`) using a `24h` Redis pipeline cache (`86400s` TTL), failing open on registry/OSV errors.
  - **Test Coverage Gap Finder (`/coverage-gaps`, `apps/coverage_gap`):** `POST /api/coverage-gaps/` & `GET /api/coverage-gaps/report/<repo_id>/<pr_number>/` (`COVERAGE_GAP_DAILY_LIMIT=20`). Pure-Python regex/indentation/brace extraction over PR diffs (`2.0s` budget, `50` files / `100` functions max) cross-checked against PR + up to `10` repo test files, with deep-link handoff to `/test-scaffold?repo=...&file=...&function=...`.
  - **Breaking Change Detector (`/breaking-changes`, `apps/breaking_change`):** `POST /api/breaking-changes/` & `GET /api/breaking-changes/report/<repo_id>/<pr_number>/` (`BREAKING_CHANGE_DAILY_LIMIT=20`). Pure-Python detector across symbols/signatures, HTTP routes/serializers, DB models/migrations/SQL/env keys, and package/OpenAPI contracts (`2.0s` budget, `50` files / `100` findings max) plus up to `10` repo caller files.
- **Privacy & Secret Safety:** All three features have **zero write actions** to GitHub, store only uid-scoped summaries/counts in Firestore and Redis, and run `redact_line_secrets` / `sanitize_report_secrets` before building snippets, caching, persisting to Firestore, logging, or calling AI (`NVIDIA -> Gemini -> Groq`).
- **Verification (`2026-12-05`, mocked/offline suites only):**
  - Backend: `155/155` tests passing inside Docker (`2.682s`; including `22` `dep_health`, `24` `coverage_gap`, `24` `breaking_change`, `30` `security_scan`, `55` core/existing tests) and `python -m ruff check backend` clean.
  - Frontend: `eslint .` clean (`0` errors / `0` warnings), `21/21` unit tests passing (`featureHelpers.test.mjs`, `securityScan.test.mjs`, `apiClient.test.mjs`, `errorMessages.test.mjs`), Vite production build entry `21.35 kB` (`7.06 kB` gz), lazy chunks `DependencyHealth` `13.48 kB` (`4.33 kB` gz), `CoverageGaps` `12.06 kB` (`4.14 kB` gz), `BreakingChanges` `10.91 kB` (`3.79 kB` gz), `SecurityScan` `14.00 kB` (`4.54 kB` gz), shared `featureHelpers` `12.39 kB` (`4.19 kB` gz), and CSS `31.98 kB` (`6.47 kB` gz).
  - Container RAM & Large-Input Benchmarks (inside Docker): `codesentinel-backend` `142.3 MiB`, `codesentinel-redis` `8.793 MiB`, `codesentinel-frontend` `17.42 MiB`. Mocked stress benchmarks inside Docker: `dep_health` (`160` -> capped `150` pkgs) `403.14 ms` (`7,299.4 KB` peak traced); `coverage_gap` (`4,000` diff lines / `2,000` functions -> capped `100`) `460.99 ms` (`1,298.6 KB` peak traced); `breaking_change` (`6,000` lines / `1,200` functions -> capped `100`, `truncated=True`) `2,451.8 ms` (`4,138.5 KB` peak traced).
  - Security & E2E (`http://localhost:5173`): `npm --prefix frontend audit --omit=dev` (`0` vulns), `pip-audit` (`No known vulnerabilities found`), Firebase Emulator rules `2/2`, [e2e-dep-health.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-dep-health.mjs) `3/3`, [e2e-coverage-gap.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-coverage-gap.mjs) `3/3`, [e2e-breaking-change.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-breaking-change.mjs) `3/3`, [e2e-security-scan.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-security-scan.mjs) `4/4`, [e2e-consent.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-consent.mjs) `5/5`, [e2e-failures.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-failures.mjs) `7/7`, [e2e-5ai-mock.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-5ai-mock.mjs) `5/5`. Live GitHub-authenticated checks: **Not tested (skipped by owner)**.

### Dependency Health OOM Fix & Cross-Scanner SSE Recovery (`2026-12-05`)

- **Root Cause Reproduced Under `--cpus=0.1 --memory=512m`:** Checking `shubhranshumohanty2005-art/Extensible-Plugin-Based-AI-Agent-Harness-Skill-Runtime` (9 `package.json` files, 34 unique npm packages) fetched full `https://registry.npmjs.org/<pkg>` packuments (`vite` `37.25 MB`, `typescript` `15.27 MB`, `@playwright/test` `9.38 MB`, `react-dom` `9.29 MB`, `react` `6.86 MB`) concurrently across `8` threads. Parsing those multi-megabyte JSON documents simultaneously spiked RSS past `512 MB`, triggering Linux OOM kill (`Worker was sent SIGKILL! Perhaps out of memory?`) right after `analyzing` (55%) + two `: keepalive` heartbeats (`12.33s`, `22.33s`), dropping the SSE socket (`ChunkedEncodingError` at `27.04s`). All 4 scanner pages lacked `job_rec` write-before-emit SSE recovery, `ConditionalGetMiddleware` bypass, EOF buffer flushing, and polling fallback in `streamPost`.
- **Backend & Registry Fixes:**
  - Switched npm lookups to `https://registry.npmjs.org/{package}/latest` (`~2–5 KB`, preserving packument compatibility + `Last-Modified` header parsing) with `4 MB` streaming response caps (`MAX_REGISTRY_RESPONSE_BYTES`), lowered concurrency to `3` workers and budget to `15s` (emitting incremental `Checking X of Y packages...` progress and returning `partial: true` on budget truncation).
  - Hardened `streaming.py` (`make_json_safe`, guaranteed terminal `result`/`error`, `10s` `: keep-alive`, `X-Accel-Buffering: no`, `Connection: keep-alive`), added `SSEAwareConditionalGetMiddleware`, unified `security_scan/views.py` onto `execute_analysis_request()`, and persisted uid-scoped job records (`job_rec:{uid}:{repo_id}:{job_id}`, `900s` TTL) before emitting terminal events for `GET /api/jobs/<repo_id>/<job_id>/` recovery.
- **Frontend Recovery:** Extracted `sseStream.js` (`parseSseFrames` normalizing `\r\n` + flushing EOF buffers, `readSseStreamWithRecovery` polling `GET /api/jobs/<repo_id>/<job_id>/` at `2s -> 4s` up to `60s`, `executeStreamPost` forcing fresh Firebase tokens via `refreshToken: true`), added partial-scan status banners across all 4 scanner pages, and kept error state strictly non-persistent.
- **Verification (`2026-12-05`, mocked/offline only):**
  - Target repo reproduction under `--cpus=0.1 --memory=512m` Gunicorn (`2x8`): completed in `16.00s` (`114.06 MiB` peak container RAM vs previous `>512 MiB` OOM) with full streaming `progress` and terminal `result`; mocked `160->150`-package stress scan (with `429` & timeout failures) under `--cpus=0.1 --memory=512m` ran in `3,405.41 ms` (`2,861.0 KB` traced peak, `57.89 MiB` cgroup peak, `partial=True`).
  - Backend: `162/162` tests passing (`9.855s` local, `6.255s` inside Docker), `ruff check backend` clean, `pip-audit` `No known vulnerabilities found`.
  - Frontend: `eslint .` clean, `27/27` unit tests passing (`6` new in `streamRecovery.test.mjs`), Vite build entry `21.35 kB` (`7.06 kB` gz), `npm audit --omit=dev` `0` vulns, Firebase rules `2/2`.
  - Mocked Playwright E2E (`http://localhost:5173`): [e2e-dep-health.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-dep-health.mjs) `5/5`, [e2e-security-scan.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-security-scan.mjs) `6/6`, [e2e-coverage-gap.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-coverage-gap.mjs) `5/5`, [e2e-breaking-change.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-breaking-change.mjs) `5/5`, [e2e-consent.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-consent.mjs) `5/5`, [e2e-failures.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-failures.mjs) `7/7`, [e2e-5ai-mock.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-5ai-mock.mjs) `5/5`. Live GitHub-authenticated runs: **Not tested (skipped by owner)**.

### Coverage Gap O(N) Performance Fix, Bounded OSV/Caller Streaming & Hardening (`2026-12-05`)

- **Bottlenecks & Bugs Caught Under `--cpus=0.1 --memory=512m` Stress Suites:**
  - **Coverage Gaps Latency Spike (`109.79s` -> `1.80s`):** [coverage_gap/analyzer.py](file:///d:/PROJECT/DevLog%20AI2/backend/apps/coverage_gap/analyzer.py) previously compiled per-function word-boundary regexes and ran `N_funcs x N_test_files` full-file regex searches (`100 x 10` over ~`1.3 MB` of test files = `109.79s` on `0.1 CPU`) with no per-file char cap or budget guard. Replaced with single-pass O(N) identifier set extraction (`_IDENTIFIER_RE`), `_MAX_TEST_FILE_CHARS = 500_000`, `time_budget_sec` checks inside the match loop, and `MAX_TEST_FILE_CHARS = 500_000` slicing in [coverage_gap/services.py](file:///d:/PROJECT/DevLog%20AI2/backend/apps/coverage_gap/services.py).
  - **Breaking Change Memory Reduction (`192.39 MiB` -> `168.57 MiB`):** [breaking_change/services.py](file:///d:/PROJECT/DevLog%20AI2/backend/apps/breaking_change/services.py) now caps fetched caller files at `MAX_CALLER_FILE_CHARS = 250_000`, keeping `20 x 1 MB` caller stress runs comfortably below `200 MiB` (`4.11s`).
  - **OSV & Diff Streaming Bounds + GitHub `422` Mapping:** [security_scan/deps.py](file:///d:/PROJECT/DevLog%20AI2/backend/apps/security_scan/deps.py) now chunks OSV queries (`MAX_OSV_BATCH_SIZE = 500`, `MAX_OSV_QUERY_PACKAGES = 1,000` returning `dependencyStatus: "partial"` beyond `1,000`) and streams bounded responses (`MAX_OSV_RESPONSE_BYTES = 4 MB`). [github_client.py](file:///d:/PROJECT/DevLog%20AI2/backend/apps/github_integration/github_client.py) streams `get_pr_diff()` up to `2 MB` and maps HTTP `422` (`GITHUB_UNPROCESSABLE`) in [view_helpers.py](file:///d:/PROJECT/DevLog%20AI2/backend/apps/core/view_helpers.py) instead of `500`.
- **`--cpus=0.1 --memory=512m` Gunicorn (`2x8`) Stress Verification (`2026-12-05`, mocked GitHub/OSV/AI):**
  - **Security Scan** (`300` files, `25,024` lines / `0.99 MiB`, `2,100`-pkg `package-lock.json`, minified bundle, binaries, `100 KB` line w/ embedded secrets, non-UTF8): `huge` `2.70s` / `128.01 MiB` (`partial=True`, `depStatus=partial`, `0` secret leaks, `0` SIGKILL); `slow` `15.70s` / `156.75 MiB` (emits `: keep-alive` + `result`); `429` `2.70s` / `156.75 MiB` (`depStatus=unavailable`); `timeout` `3.20s` / `156.75 MiB` (`depStatus=unavailable`).
  - **Coverage Gaps** (`500` Py/JS/TS functions, `5,000` repo tree paths, `10` x `40k`-line ~`1.3 MB` test files): **`1.80s`** / `151.14 MiB` (`partial=True`, `terminals=1`, `0` SIGKILL).
  - **Breaking Changes** (`150` files, `2.76 MiB` diff, `80k`-line OpenAPI YAML, Django migration, `package.json` `exports`, `20 x 1 MB` caller files): **`4.11s`** / `168.57 MiB` (`partial=True`, `terminals=1`, `0` SIGKILL).
- **Resilience, E2E & Hygiene Verification (`2026-12-05`, mocked/offline + unauthenticated live checks):**
  - Backend: `168/168` tests pass (`1.664s` local, `4.959s` inside Docker), `python -m ruff check backend` clean, Docker `manage.py check` `0` issues.
  - Frontend & Rules: `eslint .` clean, `27/27` unit tests pass, Vite build clean (`index-BpBXnb3L.js` `21.35 kB` / `7.06 kB` gz), `npm --prefix frontend audit --omit=dev` `0` vulns, Firebase Emulator rules `2/2`.
  - Mocked Playwright E2E (`http://localhost:5173`): [e2e-security-scan.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-security-scan.mjs) `7/7`, [e2e-coverage-gap.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-coverage-gap.mjs) `5/5`, [e2e-breaking-change.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-breaking-change.mjs) `5/5`, [e2e-dep-health.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-dep-health.mjs) `5/5`, [e2e-consent.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-consent.mjs) `5/5`, [e2e-failures.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-failures.mjs) `7/7`, [e2e-5ai-mock.mjs](file:///d:/PROJECT/DevLog%20AI2/scripts/e2e-5ai-mock.mjs) `5/5` (`pageErrors=0`).
  - Live unauthenticated checks (`92b87d8`): Render `/api/health` (`200`), `/api/health?deep=true` (`200`, `redis ok 126.9ms`, `firebase ok private_key_id: 2954cd55`), Vercel routes `200`, missing/malformed auth `401`, live signed-out routes `0` console/page errors. Live GitHub-authenticated runs: **Not tested (skipped by owner)**.
