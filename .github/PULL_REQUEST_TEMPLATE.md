## What Changed

<!-- Summarize the changes made in this PR and link any related issue (e.g. Fixes #12). -->

## How Tested

- [ ] `python -m ruff check backend`
- [ ] `python backend/manage.py check`
- [ ] `python backend/manage.py test apps`
- [ ] `npm --prefix frontend run lint`
- [ ] `node --test frontend/src/utils/*.test.mjs`
- [ ] `npm --prefix frontend run build`
- [ ] Mocked Playwright E2E scripts (`scripts/e2e-*.mjs`) against `http://localhost:5173`
- [ ] Firebase Emulator security rules (`infra/rules.test.mjs`)

## Screenshots (if UI changed)

<!-- Attach before/after screenshots or state "N/A (no UI changes)". -->

## PR Checklist

- [ ] Changes follow Conventional Commits (`type(scope): description`) and project conventions in `AGENTS.md`.
- [ ] No hardcoded secrets, API keys, GitHub tokens, personal emails, or service account files added.
- [ ] User-scoped isolation (`uid`) and `require_ai_consent()` enforced where applicable.
- [ ] Free-tier limits respected (Render Free `512 MB` / `0.1 CPU`, Upstash Free, Firebase Spark, Vercel Hobby, no paid APIs).
- [ ] `ARCHITECTURE.md` / `DECISIONS.md` / `CHANGELOG.md` updated if limits, architecture, or user-facing behavior changed.
