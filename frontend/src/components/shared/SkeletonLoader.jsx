// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

export default function SkeletonLoader() {
  return (
    <div className="animate-pulse p-6 bg-navy-800/40 rounded-xl border border-white/5 w-full">
      <div className="flex items-center space-x-4 mb-6">
        <div className="w-12 h-12 bg-white/10 rounded-full"></div>
        <div className="space-y-2 flex-1">
          <div className="h-4 bg-white/10 rounded w-1/4"></div>
          <div className="h-3 bg-white/5 rounded w-1/3"></div>
        </div>
      </div>
      <div className="space-y-3">
        <div className="h-3 bg-white/10 rounded w-full"></div>
        <div className="h-3 bg-white/10 rounded w-5/6"></div>
        <div className="h-3 bg-white/10 rounded w-4/6"></div>
        <div className="h-3 bg-white/10 rounded w-full mt-4"></div>
        <div className="h-3 bg-white/10 rounded w-3/4"></div>
      </div>
      <div className="mt-8 space-y-3">
        <div className="h-24 bg-white/5 rounded w-full"></div>
      </div>
    </div>
  );
}

export function RepoDropdownSkeleton({ className = 'w-full' }) {
  return (
    <div
      aria-busy="true"
      aria-label="Loading repositories"
      className={`glass-input flex items-center justify-between animate-pulse ${className}`}
    >
      <div className="h-4 bg-white/15 rounded w-40" />
      <div className="h-3 w-3 bg-white/15 rounded-sm" />
    </div>
  );
}

export function RepoGridSkeleton({ count = 6 }) {
  return (
    <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
      {Array.from({ length: count }).map((_, i) => (
        <div key={i} className="animate-pulse p-6 rounded-2xl bg-white/5 border border-white/10">
          <div className="h-4 bg-white/10 rounded w-2/3 mb-3" />
          <div className="h-3 bg-white/5 rounded w-1/2 mb-6" />
          <div className="flex items-center justify-between pt-3 border-t border-white/5">
            <div className="h-3 bg-white/10 rounded w-16" />
            <div className="h-7 bg-white/10 rounded-lg w-20" />
          </div>
        </div>
      ))}
    </div>
  );
}
