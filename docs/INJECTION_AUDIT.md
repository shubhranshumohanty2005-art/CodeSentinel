# Backend Injection Protection Audit

Scope: all non-test Python modules under `backend/` audited for SQL injection, NoSQL/Firestore/RTDB path injection, Redis key/glob injection, command/code execution, filesystem path traversal, and outbound SSRF.

In addition to per-site hardening below, `apps.core.injection_guard.RequestInspectionMiddleware` provides centralized request inspection for query parameters, recursive JSON keys (bounded depth and key count), identifier string fields, and security/tracing headers while exempting free-form code/text body fields (`code`, `diff`, `content`, `body`, `patch`, `description`, `message`, `prompt`, `source`, `summary`, `test_code`) to avoid false positives.

## Summary

- Raw SQL calls (`.raw(`, `.extra(`, `cursor.execute`, `connection.cursor`): **0 found**.
- OS command/shell/dynamic code calls (`subprocess`, `os.system`, `os.popen`, `shell=True`, Python `eval`/`exec`): **0 found**.
- Unsafe deserialization (`pickle.load`, `yaml.load`): **0 found**.
- User-reachable filesystem `open()` / `Path()` joins: **0 found**.
- Hardening applied to Firestore/RTDB document path builders, Redis cache/lock/scan keys, and Upstash REST outbound URL validation.

## Findings

| Location (`file:line`) | Category | User Input Reachable | Status | Notes |
| --- | --- | --- | --- | --- |
| `backend/apps/agents/batch_state.py:341` | Redis Lua `eval` | No (script constant) | SAFE | Constant check-and-delete Lua script; `lock_key` and `holder_id` passed as parameterized `KEYS[1]` / `ARGV[1]`. |
| `backend/apps/security_scan/rules.py:257,268,364` | Static-scanner rule text | No | SAFE | Rule descriptions mentioning `eval()`, `exec()`, `shell=True`, `pickle.load`, `yaml.load`; no executable calls. |
| `backend/apps/coverage_gap/analyzer.py:68` | Regex pattern literal | No | SAFE | Regex matching DB/HTTP calls in scanned diffs; no executable calls. |
| `backend/apps/core/firebase_auth.py:74` | Filesystem `open()` | No | SAFE | Opens server-configured `FIREBASE_ADMIN_SDK_JSON_PATH` environment variable only. |
| `backend/codesentinel/settings.py:17` | Filesystem `Path()` | No | SAFE | Constant `BASE_DIR = Path(__file__).resolve().parent.parent`. |
| `backend/apps/core/firestore_client.py:298` | Firestore doc ID | Yes (via `data['timestamp']`, `uid`) | HARDENED | Added `validate_firestore_doc_id()` (allowing ISO timestamp colons on consent records) rejecting `/`, `..`, `.`, `\`, and control chars. |
| `backend/apps/core/firestore_client.py:323-324` | Firestore doc ID | Yes (`uid`, `repo_id`) | HARDENED | `_repo_doc_ref()` validates `uid` and `repo_id` via `validate_firestore_doc_id()` before `.document(...)`. |
| `backend/apps/core/firestore_client.py:142,162,203,220,232,274,309-311,403,445` | Firestore doc ID | Indirect (`request.user_id`, validated `repo_id`) | SAFE | Scoped to Firebase-verified `uid` and validated `repo_id`; subcollection names are hardcoded internal constants (`pr_reviews`, `security_scans`, `dep_health`, `coverage_gaps`, `breaking_changes`, `docs`, `triage`, `tests`, `health_reports`). |
| `backend/apps/core/firestore_client.py:577,614,622,724-726` | Redis key | Indirect (`uid`) | HARDENED | Wrapped `uid` with `sanitize_cache_segment()` for `gh_enc_tok`, `repos_swr`, and `repos_lock` keys (preserving normal UID keys). |
| `backend/apps/core/firestore_client.py:744` | Redis glob scan pattern | Indirect (`uid`) | HARDENED | Validates `uid` with `validate_safe_uid()` before building `ai_cache:*:{uid}:*` and `job_rec:{uid}:*`, blocking `*`/`?`/`[` glob injection. |
| `backend/apps/core/firestore_client.py:660-664` | Firebase RTDB path | Yes (`uid`, `repo_id`, `job_id`) | HARDENED | `_job_status_path()` validates every segment via `validate_rtdb_segment()`, rejecting `/`, `..`, `.`, `#`, `$`, `[`, `]`, `\`, and control chars. |
| `backend/apps/agents/batch_state.py:83,110,117-118` | Firestore doc ID | Yes (`uid`, `repo_id`, `run_id`) | HARDENED | Validates `uid`, `repo_id`, and `run_id` via `db.validate_firestore_doc_id()` before `.document(...)`. |
| `backend/apps/agents/batch_state.py:278,330` | Redis lock key | Yes (`repo_id`, `run_id`, `lock_scope`) | HARDENED | `repo_id` uses `make_safe_repo_key_segment()`; `lock_scope or run_id` now uses `sanitize_cache_segment()`. |
| `backend/apps/ai/provider_quota.py:134` | Firestore doc ID | No | SAFE | Uses UTC date formatted via `strftime('%Y-%m-%d')`. |
| `backend/apps/core/management/commands/cleanup_stale_runs.py:80-90` | Firestore doc ID | No (CLI maintenance) | SAFE | Iterates existing document IDs returned by Firestore `.stream()`. |
| `backend/apps/core/scan_utils.py:252` | Redis cache key | Yes (`uid`, `repo_id`, `job_id`) | HARDENED | Sanitizes all three segments via `sanitize_cache_segment()` while keeping safe IDs unchanged. |
| `backend/apps/bug_triage/services.py:109` | Redis cache key | Yes (`uid`, `owner`, `repo`, `issue_number`, `updated_at`) | HARDENED | Sanitizes `uid`, `owner`, `repo`, and `updated_at` with `sanitize_cache_segment()`; casts `issue_number` to `int`. |
| `backend/apps/docs_generator/services.py:115,160` | Redis cache key | Yes (`uid`, `owner`, `repo`, `tree_sha`, `base_ref`, `head_ref`) | HARDENED | Sanitizes all segments via `sanitize_cache_segment()` (`allow_slash=True` for git refs). |
| `backend/apps/pr_review/services.py:95` | Redis cache key | Yes (`uid`, `owner`, `repo`, `pr_number`, `head_sha`) | HARDENED | Sanitizes `uid`, `owner`, `repo`, and `head_sha` via `sanitize_cache_segment()`; casts `pr_number` to `int`. |
| `backend/apps/test_scaffolding/services.py:141` | Redis cache key | Yes (`uid`, `owner`, `repo`, `file_path`, `file_sha`, `function_name`) | HARDENED | Sanitizes all segments via `sanitize_cache_segment()` (`allow_slash=True` for `file_path`, preserving empty `function_name`). |
| `backend/apps/breaking_change/services.py:167` | Redis cache key | Yes | SAFE | Already uses `sanitize_cache_segment()` / validated `owner`, `repo`, `head_sha`. |
| `backend/apps/coverage_gap/services.py:170` | Redis cache key | Yes | SAFE | Already uses `sanitize_cache_segment()` / validated `owner`, `repo`, `head_sha`. |
| `backend/apps/dep_health/services.py:283` | Redis cache key | Yes | SAFE | Already uses `sanitize_cache_segment()` / validated `owner`, `repo`, `cache_branch`, `head_sha`. |
| `backend/apps/security_scan/services.py:108,258` | Redis cache key | Yes | SAFE | Already uses `sanitize_cache_segment()` / validated segments. |
| `backend/apps/security_scan/deps.py:936` | Redis cache key | Yes | SAFE | Already uses `sanitize_cache_segment()` on ecosystem, package name, and version. |
| `backend/apps/dep_health/analyzer.py:203` | Redis cache key | Yes | SAFE | Already uses `sanitize_cache_segment()` on ecosystem, package name, and version. |
| `backend/apps/agents/repo_health_agent.py:141` | Redis cache key | Yes | SAFE | Uses sanitized repo key, `int(pr_number)`, and validated `head_sha`. |
| `backend/apps/github_integration/services.py:36,41` | Redis cache key | Indirect (`uid`) | SAFE | Uses `safe_uid` sanitized key segments. |
| `backend/apps/github_integration/github_client.py:209` | Redis cache key | Yes | SAFE | SHA-256 digests full key tuple (`gh_cache:<sha256>`). |
| `backend/apps/core/rate_limit.py:363,807,1071,1093,1231` | Redis key | Yes | SAFE | SHA-256 hashes user/actor components via `_hash_component()`. |
| `backend/apps/core/throttling.py:426` | Redis/cache key | Indirect (`scope`, `ident`, `bucket`) | SAFE | Scoped by fixed DRF scope, numeric bucket, and client IP/hashed user identifier. |
| `backend/apps/ai/ai_client.py:549,582,610` | Outbound HTTP (SSRF) | No (fixed URLs) | SAFE | Validated via `validate_outbound_url(..., allowed_hosts=ALLOWED_AI_HOSTS)` with `allow_redirects=False` and `ensure_no_redirect_response()`. |
| `backend/apps/github_integration/github_client.py:224,251,284` | Outbound HTTP (SSRF) | Path/query params validated | SAFE | Validated via `validate_outbound_url(..., allowed_hosts=ALLOWED_GITHUB_HOSTS)`, `allow_redirects=False`, `ensure_no_redirect_response()`, and bounded JSON reads. |
| `backend/apps/dep_health/analyzer.py:338,347,354` | Outbound HTTP (SSRF) | Package names encoded | SAFE | Validated via `validate_outbound_url(..., allowed_hosts=ALLOWED_REGISTRY_HOSTS)` with `allow_redirects=False` and byte ceiling. |
| `backend/apps/security_scan/deps.py:920,922,1114,1123,1125` | Outbound HTTP (SSRF) | Vuln IDs validated | SAFE | Validated via `validate_vuln_id()` and `validate_outbound_url(..., allowed_hosts=ALLOWED_OSV_HOSTS)` with `allow_redirects=False`. |
| `backend/apps/core/rate_limit.py:516-548,633` | Outbound HTTP (SSRF) | Env var `UPSTASH_REDIS_REST_URL` | HARDENED | `_validate_upstash_url()` now also rejects control/whitespace chars, non-443 ports, `localhost`/`.local`/`.internal`, raw IP literals, and private/loopback/link-local/metadata IPs via `_is_forbidden_ip()`. |
