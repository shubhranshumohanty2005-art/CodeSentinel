# Security Policy

## Supported Versions

Security fixes are applied to `main` and the latest tagged release:

| Version | Supported |
| --- | --- |
| `1.4.x` (Latest) | ✅ Supported |
| `main` branch | ✅ Supported |
| `< 1.4.0` | ❌ Unsupported |

---

## Reporting a Vulnerability

**Please do NOT open public GitHub issues for security vulnerabilities.**

Report vulnerabilities privately using GitHub's **Private Vulnerability Reporting** form:

- https://github.com/shubhranshumohanty2005-art/CodeSentinel/security/advisories/new

### What to Include

- Affected component, route, or file path (e.g., `/api/security-scan/`, `backend/apps/core/firebase_auth.py`, `infra/firestore.rules`)
- Clear reproduction steps or a minimal proof-of-concept (PoC)
- Security impact assessment (e.g., auth bypass, cross-user IDOR, token/secret exposure, XSS/CSRF/CSP bypass)
- Any suggested remediation if known

Do **not** include live user credentials, real GitHub OAuth tokens, or Firebase service account keys in your report.

---

## Response Targets

| Severity | Initial Acknowledgment | Target Fix / Advisory |
| --- | --- | --- |
| Critical | Within 3 days | Within 7 days |
| High | Within 3 days | Within 14 days |
| Medium | Within 3 days | Within 30 days |
| Low | Within 3 days | Within 60 days |

---

## Scope

In scope:
- Frontend web application (`frontend/` hosted on Vercel Hobby)
- Backend Django REST API (`backend/` hosted on Render Free)
- All 9 CodeSentinel analyzer & AI features, SSE streaming/job status endpoints, and caching layers
- Firestore & Realtime Database security rules (`infra/firestore.rules`, `infra/database.rules.json`)

Out of scope:
- Volumetric/DoS traffic or brute-force exhaustion against hosted free-tier infrastructure (Render Free `512 MB` / `0.1 CPU`, Upstash Free Redis, Vercel Hobby, Firebase Spark, or free AI provider quotas)
- Social engineering, phishing, or physical attacks
- Vulnerabilities in third-party services outside CodeSentinel's repository code (report those upstream to the respective vendor)

---

## Safe Harbor

We support good-faith security research conducted responsibly against local setups or non-destructive verification paths:

- Keep testing focused on demonstrating impact without accessing, modifying, or exfiltrating other users' data.
- Avoid automated high-rate scanning against live free-tier deployments.
- Allow reasonable time for triage and remediation before public disclosure.

Researchers following these guidelines will not face legal action from project maintainers for good-faith reports made privately through GitHub Security Advisories.

---

## How Secrets & Tokens Are Handled

- **User GitHub OAuth Tokens:** Encrypted at rest in Firestore and Redis using `FIELD_ENCRYPTION_KEY` (`Fernet` / `MultiFernet` rotation) and never returned to frontend JavaScript.
- **Firebase Admin Credentials:** Loaded from environment secrets (`FIREBASE_ADMIN_SDK_JSON` or read-only Docker mount) and never committed to git.
- **PR Secret Scanner Guarantee:** Secrets matched in PR diffs are masked in memory immediately to their first 4 and last 2 characters (e.g., `AKIA******XY`). Raw secret values are never cached in Redis, stored in Firestore, written to logs, returned in API/SSE payloads, posted to GitHub comments, or sent to AI providers.
