// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../../hooks/useAuth';
import { isExternalHttpUrl, safeMarkdownUrlTransform } from '../../utils/markdownSafety';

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

function formatRetryAfter(seconds) {
  const total = Number(seconds);
  if (!Number.isFinite(total) || total <= 0) return null;
  const rounded = Math.ceil(total);
  if (rounded < 60) {
    return `${rounded} second${rounded === 1 ? '' : 's'}`;
  }
  const mins = Math.floor(rounded / 60);
  const secs = rounded % 60;
  if (secs === 0) {
    return `${mins} minute${mins === 1 ? '' : 's'}`;
  }
  return `${mins} min ${secs} sec`;
}

export default function ErrorNotice({ error, onRetry, compact = false }) {
  const { login, logout, oauthScope } = useAuth();
  const navigate = useNavigate();
  const [reconnecting, setReconnecting] = useState(false);

  if (!error) return null;

  const errObj = typeof error === 'string' ? { message: error } : error;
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

  const retryAfterSec = Number(errObj.retryAfter ?? errObj.retry_after);
  const formattedRetry =
    isRateLimit || errObj.status === 503 ? formatRetryAfter(retryAfterSec) : null;

  const safeApprovalUrl = sanitizeApprovalUrl(errObj.approvalUrl || errObj.approval_url);

  let baseMessage = typeof errObj.message === 'string' ? errObj.message : '';
  if (!baseMessage || /^Request failed \(\d+\)$/i.test(baseMessage)) {
    if (isReconnect) {
      baseMessage = 'Your GitHub session expired or was revoked. Please reconnect GitHub.';
    } else if (isOrgBlock) {
      baseMessage = 'This GitHub organization requires OAuth app approval before access is allowed.';
    } else if (isRateLimit) {
      baseMessage = 'Rate limit reached. Please wait before trying again.';
    } else {
      baseMessage = baseMessage || 'Something went wrong.';
    }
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
      <p className="font-medium text-red-300">
        {baseMessage}
        {formattedRetry && (
          <span data-testid="error-retry-after">
            {` (Retry in ${formattedRetry})`}
          </span>
        )}
      </p>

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
