// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

export const routeImporters = {
  '/': () => import('../pages/Landing'),
  '/login': () => import('../pages/Login'),
  '/dashboard': () => import('../pages/Dashboard'),
  '/connect-repo': () => import('../pages/ConnectRepo'),
  '/pr-review': () => import('../pages/PRReview'),
  '/security-scan': () => import('../pages/SecurityScan'),
  '/dependency-health': () => import('../pages/DependencyHealth'),
  '/coverage-gaps': () => import('../pages/CoverageGaps'),
  '/breaking-changes': () => import('../pages/BreakingChanges'),
  '/docs': () => import('../pages/DocsGenerator'),
  '/bug-triage': () => import('../pages/BugTriage'),
  '/test-scaffold': () => import('../pages/TestScaffolding'),
  '/settings': () => import('../pages/Settings'),
  '/privacy': () => import('../pages/Privacy'),
  '/terms': () => import('../pages/Terms'),
  '/cookies': () => import('../pages/Cookies'),
  '/refund': () => import('../pages/Refund'),
  '/data': () => import('../pages/DataPrivacy'),
  '/status': () => import('../pages/Status'),
};

const preloaded = new Set();

export function preloadRoute(path) {
  if (!path || preloaded.has(path)) return;
  const loader = routeImporters[path];
  if (typeof loader === 'function') {
    preloaded.add(path);
    loader().catch(() => {
      preloaded.delete(path);
    });
  }
}
