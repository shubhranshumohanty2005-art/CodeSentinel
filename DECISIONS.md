# CodeSentinel Decisions Log

## Assumptions & Decisions

### Architecture Decisions

| Decision | Choice | Rationale |
|---|---|---|
| AI primary model (NVIDIA) | `meta/llama-3.1-70b-instruct` | Best available reasoning model on NVIDIA NIM for code tasks |
| AI fallback 1 (Gemini) | `gemini-1.5-flash` | Fast, reliable, good at planning/summarization |
| AI fallback 2 (Groq) | `llama-3.1-70b-versatile` | Ultra-fast inference as last resort |
| Accent color | Electric blue `#00D4FF` | High contrast on dark navy, matches tech/code aesthetic |
| Duplicate detection | Keyword/Jaccard similarity | Simple but effective for hackathon; documented where embedding search would go |
| GitHub token encryption | Fernet symmetric encryption | Industry standard; key from `FIELD_ENCRYPTION_KEY` env var |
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

### Hosting & Region Strategy (Updated 2026-12-04)

- The currently deployed backend (`codesentinel-backend-nk87.onrender.com`) runs on Render free tier in `oregon` (US-West). Measured live `/api/health` on 2026-12-04: pre-optimization cold start **31,146.4 ms**; post-optimization cold/first **1,077.1 ms**, warm `p50` **374.3 ms**, `p95` **873.4 ms** (`Server-Timing: total;dur=0.37–0.69` ms; remaining ~370 ms is Oregon RTT).
- **Target hosting & cutover status (as of 2026-12-04):** Backend cutover to **Google Cloud Run (`asia-south1`, Mumbai)** via `.github/workflows/deploy-cloud-run.yml` is configured with `--min-instances=1`, `--max-instances=10`, `--concurrency=16`, `--cpu-boost`, deep `/api/health?deep=true` verification, and automatic previous-revision rollback (cutover date pending user cloud account execution).
- **Upstash Redis plan sizing:** Upstash Free allows 10,000 commands/day (~200 active user analyses or ~1,500 `/api/repos` SWR requests/day with L1 LRU absorbing repeat checks). For public multi-user launch, **Upstash Pay-as-you-go** (`ap-south-1`, `\$0.20 / 100K commands`, supports 1,000+ concurrent connections) avoids hitting a hard 10K/day cap.
- **Vercel plan note:** Vercel **Hobby** is strictly for personal/non-commercial projects (100 GB bandwidth/month, 6,000 build minutes/month). For public commercial or multi-user SaaS launch, upgrade to **Vercel Pro** (`\$20/seat/month`, 1 TB fast data transfer, commercial license).
- `keep-alive.yml` skips 5-minute wakeup pings and switches to a daily/manual `/api/health` smoke check once `MIN_INSTANCES_ENABLED=true`.
- Live Vercel (`https://code-sentinel-seven.vercel.app`) verified on 2026-12-04: entry JS **18.67 kB** (**6.19 kB** gzip, Brotli served with `Cache-Control: public, max-age=31536000, immutable`), CORS `Access-Control-Expose-Headers: Server-Timing, X-Response-Time-Ms, X-Cache-Status`.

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
- **WARNING**: The `.env.example` file contains the user's actual API keys for convenience during the hackathon. In production, these should be replaced with placeholders.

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
