import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../../hooks/useAuth';

export default function ErrorNotice({ error, onRetry, compact = false }) {
  const { login, logout, oauthScope } = useAuth();
  const navigate = useNavigate();
  const [reconnecting, setReconnecting] = useState(false);

  if (!error) return null;

  const errObj = typeof error === 'string' ? { message: error } : error;
  const isReconnect = Boolean(errObj.reconnect) || errObj.code === 'GITHUB_TOKEN_EXPIRED' || errObj.code === 'GITHUB_TOKEN_MISSING';
  const isAuthExpired =
    !isReconnect &&
    (Boolean(errObj.authExpired) || String(errObj.code || '').startsWith('AUTH_') || errObj.status === 401);
  const isOrgBlock = errObj.code === 'GITHUB_ORG_APPROVAL_REQUIRED';
  const isRateLimit = errObj.status === 429 || errObj.code === 'RATE_LIMITED' || errObj.code === 'AI_RATE_LIMITED' || errObj.code === 'GITHUB_RATE_LIMIT';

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
        {isRateLimit && errObj.retryAfter
          ? `${errObj.message} (Retry in ${
              errObj.retryAfter >= 60
                ? `~${Math.ceil(errObj.retryAfter / 60)} min`
                : `${errObj.retryAfter}s`
            })`
          : errObj.message || 'Something went wrong.'}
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
              href={errObj.approvalUrl || 'https://github.com/settings/applications'}
              target="_blank"
              rel="noopener noreferrer"
              className="btn-accent text-xs py-1.5 px-3 inline-block"
            >
              Request / Grant Org Approval
            </a>
            {onRetry && (
              <button type="button" onClick={onRetry} className="btn-ghost text-xs py-1.5 px-3">
                Refresh Repos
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
