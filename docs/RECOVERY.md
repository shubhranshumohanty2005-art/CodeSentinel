<!-- Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved. -->
<!-- Proprietary and confidential. See LICENSE and TERMS.md. -->

# CodeSentinel Disaster Recovery & Rotation Runbook

This runbook covers automated Firestore backups, point-in-time archive restoration,
secret rotation across all runtime providers, and instant rollback for bad deploys.

---

## 1. Firestore Backup Schedule & Coverage

### Automated Workflow
- Workflow: [`.github/workflows/firestore-backup.yml`](../.github/workflows/firestore-backup.yml)
- Script: [`scripts/backup-firestore.py`](../scripts/backup-firestore.py)
- Schedule: **Weekly on Sundays at 04:00 UTC** (`0 4 * * 0`), plus manual `workflow_dispatch`.
- Storage: Written exclusively to `$RUNNER_TEMP/firestore-backup-<timestamp>.json.gz` (never inside the git tree) and uploaded as a **private GitHub Actions artifact** with **30-day retention**.

### Collections Backed Up
The script exports the real Firestore schema defined in `backend/apps/core/firestore_client.py` recursively (including any future nested subcollections):

| Top-level Collection | Nested Subcollections |
| --- | --- |
| `users` | `repos`, `consent_records`, `repo_data` -> `pr_reviews`, `security_scans`, `dep_health`, `coverage_gaps`, `breaking_changes`, `docs`, `triage`, `tests`, `health_reports` |
| `repos` *(legacy unscoped fallback)* | `pr_reviews`, `security_scans`, `dep_health`, `coverage_gaps`, `breaking_changes`, `docs`, `triage`, `tests`, `health_reports` |

> **Security note:** `users/{uid}.githubTokenEncrypted` is Fernet/MultiFernet encrypted at rest.
> Without `--exclude-secrets`, the ciphertext is included so restored users keep working GitHub
> connections (provided `FIELD_ENCRYPTION_KEY` is retained). Never commit, share, or paste backup
> archives into public channels.

### Enabling Automated Backups
1. In **Google Cloud Console -> IAM & Admin -> Service Accounts**, create a dedicated read-only backup service account (for example `codesentinel-backup@devlog-ai-a07cf.iam.gserviceaccount.com`).
2. Grant the minimal role **`roles/datastore.viewer`** (read-only Firestore access; do not grant editor or admin).
3. Generate a JSON key for that service account and save it directly into **GitHub -> Settings -> Secrets and variables -> Actions -> Repository secrets** as:
   - `FIREBASE_BACKUP_SA_JSON`
4. Delete the downloaded JSON key from your local machine.
5. Verify by running **Actions -> Firestore Weekly Backup -> Run workflow** with `dry_run: true`. Confirm document counts print cleanly and no secret values appear in logs.

### Optional Private GCS Bucket Archival (Long-Term Retention)
GitHub Actions artifacts expire after 30 days. For longer retention (90–365 days):
1. Create a **private** GCS bucket with **Uniform bucket-level access**, **Object Versioning**, and a lifecycle rule deleting versions older than your retention target.
2. Grant the backup service account `roles/storage.objectCreator` on that bucket only.
3. Set the repository variable `GCS_BACKUP_BUCKET` (bucket name only, no `gs://` prefix).
4. Add a SHA-pinned upload step (e.g., `google-github-actions/auth` + `google-github-actions/upload-cloud-storage`) in `.github/workflows/firestore-backup.yml` replacing the notice step.

---

## 2. Firestore Restore Procedure

> [!WARNING]
> Always test restores against a **staging Firebase project** or run a dry-run validation first.
> Full restores overwrite documents at matching paths.

### Step 1: Retrieve & Validate Archive
1. Download `firestore-backup-<run_id>.zip` from the GitHub Actions run artifact tab (or from your private GCS bucket).
2. Extract the `.json.gz` file to a secure temporary directory (outside the git repo).
3. Validate gzip integrity and inspect metadata/counts **without printing document contents**:
   ```bash
   python - <<'PY'
   import gzip, json
   path = "firestore-backup-YYYYMMDDTHHMMSSZ.json.gz"
   with gzip.open(path, "rt", encoding="utf-8") as fh:
       archive = json.load(fh)
   print(json.dumps(archive["metadata"], indent=2))
   PY
   ```
4. Confirm `metadata.schemaVersion == 1`, expected `metadata.counts`, and whether `metadata.excludeSecrets` is `false` (if `true`, users will need to reconnect GitHub after restore because `githubTokenEncrypted` was redacted).

### Step 2: Dry-Run / Selective Restore / Full Restore
Use the following restore script against the target Firebase project. Set `TARGET_USER_UID` to restore a single user, or leave unset for a full restore. Keep `DRY_RUN = True` first to verify operation counts.

```python
# Run in a secure local shell with firebase-admin installed.
# Set GOOGLE_APPLICATION_CREDENTIALS to a short-lived restore SA key (roles/datastore.user).
import base64, datetime as dt, gzip, json, os
import firebase_admin
from firebase_admin import firestore

ARCHIVE_PATH = os.environ["BACKUP_ARCHIVE_PATH"]
TARGET_USER_UID = os.environ.get("TARGET_USER_UID")  # Optional: selective single-user restore
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"

firebase_admin.initialize_app()
db = firestore.client()


def deserialize(value):
    if isinstance(value, dict):
        tag = value.get("__type__")
        if tag == "datetime":
            return dt.datetime.fromisoformat(value["value"])
        if tag == "date":
            return dt.date.fromisoformat(value["value"])
        if tag == "bytes":
            return base64.b64decode(value["base64"])
        if tag == "geopoint":
            return firestore.GeoPoint(value["latitude"], value["longitude"])
        if tag == "ref":
            return db.document(value["path"])
        return {k: deserialize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [deserialize(v) for v in value]
    return value


batch = db.batch()
ops = 0
total = 0


def commit_if_needed(force=False):
    global batch, ops
    if not DRY_RUN and ops and (force or ops >= 400):
        batch.commit()
        batch = db.batch()
        ops = 0


def restore_collection(coll_ref, docs_map):
    global ops, total
    for doc_id, node in docs_map.items():
        doc_ref = coll_ref.document(doc_id)
        fields = deserialize(node["fields"])
        total += 1
        if not DRY_RUN:
            batch.set(doc_ref, fields, merge=True)
            ops += 1
            commit_if_needed()
        for sub_name, sub_docs in node.get("subcollections", {}).items():
            restore_collection(doc_ref.collection(sub_name), sub_docs)


with gzip.open(ARCHIVE_PATH, "rt", encoding="utf-8") as fh:
    archive = json.load(fh)

for coll_name, docs_map in archive["data"].items():
    if TARGET_USER_UID:
        if coll_name != "users" or TARGET_USER_UID not in docs_map:
            continue
        docs_map = {TARGET_USER_UID: docs_map[TARGET_USER_UID]}
    restore_collection(db.collection(coll_name), docs_map)

commit_if_needed(force=True)
print(f"restore complete dry_run={DRY_RUN} docs={total}")
```

### Step 3: Post-Restore Cleanup
1. Flush stale L2 Redis caches (`gh_enc_tok:*`, `repos_swr:*`, `ai_cache:*`) from Upstash console or `FLUSHDB` on your Redis DB if restoring older data.
2. Delete the temporary restore service account key in Google Cloud IAM and remove the local archive copy.
3. Verify `/api/health`, sign in with a test account, and inspect dashboard reports.

---

## 3. Secret Rotation Procedures

Never print, commit, or paste secret values into tickets or chat. Rotate immediately if any secret is suspected leaked.

### 3.1 Render Backend (`CodeSentinel-1`)

#### `DJANGO_SECRET_KEY`
- **Impact:** Invalidates Django signed cookies/sessions and changes the fallback HMAC signing key for client integrity tokens (if `CLIENT_INTEGRITY_SECRET` is unset).
- **Procedure:**
  1. Generate a strong replacement:
     ```bash
     python -c "import secrets; print(secrets.token_urlsafe(50))"
     ```
  2. Update `DJANGO_SECRET_KEY` in **Render Dashboard -> CodeSentinel-1 -> Environment**.
  3. Trigger a redeploy and verify `/api/health` returns HTTP `200`.

#### `FIELD_ENCRYPTION_KEY` (CRITICAL — Read Before Rotating)
> [!CAUTION]
> Replacing `FIELD_ENCRYPTION_KEY` with a single new key **permanently breaks decryption** of all
> existing `users/{uid}.githubTokenEncrypted` values in Firestore! Users would have to reconnect
> GitHub unless you perform the zero-downtime `MultiFernet` rotation below.

CodeSentinel's `backend/apps/core/firestore_client.py` supports comma-separated **`MultiFernet`** keys (first key encrypts new values; all keys decrypt existing values):
1. Generate a new Fernet key:
   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
2. Set `FIELD_ENCRYPTION_KEY=<NEW_KEY>,<OLD_KEY>` in Render Environment and redeploy.
   - New logins/token writes encrypt with `<NEW_KEY>`.
   - Existing tokens continue to decrypt with `<OLD_KEY>`.
3. Take a fresh Firestore backup first, then re-encrypt every stored `users/{uid}.githubTokenEncrypted` using `<NEW_KEY>`:
   ```python
   # Run in backend shell with FIELD_ENCRYPTION_KEY="<NEW_KEY>,<OLD_KEY>" configured.
   from cryptography.fernet import Fernet, MultiFernet
   import os
   from apps.core.firestore_client import _get_firestore_client

   keys = [k.strip().encode() for k in os.environ["FIELD_ENCRYPTION_KEY"].split(",") if k.strip()]
   mf = MultiFernet([Fernet(k) for k in keys])
   db = _get_firestore_client()

   rotated = 0
   for doc in db.collection("users").stream():
       enc = (doc.to_dict() or {}).get("githubTokenEncrypted")
       if not enc:
           continue
       new_enc = mf.rotate(enc.encode()).decode()
       doc.reference.set({"githubTokenEncrypted": new_enc}, merge=True)
       rotated += 1
   print(f"re-encrypted {rotated} user token(s)")
   ```
4. Flush Redis `gh_enc_tok:*` keys so L2 cache holds only re-encrypted values.
5. Update `FIELD_ENCRYPTION_KEY=<NEW_KEY>` (drop `<OLD_KEY>`) in Render and redeploy.
6. Confirm an existing user can still list repos and trigger a PR action.

#### `GITHUB_WEBHOOK_SECRET`
1. Generate a new random secret:
   ```bash
   python -c "import secrets; print(secrets.token_hex(32))"
   ```
2. Update `GITHUB_WEBHOOK_SECRET` in **Render -> Environment** and redeploy.
3. Update the matching webhook secret on GitHub repository/app webhook settings immediately afterwards (brief mismatch window returns `403`).
4. Redeliver a recent ping/webhook event in GitHub and confirm HTTP `200`.

#### `CLIENT_INTEGRITY_SECRET`
1. Generate a new random secret (`secrets.token_urlsafe(48)`).
2. Update `CLIENT_INTEGRITY_SECRET` in **Render -> Environment** and redeploy.
3. Active clients holding old HMAC tokens (TTL: `CLIENT_INTEGRITY_TTL_SECONDS`, default 15 min) automatically refresh or receive a new token on next page load.

#### AI Provider Keys (`NVIDIA_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`)
1. Generate a new key in the respective provider console (NVIDIA Build / Google AI Studio / Groq Console).
2. Update the variable in **Render -> Environment** and redeploy.
3. Run a smoke test for an AI-backed endpoint and confirm `aiProvider` succeeds.
4. Revoke the old key in the provider console.

### 3.2 Firebase / Google Cloud

#### Service Account Keys (`FIREBASE_ADMIN_SDK_JSON` and `FIREBASE_BACKUP_SA_JSON`)

| Secret | Service Account | Role | Current Key ID | Created | Next Rotation (90 days) |
| --- | --- | --- | --- | --- | --- |
| `FIREBASE_BACKUP_SA_JSON` | `codesentinel-backup@devlog-ai-a07cf.iam.gserviceaccount.com` | `roles/datastore.viewer` | `2b05f852650c2da6cd64f2e8d018a748b5235435` | `2026-12-20` | **`2027-03-20`** |

Automated monthly reminder: `.github/workflows/rotate-reminder.yml` opens an `ops`-labeled issue when the key is `>= 80` days old (`<= 10` days left).

**One-command rotation (recommended):**
```powershell
node scripts/rotate-backup-key.js
```
*(Creates a new key in temp dir, updates `FIREBASE_BACKUP_SA_JSON` via stdin, deletes the local temp file, runs `firestore-backup.yml` to confirm, deletes the old key only after backup succeeds, and updates this table.)*

**Manual fallback:**
1. In **Google Cloud Console -> IAM & Admin -> Service Accounts**, open the target service account (`firebase-adminsdk-...` or `codesentinel-backup`).
2. **Keys -> Add Key -> Create new key (JSON)**.
3. Update `FIREBASE_ADMIN_SDK_JSON` on Render (and redeploy) or `FIREBASE_BACKUP_SA_JSON` on GitHub Actions Secrets.
4. Verify:
   - Runtime key: hit `/api/health` and confirm Firebase Auth + Firestore reads succeed.
   - Backup key: trigger `workflow_dispatch` with `dry_run: true`.
5. Return to **Keys**, **Disable** the old key first (confirm no errors for 24h), then **Delete** it permanently.

#### Firebase Web API Key Restriction Check
The frontend `VITE_FIREBASE_API_KEY` is public by design, so verify Google Cloud API restrictions periodically:
1. Open **Google Cloud Console -> APIs & Services -> Credentials**.
2. Inspect the browser API key used by `frontend/.env.production`.
3. Confirm **Application restrictions** is set to **Websites (HTTP referrers)**:
   - `https://code-sentinel-seven.vercel.app/*`
   - `http://localhost:5173/*` *(only if local dev requires it)*
4. Confirm **API restrictions** allows only required Firebase APIs (Identity Toolkit, Token Service, Firebase Installations, Realtime Database/Firestore as needed).
5. If leaked alongside misconfigured restrictions, rotate the key in GCP, update Vercel env vars (`VITE_FIREBASE_API_KEY`), redeploy, and revoke the old key.

### 3.3 GitHub Secrets & Tokens
- **OAuth App Client Secret (`GITHUB_CLIENT_SECRET`):**
  1. **GitHub -> Settings -> Developer settings -> OAuth Apps -> CodeSentinel -> Generate a new client secret**.
  2. Update `GITHUB_CLIENT_SECRET` in Render and redeploy.
  3. Test GitHub OAuth connect flow end-to-end.
  4. Delete the old client secret in GitHub.
- **Webhook Secret (`GITHUB_WEBHOOK_SECRET`):** See section 3.1 above.
- **Personal Access Tokens (PATs):** Revoke compromised PATs immediately under **GitHub -> Settings -> Developer settings -> Tokens**, issue scoped fine-grained replacements, and update any local/CI consumer secrets.

### 3.4 Upstash Redis (`REDIS_URL`, `UPSTASH_REDIS_REST_URL`, `UPSTASH_REDIS_REST_TOKEN`)
Redis holds **ephemeral** cache, rate-limit, and encrypted-token L2 entries only (Firestore is the system of record).
1. In **Upstash Console -> CodeSentinel Redis DB -> Details**, reset the database password / rotate REST token.
2. Update `REDIS_URL`, `UPSTASH_REDIS_REST_URL`, and `UPSTASH_REDIS_REST_TOKEN` in Render Environment.
3. Trigger a Render redeploy (rate limits and caches repopulate automatically with zero data loss).
4. Verify Redis connectivity via `/api/health`.
- **Redis Cloud Free (active store):** 30 MB RAM, 30 connections, 100 ops/sec, 5 GB/mo bandwidth, ephemeral; to rotate credentials, regenerate the default user password in Redis Cloud and update `REDIS_URL` on Render (removing `UPSTASH_REDIS_REST_*` if set) — flushing resets rate-limit windows, daily budget/usage/provider quota caches, SSE slots, batch locks, and L2 caches only.

---

## 4. Bad Deploy Rollback Procedures

### 4.1 Render Backend Rollback (`CodeSentinel-1`)

#### Option A: Render Dashboard (Fastest)
1. Open **Render Dashboard -> Services -> `CodeSentinel-1` -> Events / Deploys**.
2. Locate the last known-good **Live** deploy.
3. Click **`...` -> Rollback to this deploy**.
4. Wait for the health check (`/api/health`) to turn green (typically < 2 minutes).

#### Option B: Render API
```bash
# Requires RENDER_API_KEY, SERVICE_ID, and known-good DEPLOY_ID.
curl -fsS -X POST \
  "https://api.render.com/v1/services/${SERVICE_ID}/rollback" \
  -H "Authorization: Bearer ${RENDER_API_KEY}" \
  -H "Content-Type: application/json" \
  -d "{\"deployId\": \"${DEPLOY_ID}\"}"
```
*(If a breaking environment variable change caused the outage, revert the env var first in Dashboard before rolling back.)*

### 4.2 Vercel Frontend Rollback (`code-sentinel-seven.vercel.app`)

#### Option A: Vercel Dashboard (Fastest)
1. Open **Vercel Dashboard -> CodeSentinel project -> Deployments**.
2. Find the previous healthy **Production** deployment.
3. Click **`...` -> Instant Rollback** (or **Promote to Production**).
4. Traffic switches instantly at the edge without waiting for a rebuild.

#### Option B: Vercel CLI
```bash
# Roll back production to the previous ready deployment:
vercel rollback --yes

# Or promote a specific deployment URL:
vercel promote https://<previous-deployment>.vercel.app --yes
```

---

## 5. Post-Incident Verification Checklist

- [ ] `GET https://<render-host>/api/health` returns HTTP `200` with healthy dependency checks.
- [ ] Frontend loads cleanly at `https://code-sentinel-seven.vercel.app` with no console/CSP errors.
- [ ] Firebase sign-in and an authenticated dashboard load succeed.
- [ ] Connected GitHub repo listing and webhook ping succeed.
- [ ] Redis cache/rate-limit operations succeed (no repeated fallback warnings in logs).
- [ ] No secret values appeared in Render logs, Vercel logs, or GitHub Actions logs.
- [ ] Old/compromised keys and temporary restore artifacts have been permanently deleted.
