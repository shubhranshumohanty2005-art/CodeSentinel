// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Lightweight frontend performance marks/measures for diagnosing
 * repo fetch and dropdown first-render latency.
 */

const recordedMarks = new Set();

export function markPerf(name) {
  if (typeof performance === 'undefined' || !performance.mark) return;
  try {
    performance.mark(name);
  } catch {
    // Ignore mark errors on unsupported browsers
  }
}

export function measurePerf(name, startMark, endMark) {
  if (typeof performance === 'undefined' || !performance.measure) return null;
  try {
    performance.mark(endMark);
    const entry = performance.measure(name, startMark, endMark);
    if (import.meta.env.DEV) {
      console.info(`[PERF] ${name}: ${entry.duration.toFixed(1)}ms`);
    }
    return entry.duration;
  } catch {
    return null;
  }
}

export function markOnce(name) {
  if (recordedMarks.has(name)) return;
  recordedMarks.add(name);
  markPerf(name);
  if (typeof performance !== 'undefined' && performance.now && import.meta.env.DEV) {
    console.info(`[PERF] ${name} @ ${performance.now().toFixed(1)}ms`);
  }
}
