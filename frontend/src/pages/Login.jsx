// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useEffect } from 'react';
import { Navigate, useNavigate, Link } from 'react-router-dom';
import { prefetchBackendHealth } from '../utils/coldStart';
import { motion } from 'framer-motion';
import { useAuth } from '../hooks/useAuth';
import { OAUTH_SCOPE_MODES } from '../firebase';
import Loader from '../components/shared/Loader';

export default function Login() {
  const { login, loginLocalDev, localDevAuth, user, loading: authLoading, oauthScope } = useAuth();
  const navigate = useNavigate();
  const [selectedScope, setSelectedScope] = useState(oauthScope || 'public_repo');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [consentAgreed, setConsentAgreed] = useState(false);

  useEffect(() => {
    prefetchBackendHealth();
  }, []);

  if (authLoading) {
    return (
      <div className="min-h-screen flex items-center justify-center">
        <Loader text="Loading..." size="lg" />
      </div>
    );
  }

  if (user) {
    return <Navigate to="/dashboard" replace />;
  }

  const handleLogin = async () => {
    setLoading(true);
    setError(null);
    try {
      await login(selectedScope);
      navigate('/dashboard', { replace: true });
    } catch (e) {
      setError(e.message || 'Sign-in failed. Please try again.');
    } finally {
      setLoading(false);
    }
  };

  const handleLocalLogin = async () => {
    setLoading(true);
    setError(null);
    try {
      await loginLocalDev();
      navigate('/dashboard', { replace: true });
    } catch (e) {
      setError(e.message || 'Local sign-in failed. Is the Auth emulator running?');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen flex items-center justify-center px-4 py-10">
      <motion.div
        initial={{ opacity: 0, scale: 0.95 }}
        animate={{ opacity: 1, scale: 1 }}
        transition={{ duration: 0.5 }}
        className="glass-card p-8 sm:p-10 max-w-lg w-full text-center"
      >
        <div className="text-5xl mb-4">🛡️</div>
        <h1 className="text-3xl font-bold text-white mb-2">Welcome to CodeSentinel</h1>
        <p className="text-white/50 mb-6 text-sm">
          Sign in with any GitHub account to start analyzing pull requests and repositories
        </p>

        {error && (
          <div className="bg-red-500/10 border border-red-500/30 rounded-xl p-4 mb-5 text-red-400 text-sm">
            {error}
          </div>
        )}

        {/* OAuth scope choice */}
        <div className="text-left mb-5 space-y-2">
          <p className="text-xs font-semibold uppercase tracking-wider text-white/60">
            Choose GitHub access level
          </p>
          {Object.values(OAUTH_SCOPE_MODES).map((mode) => (
            <label
              key={mode.id}
              className={`block p-3 rounded-xl border cursor-pointer transition-colors ${
                selectedScope === mode.id
                  ? 'border-accent/60 bg-accent/10'
                  : 'border-white/10 bg-white/5 hover:border-white/20'
              }`}
            >
              <div className="flex items-start gap-2.5">
                <input
                  type="radio"
                  name="oauth-scope"
                  value={mode.id}
                  checked={selectedScope === mode.id}
                  onChange={() => setSelectedScope(mode.id)}
                  className="mt-1 accent-accent"
                />
                <div>
                  <div className="text-sm font-medium text-white">{mode.label}</div>
                  <div className="text-xs text-white/50 mt-0.5">{mode.description}</div>
                </div>
              </div>
            </label>
          ))}
          <p className="text-[11px] text-white/60 leading-relaxed pt-1">
            Tip: Start with <span className="text-white/80">public_repo</span> if you only work on public repositories.
            Write actions (PR reviews, issue labels, docs/test commits) only run when you explicitly trigger them, and
            you can upgrade to <span className="text-white/80">repo</span> or disconnect GitHub anytime.
          </p>
        </div>

        <label className="flex items-start gap-3 mb-6 text-left cursor-pointer group">
          <input
            type="checkbox"
            checked={consentAgreed}
            onChange={(e) => setConsentAgreed(e.target.checked)}
            className="mt-1 w-4 h-4 rounded accent-accent bg-white/5 border-white/20"
          />
          <span className="text-xs text-white/60 group-hover:text-white/80 transition-colors leading-relaxed">
            I agree to the{' '}
            <Link to="/terms" className="text-accent underline underline-offset-2 hover:text-accent-light">
              Terms &amp; Conditions
            </Link>{' '}
            and{' '}
            <Link to="/privacy" className="text-accent underline underline-offset-2 hover:text-accent-light">
              Privacy Policy
            </Link>, including encrypted
            OAuth token storage (for the selected <span className="text-white/80">{selectedScope}</span> scope) and
            sending requested code diffs to NVIDIA NIM, Google Gemini, or Groq for analysis.
          </span>
        </label>

        <button
          onClick={handleLogin}
          disabled={loading || !consentAgreed}
          className="btn-accent w-full text-lg py-3.5 flex items-center justify-center gap-3 disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {loading ? (
            <div className="w-5 h-5 border-2 border-navy-900/30 border-t-navy-900 rounded-full animate-spin" />
          ) : (
            <svg className="w-6 h-6" fill="currentColor" viewBox="0 0 24 24">
              <path d="M12 0c-6.626 0-12 5.373-12 12 0 5.302 3.438 9.8 8.207 11.387.599.111.793-.261.793-.577v-2.234c-3.338.726-4.033-1.416-4.033-1.416-.546-1.387-1.333-1.756-1.333-1.756-1.089-.745.083-.729.083-.729 1.205.084 1.839 1.237 1.839 1.237 1.07 1.834 2.807 1.304 3.492.997.107-.775.418-1.305.762-1.604-2.665-.305-5.467-1.334-5.467-5.931 0-1.311.469-2.381 1.236-3.221-.124-.303-.535-1.524.117-3.176 0 0 1.008-.322 3.301 1.23.957-.266 1.983-.399 3.003-.404 1.02.005 2.047.138 3.006.404 2.291-1.552 3.297-1.23 3.297-1.23.653 1.653.242 2.874.118 3.176.77.84 1.235 1.911 1.235 3.221 0 4.609-2.807 5.624-5.479 5.921.43.372.823 1.102.823 2.222v3.293c0 .319.192.694.801.576 4.765-1.589 8.199-6.086 8.199-11.386 0-6.627-5.373-12-12-12z"/>
            </svg>
          )}
          {loading ? 'Signing in...' : 'Sign in with GitHub'}
        </button>

        {localDevAuth && (
          <button
            type="button"
            onClick={handleLocalLogin}
            disabled={loading}
            className="mt-3 w-full text-sm py-2.5 rounded-xl border border-accent/40 text-accent hover:bg-accent/10 disabled:opacity-50"
          >
            Local dev sign-in (Auth emulator, no GitHub)
          </button>
        )}

        <div className="mt-5 flex items-center justify-center gap-4 text-xs text-white/60">
          <Link to="/status" className="hover:text-white transition-colors">System Status</Link>
          <span>•</span>
          <a
            href="https://github.com/shubhranshumohanty2005-art/CodeSentinel/issues/new"
            target="_blank"
            rel="noopener noreferrer"
            className="hover:text-white transition-colors"
          >
            Report an Issue
          </a>
        </div>
      </motion.div>
    </div>
  );
}
