import axios from 'axios';
import { auth, getIdToken } from '../firebase';
import { clearPersistedQueryCache } from '../queryClient';
import { isFirebaseAuth401, retryWithFreshToken } from '../utils/authRetry';
import { AI_CONSENT_VERSION, readAiConsent } from '../utils/aiConsent';
import { withColdStartRetry } from '../utils/coldStart';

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

// Attach Firebase ID token to every request
apiClient.interceptors.request.use(async (config) => {
  try {
    const token = await getIdToken();
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
  } catch (e) {
    console.warn('Failed to get auth token:', e);
  }
  return config;
});

// Response error handling with automatic single 401 Firebase ID token refresh + retry
apiClient.interceptors.response.use(
  (response) => response,
  async (error) => {
    const retriedResponse = await retryWithFreshToken(error, {
      getIdToken,
      replayRequest: (cfg) => apiClient(cfg),
      onAuthFailed: clearPersistedQueryCache,
    });
    if (retriedResponse) {
      return retriedResponse;
    }

    const data = error.response?.data || {};
    const status = error.response?.status;
    const retryAfterHeader = error.response?.headers?.['retry-after'];
    const retryAfter = data.retry_after || (retryAfterHeader ? parseInt(retryAfterHeader, 10) : undefined);
    const message =
      (typeof data.error === 'string' && data.error) ||
      data.message ||
      error.message ||
      'An unexpected error occurred';

    const authExpired = isFirebaseAuth401(status, data.code);
    if (authExpired || data.code === 'GITHUB_TOKEN_EXPIRED' || data.code === 'GITHUB_TOKEN_MISSING') {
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
async function streamPost(path, body, { onProgress } = {}) {
  const url = `${API_BASE}${path}${path.includes('?') ? '&' : '?'}stream=true`;
  const sendFetch = (tok) =>
    fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream, application/json',
        ...(tok ? { Authorization: `Bearer ${tok}` } : {}),
      },
      body: JSON.stringify(body),
    });

  let token = await getIdToken().catch(() => null);
  let response = await sendFetch(token);

  if (response.status === 401) {
    const firstErr = await response.clone().json().catch(() => ({}));
    if (isFirebaseAuth401(401, firstErr.code)) {
      const freshToken = await getIdToken(true).catch(() => null);
      if (freshToken) {
        response = await sendFetch(freshToken);
      }
    }
  }

  if (!response.ok) {
    const errJson = await response.json().catch(() => ({}));
    const retryAfter = errJson.retry_after || parseInt(response.headers.get('retry-after') || '0', 10) || undefined;
    const authExpired = isFirebaseAuth401(response.status, errJson.code);
    if (authExpired) clearPersistedQueryCache();
    throw {
      message: (typeof errJson.error === 'string' && errJson.error) || errJson.message || `Request failed (${response.status})`,
      status: response.status,
      code: errJson.code,
      authExpired,
      reconnect: Boolean(errJson.reconnect),
      approvalUrl: errJson.approval_url,
      retryAfter,
    };
  }

  const contentType = response.headers.get('content-type') || '';
  if (!contentType.includes('text/event-stream') || !response.body) {
    const data = await response.json();
    return { data };
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finalResult = null;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const frames = buffer.split('\n\n');
    buffer = frames.pop() || '';

    for (const frame of frames) {
      if (!frame.trim() || frame.startsWith(':')) continue;
      let eventType = 'message';
      const dataLines = [];
      for (const line of frame.split('\n')) {
        if (line.startsWith('event:')) eventType = line.slice(6).trim();
        else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
      }
      if (!dataLines.length) continue;
      const payload = JSON.parse(dataLines.join('\n'));
      if (eventType === 'progress' && onProgress) {
        onProgress(payload);
      } else if (eventType === 'result') {
        finalResult = payload;
      } else if (eventType === 'error') {
        throw {
          message: payload.error || 'Streaming job failed',
          status: payload.status_code,
          code: payload.code,
          reconnect: Boolean(payload.reconnect),
          approvalUrl: payload.approval_url,
          retryAfter: payload.retry_after,
        };
      }
    }
  }

  if (!finalResult) {
    throw { message: 'Stream ended without a result' };
  }
  return { data: finalResult };
}

function withAiConsent(body, opts) {
  const consentRecord = opts?.consent || readAiConsent(auth.currentUser?.uid);
  return {
    ...body,
    ai_consent: Boolean(consentRecord?.consented),
    ai_consent_version: consentRecord?.version || AI_CONSENT_VERSION,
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
  const payload = withAiConsent({ repo }, opts);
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

export default apiClient;
