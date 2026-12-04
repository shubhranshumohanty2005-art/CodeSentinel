import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { RepoDropdownSkeleton } from './SkeletonLoader';
import ErrorNotice from './ErrorNotice';
import { useAuth } from '../../hooks/useAuth';
import { markOnce } from '../../utils/perf';
import { subscribeWakeState } from '../../utils/coldStart';

export default function RepoSelect({
  repos = [],
  loading = false,
  error = null,
  errorDetails = null,
  onRetry,
  value = '',
  onChange,
  placeholder = 'Select a repository...',
  className = 'glass-input w-full',
  perfMarkName,
}) {
  const { oauthScope, login } = useAuth();
  const [wakeMessage, setWakeMessage] = useState(null);

  useEffect(() => subscribeWakeState(setWakeMessage), []);

  useEffect(() => {
    if (perfMarkName && !loading) {
      markOnce(perfMarkName);
    }
  }, [perfMarkName, loading, repos.length]);

  if (loading) {
    return (
      <div className={className}>
        <RepoDropdownSkeleton />
        {wakeMessage && (
          <p role="status" className="text-xs text-cyan-300/90 mt-1.5">
            {wakeMessage}
          </p>
        )}
      </div>
    );
  }

  if (errorDetails || error) {
    return <ErrorNotice error={errorDetails || error} onRetry={onRetry} compact />;
  }

  if (repos.length === 0) {
    return (
      <div className="p-3 rounded-xl border border-white/10 bg-white/5 text-xs text-white/60 space-y-2">
        <p>No accessible GitHub repositories found for this account.</p>
        <div className="flex flex-wrap gap-2 items-center">
          {oauthScope === 'public_repo' && (
            <button
              type="button"
              onClick={() => login('repo')}
              className="text-accent hover:underline font-medium"
            >
              Include private repos (grant `repo` scope)
            </button>
          )}
          <Link to="/connect-repo" className="text-white/50 hover:text-white underline">
            Manage connections
          </Link>
        </div>
      </div>
    );
  }

  return (
    <select
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className={className}
    >
      <option value="">{placeholder}</option>
      {repos.map((r) => (
        <option key={r.id} value={r.full_name}>
          {r.full_name}{r.private ? ' (private)' : ''}
        </option>
      ))}
    </select>
  );
}
