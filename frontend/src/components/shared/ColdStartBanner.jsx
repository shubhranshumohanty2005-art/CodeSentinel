// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useEffect, useState } from 'react';
import { formatWakeProgress, subscribeWakeState } from '../../utils/coldStart';

/**
 * Non-blocking status banner displayed whenever a backend request is waking
 * a sleeping free-tier server or retrying after a transient cold-start error.
 */
export default function ColdStartBanner() {
  const [wakeState, setWakeState] = useState({ message: null, meta: null });
  const [elapsedSeconds, setElapsedSeconds] = useState(0);

  useEffect(() => {
    return subscribeWakeState((message, meta) => {
      setWakeState({ message, meta });
      if (!message) {
        setElapsedSeconds(0);
      } else {
        const startedAt = meta?.startedAt || Date.now();
        setElapsedSeconds(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)));
      }
    });
  }, []);

  useEffect(() => {
    if (!wakeState.message) return undefined;
    const startedAt = wakeState.meta?.startedAt || Date.now();
    const timer = window.setInterval(() => {
      setElapsedSeconds(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [wakeState.message, wakeState.meta?.startedAt]);

  if (!wakeState.message) return null;

  const progressText = formatWakeProgress({
    attempt: wakeState.meta?.attempt,
    maxAttempts: wakeState.meta?.maxAttempts,
    elapsedSeconds,
  });
  const approxPercent = Math.min(95, Math.max(8, Math.round((elapsedSeconds / 50) * 100)));

  return (
    <div
      className="fixed top-16 left-0 right-0 z-[90] px-4 pointer-events-none"
      data-testid="cold-start-banner"
    >
      <div
        role="status"
        aria-live="polite"
        className="max-w-xl mx-auto glass-card border-cyan-400/35 bg-navy-900/90 px-4 py-3 shadow-lg pointer-events-auto"
      >
        <div className="flex items-center gap-3">
          <div
            aria-hidden="true"
            className="w-4 h-4 shrink-0 border-2 border-cyan-400/30 border-t-cyan-300 rounded-full animate-spin"
          />
          <p className="text-xs sm:text-sm text-cyan-100 leading-snug">
            {progressText}
          </p>
        </div>
        <div className="mt-2 h-1 w-full rounded-full bg-white/10 overflow-hidden" aria-hidden="true">
          <div
            className="h-full rounded-full bg-gradient-to-r from-cyan-400/70 to-accent transition-all duration-700"
            style={{ width: `${approxPercent}%` }}
          />
        </div>
      </div>
    </div>
  );
}
