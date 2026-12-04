import { useEffect } from 'react';
import { RepoDropdownSkeleton } from './SkeletonLoader';
import { markOnce } from '../../utils/perf';

export default function RepoSelect({
  repos = [],
  loading = false,
  error = null,
  value = '',
  onChange,
  placeholder = 'Select a repository...',
  className = 'glass-input w-full',
  perfMarkName,
}) {
  useEffect(() => {
    if (perfMarkName && !loading && repos.length > 0) {
      markOnce(perfMarkName);
    }
  }, [perfMarkName, loading, repos.length]);

  if (loading) {
    return <RepoDropdownSkeleton className={className} />;
  }

  if (error) {
    return <div className="glass-input w-full text-red-400 text-sm">Failed to load repos</div>;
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
          {r.full_name}
        </option>
      ))}
    </select>
  );
}
