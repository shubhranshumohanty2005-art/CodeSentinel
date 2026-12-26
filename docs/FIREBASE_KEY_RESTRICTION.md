# Firebase Web API Key Restriction & Rules Verification

> **Summary:** GitHub Secret Scanning Alert `#1` (`google_api_key` in `frontend/.env.production`) flags the **Firebase Web SDK public API key** (`VITE_FIREBASE_API_KEY`). This key is **public by design** — it is embedded in every Vite client bundle so browsers can identify the Firebase project. **Do NOT rotate or revoke it blindly**, because rotating it without simultaneously updating Google Cloud Console, Vercel environment variables, and rebuilding the frontend breaks live authentication.

Instead, harden the key in **Google Cloud Console** with HTTP referrer and API allowlist restrictions, confirm the locked-down Firebase Security Rules below, and dismiss Alert `#1` with documented rationale.

---

## 1. Why Not Rotate It Blindly?

- Firebase Web API keys (`VITE_FIREBASE_API_KEY`) are **project identifiers**, not private credentials or service account keys. They ship publicly in the compiled JavaScript bundle served from Vercel (`https://code-sentinel-seven.vercel.app`).
- Authorization is enforced by **Firebase Auth**, **Firebase Security Rules** (Firestore and Realtime Database), and the **Django backend's Firebase Admin SDK token verification** — never by secrecy of the Web API key.
- Rotating the key immediately invalidates the active bundle in production and breaks GitHub login until the new key is copied into Vercel, local `.env` files, and redeployed.
- Restricting the existing key in place (HTTP referrers + API allowlist) prevents unauthorized third-party quota abuse or unintended API calls with zero downtime.

---

## 2. Restrict the Key in Google Cloud Console (Click-by-Click)

1. Open [Google Cloud Console](https://console.cloud.google.com/) and select project **`devlog-ai-a07cf`**.
2. Navigate to **APIs & Services** → **Credentials**.
3. Under **API keys**, click the Browser/Firebase API key matching `VITE_FIREBASE_API_KEY` (typically named *Browser key (auto created by Firebase)*).
4. Under **Set an application restriction**, select **Websites** (HTTP referrers).
5. Click **Add** under **Website restrictions** and add each referrer below:
   - `https://code-sentinel-seven.vercel.app/*`
   - `https://devlog-ai-a07cf.firebaseapp.com/*` *(required — `signInWithPopup` OAuth handler origin)*
   - `https://devlog-ai-a07cf.web.app/*` *(required — Firebase Hosting alternate auth handler origin)*
   - `https://*-shubhranshumohanty2005-arts-projects.vercel.app/*` *(optional — only needed for Vercel preview deployments)*
   - `http://localhost:5173/*` *(for local Vite development)*
   - `http://127.0.0.1:5173/*` *(for local Vite development)*
6. Under **API restrictions**, select **Restrict key** and check **only** the APIs required by the browser client:
   - **Identity Toolkit API** — required for Firebase Auth (`signInWithPopup`, session management)
   - **Token Service API** — required for Firebase Auth ID token refresh
   - **Cloud Firestore API** — *Note: CodeSentinel accesses Firestore exclusively server-side through the Django backend using the Firebase Admin SDK (the frontend does not import `firebase/firestore`). Only include this API if a future client feature directly uses the Firestore Web SDK.*
   - **Firebase Realtime Database API** *(keep enabled if live client RTDB job-status listeners are active)* — `frontend/src/firebase.js` currently subscribes via `firebase/database` (`onValue`) to `job_status/{uid}/{repoId}/{jobId}`.
   - **Firebase Installations API** *(optional — include only if Firebase SDK features requiring Installations are enabled)*
7. Click **Save** and wait **2–5 minutes** for the restrictions to propagate globally.
8. **Verify production:** open `https://code-sentinel-seven.vercel.app/login` in an incognito window, sign in with GitHub, open the dashboard, and confirm there are no `auth/api-key-*` or `API_KEY_HTTP_REFERRER_BLOCKED` errors in DevTools Console.

> **Rollback note:** If live sign-in or job-status updates show a blocked API error in DevTools Console after saving, return to **APIs & Services** → **Credentials**, add the missing API or referrer pattern from the error message, and click **Save**. Do not switch back to *Unrestricted* except briefly while diagnosing.

---

## 3. Dismiss GitHub Secret Scanning Alert `#1`

Once the restrictions above are saved and verified on production:

1. Go to the GitHub repository → **Security** → **Secret scanning** → **Alert #1**.
2. Click **Close as** and choose **`Used in tests`** (GitHub's UI offers options such as **`Used in tests`**, **`Revoked`**, and **`Won't fix`**; **`Won't fix`** is also appropriate if preferred for an intentionally public client identifier — document the reason clearly in the comment).
3. Paste the following comment before confirming:

```text
This alert flags the Firebase Web SDK public API key (VITE_FIREBASE_API_KEY) for GCP project devlog-ai-a07cf. Per Firebase documentation, Web API keys are public project identifiers embedded in browser bundles by design and do not grant privileged access. The key is now restricted in Google Cloud Console by HTTP referrer (production Vercel origin, optional preview wildcard, and localhost:5173 for local dev) and restricted to an explicit API allowlist (Identity Toolkit API, Token Service API, and active client Firebase services only). All Firestore access is server-mediated via the Django backend Admin SDK (infra/firestore.rules denies all direct client reads/writes), and Realtime Database access is locked down to owner read-only job_status nodes with all client writes and other paths denied (infra/database.rules.json).
```

---

## 4. Verified Security Rules Summary

No gaps were found during the audit of `infra/firestore.rules` and `infra/database.rules.json`.

### Cloud Firestore (`infra/firestore.rules`)

- **Policy:** `match /{document=**} { allow read, write: if false; }`
- **Effect:**
  - Denies **all unauthenticated** reads and writes across every path (`/users/*`, `/repos/*`, `/other/*`, etc.).
  - Denies **all authenticated direct client** reads and writes (even for the signed-in owner).
  - All Firestore reads/writes are mediated server-side by the Django backend using the Firebase Admin SDK (which bypasses Security Rules), protecting encrypted GitHub tokens, consent records, scopes, and audit/report documents from direct client access or tampering.

### Realtime Database (`infra/database.rules.json`)

- **Policy:**
  - Root: `".read": false`, `".write": false`
  - `job_status/$uid/$repoId/$jobId`: `".read": "auth != null && auth.uid === $uid"`, `".write": false`
- **Effect:**
  - Denies **all unauthenticated** reads and writes everywhere (including `job_status`, `presence`, and `/`).
  - Allows an authenticated user to **read only their own** `job_status/{uid}/{repoId}/{jobId}` node.
  - Denies reading parent nodes (`job_status/{uid}`, `job_status/{uid}/{repoId}`, `job_status`).
  - Denies **all client writes** to `job_status` (including the owner and nested children) and denies cross-user reads/writes.
  - Denies **all reads and writes** to `presence`, `/`, and any other path.

### Emulator Tests (`infra/rules.test.mjs`)

Automated rules verification runs in CI (`firebase-rules` job in `.github/workflows/ci.yml`) via:

```bash
npx --yes firebase-tools@15 emulators:exec --only firestore,database --project demo-codesentinel "node --test --test-force-exit --test-timeout=20000 infra/rules.test.mjs"
```

---

*Note: Never commit real API keys, service account JSON files, or secrets to this document or repository history.*
