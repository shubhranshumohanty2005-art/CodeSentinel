// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useEffect } from 'react';
import { onAuthStateChanged } from 'firebase/auth';
import { auth, signInWithGithub, logOut, signInLocalDev, LOCAL_DEV_AUTH } from '../firebase';
import { createSession } from '../api/client';
import { prefetchRepos, clearReposCache } from './useRepos';
import { clearAllAiConsent } from '../utils/aiConsent';
import { AuthContext } from './authContext';

const OAUTH_SCOPE_KEY = 'cs_oauth_scope';
const ALLOWED_OAUTH_SCOPES = new Set(['public_repo', 'repo']);

function normalizeScopeMode(scope) {
  return ALLOWED_OAUTH_SCOPES.has(scope) ? scope : 'public_repo';
}

function readStoredScope() {
  try {
    const saved = window.localStorage?.getItem(OAUTH_SCOPE_KEY);
    return normalizeScopeMode(saved);
  } catch {
    return 'public_repo';
  }
}

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [loading, setLoading] = useState(true);
  const [oauthScope, setOauthScope] = useState(readStoredScope);

  useEffect(() => {
    const unsubscribe = onAuthStateChanged(auth, (firebaseUser) => {
      setUser(firebaseUser);
      setLoading(false);
      if (firebaseUser?.uid) {
        prefetchRepos(firebaseUser.uid);
      } else {
        clearReposCache();
      }
    });
    return () => unsubscribe();
  }, []);

  const login = async (requestedScope) => {
    const scopeMode = normalizeScopeMode(requestedScope || oauthScope);
    try {
      window.localStorage?.setItem(OAUTH_SCOPE_KEY, scopeMode);
    } catch {
      // Ignore storage errors
    }
    setOauthScope(scopeMode);

    const result = await signInWithGithub(scopeMode);
    const verifiedScope = normalizeScopeMode(result?.oauthScope || scopeMode);
    try {
      await createSession(
        result.firebaseToken,
        result.githubToken,
        result.user.displayName || result.user.email || '',
        verifiedScope
      );
      if (result.user?.uid) {
        clearReposCache();
        prefetchRepos(result.user.uid);
      }
    } catch (e) {
      console.warn('Session creation failed (backend may be unreachable):', e);
    }
    return result;
  };

  const loginLocalDev = async () => {
    // Local-only sign-in against the Auth emulator (no GitHub OAuth).
    const result = await signInLocalDev();
    if (LOCAL_DEV_AUTH && result?.user) {
      try {
        const firebaseToken = await result.user.getIdToken();
        await createSession(firebaseToken, '', result.user.email || 'dev@local.test', 'public_repo');
        clearReposCache();
        prefetchRepos(result.user.uid);
      } catch (e) {
        console.warn('Local dev session creation failed:', e);
      }
    }
    return result;
  };

  const logout = async () => {
    clearReposCache();
    clearAllAiConsent();
    await logOut();
    setUser(null);
  };

  return (
    <AuthContext.Provider
      value={{ user, loading, oauthScope, login, logout, loginLocalDev, localDevAuth: LOCAL_DEV_AUTH }}
    >
      {children}
    </AuthContext.Provider>
  );
}
