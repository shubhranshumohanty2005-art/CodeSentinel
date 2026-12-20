// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useEffect } from 'react';
import KageLanding from '../components/landing/KageLanding';
import { prefetchBackendHealth } from '../utils/coldStart';

/* ═══════════════════════════════════════════════════════════════════════════
   CodeSentinel Landing Page — Kage Design Language
   Full interactive Kage temple experience with scroll-driven camera,
   foreground parallax layers, and CodeSentinel branding injected via
   contentDocument into the same-origin kage.html iframe.
   ═══════════════════════════════════════════════════════════════════════════ */

export default function Landing() {
  useEffect(() => {
    prefetchBackendHealth();
  }, []);

  return <KageLanding />;
}
