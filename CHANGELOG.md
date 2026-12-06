# Changelog

All notable changes to **CodeSentinel** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

<!-- Integrator checklist before tagging v1.4.2: bump APP_VERSION in backend/codesentinel/settings.py and "version" in frontend/package.json to 1.4.2, and fill in A–D commit details below. -->

---

## [1.4.2] - 2026-12-06

### Added
- GitHub community health and security governance files (`LICENSE`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, `.github/ISSUE_TEMPLATE/*`, `.github/PULL_REQUEST_TEMPLATE.md`, `.github/dependabot.yml`, `CHANGELOG.md`, `.github/workflows/release.yml`).
- Full local & pre-release verification runner (`scripts/verify-all.sh`) executing backend/frontend lint, unit tests, production build, Firebase Emulator rules tests, npm/pip dependency audits, Docker Compose rebuild/tests, and all 7 mocked Playwright E2E suites.
- <!-- [Workstream A–D] Add feature, endpoint, or test additions here -->

### Changed
- <!-- [Workstream A–D] Add behavior, CI, config, or documentation changes here -->

### Fixed
- <!-- [Workstream A–D] Add bug fixes or resilience hardening here -->

### Security
- <!-- [Workstream A–D] Add security header, auth, or dependency-hardening notes here -->

### Dependencies
- Merged safe Dependabot updates on `main`: `/frontend` `npm-minor-and-patch` group (`three` `0.159.0` → `0.187.0`, `autoprefixer` `10.5.4` → `10.7.1`, `postcss` `8.5.25` → `8.5.34`) and GitHub Actions (`actions/checkout` `5` → `7`, `actions/setup-node` `4` → `7`, `actions/setup-java` `4` → `6`, `google-github-actions/auth` `2` → `3`, `google-github-actions/setup-gcloud` `2` → `3`); closed major/breaking PRs and configured `.github/dependabot.yml` to ignore semver-major updates for `/frontend`, `/infra`, `/backend`, and Docker base images.
- Resolved all 26 dev-scope Dependabot alerts (`npm audit` = `0` in `/frontend` and `/infra`, `npm audit --omit=dev` = `0`): upgraded `/frontend` `vite` (`^5.0.0` → `^6.4.4`, `vite@6.4.6` + `esbuild@0.25.12`) and added npm `overrides` in `/infra` for `undici` (`^6.29.1`) and `@grpc/grpc-js` (`^1.13.6`) with `2/2` Firebase Emulator rules tests passing; closed conflicting pip PR #19 (`firebase-admin==6.9.0` / `google-genai==1.75.0` vs pinned `httpx==0.29.0` / `tenacity==9.2.1`).

---

## [1.4.1] - 2026-12-05

### Added
- `GET /api/jobs/<repo_id>/<job_id>/` uid-scoped job status polling endpoint with Redis + in-memory fallback (`900s` TTL) written before SSE terminal emissions.
- Resumable SSE recovery in `frontend/src/utils/sseStream.js` (CRLF normalization, EOF buffer flushing, `2s -> 4s` job polling backoff up to `60s`, fresh Firebase token refresh on `"Try again"`) and partial-scan banners across all 4 analyzer pages.
- GitHub `422` oversized-diff handling (`GITHUB_UNPROCESSABLE`) in `github_client.py` and `view_helpers.py`.

### Changed
- **Dependency Health npm OOM Fix (`72ece56`):** Switched npm registry lookups to slim `/latest` metadata (`~2–5 KB` vs multi-megabyte full packuments), lowered worker pool concurrency from `8` to `3`, reduced global budget to `15s`, and capped streaming registry bodies at `4 MB` — cutting peak container RAM on a 34-package real-world repo under `--cpus=0.1 --memory=512m` from `>512 MB` (`SIGKILL` OOM) down to `114.06 MiB` (`16.00s`).
- **Coverage Gaps `0.1 CPU` Optimization (`08a6626`):** Replaced nested per-function regex searches across repo test files with single-pass O(N) identifier set indexing (`_IDENTIFIER_RE`) and capped test files at `500,000` chars (`MAX_TEST_FILE_CHARS`), cutting `--cpus=0.1 --memory=512m` stress time on 500 PR functions + `1.3 MB` test files from `109.79s` down to `1.80s` (`151.14 MiB` peak).
- **Breaking Changes & Security Scan Payload Bounds (`08a6626`):** Capped `get_pr_diff()` streaming at `2 MB`, Breaking Change caller files at `250,000` chars (`192.39 MiB` → `168.57 MiB` in `4.11s`), and OSV batch queries at `500`/batch (`1,000` packages max, `4 MB` streaming response cap, `128.01–156.75 MiB` in `2.70–15.70s`).

### Fixed
- Hardened `streaming.py` (`make_json_safe`, `10s` `: keep-alive` comments, guaranteed terminal `result`/`error` event) and added `SSEAwareConditionalGetMiddleware` (`168/168` backend tests, `27/27` frontend unit tests, and Playwright mocked E2E suites passing).

---

## [1.4.0] - 2026-12-05

### Added
- **Dependency Health Report (`/dependency-health`, `apps/dep_health`):** Repo-wide manifest audit (`30` manifests / `150` packages) checking OSV.dev CVEs, npm/PyPI versions, deprecation, staleness, and license risks with `24h` Redis pipeline caching, `DEP_HEALTH_DAILY_LIMIT=10`, and AI upgrade priorities.
- **Test Coverage Gap Finder (`/coverage-gaps`, `apps/coverage_gap`):** Deterministic PR diff symbol extractor (`2.0s` budget, `50` files / `100` functions, max `10` repo test files) marking `Covered` / `Possibly covered` / `Uncovered` functions with direct `/test-scaffold` pre-filled deep links and `COVERAGE_GAP_DAILY_LIMIT=20`.
- **Breaking Change Detector (`/breaking-changes`, `apps/breaking_change`):** Pure-Python detector for removed exports, signature changes, route/serializer/migration breaks, and OpenAPI/package contract diffs with caller cross-checks, redacted snippets, semver bump guidance, and `BREAKING_CHANGE_DAILY_LIMIT=20`.
- Shared analyzer pipeline in `apps/core/scan_utils.py`, per-feature legal disclosures, `155/155` backend tests, `21/21` frontend unit tests, and Playwright mocked E2E suites.

---

## [1.3.0] - 2026-12-05

### Added
- **Security Scanner (`/security-scan`, `apps/security_scan`):** Deterministic PR added-line scanner detecting `9` secret types (masked immediately in memory to first 4 + last 2 characters), `11` risky code patterns, and **OSV.dev** dependency CVEs (`24h` Redis cache, fail-open).
- Redacted AI security risk summary (`include_ai` + `require_ai_consent()`), opt-in GitHub PR comment posting (`POST /api/security-scan/post-to-github/`, toggle default OFF), `SECURITY_SCAN_DAILY_LIMIT=20`, `85/85` backend tests, and Playwright mocked E2E verification.

---

## [1.2.0] - 2026-12-04

### Added
- Two-user isolation tests (`c25e5d9`), Firebase Emulator Firestore & RTDB security rules test suite (`2/2`) + CI job (`df051c1`), `/status` public health/AI quota view, offline cached repository indicator (`3e434f5`), and ESLint/Ruff CI gates (`4bbd0be`).
- Explicit AI consent persistence, withdrawal, and backend `require_ai_consent()` enforcement (`4040cee`, `78d8859`).

### Changed
- Migrated Render backend to Singapore (`CodeSentinel-1`) with `GUNICORN_WORKERS=2`, `GUNICORN_THREADS=8` selected from `--cpus=0.1 --memory=512m` benchmarks (`127.0 MiB` peak at 200 concurrent users, `12.31s` cold boot).
- Added `SSEAwareGZipMiddleware`, `ETag`/`304 Not Modified`, shallow `/api/health` fast-path (`242b0b6`), and Lighthouse optimizations reaching Desktop `99–100` / Mobile `93–95` Perf and `100` Accessibility/Best Practices (`409b050`).

### Security
- Enforced `verify_id_token(..., check_revoked=True)` on sensitive mutations, strict `uid` scoping across Firestore/RTDB/Redis, Redis rate limiting (`10/hr`, `25/day`, `120/min` IP burst, `AI_DAILY_GLOBAL_BUDGET=400`), CSP/HSTS/XFO/Referrer-Policy headers (`763b803`), `rediss://` TLS enforcement, and service account key rotation (`8a20a18`).

---

## [1.1.0] - 2026-12-04

### Added
- Stale-while-revalidate `GET /api/repos` Redis cache with `ETag` (`304`) conditional requests and distributed stampede lock (`09647be`).
- `Server-Timing` telemetry middleware, L1/L2 Firebase & encrypted GitHub token caches (`95f0afa`), AI circuit breakers (`60s`), diff filtering, SSE streaming skipping RTDB writes (`1b02c10`), and TanStack React Query persistence (`7c96f78`).

### Changed
- Split React routes lazily and deferred WebGL landing shaders (`ead4c36`), and hardened multi-stage non-root Dockerfiles (`c6abf6f`).

---

## [1.0.0] - 2026-10-02

### Added
- Initial deployed release of **CodeSentinel** across React/Vite (Vercel), Django/DRF + Gunicorn (Render), Redis, and Firebase (Auth/Firestore/RTDB).
- Core 5 AI features powered by the triple-AI fallback chain (`NVIDIA NIM -> Google Gemini -> Groq`): **PR Reviewer**, **Docs & Changelog**, **Bug Triage**, **Test Generator**, and **Repo Health Agent**.
- Legal & compliance pages, GitHub OAuth flow, dark glassmorphism UI, and health/keep-alive automation.

[Unreleased]: https://github.com/shubhranshumohanty2005-art/CodeSentinel/compare/v1.4.2...HEAD
[1.4.2]: https://github.com/shubhranshumohanty2005-art/CodeSentinel/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/shubhranshumohanty2005-art/CodeSentinel/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/shubhranshumohanty2005-art/CodeSentinel/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/shubhranshumohanty2005-art/CodeSentinel/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/shubhranshumohanty2005-art/CodeSentinel/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/shubhranshumohanty2005-art/CodeSentinel/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/shubhranshumohanty2005-art/CodeSentinel/releases/tag/v1.0.0
