# CodeSentinel Production Capacity & Free-Tier Guardrails

**Verified Date:** `2026-12-06`  
**Operating Cost:** `$0/month` (100% free tiers, zero paid add-ons or billing accounts)  
**Public Status Page:** [https://stats.uptimerobot.com/hn7iVIOolF](https://stats.uptimerobot.com/hn7iVIOolF)

## 1. Free-Tier Limits Inventory (`2026-12-06`)

| Service | Plan | Verified Free-Tier Limits | Built-In Guardrails & Mitigations |
|---|---|---|---|
| **Render** | Free Web Service | `512 MB` RAM, `0.1` shared CPU, `1` instance, sleeps after `15m` idle, `750` instance-hours/month workspace cap | Single Singapore service (`2` Gunicorn workers × `8` threads), [UptimeRobot 5m keep-alive](https://stats.uptimerobot.com/hn7iVIOolF), `2.0s` diff parse budgets, streaming cap bounds |
| **Upstash Redis** | Free (`ap-south-1`) | `500,000` commands/month (~`16,666/day`), `250 MB` storage, `10 GB/mo` bandwidth | SWR repo JSON cache, L1 in-process caches (`60s`–`300s`), `15s` fail-open cooldown on quota/connection errors |
| **Firebase Spark (Firestore)** | Free | `50,000` reads/day, `20,000` writes/day, `20,000` deletes/day, `1 GiB` storage | L1 user/repo/token caches, batched deletes (`400` ops/batch), daily usage telemetry |
| **Firebase Spark (RTDB & Auth)** | Free | RTDB: `100` concurrent connections, `1 GB` storage, `10 GB/mo`; Auth: `50,000` MAU | SSE streaming skips RTDB `job_status` writes; `60s` token verification cache |
| **Vercel** | Hobby | `100 GB/mo` Fast Data Transfer, `100` deploys/day, `1` concurrent build (non-commercial personal use) | Route-level `React.lazy` splitting (`~21 kB` entry JS), React Query `staleTime` caching |
| **AI Providers (NVIDIA NIM → Gemini → Groq)** | Free Tiers | Global budget `400` calls/day (`AI_DAILY_GLOBAL_BUDGET=400`); NVIDIA NIM ~`40 RPM`; Gemini `2.5-flash` `10 RPM` / `250–500 RPD`; Groq `30 RPM` / `1,000 RPD` | Automatic fallback chain, `10s` per-provider timeout, `60s` circuit breakers, `AI_MAX_CONCURRENT=8`, DRF `10/hour` & `25/day` per-user throttles, `>=95%` protective token cap |
| **OSV.dev / npm / PyPI** | Public Free APIs | Unauthenticated public endpoints subject to fair-use rate limits | `24h` (`86400s`) Redis cache per `(ecosystem, package, version)`, bounded payloads (`4 MB`), fail-open degradation |
| **Sentry** | Developer Free | `5,000` errors/mo, `5M` spans/mo, `50` replays/mo (hard drop, no overage billing) | `SENTRY_TRACES_SAMPLE_RATE=0.05`, strict PII & token scrubbing before send |

## 2. Which Limit Breaks First

- **Primary Bottleneck:** **AI free-tier daily quota (`AI_DAILY_GLOBAL_BUDGET=400/day`, ~`10–40 RPM`)** breaks first at **~200–400 DAU** (assuming 1–2 AI calls per active user/day, or fewer if users trigger multi-step Repo Health Agent runs).
- **Secondary Bottlenecks:**
  1. **Render `0.1` CPU & RTDB `100` concurrent connections** under sustained concurrent bursts.
  2. **Upstash Redis `500,000` commands/month (~`16,666/day`)** at **~300–660 DAU** (~`20–25` Redis commands per cold session).
  3. **Firestore `50,000` reads/day & `20,000` writes/day** (headroom for **~6,250+ DAU** thanks to L1 caching).

## 3. Automated Usage Guardrails (`80%` Warning & `95%` Protective Mode)

`apps/core/usage.py` tracks anonymous UTC daily counters in Redis (`INCR`/`EXPIRE 48h`, fail-open with thread-safe in-memory fallback and `sha256[:12]` hashed actor keys only — zero raw UIDs, emails, or secrets) for `ai_calls`, `redis_commands`, `firestore_reads`, and `firestore_writes`, exposed via `GET /api/status` under `usage` (and mirrored on the [UptimeRobot Public Status Page](https://stats.uptimerobot.com/hn7iVIOolF) covering `CodeSentinel Backend Health`, `CodeSentinel Backend Health (Keyword)`, and `CodeSentinel Frontend (Vercel)`):

- **`< 80%` (Normal):** `warning: false`, `protective_mode: false`, `message: null`. Standard AI token limits (`4096` NVIDIA/Gemini, `2048` Groq) apply.
- **`>= 80%` (Warning):** `warning: true`, `protective_mode: false`. `/api/status` emits a friendly, non-alarming status message (`usage.message`) identifying `highest_metric` and `max_percent` so operators and users have early visibility before limits are reached.
- **`>= 95%` (Protective Mode):** `warning: true`, `protective_mode: true`.
  - `apps/ai/ai_client.py` automatically shortens `max_tokens` / `max_output_tokens` to `AI_PROTECTIVE_MAX_TOKENS` (default `1024`) across NVIDIA NIM, Gemini, and Groq so remaining free-tier quota stretches further without failing requests.
  - `/api/status` surfaces the active protective-mode message.
  - Any Redis error during usage recording or status reads fails open cleanly to in-memory counters so core API routes never return `500`.

## 4. Zero-Cost Operator Levers When Full

When sustained traffic approaches daily free-tier limits, operators can apply zero-cost environment controls immediately without code changes or paid upgrades:

1. **Tighten Per-User & Global AI Caps:** Lower `AI_RATE_LIMIT_DAILY` (e.g., `25/day` → `10/day`), `AI_RATE_LIMIT_HOURLY` (e.g., `10/hour` → `5/hour`), and `AI_DAILY_GLOBAL_BUDGET` (or shorten `AI_PROTECTIVE_MAX_TOKENS` to `512`).
2. **Invite-Only Allowlist Mode:** Gate AI generation behind an environment-configured UID allowlist so invited testers keep full access while public traffic stays read-only/deterministic.
3. **Optional Bring-Your-Own-Key (BYOK) Plan:** Allow power users to supply their own NVIDIA NIM, Gemini, or Groq API key per session (stored encrypted or in-session only) so their workloads bypass shared free-tier provider quotas.
4. **Emergency AI Pause:** Set `AI_KILL_SWITCH=true` to pause all AI generation gracefully (`HTTP 503` with `Retry-After`) while deterministic Security Scan, Dependency Health, Coverage Gap, Breaking Change, and GitHub repo browsing remain operational.
