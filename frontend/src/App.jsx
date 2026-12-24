// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { Suspense, lazy, useEffect, useState } from 'react';
import { Routes, Route, Navigate, useLocation } from 'react-router-dom';
import { PersistQueryClientProvider } from '@tanstack/react-query-persist-client';
import { AuthProvider } from './hooks/AuthProvider';
import { useAuth } from './hooks/useAuth';
import { ConsentProvider } from './hooks/ConsentProvider';
import { queryClient, queryPersister, PERSIST_DEHYDRATE_OPTIONS } from './queryClient';
import Navbar from './components/layout/Navbar';
import ColdStartBanner from './components/shared/ColdStartBanner';
import CookieBanner from './components/shared/CookieBanner';
import ErrorBoundary from './components/shared/ErrorBoundary';
import Loader from './components/shared/Loader';
import SkeletonLoader from './components/shared/SkeletonLoader';
import { routeImporters } from './utils/routePreload';

// Code-split every route so initial bundle stays small
const Landing = lazy(routeImporters['/']);
const Login = lazy(routeImporters['/login']);
const Dashboard = lazy(routeImporters['/dashboard']);
const ConnectRepo = lazy(routeImporters['/connect-repo']);
const PRReview = lazy(routeImporters['/pr-review']);
const SecurityScan = lazy(routeImporters['/security-scan']);
const DependencyHealth = lazy(routeImporters['/dependency-health']);
const CoverageGaps = lazy(routeImporters['/coverage-gaps']);
const BreakingChanges = lazy(routeImporters['/breaking-changes']);
const DocsGenerator = lazy(routeImporters['/docs']);
const BugTriage = lazy(routeImporters['/bug-triage']);
const TestScaffolding = lazy(routeImporters['/test-scaffold']);
const Settings = lazy(routeImporters['/settings']);
const Privacy = lazy(routeImporters['/privacy']);
const Terms = lazy(routeImporters['/terms']);
const Cookies = lazy(routeImporters['/cookies']);
const Refund = lazy(routeImporters['/refund']);
const DataPrivacy = lazy(routeImporters['/data']);
const Status = lazy(routeImporters['/status']);

// Lazy-load heavy WebGL background only after first paint on capable devices
const BlackHoleBackground = lazy(() => import('./components/shared/BlackHoleBackground'));

function shouldSkipHeavyBackground() {
  if (typeof window === 'undefined') return true;
  if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return true;
  if (window.innerWidth < 768 || window.matchMedia?.('(pointer: coarse)').matches) return true;
  if (navigator.connection?.saveData) return true;
  const cores = navigator.hardwareConcurrency || 8;
  const mem = navigator.deviceMemory || 8;
  return cores <= 4 || mem <= 4;
}

function DeferredBackground() {
  const [mountWebGL, setMountWebGL] = useState(false);

  useEffect(() => {
    if (shouldSkipHeavyBackground()) return undefined;

    let cancelled = false;
    const activate = () => {
      if (!cancelled) setMountWebGL(true);
    };

    if (typeof window.requestIdleCallback === 'function') {
      const id = window.requestIdleCallback(activate, { timeout: 1200 });
      return () => {
        cancelled = true;
        window.cancelIdleCallback?.(id);
      };
    }

    const timer = window.setTimeout(activate, 200);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, []);

  return (
    <>
      {/* Instant CSS gradient fallback while WebGL loads or on low-power/mobile */}
      <div
        aria-hidden="true"
        className="fixed inset-0 z-0 pointer-events-none"
        style={{
          background:
            'radial-gradient(circle at 50% 35%, rgba(0, 212, 255, 0.10) 0%, rgba(26, 36, 102, 0.25) 38%, #0B0E1A 78%)',
        }}
      />
      {mountWebGL && (
        <Suspense fallback={null}>
          <BlackHoleBackground />
        </Suspense>
      )}
    </>
  );
}

function ProtectedRoute({ children }) {
  const { user, loading } = useAuth();

  if (loading) {
    return (
      <div className="min-h-screen flex items-center justify-center">
        <Loader text="Loading..." size="lg" />
      </div>
    );
  }

  if (!user) {
    return <Navigate to="/login" replace />;
  }

  return children;
}

function RouteFallback() {
  return (
    <div className="pt-24 pb-12 px-4 sm:px-6 lg:px-8 max-w-7xl mx-auto">
      <SkeletonLoader />
    </div>
  );
}

function AppRoutes() {
  const location = useLocation();
  const { user, loading: authLoading } = useAuth();

  // Show background on all authenticated/content pages except Landing and Login
  const showBackground =
    !authLoading &&
    Boolean(user) &&
    location.pathname !== '/' &&
    location.pathname !== '/login';
  // Hide default navbar on Landing page (Kage has its own nav)
  const showNavbar = location.pathname !== '/';

  return (
    <>
      {showBackground && <DeferredBackground />}
      {showNavbar && <Navbar />}
      <ColdStartBanner />
      <div className="relative z-10 flex flex-col min-h-screen">
        <div className="flex-grow">
          <Suspense fallback={<RouteFallback />}>
            <Routes>
              <Route path="/" element={<Landing />} />
              <Route path="/login" element={<Login />} />
              <Route path="/dashboard" element={<ProtectedRoute><Dashboard /></ProtectedRoute>} />
              <Route path="/connect-repo" element={<ProtectedRoute><ConnectRepo /></ProtectedRoute>} />
              <Route path="/pr-review" element={<ProtectedRoute><PRReview /></ProtectedRoute>} />
              <Route path="/security-scan" element={<ProtectedRoute><SecurityScan /></ProtectedRoute>} />
              <Route path="/dependency-health" element={<ProtectedRoute><DependencyHealth /></ProtectedRoute>} />
              <Route path="/coverage-gaps" element={<ProtectedRoute><CoverageGaps /></ProtectedRoute>} />
              <Route path="/breaking-changes" element={<ProtectedRoute><BreakingChanges /></ProtectedRoute>} />
              <Route path="/docs" element={<ProtectedRoute><DocsGenerator /></ProtectedRoute>} />
              <Route path="/bug-triage" element={<ProtectedRoute><BugTriage /></ProtectedRoute>} />
              <Route path="/test-scaffold" element={<ProtectedRoute><TestScaffolding /></ProtectedRoute>} />
              <Route path="/settings" element={<ProtectedRoute><Settings /></ProtectedRoute>} />

              {/* Legal & Status Pages */}
              <Route path="/privacy" element={<Privacy />} />
              <Route path="/terms" element={<Terms />} />
              <Route path="/cookies" element={<Cookies />} />
              <Route path="/refund" element={<Refund />} />
              <Route path="/data" element={<ProtectedRoute><DataPrivacy /></ProtectedRoute>} />
              <Route path="/status" element={<Status />} />

              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </Suspense>
        </div>
      </div>
      <CookieBanner />
    </>
  );
}

export default function App() {
  return (
    <ErrorBoundary>
      <PersistQueryClientProvider
        client={queryClient}
        persistOptions={{
          persister: queryPersister,
          maxAge: 30 * 60 * 1000,
          dehydrateOptions: PERSIST_DEHYDRATE_OPTIONS,
        }}
      >
        <AuthProvider>
          <ConsentProvider>
            <AppRoutes />
          </ConsentProvider>
        </AuthProvider>
      </PersistQueryClientProvider>
    </ErrorBoundary>
  );
}
