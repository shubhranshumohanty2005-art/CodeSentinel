// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../../hooks/useAuth';
import { isExternalHttpUrl, safeMarkdownUrlTransform } from '../../utils/markdownSafety';
import {
  formatRateLimitMessage,
  formatRetryAfterDuration,
  formatServiceBusyMessage,
  getSafeErrorMessage,
} from '../../utils/errorDisplay';

const DEFAULT_GITHUB_APPROVAL_URL = 'https://github.com/settings/applications';
const APP_SETTINGS_PATH_RE = /^\/settings\/connections\/applications\/([A-Za-z0-9._-]+)$/;
const ORG_SSO_PATH_RE = /^\/orgs\/([A-Za-z0-9._-]+)\/sso$/;
const AUTH_REQ_RE = /^[A-Za-z0-9._~+/-]+=*$/;

function sanitizeApprovalUrl(rawUrl) {
  const transformed = safeMarkdownUrlTransform(rawUrl);
  if (!isExternalHttpUrl(transformed)) return DEFAULT_GITHUB_APPROVAL_URL;

  let parsed;
  try {
    parsed = new URL(transformed);
  } catch {
    return DEFAULT_GITHUB_APPROVAL_URL;
  }

  if (parsed.protocol !== 'https:' || parsed.username || parsed.password || parsed.port) {
    return DEFAULT_GITHUB_APPROVAL_URL;
  }

  if (parsed.hostname.toLowerCase() !== 'github.com') {
    return DEFAULT_GITHUB_APPROVAL_URL;
  }

  if (parsed.pathname === '/settings/applications') {
    return DEFAULT_GITHUB_APPROVAL_URL;
  }

  const appMatch = APP_SETTINGS_PATH_RE.exec(parsed.pathname);
  if (appMatch) {
    return `https://github.com/settings/connections/applications/${encodeURIComponent(appMatch[1])}`;
  }

  const ssoMatch = ORG_SSO_PATH_RE.exec(parsed.pathname);
  if (ssoMatch) {
    const base = `https://github.com/orgs/${encodeURIComponent(ssoMatch[1])}/sso`;
    const authReq = parsed.searchParams.get('authorization_request');
    if (authReq && AUTH_REQ_RE.test(authReq)) {
      return `${base}?authorization_request=${encodeURIComponent(authReq)}`;
    }
    return base;
  }

  return DEFAULT_GITHUB_APPROVAL_URL;
}

export default function ErrorNotice({ error, onRetry, compact = false, retryAfter }) {
  const { login, logout, oauthScope } = useAuth();
  const navigate = useNavigate();
  const [reconnecting, setReconnecting] = useState(false);

  if (!error) return null;

  const errObj = typeof error === 'string' ? { message: error } : error;
  const { message: safeMessage, requestId } = getSafeErrorMessage(errObj);
  const isReconnect =
    Boolean(errObj.reconnect) ||
    errObj.code === 'GITHUB_TOKEN_EXPIRED' ||
    errObj.code === 'GITHUB_TOKEN_MISSING';
  const isAuthExpired =
    !isReconnect &&
    (Boolean(errObj.authExpired) || String(errObj.code || '').startsWith('AUTH_') || errObj.status === 401);
  const isOrgBlock = errObj.code === 'GITHUB_ORG_APPROVAL_REQUIRED';
  const isRateLimit =
    errObj.status === 429 ||
    errObj.code === 'RATE_LIMITED' ||
    errObj.code === 'AI_RATE_LIMITED' ||
    errObj.code === 'AI_DAILY_BUDGET_EXCEEDED' ||
    errObj.code === 'AI_CONCURRENCY_LIMIT' ||
    errObj.code === 'AI_SERVICE_UNAVAILABLE' ||
    errObj.code === 'GITHUB_RATE_LIMIT';

  const effectiveRetryAfter = retryAfter ?? errObj.retryAfter ?? errObj.retry_after;
  const formattedRetry =
    isRateLimit || errObj.status === 503 ? formatRetryAfterDuration(effectiveRetryAfter) : null;
  const isExplicitRateLimit =
    errObj.status === 429 ||
    errObj.code === 'RATE_LIMITED' ||
    errObj.code === 'AI_RATE_LIMITED' ||
    errObj.code === 'GITHUB_RATE_LIMIT';
  const isServiceBusy = errObj.status === 503 && !isExplicitRateLimit;

  const safeApprovalUrl = sanitizeApprovalUrl(errObj.approvalUrl || errObj.approval_url);

  let baseMessage = safeMessage;
  let showRetrySuffix = false;
  if (isServiceBusy) {
    baseMessage = formatServiceBusyMessage();
  } else if (isExplicitRateLimit) {
    baseMessage = formatRateLimitMessage(effectiveRetryAfter);
  } else if (!baseMessage || /^Request failed \(\d+\)$/i.test(baseMessage)) {
    if (isReconnect) {
      baseMessage = 'Your GitHub session expired or was revoked. Please reconnect GitHub.';
    } else if (isOrgBlock) {
      baseMessage = 'This GitHub organization requires OAuth app approval before access is allowed.';
    } else if (isRateLimit) {
      baseMessage = formatRateLimitMessage(effectiveRetryAfter);
    } else {
      baseMessage = baseMessage || 'Something went wrong.';
      showRetrySuffix = Boolean(formattedRetry);
    }
  } else if (isRateLimit && /too many requests|rate limit/i.test(baseMessage)) {
    baseMessage = formatRateLimitMessage(effectiveRetryAfter);
  } else {
    showRetrySuffix = Boolean(formattedRetry);
  }

  const handleSignInAgain = async () => {
    setReconnecting(true);
    try {
      await logout();
    } catch {
      // Proceed to login screen regardless
    } finally {
      setReconnecting(false);
      navigate('/login', { replace: true });
    }
  };

  const handleReconnect = async (scopeOverride) => {
    setReconnecting(true);
    try {
      await login(scopeOverride || oauthScope);
      if (onRetry) onRetry();
    } catch {
      // AuthProvider/Login handles logging
    } finally {
      setReconnecting(false);
    }
  };

  return (
    <div
      role="alert"
      className={`${compact ? 'p-3 text-xs' : 'p-4 text-sm'} rounded-xl border border-red-500/30 bg-red-500/10 text-red-200 space-y-2`}
    >
      <p className="font-medium text-red-300" data-testid={isExplicitRateLimit ? 'error-retry-after' : undefined}>
        {baseMessage}
        {showRetrySuffix && formattedRetry && (
          <span data-testid="error-retry-after">
            {` (Retry in ${formattedRetry})`}
          </span>
        )}
      </p>

      {requestId && (
        <p className="text-[11px] text-red-300/70 font-mono" data-testid="error-request-id">
          {`Request ID: ${requestId}`}
        </p>
      )}

      <div className="flex flex-wrap items-center gap-2">
        {isReconnect && (
          <button
            type="button"
            onClick={() => handleReconnect()}
            disabled={reconnecting}
            className="btn-accent text-xs py-1.5 px-3 disabled:opacity-50"
          >
            {reconnecting ? 'Reconnecting...' : 'Reconnect GitHub'}
          </button>
        )}

        {isOrgBlock && (
          <>
            <a
              href={safeApprovalUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="btn-accent text-xs py-1.5 px-3 inline-block"
            >
              Request / Grant Org Approval
            </a>
            {onRetry && (
              <button type="button" onClick={onRetry} className="btn-ghost text-xs py-1.5 px-3">
                {compact ? 'Refresh Repos' : 'Try again'}
              </button>
            )}
          </>
        )}

        {isAuthExpired && (
          <button
            type="button"
            onClick={handleSignInAgain}
            disabled={reconnecting}
            className="btn-accent text-xs py-1.5 px-3 disabled:opacity-50"
          >
            {reconnecting ? 'Signing out...' : 'Please sign in again'}
          </button>
        )}

        {!isReconnect && !isOrgBlock && onRetry && (
          <button type="button" onClick={onRetry} className="btn-ghost text-xs py-1.5 px-3">
            Try again
          </button>
        )}
      </div>
    </div>
  );
}
