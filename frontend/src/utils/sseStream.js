// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

export const DEFAULT_POLL_DELAYS_MS = [2000, 4000];
export const DEFAULT_MAX_POLL_MS = 60000;

function defaultSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function parseSseFrames(bufferText, { flush = false } = {}) {
  const normalized = String(bufferText || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const rawBlocks = normalized.split('\n\n');
  const rest = flush ? '' : rawBlocks.pop() || '';
  const events = [];

  for (const block of rawBlocks) {
    const trimmed = block.trim();
    if (!trimmed || trimmed.startsWith(':')) continue;

    let eventType = 'message';
    const dataLines = [];
    for (const line of block.split('\n')) {
      if (line.startsWith(':')) continue;
      if (line.startsWith('event:')) {
        eventType = line.slice(6).trim();
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (!dataLines.length) continue;

    const rawData = dataLines.join('\n');
    try {
      const payload = JSON.parse(rawData);
      events.push({ eventType, payload });
    } catch {
      events.push({ eventType: 'malformed', rawData });
    }
  }

  return { events, rest };
}

export function buildServerStreamError(payload = {}, fallbackStatus = 500) {
  const status = payload.status_code || payload.status || fallbackStatus;
  const code = payload.code || (status === 429 ? 'RATE_LIMITED' : 'SERVER_ERROR');
  const retryAfter = payload.retry_after ?? payload.retryAfter;
  let message =
    (typeof payload.error === 'string' && payload.error) ||
    payload.message ||
    '';

  if (!message) {
    if (status === 429) {
      message = 'Rate limit reached while running analysis. Please wait before trying again.';
    } else if (status >= 500) {
      message = 'Server error occurred while running analysis. Please try again.';
    } else {
      message = 'Analysis failed. Please try again.';
    }
  }

  return {
    message,
    status,
    code,
    authExpired: status === 401 && String(code).startsWith('AUTH_'),
    reconnect: Boolean(payload.reconnect),
    approvalUrl: payload.approval_url || payload.approvalUrl,
    retryAfter,
  };
}

export function classifyStreamFailure(err, { timedOut = false, statusCode } = {}) {
  if (err && typeof err === 'object' && (err.code || err.status)) {
    return err;
  }
  if (timedOut) {
    return {
      message: 'Analysis timed out while checking job status. Please try again.',
      code: 'STREAM_TIMEOUT',
      status: statusCode || 504,
    };
  }
  const cause = err?.message ? ` (${err.message})` : '';
  return {
    message: `Connection to the analysis stream was interrupted before completion${cause}. Please try again.`,
    code: 'STREAM_INTERRUPTED',
    status: statusCode || 503,
  };
}

async function pollRecoveredJob({
  apiBase,
  repoId,
  jobId,
  getToken,
  onProgress,
  fetchFn,
  pollDelaysMs,
  maxPollMs,
  sleepFn,
}) {
  if (onProgress) {
    onProgress({
      job_id: jobId,
      status: 'recovering',
      percent: 90,
      message: 'Connection interrupted, checking job status...',
    });
  }

  const startAt = Date.now();
  let attempt = 0;
  let token = typeof getToken === 'function' ? await getToken(false).catch(() => null) : null;

  while (Date.now() - startAt < maxPollMs) {
    const delay =
      attempt < pollDelaysMs.length
        ? pollDelaysMs[attempt]
        : pollDelaysMs[pollDelaysMs.length - 1] || 4000;
    const remaining = maxPollMs - (Date.now() - startAt);
    if (remaining <= 0) break;
    await sleepFn(Math.min(delay, remaining));
    attempt += 1;

    const url = `${apiBase}/jobs/${encodeURIComponent(repoId)}/${encodeURIComponent(jobId)}/`;
    const sendPoll = (tok) =>
      fetchFn(url, {
        method: 'GET',
        headers: {
          Accept: 'application/json',
          ...(tok ? { Authorization: `Bearer ${tok}` } : {}),
        },
      });

    let res;
    try {
      res = await sendPoll(token);
      if (res.status === 401 && typeof getToken === 'function') {
        const refreshed = await getToken(true).catch(() => null);
        if (refreshed) {
          token = refreshed;
          res = await sendPoll(token);
        }
      }
    } catch {
      continue;
    }

    if (res.status === 404) {
      throw {
        message: 'Analysis job could not be found on the server after stream interruption. Please try again.',
        code: 'JOB_NOT_FOUND',
        status: 404,
      };
    }

    if (res.status === 429) {
      const errJson = await res.json().catch(() => ({}));
      throw buildServerStreamError(errJson, 429);
    }

    if (!res.ok) {
      if (res.status >= 500) continue;
      const errJson = await res.json().catch(() => ({}));
      throw buildServerStreamError(errJson, res.status);
    }

    const payload = await res.json().catch(() => ({}));
    const job = payload?.job || {};

    if (job.status === 'done' && (job.report || job.result)) {
      return {
        data: {
          report: job.report || job.result,
          job_id: jobId,
        },
        recovered: true,
      };
    }

    if (job.status === 'error') {
      throw buildServerStreamError(job, job.status_code || 500);
    }

    if (onProgress && (job.message || job.percent !== undefined)) {
      onProgress({
        job_id: jobId,
        status: job.status || 'recovering',
        percent: job.percent ?? 90,
        message: job.message || 'Checking saved job status...',
      });
    }
  }

  throw classifyStreamFailure(null, { timedOut: true });
}

export async function readSseStreamWithRecovery({
  response,
  apiBase,
  repoId,
  getToken,
  onProgress,
  fetchFn = fetch,
  pollDelaysMs = DEFAULT_POLL_DELAYS_MS,
  maxPollMs = DEFAULT_MAX_POLL_MS,
  sleepFn = defaultSleep,
}) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finalResult = null;
  let serverError = null;
  let streamErr = null;
  let lastJobId = null;

  const processEvents = (events) => {
    for (const ev of events) {
      if (ev.eventType === 'malformed') continue;
      const payload = ev.payload || {};
      if (payload.job_id) {
        lastJobId = payload.job_id;
      }
      if (ev.eventType === 'progress' && onProgress) {
        onProgress(payload);
      } else if (ev.eventType === 'result') {
        finalResult = payload;
      } else if (ev.eventType === 'error') {
        serverError = buildServerStreamError(payload, payload.status_code || 500);
        throw serverError;
      }
    }
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        buffer += decoder.decode();
        if (buffer.trim()) {
          const { events } = parseSseFrames(buffer, { flush: true });
          processEvents(events);
        }
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const { events, rest } = parseSseFrames(buffer, { flush: false });
      buffer = rest;
      processEvents(events);
    }
  } catch (err) {
    if (serverError) throw serverError;
    streamErr = err;
  }

  if (finalResult) {
    return { data: finalResult };
  }

  if (lastJobId && repoId) {
    return pollRecoveredJob({
      apiBase,
      repoId,
      jobId: lastJobId,
      getToken,
      onProgress,
      fetchFn,
      pollDelaysMs,
      maxPollMs,
      sleepFn,
    });
  }

  throw classifyStreamFailure(streamErr);
}

export async function executeStreamPost({
  apiBase,
  path,
  body,
  opts = {},
  getIdToken,
  getIntegrityToken,
  refreshIntegrityToken,
  onIntegrityToken,
  isFirebaseAuth401,
  onAuthExpired,
  fetchFn = fetch,
}) {
  const {
    onProgress,
    refreshToken = false,
    repoId,
    initialPercent = 0,
    maxPollMs = DEFAULT_MAX_POLL_MS,
    pollDelaysMs = DEFAULT_POLL_DELAYS_MS,
    sleepFn = defaultSleep,
  } = opts || {};
  const hasCustomSleep = typeof opts?.sleepFn === 'function';
  const preservedPercent = Math.max(0, Math.min(100, Number(initialPercent) || 0));

  const url = `${apiBase}${path}${path.includes('?') ? '&' : '?'}stream=true`;
  const sendFetch = (tok, integrityTok) =>
    fetchFn(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream, application/json',
        ...(tok ? { Authorization: `Bearer ${tok}` } : {}),
        ...(integrityTok ? { 'X-Integrity-Token': integrityTok } : {}),
      },
      body: JSON.stringify(body),
    });

  let token = typeof getIdToken === 'function' ? await getIdToken(Boolean(refreshToken)).catch(() => null) : null;
  let integrityToken =
    typeof getIntegrityToken === 'function' ? await getIntegrityToken().catch(() => null) : null;

  const captureRefreshed = (res) => {
    const refreshed = res?.headers?.get?.('x-integrity-token');
    if (refreshed && typeof onIntegrityToken === 'function') {
      onIntegrityToken(refreshed);
    }
  };

  const attemptFetch = async () => {
    let res = await sendFetch(token, integrityToken);
    captureRefreshed(res);

    if (res.status === 401 && typeof getIdToken === 'function') {
      const firstErr = await res.clone().json().catch(() => ({}));
      if (typeof isFirebaseAuth401 === 'function' && isFirebaseAuth401(401, firstErr.code)) {
        const freshToken = await getIdToken(true).catch(() => null);
        if (freshToken) {
          token = freshToken;
          res = await sendFetch(token, integrityToken);
          captureRefreshed(res);
        }
      }
    }

    if (res.status === 403 && typeof refreshIntegrityToken === 'function') {
      const firstErr = await res.clone().json().catch(() => ({}));
      if (firstErr.code === 'INTEGRITY_TOKEN_REQUIRED' || firstErr.code === 'INTEGRITY_TOKEN_INVALID') {
        const freshIntegrity = await refreshIntegrityToken().catch(() => null);
        if (freshIntegrity) {
          integrityToken = freshIntegrity;
          res = await sendFetch(token, integrityToken);
          captureRefreshed(res);
        }
      }
    }

    return res;
  };

  let response = await attemptFetch();

  // Automatic retry for 503 Service Unavailable honoring Retry-After (max 3 attempts).
  const maxRetries = 3;
  let retryCount = 0;
  while (!response.ok && response.status === 503 && retryCount < maxRetries) {
    const busyJson = await response.clone().json().catch(() => ({}));
    const busyRetryAfter =
      busyJson.retry_after ||
      busyJson.retryAfter ||
      parseInt(response.headers?.get?.('retry-after') || '0', 10) ||
      undefined;
    if (!busyRetryAfter) break;
    retryCount += 1;
    const waitSec = Math.min(Math.max(Math.ceil(Number(busyRetryAfter)), 1), 30);
    if (hasCustomSleep) {
      if (typeof onProgress === 'function') {
        onProgress({
          status: 'retrying',
          percent: preservedPercent,
          retryAfterSec: waitSec,
          message: `Service is busy, retrying automatically in ${waitSec}s (attempt ${retryCount} of ${maxRetries})...`,
        });
      }
      await sleepFn(waitSec * 1000);
    } else {
      for (let remaining = waitSec; remaining > 0; remaining -= 1) {
        if (typeof onProgress === 'function') {
          onProgress({
            status: 'retrying',
            percent: preservedPercent,
            retryAfterSec: remaining,
            message: `Service is busy, retrying automatically in ${remaining}s (attempt ${retryCount} of ${maxRetries})...`,
          });
        }
        await sleepFn(1000);
      }
    }
    response = await attemptFetch();
  }

  if (!response.ok) {
    const errJson = await response.json().catch(() => ({}));
    const retryAfter =
      errJson.retry_after || parseInt(response.headers?.get?.('retry-after') || '0', 10) || undefined;
    const authExpired =
      typeof isFirebaseAuth401 === 'function' && isFirebaseAuth401(response.status, errJson.code);
    if (authExpired && typeof onAuthExpired === 'function') onAuthExpired();
    throw {
      message:
        (typeof errJson.error === 'string' && errJson.error) ||
        errJson.message ||
        `Request failed (${response.status})`,
      status: response.status,
      code: errJson.code,
      authExpired,
      reconnect: Boolean(errJson.reconnect),
      approvalUrl: errJson.approval_url,
      retryAfter,
    };
  }

  const contentType = response.headers?.get?.('content-type') || '';
  if (!contentType.includes('text/event-stream') || !response.body) {
    const data = await response.json();
    return { data };
  }

  const derivedRepoId =
    repoId || (typeof body?.repo === 'string' ? body.repo.replace('/', '_') : '');

  return readSseStreamWithRecovery({
    response,
    apiBase,
    repoId: derivedRepoId,
    getToken: getIdToken,
    onProgress,
    fetchFn,
    pollDelaysMs,
    maxPollMs,
    sleepFn,
  });
}
