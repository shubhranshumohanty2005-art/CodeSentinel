// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import LEGAL_CONFIG from './config';

const C = LEGAL_CONFIG;

export const privacyContent = {
  title: 'Privacy Policy',
  lastUpdated: C.privacyLastUpdated,
  sections: [
    {
      id: 'overview',
      title: '1. Overview',
      body: `CodeSentinel ("we", "us", "our") is an AI-powered code review and DevOps co-pilot. This Privacy Policy explains what personal data we collect, how we use it, and your rights regarding that data. By using CodeSentinel you agree to this policy.`,
    },
    {
      id: 'data-collected',
      title: '2. Data We Collect',
      body: `We collect the following categories of data:

**Account information** — Your name, email address, profile picture, and unique user ID via Firebase Authentication and GitHub OAuth.

**GitHub profile & repository metadata** — Your GitHub username, repository names, descriptions, and branch names (accessed via minimal \`read:user\` + \`public_repo\` OAuth scopes by default, or \`repo\` only if you explicitly choose private repository access).

**Code content sent for analysis** — Pull request diffs, code snippets, file contents, dependency manifests, commit messages, and issue descriptions that you submit to our nine tools (PR Review, Security Scanner, Dependency Health Report, Test Coverage Gap Finder, Breaking Change Detector, Docs & Changelog Generator, Bug Triage, Test Generator, and Repo Health Agent).

**Security Scanner (\`/security-scan\`) & zero-raw-secret guarantee** — The Security Scanner reads pull request diffs, checks added lines for hardcoded secrets and risky code patterns, and parses changed dependency manifests/lockfiles (\`package.json\`, \`package-lock.json\`, \`requirements.txt\`, \`pyproject.toml\`, \`poetry.lock\`) to query public vulnerability advisories. **CodeSentinel never stores, logs, caches, or transmits raw secrets**: any detected secret is masked immediately in memory to its first 4 and last 2 characters (e.g., \`AKIA******XY\`) before caching, Firestore persistence, server logging, or AI requests. Only masked/redacted snippets are sent to AI providers.

**Dependency Health Report (\`/dependency-health\`), Test Coverage Gap Finder (\`/coverage-gaps\`), and Breaking Change Detector (\`/breaking-changes\`)** — These features read repository files/manifests and pull request diffs, mask/redact secrets so only short redacted code snippets (secrets masked/removed) are sent to AI providers, check public package names and versions against **OSV.dev** and the public **npm** (\`https://registry.npmjs.org\`) and **PyPI** (\`https://pypi.org\`) registries, and store only summaries and counts scoped by your \`uid\` in Firestore.

**Usage logs** — Timestamps of tool invocations, which AI provider served each request, and error logs.

**Device and browser information** — IP address, browser type and version, operating system, and referral URLs collected automatically via standard HTTP headers.`,
    },
    {
      id: 'how-data-used',
      title: '3. How We Use Your Data',
      body: `We use the data we collect to:

- **Run the nine CodeSentinel tools** — PR Review, Security Scanner, Dependency Health Report, Test Coverage Gap Finder, Breaking Change Detector, Docs & Changelog Generation, Bug Triage, Test Scaffolding, and Repo Health analysis.
- **Improve the service** — Aggregate, anonymised usage statistics help us identify performance bottlenecks and prioritise features.
- **Security and abuse prevention** — We log access patterns to detect and block malicious activity.
- **Communicate with you** — Service announcements, security alerts, and (only with your opt-in consent) product updates.`,
    },
    {
      id: 'github-oauth',
      title: '4. GitHub OAuth',
      body: `**Scopes requested:**
- \`read:user\` — Read your GitHub profile information (username, avatar) for display in the app.
- \`public_repo\` *(Recommended minimum default)* — Read public repositories, analyze public PRs, and post review comments.
- \`repo\` *(Optional, opt-in)* — Granted only if you select full repository access so CodeSentinel can analyze private repositories, comment on private PRs, or commit generated docs/tests.

**Token storage:** Your GitHub access token is encrypted using Fernet symmetric encryption (AES-128-CBC) and stored in Google Cloud Firestore. The encryption key is held in a server-side environment variable and is never exposed to the frontend.

**Revoking & deleting access:** You can revoke CodeSentinel's access at any time via [GitHub → Settings → Applications](${C.githubOAuthSettingsUrl}) or disconnect/delete all data (Firestore, Realtime Database, Redis caches, and browser storage) on the Data & Privacy page.`,
    },
    {
      id: 'third-parties',
      title: '5. Sharing With Third Parties',
      body: `We share data with the following third-party services exclusively to operate CodeSentinel. **We do not sell your data.**

| Service | Data Shared | Purpose | Privacy Policy |
|---------|-------------|---------|----------------|
| Firebase / Google Cloud | Account info, encrypted tokens, analysis results | Authentication, data storage | [Link](${C.firebasePrivacyUrl}) |
| Upstash Redis | Short-lived repository lists, encrypted token cache, rate-limit counters | Ephemeral caching & rate limiting (fails open on quota) | [Upstash Privacy](https://upstash.com/trust/privacy.pdf) |
| GitHub API | OAuth token, repo metadata, PRs, issues | Source code access | [Link](${C.githubPrivacyUrl}) |
| OSV.dev (Open Source Vulnerabilities) | Public package ecosystem, package name, and version only (no source code, PR diffs, or secrets) | Dependency CVE/GHSA advisory lookup via \`https://api.osv.dev/v1/querybatch\` | [OSV.dev](https://osv.dev) / [Google Privacy](${C.googlePrivacyUrl}) |
| npm Registry | Public npm package name and version only (no source code, PR diffs, or secrets) | Public package release, deprecation, and license metadata lookup via \`https://registry.npmjs.org\` | [npm Terms](https://docs.npmjs.com/policies/terms) / [GitHub Privacy](${C.githubPrivacyUrl}) |
| PyPI (Python Package Index) | Public PyPI package name and version only (no source code, PR diffs, or secrets) | Public package release, deprecation/yanked, and license metadata lookup via \`https://pypi.org\` | [PyPI Privacy](https://pypi.org/policy/privacy/) / [PyPI Terms](https://pypi.org/policy/terms-of-use/) |
| NVIDIA NIM | Code snippets, PR diffs (primary AI provider; secrets masked first) | AI-powered analysis | [Link](${C.nvidiaPrivacyUrl}) |
| Google Gemini | Code snippets, PR diffs (fallback #1; secrets masked first) | AI-powered analysis | [Link](${C.googlePrivacyUrl}) |
| Groq | Code snippets, PR diffs (fallback #2; secrets masked first) | AI-powered analysis | [Link](${C.groqPrivacyUrl}) |
| Sentry (optional) | PII-scrubbed stack traces, hashed user ID | Error diagnostics & stability monitoring | [Sentry Privacy](https://sentry.io/privacy/) |

**Important:** When you use any CodeSentinel tool, the relevant code content (PR diffs, file snippets, issue descriptions) is sent to one of the AI providers listed above for processing. The AI provider chain is NVIDIA NIM → Gemini → Groq; only one provider processes each request. For the Security Scanner, Dependency Health Report, Test Coverage Gap Finder, and Breaking Change Detector, raw secrets are masked/removed immediately before caching, persistence, logging, or AI calls—only short redacted code snippets (secrets masked/removed) are sent to AI providers, and **OSV.dev**, **npm Registry** (\`https://registry.npmjs.org\`), and **PyPI** (\`https://pypi.org\`) receive only public package ecosystem, name, and version queries (never source code, PR diffs, or secrets).`,
    },
    {
      id: 'storage-retention',
      title: '6. Storage & Retention',
      body: `**Where data is stored:** All durable data is stored in Google Cloud Firestore. Ephemeral real-time job progress is temporarily held in Firebase Realtime Database and cleared once the Firestore write succeeds (SSE streams skip RTDB writes altogether). Short-lived caches and rate-limit counters live in Upstash Redis, and browser preferences/snapshots are stored in \`localStorage\` and IndexedDB.

**Retention periods by storage layer:**

- **Google Cloud Firestore (durable store):**
  - **Account profile & encrypted GitHub token** (\`users/{uid}\`): retained while your account is active; deleted immediately upon in-app account deletion (or within ${C.deletionResponseDays} days for emailed deletion requests). Your GitHub token is removed immediately when you disconnect GitHub.
  - **Connected repository metadata** (\`users/{uid}/repos\`): retained until disconnected or account deletion (up to ${C.reviewRetentionDays} days after disconnection if orphaned).
  - **Analysis reports** (\`pr_reviews\`, \`security_scans\` containing only masked secret previews, \`dep_health\`, \`coverage_gaps\`, \`breaking_changes\`, \`docs\`, \`triage\`, \`tests\`, and \`health_reports\` under \`users/{uid}/repo_data\`): retained for ${C.reviewRetentionDays} days or until account deletion.
  - **Consent audit records** (\`users/{uid}/consent_records\`): retained while your account is active for compliance, then deleted upon account deletion.
- **Firebase Realtime Database (ephemeral live state):**
  - **Job progress** (\`job_status/{uid}/{repoId}/{jobId}\`): cleared once the Firestore write completes (or skipped during SSE streaming), and deleted immediately on account deletion.
  - **Presence indicators** (\`presence/{repoId}/{uid}\`): ephemeral session state, deleted immediately on account deletion.
- **Upstash Redis (ephemeral cache & rate-limit counters):**
  - **Verified Firebase ID token cache** (\`fb_tok:{hash}\`): up to 60 seconds (capped at token expiry).
  - **Encrypted GitHub token cache** (\`gh_enc_tok:{uid}\`): 5 minutes (300 seconds), evicted immediately on GitHub disconnect or account deletion.
  - **GitHub API response cache** (\`gh_cache:*\`): 60 seconds.
  - **Repository list SWR cache** (\`repos_swr:{uid}\`): 5-minute fresh window / 30-minute (1,800 seconds) maximum retention, evicted immediately on disconnect or account deletion.
  - **SSE job recovery records** (\`job_rec:{uid}:{repoId}:{jobId}\`): 15 minutes (900 seconds), deleted on account deletion.
  - **Tool & AI result caches** (\`ai_cache:*:{uid}:*\`): 1 hour (3,600 seconds; changelog cache 30 minutes / 1,800 seconds), deleted on account deletion.
  - **Repo Health PR review cache** (\`repo_health:pr_review:v*:{owner/repo}:{pr_number}:{head_sha}\`): redacted, structured PR summaries only (no raw diffs, code snippets, or secrets), keyed with the prompt version and reused only after verifying the requesting user's own GitHub token has access to that repository; expires automatically after up to 1 hour (3,600 seconds) and is not tied to individual user accounts.
  - **Public dependency caches** (\`osv:v1:*\`, \`dep_health:*\`): 24 hours (86,400 seconds; non-PII public package metadata only).
  - **Daily rate-limit/budget counters** (\`*:daily:{uid}:*\`, \`ai_usage:daily:*\`): 48 hours; **anonymous daily aggregate counters** (\`metrics:*\`): 7 days; **AI circuit breaker flags** (\`ai_cb:*\`): 60 seconds.
- **Server logs & Sentry error tracking:**
  - **Application server logs** (structured JSON with hashed \`uid_hash\`, zero raw secrets or tokens): retained up to ${C.logsRetentionDays} days.
  - **Sentry error reports** (optional, PII-scrubbed with hashed user ID): retained up to ${C.logsRetentionDays} days.
- **Browser cookies, \`localStorage\`, & IndexedDB:**
  - **Firebase Auth session** (\`firebaseLocalStorageDb\` IndexedDB): until sign-out or account deletion.
  - **Cookie consent preferences & local audit log** (\`${C.consentStorageKey}\`, \`${C.consentRecordsKey}\` in \`localStorage\`): up to 365 days (cleared on account deletion or browser site-data clear).
  - **AI code-sharing consent** (\`cs_ai_consent:{uid}\` in \`localStorage\`): until withdrawn, sign-out, or account deletion.
  - **OAuth scope preference** (\`cs_oauth_scope\` in \`localStorage\`): until changed or account deletion.
  - **Repository list snapshot** (\`codesentinel_rq_cache_v1\` in \`localStorage\`): 5-minute stale window / 30-minute maximum retention (cleared on sign-out, auth expiry, or account deletion).
  - **Firebase RTDB connection metadata** (\`firebase:host:*\`): browser session only.

**Backups:** Firestore data is replicated across Google Cloud zones within its region; on our free-tier Firebase Spark deployment we do not maintain separate scheduled cloud backup archives of user-generated content, so deleted data cannot be restored once purged.`,
    },
    {
      id: 'user-rights',
      title: '7. Your Rights',
      body: `You have the right to:

- **Access** your data — use the "Download my data" button on the Data & Privacy page.
- **Correct** inaccurate data — update your GitHub profile; changes propagate automatically.
- **Delete** your data — use the "Delete my account and data" button, or email ${C.contactEmail}. We will process deletion within ${C.deletionResponseDays} days.
- **Export** your data — the download feature provides a JSON export of all your stored data.
- **Withdraw consent** — you can withdraw cookie consent at any time via the "Cookie settings" link in the footer, and revoke GitHub access as described in Section 4.

To exercise any right, email ${C.contactEmail} or use the in-app controls on the Data & Privacy page.`,
    },
    {
      id: 'children',
      title: '8. Children\'s Data',
      body: `CodeSentinel is not directed at children under the age of 16. We do not knowingly collect personal data from children. If you believe a child has provided us with personal data, please contact ${C.contactEmail} and we will delete it promptly.`,
    },
    {
      id: 'international-transfers',
      title: '9. International Transfers',
      body: `Your data may be processed in data centres operated by Google Cloud (Firebase) and our AI providers, which may be located outside your country of residence. By using CodeSentinel you consent to these transfers. We rely on the provider's standard contractual clauses and security certifications to safeguard your data.`,
    },
    {
      id: 'security',
      title: '10. Security Measures',
      body: `We implement the following security measures:

- All data in transit is encrypted via HTTPS/TLS.
- GitHub tokens are encrypted at rest using Fernet (AES-128-CBC).
- Firebase ID tokens are verified on every API request via server-side middleware.
- API keys are stored in server-side environment variables and never exposed in the frontend bundle.
- Content-Security-Policy headers restrict script execution sources.
- Security Scanner, Dependency Health Report, Test Coverage Gap Finder, and Breaking Change Detector redact/mask detected secrets immediately (e.g., first 4 + last 2 characters), never store, log, cache, or transmit raw secrets, send only short redacted code snippets to AI providers, and store only summaries and counts scoped by \`uid\`.`,
    },
    {
      id: 'changes',
      title: '11. Policy Changes',
      body: `We may update this Privacy Policy from time to time. When we do, we will update the "Last updated" date at the top of this page and increment the policy version. If the changes are material, we will notify you via an in-app banner and re-prompt for consent where required.`,
    },
    {
      id: 'contact',
      title: '12. Contact',
      body: `For privacy-related questions or requests, contact us at **${C.contactEmail}**.

${C.companyLegalName}
${C.companyAddress}`,
    },
  ],
};

export default privacyContent;
