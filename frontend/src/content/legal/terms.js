// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import LEGAL_CONFIG from './config';

const C = LEGAL_CONFIG;

export const termsContent = {
  title: 'Terms & Conditions',
  lastUpdated: C.termsLastUpdated,
  sections: [
    {
      id: 'acceptance',
      title: '1. Acceptance of Terms',
      body: `By creating an account or using CodeSentinel, you agree to be bound by these Terms & Conditions ("Terms"). If you do not agree, do not use the service.`,
    },
    {
      id: 'eligibility',
      title: '2. Eligibility & Account Responsibility',
      body: `You must be at least 16 years old and have a valid GitHub account to use CodeSentinel. You are responsible for maintaining the security of your account credentials and for all activity that occurs under your account.`,
    },
    {
      id: 'acceptable-use',
      title: '3. Acceptable Use & Prohibited Conduct',
      body: `You agree **not** to:

- Scan, analyse, or access repositories you do not own or do not have explicit permission to access.
- Scrape, crawl, spider, harvest, or use automated tools, bots, scripts, or headless browsers to extract source code, UI content, prompts, data, or service outputs from CodeSentinel.
- Copy, clone, mirror, republish, redistribute, sublicense, or build a competing replica or white-label clone of CodeSentinel, its codebase, design, or documentation without explicit written permission.
- Abuse, spam, or overload the nine tools (PR Review, Security Scanner, Dependency Health Report, Test Coverage Gap Finder, Breaking Change Detector, Docs Generator, Bug Triage, Test Scaffold, Repo Health Agent) with automated or bulk requests beyond fair-use limits.
- Reverse-engineer, decompile, disassemble, or attempt to extract the source logic, models, prompts, heuristics, or algorithms used by CodeSentinel or its AI providers (except where prohibited by applicable law).
- Use CodeSentinel's source code, documentation, prompts, UI assets, or any service outputs to train, fine-tune, distill, benchmark, or build datasets for any artificial intelligence or machine learning model.
- Use the service to generate malicious code, malware, or content that violates any law.
- Circumvent rate limits, authentication mechanisms, or security controls, or remove proprietary notices or integrity markers.
- Share your account credentials or GitHub token with third parties.`,
    },
    {
      id: 'user-content',
      title: '4. User Content & Licence',
      body: `**Ownership:** You retain full ownership of all code, pull requests, issues, and other content you submit to CodeSentinel ("User Content").

**Licence granted to us:** By submitting User Content, you grant CodeSentinel a limited, non-exclusive, non-transferable licence to process, transmit, and temporarily store that content solely for the purpose of running the requested tool (e.g., reviewing a PR, scanning a PR for security issues, checking dependency health, finding test coverage gaps, detecting breaking changes, or generating docs). We do not use your code to train AI models. For the Security Scanner (\`/security-scan\`), Dependency Health Report (\`/dependency-health\`), Test Coverage Gap Finder (\`/coverage-gaps\`), and Breaking Change Detector (\`/breaking-changes\`), these features read repository files/manifests and PR diffs, mask/redact secrets immediately (raw secrets are never stored, logged, cached, or sent to AI providers), send only short redacted code snippets (secrets masked/removed) to AI providers, check public package names and versions against **OSV.dev** and the public **npm** (\`https://registry.npmjs.org\`) and **PyPI** (\`https://pypi.org\`) registries, and store only summaries and counts scoped by \`uid\`.

**AI-generated output:** Output produced by CodeSentinel (reviews, docs, tests, triage reports) is provided to you under the same licence terms as your input. You may use, modify, and distribute the output freely, subject to any licences governing the original code.`,
    },
    {
      id: 'ai-disclaimer',
      title: '5. AI Output Disclaimer',
      body: `> **CodeSentinel's AI-generated and automated outputs — including PR reviews, security scan summaries, dependency health reports, test coverage gap analyses, breaking change reports, test scaffolds, documentation, changelogs, and bug triage reports — may be incorrect, incomplete, or misleading. You must review and verify all outputs before merging, deploying, or relying on them in any way.**

CodeSentinel is a tool to assist human developers, not replace them. We make no warranties regarding the accuracy, security, or fitness of any AI-generated content. You are solely responsible for the code you ship.`,
    },
    {
      id: 'third-party-services',
      title: '6. Third-Party Services',
      body: `CodeSentinel integrates with third-party services including GitHub, Firebase/Google Cloud, OSV.dev, npm Registry, PyPI, NVIDIA NIM, Google Gemini, and Groq. Your use of these services is subject to their respective terms:

- [GitHub Terms of Service](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service)
- [Google Cloud / Firebase Terms](https://cloud.google.com/terms)
- [OSV.dev (Open Source Vulnerabilities)](https://osv.dev) — queried via \`https://api.osv.dev/v1/querybatch\` with public package ecosystem, name, and version only (no source code or secrets)
- [npm Registry Terms of Use](https://docs.npmjs.com/policies/terms) — queried via \`https://registry.npmjs.org\` with public package name and version only (no source code or secrets)
- [PyPI Terms of Use](https://pypi.org/policy/terms-of-use/) — queried via \`https://pypi.org\` with public package name and version only (no source code or secrets)
- [NVIDIA NIM Terms](https://www.nvidia.com/en-us/data-center/products/ai-inference/)
- [Groq Terms of Use](${C.groqTermsUrl})

We are not responsible for the availability, performance, or policies of these third-party services.`,
    },
    {
      id: 'rate-limits',
      title: '7. Rate Limits & Fair Use',
      body: `To ensure fair access for all users, CodeSentinel enforces rate limits on API requests. Exceeding these limits may result in temporary throttling or suspension. Current limits are published in the documentation and may change without notice.`,
    },
    {
      id: 'availability',
      title: '8. Service Availability',
      body: `We strive to maintain high availability but do not guarantee uninterrupted service. Planned maintenance windows will be announced in advance where possible. We are not liable for downtime caused by third-party providers, force majeure, or circumstances beyond our reasonable control.`,
    },
    {
      id: 'suspension',
      title: '9. Suspension & Termination',
      body: `We may suspend or terminate your account at any time if you violate these Terms, engage in abusive behaviour, or if required by law. You may delete your account at any time via the Data & Privacy page. Upon termination, your data will be deleted in accordance with our Privacy Policy.`,
    },
    {
      id: 'liability',
      title: '10. Limitation of Liability',
      body: `TO THE MAXIMUM EXTENT PERMITTED BY LAW, CODESENTINEL AND ITS OPERATORS SHALL NOT BE LIABLE FOR ANY INDIRECT, INCIDENTAL, SPECIAL, CONSEQUENTIAL, OR PUNITIVE DAMAGES, OR ANY LOSS OF PROFITS, DATA, OR GOODWILL, ARISING OUT OF OR IN CONNECTION WITH YOUR USE OF THE SERVICE.

Our total aggregate liability for any claim arising from these Terms shall not exceed the amount you paid us in the twelve (12) months preceding the claim, or ₹5,000 (INR), whichever is greater.`,
    },
    {
      id: 'indemnity',
      title: '11. Indemnity',
      body: `You agree to indemnify and hold harmless CodeSentinel, its operators, and affiliates from any claims, damages, losses, or expenses (including legal fees) arising from your use of the service, your User Content, or your violation of these Terms.`,
    },
    {
      id: 'governing-law',
      title: '12. Governing Law & Jurisdiction',
      body: `These Terms are governed by the ${C.governingLaw}. Any disputes shall be resolved through ${C.disputeResolution}. You consent to the exclusive jurisdiction of the courts in ${C.jurisdiction}.`,
    },
    {
      id: 'changes',
      title: '13. Changes to Terms',
      body: `We may update these Terms from time to time. Material changes will be communicated via an in-app notification. Continued use of CodeSentinel after changes take effect constitutes acceptance of the updated Terms.`,
    },
    {
      id: 'contact',
      title: '14. Contact',
      body: `For questions about these Terms, contact us at **${C.contactEmail}**.

${C.companyLegalName}
${C.companyAddress}`,
    },
  ],
};

export default termsContent;
