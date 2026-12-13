# Firebase Rules Rollback Guide

This backup snapshots the live production Firebase rules for project `devlog-ai-a07cf` captured on **2026-12-13** before deploying the hardened rules in `infra/firestore.rules` and `infra/database.rules.json`.

## Backed-Up Files

- Firestore live ruleset (`projects/devlog-ai-a07cf/rulesets/503dcb83-8bb3-4801-b41f-5c585399d481`, updated `2026-12-04T11:37:28.958158Z`):
  `infra/rules-backup/2026-12-13/firestore.rules`
- Realtime Database live rules (`devlog-ai-a07cf-default-rtdb` in `asia-southeast1`):
  `infra/rules-backup/2026-12-13/database.rules.json`

## Exact Rollback Commands (Manual Operator Run)

If deploying the hardened rules causes any unexpected issue in production, restore the previous rules from the repository root without modifying `main` first:

### 1. Copy the backup rules into the active paths temporarily

```bash
cp infra/rules-backup/2026-12-13/firestore.rules infra/firestore.rules
cp infra/rules-backup/2026-12-13/database.rules.json infra/database.rules.json
```

*(On Windows PowerShell:)*

```powershell
Copy-Item infra/rules-backup/2026-12-13/firestore.rules infra/firestore.rules -Force
Copy-Item infra/rules-backup/2026-12-13/database.rules.json infra/database.rules.json -Force
```

### 2. Dry-run and re-deploy the backed-up rules to Firebase

```bash
firebase deploy --only firestore:rules,database --project devlog-ai-a07cf --dry-run
firebase deploy --only firestore:rules,database --project devlog-ai-a07cf
```

### 3. Alternative: Roll back Firestore ruleset directly to the previous release ID

```bash
# View recent rulesets
curl -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  "https://firebaserules.googleapis.com/v1/projects/devlog-ai-a07cf/releases/cloud.firestore"
```

*(Or in Firebase Console → Firestore Database → Rules → Version History, re-publish the `2026-12-04` ruleset.)*

### 4. Keep git clean after emergency rollback

Commit the revert on a branch (`git checkout -b fix/rollback-firebase-rules`) so CI stays in sync with live rules.
