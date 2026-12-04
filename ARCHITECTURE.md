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
| Backend | Django 4.2 + DRF | REST API + SSE (`StreamingHttpResponse`) + `TimingMiddleware` (`Server-Timing`) |
| Server | Gunicorn (`gthread`, `preload_app`) | Production WSGI server (2 workers × 4 threads, keepalive 5s, timeout 120s) |
| Auth | Firebase Auth (GitHub OAuth) | Identity and authentication (L1+L2 cached ID token verification) |
| Database | Cloud Firestore | System-of-record data store + composite indexes (`infra/firestore.indexes.json`) |
| Live Data | Firebase Realtime Database | Ephemeral job progress and presence (alongside SSE streaming) |
| Cache | Redis 7 (shared `ConnectionPool`) | Repo list SWR + ETag 304 cache, auth/token caches, AI result caches, circuit breakers |
| AI (Primary) | NVIDIA NIM API | Code analysis and generation (10s timeout + circuit breaker) |
| AI (Fallback 1) | Google Gemini API | Planning and summarization (10s timeout + circuit breaker) |
| AI (Fallback 2) | Groq API | Fast last-resort fallback (10s timeout + circuit breaker) |
| Container | Docker + Docker Compose | Development and deployment |

## Data Model (Firestore)

```
users/{uid}
├── githubLogin: string
├── githubTokenEncrypted: string
├── createdAt: string
├── updatedAt: string
└── repos/{repoId}
    ├── fullName: string
    └── connectedAt: string

repos/{repoId}
├── pr_reviews/{prNumber}
│   ├── summary: string
│   ├── riskScore: number (0-100)
│   ├── comments: [{file, line, severity, comment}]
│   ├── aiProvider: string
│   └── createdAt: string
├── docs/{docId}
│   ├── mode: "readme" | "changelog"
│   ├── content: string (Markdown)
│   ├── aiProvider: string
│   └── createdAt: string
├── triage/{issueNumber}
│   ├── labels: string[]
│   ├── severity: "P0" | "P1" | "P2" | "P3"
│   ├── likelyOwner: string
│   ├── duplicateOf: number | null
│   ├── aiProvider: string
│   └── createdAt: string
├── tests/{testId}
│   ├── filePath: string
│   ├── generatedTest: string
│   ├── aiProvider: string
│   └── createdAt: string
└── health_reports/{reportId}
    ├── healthSummary: string
    ├── prReviews: object[]
    ├── issueSummaries: object[]
    ├── aiProvider: string
    └── createdAt: string
```

## Realtime Database (Ephemeral)

```
job_status/{repoId}/{jobId}
├── type: "pr_review" | "docs" | "triage" | "test_scaffold"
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
    → Saves report to Firestore: repos/{repoId}/pr_reviews/{prNumber}
    → Updates RTDB: job_status → "done", then clears
    → Returns report to frontend
  → Frontend shows risk gauge + inline comments
  → User clicks "Post to GitHub"
    → POST /api/pr-review/post-to-github/
    → Backend posts review via GitHub Reviews API
```

### Docs & Changelog Flow

```
User → DocsGenerator.jsx
  → POST /api/docs/generate/ {repo, mode, base_ref?, head_ref?}
    → Fetch repo tree / commits via GitHub API
    → Call ai_client.generate() with prompt template
    → Save to Firestore: repos/{repoId}/docs/{docId}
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
    → Save to Firestore: repos/{repoId}/triage/{issueNumber}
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
    → Save to Firestore: repos/{repoId}/tests/{testId}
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
  → Save to Firestore: repos/{repoId}/health_reports/{reportId}
  → Return comprehensive health report
```

## AI Fallback Chain

```
Request → ai_client.generate() (10s per-provider timeout, Redis+memory circuit breaker)
  ├── Try: NVIDIA NIM API (meta/llama-3.2-11b-vision-instruct)
  │   ├── Success → reset circuit, return {content, provider: "nvidia"}
  │   └── Fail (timeout/429/5xx) → trip circuit (60s) & fail fast
  ├── Try: Google Gemini API (gemini-2.0-flash)
  │   ├── Success → reset circuit, return {content, provider: "gemini"}
  │   └── Fail → trip circuit (60s) & fail fast
  ├── Try: Groq API (llama-3.3-70b-versatile)
  │   ├── Success → reset circuit, return {content, provider: "groq"}
  │   └── Fail → trip circuit (60s), raise RuntimeError
  └── All failed → RuntimeError("All AI providers failed")
```

Every AI-generated result stored in Firestore records which provider produced it
via the `aiProvider` field.

## Caching & Performance Architecture

- **Repo List (`GET /api/repos`)**:
  - Fetches GitHub `/user/repos?per_page=100&sort=updated` page 1 in parallel with Firestore `users/{uid}/repos` connected IDs (`ThreadPoolExecutor`), projecting only `{id, full_name, private, default_branch, updated_at, connected}`.
  - Remaining pages (pages 2+) are fetched in a background thread and merged into Redis.
  - Stored in Redis (`repos_swr:{uid}`) with a 5-minute fresh window and 30-minute stale-while-revalidate window, using `If-None-Match` / `ETag` conditional requests (304s refresh TTL without consuming rate limit) and a distributed Redis lock (`repos_lock:{uid}`) to prevent stampedes.
  - Warmed asynchronously right after login (`POST /api/auth/session/`) and prefetched on the frontend right after Firebase auth resolves.
  - Frontend uses one shared query store (`useQueryCache` + `useRepos`) with request deduplication and `localStorage` persistence (5m `staleTime`, 30m `gcTime`) across Dashboard, PR Review, Docs, Bug Triage, Test Generator, and Connect Repo.
- **Auth & Token Caching**:
  - Firebase ID tokens are verified once per request via `verify_firebase_token()` and cached by SHA-256 token hash in L1 process LRU + L2 Redis (`fb_tok:{hash}`, 60s TTL capped at token `exp`).
  - Sensitive mutating routes (`/api/auth/data/delete/`, `/api/auth/data/disconnect-github/`, `/api/pr-review/post-to-github/`, `/api/docs/commit/`, `/api/test-scaffolding/commit/`) enforce `verify_id_token(token, check_revoked=True)` bypassing cache.
  - Firebase Admin credentials load from `FIREBASE_ADMIN_SDK_JSON_PATH` (if present on disk) with fallback to `FIREBASE_ADMIN_SDK_JSON` (Cloud Run Secret Manager), logging the credential source without secrets.
  - Decrypted GitHub tokens are cached in L1 process LRU (`_gh_token_cache`) and encrypted payloads in L2 Redis (`gh_enc_tok:{uid}`, 5m TTL, `rediss://` TLS verified via `certifi`) with explicit invalidation on login/disconnect/delete.
- **AI Analysis Result Caching & Diff Filtering**:
  - Lockfiles, binaries, sourcemaps, and minified bundles are stripped and large files truncated before calling AI (`apps/ai/diff_utils.py`).
  - PR Review results are cached in Redis by `(repo, pr_number, head_sha)`; Docs by `(repo, mode, tree_sha|refs)`; Bug Triage by `(repo, issue_number, updated_at)`; Test Scaffolding by `(repo, file_path, file_sha, function_name)`.
  - AI endpoints support SSE streaming (`?stream=true` / `Accept: text/event-stream`) while preserving Firebase RTDB `job_status` updates.
