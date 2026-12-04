# External Keep-Alive Setup for Render Free (`codesentinel-backend-nk87`)

GitHub Actions scheduled workflows on free runners can be delayed by 5–13+ hours (or skipped), whereas Render Free spins down web services after **15 minutes** of inbound inactivity (~35 s cold start on the next request).

Use one of the free external HTTP monitors below as your **primary** 5-minute pinger while still on Render Free, and keep [keep-alive.yml](../.github/workflows/keep-alive.yml) enabled as a **secondary** pinger/smoke check.

> **Note:** An external pinger reduces sleep frequency during active windows, but Render Free can still restart instances or exhaust monthly free hours; the permanent fix is migrating to Cloud Run (`asia-south1`, `--min-instances=1`) via [migrate-checklist.md](./migrate-checklist.md).

---

## Option A: UptimeRobot (Recommended)

1. Sign in at [uptimerobot.com](https://uptimerobot.com/) -> **Dashboard** -> click **+ New Monitor**.
2. Set **Monitor Type** to **HTTP(s)**.
3. **Friendly Name**: `CodeSentinel Backend Health`
4. **URL (or IP)**:
   ```
   https://codesentinel-backend-nk87.onrender.com/api/health
   ```
5. **Monitoring Interval**: `5 minutes` (minimum on free tier).
6. Expand **Advanced Settings** -> **HTTP Method**: `GET` (or `HEAD` — `GET` ensures the full WSGI handler responds).
7. **Expected HTTP Status Codes**: `200` (`Status Codes Up: 200`).
8. **Request Timeout**: `30 seconds` (or `60 seconds` if configurable on your plan so a rare cold wake completes).
9. Under **Alert Contacts**, check your email (or Slack/Discord webhook) so you receive failure alerts if Render returns non-`200` or times out.
10. Click **Create Monitor**.

---

## Option B: cron-job.org

1. Sign in at [console.cron-job.org](https://console.cron-job.org/) -> **Cronjobs** -> click **CREATE CRONJOB**.
2. **Title**: `CodeSentinel Keep-Alive`
3. **URL**:
   ```
   https://codesentinel-backend-nk87.onrender.com/api/health
   ```
4. **Execution schedule**: select **Every 5 minute(s)**.
5. Expand **ADVANCED** -> **Request method**: `GET`, **Request timeout**: `30` seconds (max allowed on free tier).
6. Under **Notify me when**, check **execution of the cronjob fails** (HTTP status >= 400 or timeout -> sends alert email).
7. Click **CREATE**.

---

## After Migrating to Cloud Run (`--min-instances=1`)

Once traffic is cut over to Cloud Run Mumbai (`asia-south1`):
1. Pause/delete the UptimeRobot or cron-job.org monitor so it no longer hits Render.
2. Set GitHub repository variables `BACKEND_HEALTH_URL` (new Cloud Run `/api/health`) and `MIN_INSTANCES_ENABLED=true` so [keep-alive.yml](../.github/workflows/keep-alive.yml) switches to a daily + manual smoke check.
