# CodeSentinel Backend Migration Checklist (Optional Upgrade -> Cloud Run Mumbai `asia-south1`)

> **Current Production Status (2026-12-04):** Backend cut over from Render Oregon (`codesentinel-backend-nk87`, retired/deleted) to **Render Free Singapore (`CodeSentinel-1` / `https://codesentinel-1-w52d.onrender.com`, `141.7 ms` warm p50)** paired with **Upstash Redis Mumbai (`ap-south-1`, `rediss://`)** and **UptimeRobot 5-minute keep-alive**. Follow steps 2+ below if/when upgrading from Render Free to Google Cloud Run (`asia-south1`, `--min-instances=1`).

1. **Provision Upstash Redis (Mumbai `ap-south-1` or Singapore `ap-southeast-1`)**
   - In the [Upstash Console](https://console.upstash.com/), create a Redis database in `ap-south-1` (closest to Cloud Run `asia-south1`) or `ap-southeast-1` with TLS enabled.
   - Copy the `rediss://default:<password>@<host>:6379` connection string.

2. **Run Cloud Shell Setup (`scripts/gcp-setup.sh`)**
   - Open [Google Cloud Shell](https://shell.cloud.google.com/), clone/pull the repo, upload `firebase-service-account.json` temporarily if using file upload, and run:
     ```bash
     bash scripts/gcp-setup.sh
     ```
   - Preview without making changes first via `bash scripts/gcp-setup.sh --dry-run`.
   - Remove any temporary `firebase-service-account.json` from Cloud Shell when finished.

3. **Set GitHub Repository Variables (`scripts/setup-github-vars.ps1`)**
   - Copy `.env.deploy.example` to `.env.deploy` (gitignored).
   - Paste `GCP_PROJECT_ID`, `GCP_WIF_PROVIDER`, `GCP_WIF_SERVICE_ACCOUNT`, `FIREBASE_PROJECT_ID`, and `FIREBASE_RTDB_URL` printed by `gcp-setup.sh`.
   - Push them to GitHub Actions:
     ```powershell
     .\scripts\setup-github-vars.ps1
     ```

4. **Deploy Backend to Cloud Run**
   ```powershell
   gh workflow run deploy-cloud-run.yml
   gh run watch
   ```

5. **Verify Cloud Run Deep Health Endpoint**
   - Note the `*.run.app` service URL printed in the deploy workflow output and verify both Redis and Firebase are healthy:
     ```powershell
     curl.exe -s "https://<YOUR-CLOUD-RUN-HOST>/api/health?deep=true"
     ```
   - Expected: HTTP `200` with `"redis":{"status":"ok",...}` and `"firebase":{"status":"ok",...}`.
   - Update `.env.deploy` with `BACKEND_HEALTH_URL=https://<YOUR-CLOUD-RUN-HOST>/api/health` and `MIN_INSTANCES_ENABLED=true`, then re-run `.\scripts\setup-github-vars.ps1`.

6. **Update Vercel Frontend API URL**
   - In Vercel Dashboard -> Project `CodeSentinel` -> **Settings > Environment Variables**, set `VITE_API_BASE_URL` to `https://<YOUR-CLOUD-RUN-HOST>/api` (Production), then trigger a Production redeploy.

7. **Verify Firebase & GitHub OAuth Domains**
   - Firebase Console -> **Authentication > Settings > Authorized domains**: ensure `code-sentinel-seven.vercel.app` is listed.
   - GitHub Developer Settings -> OAuth App: confirm the Authorization callback URL matches your Firebase Auth handler (`https://<FIREBASE_AUTH_DOMAIN>/__/auth/handler`).

8. **Benchmark Cloud Run vs Render**
   ```powershell
   node scripts/bench.mjs --url https://<YOUR-CLOUD-RUN-HOST>/api --runs 20
   node scripts/playwright-perf.mjs --url https://code-sentinel-seven.vercel.app --storage-state auth.json --network both
   ```

9. **Retire Render After 24 Hours of Clean Traffic**
   - Once Cloud Run logs, error rates, and `/api/health?deep=true` remain clean for 24 hours, suspend or delete `codesentinel-backend` and `codesentinel-redis` in the Render Dashboard.
