import { useState, useEffect, useContext, createContext } from 'react';
import { onAuthStateChanged } from 'firebase/auth';
import { auth, signInWithGithub, logOut } from '../firebase';
import { createSession } from '../api/client';
import { prefetchRepos, clearReposCache } from './useRepos';
import { clearAllAiConsent } from '../utils/aiConsent';

const OAUTH_SCOPE_KEY = 'cs_oauth_scope';
const AuthContext = createContext(null);

function readStoredScope() {
  try {
    const saved = window.localStorage?.getItem(OAUTH_SCOPE_KEY);
    return saved === 'repo' ? 'repo' : 'public_repo';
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
    const scopeMode = requestedScope || oauthScope || 'public_repo';
    try {
      window.localStorage?.setItem(OAUTH_SCOPE_KEY, scopeMode);
    } catch {
      // Ignore storage errors
    }
    setOauthScope(scopeMode);

    const result = await signInWithGithub(scopeMode);
    try {
      await createSession(
        result.firebaseToken,
        result.githubToken,
        result.user.displayName || result.user.email || '',
        result.oauthScope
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

  const logout = async () => {
    clearReposCache();
    clearAllAiConsent();
    await logOut();
    setUser(null);
  };

  return (
    <AuthContext.Provider value={{ user, loading, oauthScope, login, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
}
