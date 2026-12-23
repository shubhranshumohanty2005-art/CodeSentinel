// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import axios from 'axios';
import { auth, getIdToken } from '../firebase';
import { clearPersistedQueryCache } from '../queryClient';
import { isFirebaseAuth401, retryWithFreshToken } from '../utils/authRetry';
import { AI_CONSENT_VERSION, readAiConsent } from '../utils/aiConsent';
import { withColdStartRetry } from '../utils/coldStart';
import { executeStreamPost } from '../utils/sseStream';

// Direct backend URL in production (no serverless proxy hop)
const DEFAULT_PROD_API = 'https://codesentinel-1-w52d.onrender.com/api';
export const API_BASE = import.meta.env.DEV
  ? (import.meta.env.VITE_API_BASE_URL || import.meta.env.VITE_API_URL || 'http://localhost:8000/api')
  : (import.meta.env.VITE_API_BASE_URL || import.meta.env.VITE_API_URL || DEFAULT_PROD_API);

const apiClient = axios.create({
  baseURL: API_BASE,
  timeout: 300000,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Short-lived HMAC-signed client integrity token (kept in memory only, never localStorage)
let currentIntegrityToken = null;
let pendingIntegrityPromise = null;

function setIntegrityToken(token) {
  if (typeof token === 'string' && token.trim()) {
    currentIntegrityToken = token.trim();
  }
}

export function clearIntegrityToken() {
  currentIntegrityToken = null;
  pendingIntegrityPromise = null;
}

function captureIntegrityHeader(headers) {
  if (!headers) return;
  const val = typeof headers.get === 'function' ? headers.get('x-integrity-token') : headers['x-integrity-token'];
  if (val) setIntegrityToken(val);
}

function isIntegrity403(status, code) {
  return status === 403 && (code === 'INTEGRITY_TOKEN_REQUIRED' || code === 'INTEGRITY_TOKEN_INVALID');
}

export async function fetchIntegrityToken(force = false) {
  if (!force && currentIntegrityToken) {
    return currentIntegrityToken;
  }
  if (pendingIntegrityPromise) {
    return pendingIntegrityPromise;
  }
  pendingIntegrityPromise = (async () => {
    try {
      const fbToken = await getIdToken().catch(() => null);
      if (!fbToken) return null;
      const res = await apiClient.get('/auth/integrity-token/', {
        _skipIntegrityRetry: true,
        headers: { Authorization: `Bearer ${fbToken}` },
      });
      const tok = res.data?.integrityToken || res.headers?.['x-integrity-token'];
      if (tok) setIntegrityToken(tok);
      return currentIntegrityToken;
    } catch {
      return null;
    } finally {
      pendingIntegrityPromise = null;
    }
  })();
  return pendingIntegrityPromise;
}

// Attach Firebase ID token and client integrity token to every request
apiClient.interceptors.request.use(async (config) => {
  try {
    const token = await getIdToken();
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
  } catch (e) {
    console.warn('Failed to get auth token:', e);
  }
  if (currentIntegrityToken && !config.headers['X-Integrity-Token']) {
    config.headers['X-Integrity-Token'] = currentIntegrityToken;
  }
  return config;
});

// Response error handling with automatic single 401 Firebase ID token refresh + retry
apiClient.interceptors.response.use(
  (response) => {
    captureIntegrityHeader(response.headers);
    if (response.data?.integrityToken) {
      setIntegrityToken(response.data.integrityToken);
    }
    return response;
  },
  async (error) => {
    const retriedResponse = await retryWithFreshToken(error, {
      getIdToken,
      replayRequest: (cfg) => apiClient(cfg),
      onAuthFailed: () => {
        clearIntegrityToken();
        clearPersistedQueryCache();
      },
    });
    if (retriedResponse) {
      return retriedResponse;
    }

    const data = error.response?.data || {};
    const status = error.response?.status;
    captureIntegrityHeader(error.response?.headers);

    if (
      error.config &&
      !error.config._skipIntegrityRetry &&
      !error.config._integrityRetried &&
      isIntegrity403(status, data.code)
    ) {
      const freshIntegrity = await fetchIntegrityToken(true);
      if (freshIntegrity) {
        const retryCfg = {
          ...error.config,
          _integrityRetried: true,
          headers: { ...(error.config.headers || {}), 'X-Integrity-Token': freshIntegrity },
        };
        return apiClient(retryCfg);
      }
    }

    const retryAfterHeader = error.response?.headers?.['retry-after'];
    const retryAfter = data.retry_after || (retryAfterHeader ? parseInt(retryAfterHeader, 10) : undefined);
    const requestIdHeader =
      typeof error.response?.headers?.get === 'function'
        ? error.response.headers.get('x-request-id')
        : error.response?.headers?.['x-request-id'];
    const requestId = requestIdHeader || data.request_id || undefined;
    const message =
      (typeof data.error === 'string' && data.error) ||
      data.message ||
      error.message ||
      'An unexpected error occurred';

    // Automatic retry for 503 Service Unavailable honoring Retry-After (max 3 attempts).
    if (
      status === 503 &&
      retryAfter &&
      error.config &&
      !error.config._skipIntegrityRetry &&
      (error.config._rlRetryCount || 0) < 3
    ) {
      const delayMs = Math.min(Math.max(Number(retryAfter), 1) * 1000, 30000);
      error.config._rlRetryCount = (error.config._rlRetryCount || 0) + 1;
      await new Promise((resolve) => setTimeout(resolve, delayMs));
      return apiClient(error.config);
    }

    const authExpired = isFirebaseAuth401(status, data.code);
    if (authExpired || data.code === 'GITHUB_TOKEN_EXPIRED' || data.code === 'GITHUB_TOKEN_MISSING') {
      clearIntegrityToken();
      clearPersistedQueryCache();
    }

    console.error('API Error:', message);
    return Promise.reject({
      message,
      status,
      code: data.code,
      authExpired,
      reconnect: Boolean(data.reconnect),
      approvalUrl: data.approval_url,
      retryAfter,
      requestId,
    });
  }
);

// ── Auth ──────────────────────────────────────────────
export function createSession(firebaseToken, githubToken, githubLogin, oauthScope) {
  return apiClient.post('/auth/session/', {
    firebase_token: firebaseToken,
    github_token: githubToken,
    github_login: githubLogin,
    oauth_scope: oauthScope,
  });
}

export function getCurrentUser() {
  return apiClient.get('/auth/me/');
}

export function getServiceStatus() {
  return withColdStartRetry(() => apiClient.get('/status/'));
}

export function getDeepHealth() {
  return withColdStartRetry(() => apiClient.get('/health/?deep=true'));
}

// ── GitHub ────────────────────────────────────────────
export function listRepos() {
  return withColdStartRetry(() => apiClient.get('/repos'));
}

export function connectRepo(repoId, fullName) {
  return apiClient.post('/github/repos/connect/', { repo_id: repoId, full_name: fullName });
}

export function disconnectRepo(repoId) {
  return apiClient.post('/github/repos/disconnect/', { repo_id: repoId });
}

// ── SSE Streaming Helper ──────────────────────────────
function streamPost(path, body, opts = {}) {
  return executeStreamPost({
    apiBase: API_BASE,
    path,
    body,
    opts,
    getIdToken,
    getIntegrityToken: () => fetchIntegrityToken(false),
    refreshIntegrityToken: () => fetchIntegrityToken(true),
    onIntegrityToken: setIntegrityToken,
    isFirebaseAuth401,
    onAuthExpired: () => {
      clearIntegrityToken();
      clearPersistedQueryCache();
    },
  });
}

function withAiConsent(body, opts) {
  const consentRecord = opts?.consent || readAiConsent(auth.currentUser?.uid);
  const requireCurrentVersion = opts?.requireCurrentVersion ?? false;
  let version = consentRecord?.version || AI_CONSENT_VERSION;

  // If require_current_version is set and the consent version is stale, clear it
  if (requireCurrentVersion && version !== AI_CONSENT_VERSION) {
    // Consent version is old - will be handled by UI re-consent banner
    // but we still include the version so the UI can show the banner
  }

  return {
    ...body,
    ai_consent: Boolean(consentRecord?.consented),
    ai_consent_version: version,
    ai_consent_at: consentRecord?.timestamp || '',
  };
}

// ── PR Review ─────────────────────────────────────────
export function analyzePR(repo, prNumber, opts) {
  const payload = withAiConsent({ repo, pr_number: prNumber }, opts);
  if (opts?.onProgress) {
    return streamPost('/pr-review/analyze/', payload, opts);
  }
  return apiClient.post('/pr-review/analyze/', payload);
}

export function postPRToGithub(repo, prNumber) {
  return apiClient.post('/pr-review/post-to-github/', { repo, pr_number: prNumber });
}

export function getPRReport(repoId, prNumber) {
  return apiClient.get(`/pr-review/report/${repoId}/${prNumber}/`);
}

// ── Security Scanner ──────────────────────────────────
export function scanPRSecurity(repo, prNumber, opts) {
  const payload = withAiConsent(
    {
      repo,
      pr_number: prNumber,
      include_ai: opts?.includeAi ?? true,
    },
    opts
  );
  if (opts?.onProgress) {
    return streamPost('/security-scan/', payload, opts);
  }
  return apiClient.post('/security-scan/', payload);
}

export function postSecurityScanToGithub(repo, prNumber) {
  return apiClient.post('/security-scan/post-to-github/', { repo, pr_number: prNumber });
}

export function getSecurityScanReport(repoId, prNumber) {
  return apiClient.get(`/security-scan/report/${repoId}/${prNumber}/`);
}

// ── Docs Generator ────────────────────────────────────
export function generateDocs(repo, mode, baseRef, headRef, opts) {
  const payload = withAiConsent({ repo, mode, base_ref: baseRef, head_ref: headRef }, opts);
  if (opts?.onProgress) {
    return streamPost('/docs/generate/', payload, opts);
  }
  return apiClient.post('/docs/generate/', payload);
}

export function commitDocs(repo, filePath, content, message) {
  return apiClient.post('/docs/commit/', { repo, file_path: filePath, content, message });
}

// ── Bug Triage ────────────────────────────────────────
export function analyzeIssue(repo, issueNumber, opts) {
  const payload = withAiConsent({ repo, issue_number: issueNumber }, opts);
  if (opts?.onProgress) {
    return streamPost('/bug-triage/analyze/', payload, opts);
  }
  return apiClient.post('/bug-triage/analyze/', payload);
}

export function applyLabels(repo, issueNumber, labels) {
  return apiClient.post('/bug-triage/apply-labels/', { repo, issue_number: issueNumber, labels });
}

// ── Test Scaffolding ──────────────────────────────────
export function generateTests(repo, filePath, functionName, opts) {
  const payload = withAiConsent({
    repo, file_path: filePath, function_name: functionName,
  }, opts);
  if (opts?.onProgress) {
    return streamPost('/test-scaffolding/generate/', payload, opts);
  }
  return apiClient.post('/test-scaffolding/generate/', payload);
}

export function commitTest(repo, testPath, content, message) {
  return apiClient.post('/test-scaffolding/commit/', {
    repo, test_path: testPath, content, message,
  });
}

// ── Agents ────────────────────────────────────────────
export function runHealthAgent(repo, opts) {
  const body = opts?.summaryOnly ? { repo, summary_only: true } : { repo };
  const payload = withAiConsent(body, opts);
  if (opts?.onProgress) {
    return streamPost('/agents/repo-health/run/', payload, opts);
  }
  return apiClient.post('/agents/repo-health/run/', payload);
}

export function getHealthReport(repoId) {
  return apiClient.get(`/agents/repo-health/report/${repoId}/`);
}

// ── Dependency Health ─────────────────────────────────
export function runDepHealth(repo, branch, opts) {
  const normalizedBranch = typeof branch === 'string' ? branch.trim() : branch;
  const payload = withAiConsent(
    {
      repo,
      branch: normalizedBranch || undefined,
      include_ai: opts?.includeAi ?? true,
    },
    opts
  );
  if (opts?.onProgress) {
    return streamPost('/dep-health/', payload, opts);
  }
  return apiClient.post('/dep-health/', payload);
}

export function getDepHealthReport(repoId) {
  return apiClient.get(`/dep-health/report/${repoId}/`);
}

// ── Coverage Gaps ─────────────────────────────────────
export function runCoverageGaps(repo, prNumber, opts) {
  const payload = withAiConsent(
    {
      repo,
      pr_number: prNumber,
      include_ai: opts?.includeAi ?? true,
    },
    opts
  );
  if (opts?.onProgress) {
    return streamPost('/coverage-gaps/', payload, opts);
  }
  return apiClient.post('/coverage-gaps/', payload);
}

export function getCoverageGapReport(repoId, prNumber) {
  return apiClient.get(`/coverage-gaps/report/${repoId}/${prNumber}/`);
}

// ── Breaking Changes ──────────────────────────────────
export function runBreakingChanges(repo, prNumber, opts) {
  const payload = withAiConsent(
    {
      repo,
      pr_number: prNumber,
      include_ai: opts?.includeAi ?? true,
    },
    opts
  );
  if (opts?.onProgress) {
    return streamPost('/breaking-changes/', payload, opts);
  }
  return apiClient.post('/breaking-changes/', payload);
}

export function getBreakingChangeReport(repoId, prNumber) {
  return apiClient.get(`/breaking-changes/report/${repoId}/${prNumber}/`);
}

// ── Data Management ───────────────────────────────────
export function downloadMyData() {
  return apiClient.get('/auth/data/download/');
}

export function deleteMyAccount() {
  return apiClient.delete('/auth/data/delete/');
}

export function disconnectGitHub() {
  return apiClient.post('/auth/data/disconnect-github/');
}

export function saveConsentRecord(consentData) {
  return apiClient.post('/auth/data/consent/', consentData);
}

// ── Batch Repo Health ────────────────────────────────────
export function runBatchHealth(uid, repo_fulls, opts) {
  const payload = withAiConsent(
    { uid, repo_fulls },
    { ...opts, requireCurrentVersion: opts?.requireCurrentVersion }
  );
  if (opts?.onProgress) {
    return streamPost('/api/agents/repo-health/batch/run/', payload, opts);
  }
  return apiClient.post('/api/agents/repo-health/batch/run/', payload);
}

export function getBatchRunStatus(run_id) {
  return apiClient.get(`/api/agents/repo-health/batch/status/${run_id}/`);
}

export function cancelBatchRun(run_id) {
  return apiClient.post(`/api/agents/repo-health/batch/cancel/${run_id}/`);
}

// ── Progress callback wrapper ────────────────────────────
function streamPost(path, body, opts = {}) {
  return executeStreamPost({
    apiBase: API_BASE,
    path,
    body,
    opts,
    getIdToken,
    getIntegrityToken: () => fetchIntegrityToken(false),
    refreshIntegrityToken: () => fetchIntegrityToken(true),
    onIntegrityToken: setIntegrityToken,
    isFirebaseAuth401,
    onAuthExpired: () => {
      clearIntegrityToken();
      clearPersistedQueryCache();
    },
    onProgress: opts.onProgress,
  });
}

// Keep existing streamPost exported for internal use if needed
// (the function above replaces the module-level streamPost usage)

export default apiClient;
