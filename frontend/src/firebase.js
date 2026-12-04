import { initializeApp } from 'firebase/app';
import { getAuth, GithubAuthProvider, signInWithPopup, signOut } from 'firebase/auth';
import { getDatabase, ref, onValue, set, onDisconnect, serverTimestamp } from 'firebase/database';

const firebaseConfig = {
  apiKey: import.meta.env.VITE_FIREBASE_API_KEY,
  authDomain: import.meta.env.VITE_FIREBASE_AUTH_DOMAIN,
  projectId: import.meta.env.VITE_FIREBASE_PROJECT_ID,
  storageBucket: import.meta.env.VITE_FIREBASE_STORAGE_BUCKET,
  messagingSenderId: import.meta.env.VITE_FIREBASE_MESSAGING_SENDER_ID,
  appId: import.meta.env.VITE_FIREBASE_APP_ID,
  databaseURL: import.meta.env.VITE_FIREBASE_RTDB_URL,
};

const app = initializeApp(firebaseConfig);
export const auth = getAuth(app);
export const rtdb = getDatabase(app);

export const OAUTH_SCOPE_MODES = {
  public_repo: {
    id: 'public_repo',
    label: 'Public repos only (Recommended minimum)',
    scopes: ['read:user', 'public_repo'],
    description:
      'Default least-privilege mode: read public repos for PR review, docs, bug triage, test generation, and repo health; optionally post PR comments, apply labels, or commit docs/tests to public repos you have write access to. Private repos stay inaccessible.',
  },
  repo: {
    id: 'repo',
    label: 'Full repository access (Public & Private)',
    scopes: ['read:user', 'repo'],
    description:
      'Optional elevated scope required to list, analyze, post PR reviews, apply labels, or commit generated docs/tests on private repositories (grants read/write access across public and private repos).',
  },
};

export async function signInWithGithub(scopeMode = 'public_repo') {
  const mode = OAUTH_SCOPE_MODES[scopeMode] ? scopeMode : 'public_repo';
  const provider = new GithubAuthProvider();
  for (const scope of OAUTH_SCOPE_MODES[mode].scopes) {
    provider.addScope(scope);
  }
  provider.setCustomParameters({ allow_signup: 'true' });

  try {
    const result = await signInWithPopup(auth, provider);
    const credential = GithubAuthProvider.credentialFromResult(result);
    const githubToken = credential?.accessToken;
    const user = result.user;

    return {
      user,
      githubToken,
      oauthScope: mode,
      firebaseToken: await user.getIdToken(),
    };
  } catch (error) {
    console.error('GitHub sign-in failed:', error);
    throw error;
  }
}

export async function logOut() {
  await signOut(auth);
}

export async function getIdToken(forceRefresh = false) {
  if (!auth.currentUser && typeof auth.authStateReady === 'function') {
    await auth.authStateReady();
  }
  return auth.currentUser?.getIdToken(forceRefresh);
}

// Realtime Database helpers (uid-scoped job_status)
export function subscribeToJobStatus(uid, repoId, jobId, callback) {
  if (!uid || !repoId || !jobId) return () => {};
  const jobRef = ref(rtdb, `job_status/${uid}/${repoId}/${jobId}`);
  return onValue(jobRef, (snapshot) => {
    callback(snapshot.val());
  });
}

export function setupPresence(repoId, uid) {
  if (!repoId || !uid) return () => {};
  const presenceRef = ref(rtdb, `presence/${repoId}/${uid}`);
  set(presenceRef, {
    online: true,
    lastActive: serverTimestamp(),
  });

  onDisconnect(presenceRef).remove();

  return () => {
    set(presenceRef, null);
  };
}

export function subscribeToPresence(repoId, callback) {
  const presenceRef = ref(rtdb, `presence/${repoId}`);
  return onValue(presenceRef, (snapshot) => {
    callback(snapshot.val() || {});
  });
}
