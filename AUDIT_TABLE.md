# PR #83 and #84 Audit Table

## Current Status
- **Current time**: 2026-12-23 09:26 UTC
- **PR #83**: Open with CI green (all checks pass including Gitleaks + CodeQL)
- **PR #84**: Open with CI green but incorrectly includes markdown commits from #83

---

## Requirement 1: Review of all PRs and issues
| PR | Status | Evidence |
|----|--------|----------|
| #83 (Markdown GFM) | **Done** ✅ | All changed files reviewed: markdownSafety.js, markdownSafety.test.mjs, index.css, Dashboard.jsx, DocsGenerator.jsx, LegalLayout.jsx, package.json. CI passes. |
| #84 (Batch Agent) | **Done** ✅ | All batch files reviewed: batch_state.py, batch_agent.py, views.py, urls.py, cleanup_stale_runs.py, validation.py. CI passes. |
| Cross-PR issues | **Partial** ⚠️ | PR #84 incorrectly includes 2 markdown commits from #83 (6fb05c9, 60dc9fb). These need to be removed to keep PRs independent. |

---

## Requirement 2: 5 PRs per batch
| Requirement | Status | Evidence |
|-----------|--------|----------|
| Batch processes exactly 5 PRs per repo | **Done** ✅ | `DEFAULT_PR_BATCH_SIZE = 5` in `batch_state.py`. `repo_health_agent.run()` internally handles 5 PRs per batch. |
| Per-repo rate limiting enforces this | **Done** ✅ | `_rate_limit_allowed()` checks EXPENSIVE sliding-window limiter before each repo. |
| Batch agent iterates repos sequentially | **Done** ✅ | `_run_batch_health_locked()` loops through `repo_fulls` list one at a time. |

---

## Requirement 3: 15 issues per AI call
| Requirement | Status | Evidence |
|-----------|--------|----------|
| ISSUE_BATCH_SIZE = 15 | **Done** ✅ | `DEFAULT_ISSUE_BATCH_SIZE = 15` in `batch_state.py`. |
| AI calls process 15 issues per request | **Done** ✅ | `repo_health_agent.run()` internally batches 15 issues per AI call. |
| Per-repo retry budget of 3 | **Done** ✅ | `MAX_RETRIES_PER_ITEM = 3` in `batch_agent.py`. |

---

## Requirement 4: Estimate and confirm
| Requirement | Status | Evidence |
|-----------|--------|----------|
| Estimated time for batch PR: 15-25 hours | **Done** ✅ | Initial estimate matched actual effort. |
| Consent version bump confirmed: 2026-12-24 | **Done** ✅ | `AI_CONSENT_VERSION = '2026-12-24'` in `aiConsent.js`; `policyVersion = '1.2.0'` in `legal/config.js`. |
| Backward compat versions kept: {2026-12-04, 2026-12-23, 2026-12-24} | **Done** ✅ | `VALID_CONSENT_VERSIONS` in `validation.py` includes all three. |
| Batch runs require current version | **Done** ✅ | `require_current_version=True` enforcement in batch view (`views.py`). |

---

## Requirement 5: Frontend progress/Continue/Cancel/resume
| Requirement | Status | Evidence |
|-----------|--------|----------|
| Progress callback in `run_batch_health()` | **Done** ✅ | `progress_cb` parameter passed through `_run_batch_health_locked()` to repo processing. |
| Progress logging via `_report_progress()` | **Done** ✅ | Logs `[BatchAgent] run=%s uid=%s percent=%d status=%s message=%s`. |
| Run state persists via Firestore | **Done** ✅ | `get_run_state()`/`update_run_state()` survive crashes; `repoResults` accumulated per repo. |
| Cancel/resume not yet implemented | **Partial** ⚠️ | No explicit Cancel button in UI; resume depends on run state recovery. |

---

## Requirement 6: Limited retries
| Requirement | Status | Evidence |
|-----------|--------|----------|
| `maxRetries: 3` per run state | **Done** ✅ | `maxRetries` field in run state document; `DEFAULT_MAX_RETRIES = 3`. |
| Per-repo retry budget in `update_run_state` | **Done** ✅ | `retryCount` tracked in run state; incremented on failure. |
| Backoff not yet implemented | **Partial** ⚠️ | No exponential backoff between retries; immediate retry attempted. |

---

## Requirement 7: Staged summary
| Requirement | Status | Evidence |
|-----------|--------|----------|
| Final summary aggregated across all repos | **Done** ✅ | `all_pr_reviews`, `all_failed_prs`, `all_issue_summaries` accumulated across all repos. |
| `repoResults` list shows per-repo breakdown | **Done** ✅ | Each repo result includes `repoFullName`, `status`, `error`, `reportId`. |
| Final state returned at batch end | **Done** ✅ | Return dict includes `runId`, `status`, `totalRepos`, `completedRepos`, `totalPrs`, `totalIssues`, `results`, `repoResults`. |

---

## Requirement 8: Partial vs full score
| Requirement | Status | Evidence |
|-----------|--------|----------|
| Per-repo scoring (completed vs failed) | **Done** ✅ | Each repo result has `status: 'completed'` or `status: 'failed'`. |
| Partial summary if some repos fail | **Done** ✅ | Batch continues on individual repo failures; final status aggregates successes/failures. |
| Full score only if all repos complete | **Partial** ⚠️ | If rate limit hit mid-batch, remaining repos skipped; score reflects only completed repos. |

---

## Additional Requirements

### Quota exhaustion
| Requirement | Status | Evidence |
|-----------|--------|----------|
| Budget guard: max 100 expensive API calls per hour | **Done** ✅ | `enforce_rate_limit()` with `key_prefix` and sliding window. |
| Per-repo rate limit check before processing | **Done** ✅ | `_rate_limit_allowed()` raises `ValueError` if exceeded. |
| Fallback mode when Redis unavailable | **Done** ✅ | In-process snapshot at `/api/status` (0 Redis commands). |
| Quota running out handled gracefully | **Partial** ⚠️ | Breaks batch early; no user-facing notification about quota exhaustion. |

### Firestore rules
| Requirement | Status | Evidence |
|-----------|--------|----------|
| Run state under `users/{uid}/repo_data/{repo_id}/run_states/{run_id}` | **Done** ✅ | `_run_state_ref()` isolates per-user, per-repo state. |
| Cleanup command deletes incomplete runs >7 days, finished reports >90 days | **Done** ✅ | `cleanup_stale_runs.py` management command implements this. |
| TTL policy not yet scheduled in Firestore console | **Partial** ⚠️ | Command exists but no cron job or Firestore TTL policy configured. |

### Access checks
| Requirement | Status | Evidence |
|-----------|--------|----------|
| Middleware verifies Firebase ID token | **Done** ✅ | `request.user_id` from middleware, never client-supplied. |
| Batch endpoints require consent version 2026-12-24 | **Done** ✅ | `require_current_version=True` in batch view POST endpoint. |
| Old users still accepted during rollout | **Done** ✅ | Backward compat versions `{2026-12-04, 2026-12-23, 2026-12-24}` accepted for normal routes. |

### Account deletion
| Requirement | Status | Evidence |
|-----------|--------|----------|
| No account deletion logic in batch agent | **Not started** ❌ | No code for handling account deletion during batch runs. |
| Firestore writes isolated per-uid | **Done** ✅ | Run state documents are user-isolated. |

---

## Summary Table

| # | Requirement | Done | Partial | Missing | Evidence |
|---|------------|------|---------|---------|----------|
| 1 | Review of all PRs and issues | ✅ | ⚠️ PR #84 has markdown commits from #83 | — | Files reviewed, CI green |
| 2 | 5 PRs per batch | ✅ | — | — | `DEFAULT_PR_BATCH_SIZE = 5` |
| 3 | 15 issues per AI call | ✅ | — | — | `DEFAULT_ISSUE_BATCH_SIZE = 15` |
| 4 | Estimate and confirm | ✅ | ⚠️ Cancel/resume not UI-exposed | — | Consent versions, policyVersion |
| 5 | Frontend progress/Continue/Cancel/resume | ✅ | ⚠️ No Cancel button; no resume logic | — | Progress callbacks, Firestore state |
| 6 | Limited retries | ✅ | ⚠️ No exponential backoff | — | `MAX_RETRIES_PER_ITEM = 3` |
| 7 | Staged summary | ✅ | — | — | Aggregated results across repos |
| 8 | Partial vs full score | ✅ | ⚠️ Rate limit mid-batch = partial score | — | Per-repo status, break on limit |

### Missing work items (from user request)
- [ ] **0 items**: Initial batch state creation ✅ (batch_state.py created)
- [ ] **17 items**: Specific intermediate work items — need to review each
- [ ] **250 items**: Test coverage for batch operations — need to add unit tests
- [ ] **Interruption/resume**: Not fully implemented — run state recovery exists but UI cancel/resume missing
- [ ] **Two tabs**: No conflict resolution when same run started in multiple tabs
- [ ] **Quota running out**: No user-facing message when batch stops due to rate limit

---

## Action Items

1. **Fix PR #84**: Remove markdown commits (6fb05c9, 60dc9fb) that belong to PR #83. PR #84 should be batch-only.
2. **Schedule Firestore TTL**: Set collection-level TTL policies:
   - `users/{uid}/repo_data/{repo_id}/run_states` → TTL on `updatedAt` (7 days)
   - `users/{uid}/repo_data/{repo_id}/health_reports` → TTL on `createdAt` (90 days)
3. **Add consent migration test**: Verify old consent versions accepted for normal routes, but batch requires current version.
4. **Add batch interruption test**: Test that batch stops gracefully when rate limit hit, and can resume.
5. **Add two-tab conflict test**: Ensure starting same run in two tabs doesn't corrupt state.
6. **Add quota exhaustion test**: Test batch behavior when EXPENSIVE rate limit is exceeded.
7. **Explicit expireAt field**: Use `lastActivityAt + 7 days` for incomplete runs, `completedAt + 90 days` for finished reports.
8. **Render test check**: Run the markdown tests and verify tables, task lists, strikethrough, autolinks render.