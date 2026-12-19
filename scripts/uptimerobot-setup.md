# UptimeRobot Free-Plan Monitoring & Public Status Page Setup

Use [UptimeRobot](https://uptimerobot.com/) (Free plan: up to 50 monitors, 5-minute check interval, public status page) alongside [prod-monitor.yml](../.github/workflows/prod-monitor.yml) (30-minute deep checks + automated GitHub incident issues) and [keepalive-external.md](./keepalive-external.md).

---

## 1. Keep the Existing 5-Minute Backend `/api/health` Monitor

Retain the existing HTTP(s) keep-alive monitor so Render Free stays warm during active periods and alerts on HTTP outages:

- **Monitor Type**: `HTTP(s)`
- **Friendly Name**: `CodeSentinel Backend Health`
- **URL (or IP)**: `https://codesentinel-1-w52d.onrender.com/api/health`
- **Monitoring Interval**: `5 minutes` (free-plan minimum)
- **HTTP Method**: `GET` (ensures the full Django/WSGI handler responds)
- **Expected HTTP Status Codes**: `200`
- **Request Timeout**: `30 seconds` (or highest allowed on your free account to absorb cold wakes)

---

## 2. Add an HTTPS Monitor for the Vercel Frontend

Monitor the live React/Vite frontend served on Vercel:

1. Sign in to the UptimeRobot dashboard -> click **+ New Monitor**.
2. **Monitor Type**: `HTTP(s)`
3. **Friendly Name**: `CodeSentinel Frontend (Vercel)`
4. **URL (or IP)**:
   ```text
   https://code-sentinel-seven.vercel.app
   ```
5. **Monitoring Interval**: `5 minutes`
6. **Advanced Settings** -> **HTTP Method**: `GET` -> **Expected HTTP Status Codes**: `200`.
7. Under **Alert Contacts**, select your notification channel(s) (email, Slack, or Discord webhook).
8. Click **Create Monitor**.

---

## 3. Add a Keyword Monitor for Backend `"healthy"` JSON Status

A standard HTTP monitor only checks status codes; a Keyword monitor also verifies the JSON body reports `"healthy"` (catching `"degraded"` responses):

1. Click **+ New Monitor**.
2. **Monitor Type**: `Keyword`
3. **Friendly Name**: `CodeSentinel Backend Health (Keyword)`
4. **URL (or IP)**:
   ```text
   https://codesentinel-1-w52d.onrender.com/api/health
   ```
5. **Keyword**:
   ```text
   "healthy"
   ```
6. **Alert When**: `Keyword Not Exists` (alerts if the response is unreachable or does not contain `"healthy"`).
7. **Monitoring Interval**: `5 minutes`
8. **Advanced Settings** -> **HTTP Method**: `GET` -> **Request Timeout**: `30 seconds`.
9. Attach your **Alert Contacts** and click **Create Monitor**.

> **Note on Render Free cold starts:** Render Free sleeps after 15 minutes of inactivity (~30–60s cold wake). While the 5-minute monitor normally keeps it warm, an occasional restart or timeout can cause a transient alert. The GitHub Actions workflow [prod-monitor.yml](../.github/workflows/prod-monitor.yml) uses a 4-attempt retry loop with 20s backoff before opening a GitHub incident issue.

---

## 3b. Add a Deep Health Monitor (`/api/health?deep=true`)

In addition to the lightweight liveness checks above, add a deep monitor that verifies **both Redis and Firebase** connectivity every 5 minutes:

1. Click **+ New Monitor**.
2. **Monitor Type**: `Keyword`
3. **Friendly Name**: `CodeSentinel Backend Deep Health`
4. **URL (or IP)**:
   ```text
   https://codesentinel-1-w52d.onrender.com/api/health?deep=true
   ```
5. **Keyword**: `"healthy"` (**Alert When**: `Keyword Not Exists`)
6. **Monitoring Interval**: `5 minutes`
7. **Request Timeout**: `30 seconds`
8. **Alert Threshold / Consecutive Failures**: under **Alert Contacts / Notifications** (or **Integrations & Team**), configure alerts to trigger after **2 consecutive failures** (or `5–10 minutes` down) so a single Render cold-start blip does not page you. *(This hits `12 req/hour`, comfortably under the `15/min` `health_deep` cap.)*
9. Click **Create Monitor**.

---

## 4. Create a Free UptimeRobot Public Status Page

Expose live uptime metrics publicly without adding backend load:

1. In the left sidebar of UptimeRobot, click **Status Pages** -> **+ Add Status Page** (or **Create Status Page**).
2. **Name**: `CodeSentinel Status`
3. **Monitors to Display**: select all three monitors:
   - `CodeSentinel Frontend (Vercel)`
   - `CodeSentinel Backend Health`
   - `CodeSentinel Backend Health (Keyword)`
4. **Access / Visibility**: select **Public** (available on the free plan; custom domain CNAME is optional/paid, so use the default `stats.uptimerobot.com/...` URL on the free tier).
5. **Sort Order / Display**: choose **Show uptime percentages** and **Show 24h/7d/30d history** so users can distinguish transient cold starts from extended downtime.
6. Click **Create Status Page** and publish it at the live free public URL:
   - **Public Status Page URL**: `https://stats.uptimerobot.com/hn7iVIOolF`
   - **Included Monitors**: `CodeSentinel Backend Health`, `CodeSentinel Backend Health (Keyword)`, `CodeSentinel Frontend (Vercel)`

---

## 5. Verification Checklist

- [x] `CodeSentinel Backend Health` shows `Up` (`HTTP 200`) every 5 minutes.
- [x] `CodeSentinel Frontend (Vercel)` shows `Up` (`HTTP 200`).
- [x] `CodeSentinel Backend Health (Keyword)` matches `"healthy"` in the JSON response.
- [x] Public Status Page (`https://stats.uptimerobot.com/hn7iVIOolF`) opens cleanly in an incognito browser tab and lists all three monitors.
- [ ] If migrating to Cloud Run (`--min-instances=1`) later, update the backend monitor URLs per [migrate-checklist.md](./migrate-checklist.md).
