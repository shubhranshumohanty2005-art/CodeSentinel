#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.
'use strict';

/**
 * Rotate the `codesentinel-backup` GCP service account key safely (Node 20+, zero deps).
 *
 * Usage:
 *   node scripts/rotate-backup-key.js [--dry-run] [--skip-workflow] [--no-update-docs] [--help]
 *
 * Flow (idempotent, masked):
 *   1. Lists existing USER_MANAGED keys for codesentinel-backup@devlog-ai-a07cf.iam.gserviceaccount.com
 *   2. Creates one new JSON key in os.tmpdir() (never inside the repo)
 *   3. Pipes key JSON via stdin into `gh secret set FIREBASE_BACKUP_SA_JSON`
 *   4. Deletes the local temp key file in `finally` (always)
 *   5. Triggers `gh workflow run firestore-backup.yml -f exclude_secrets=true` and waits for success
 *   6. Only after the backup succeeds, deletes all prior USER_MANAGED keys
 *   7. Updates the rotation table row in docs/RECOVERY.md with new key ID, created date, and +90 days
 */

const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const DEFAULTS = {
  project: 'devlog-ai-a07cf',
  serviceAccount: 'codesentinel-backup@devlog-ai-a07cf.iam.gserviceaccount.com',
  repo: 'shubhranshumohanty2005-art/CodeSentinel',
  secretName: 'FIREBASE_BACKUP_SA_JSON',
  workflowFile: 'firestore-backup.yml',
  recoveryDocPath: path.resolve(__dirname, '..', 'docs', 'RECOVERY.md'),
  rotationDays: 90,
};

function findGcloudBinary(env = process.env) {
  if (env.GCLOUD_BIN) return env.GCLOUD_BIN;
  if (process.platform === 'win32') {
    const candidates = [
      path.join(env.LOCALAPPDATA || '', 'Google', 'Cloud SDK', 'google-cloud-sdk', 'bin', 'gcloud.cmd'),
      'C:\\Program Files (x86)\\Google\\Cloud SDK\\google-cloud-sdk\\bin\\gcloud.cmd',
      'C:\\Program Files\\Google\\Cloud SDK\\google-cloud-sdk\\bin\\gcloud.cmd',
    ];
    for (const c of candidates) {
      if (c && fs.existsSync(c)) return c;
    }
  }
  return 'gcloud';
}

function defaultRunCommand(cmd, args, opts = {}) {
  const res = spawnSync(cmd, args, {
    encoding: 'utf8',
    env: opts.env || process.env,
    input: opts.input,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  if (res.error) throw res.error;
  return {
    status: res.status ?? 1,
    stdout: res.stdout || '',
    stderr: res.stderr || '',
  };
}

function formatUtcDate(date) {
  return date.toISOString().slice(0, 10);
}

function addDays(date, days) {
  return new Date(date.getTime() + days * 24 * 60 * 60 * 1000);
}

function updateRecoveryDoc(docPath, newKeyId, createdDate, nextRotationDate) {
  if (!fs.existsSync(docPath)) return false;
  const content = fs.readFileSync(docPath, 'utf8');
  const rowRe = /(\|\s*`FIREBASE_BACKUP_SA_JSON`\s*\|\s*`[^`]+`\s*\|\s*`[^`]+`\s*\|\s*`)[0-9a-f]{40}(`\s*\|\s*`)\d{4}-\d{2}-\d{2}(`\s*\|\s*\*\*`)\d{4}-\d{2}-\d{2}(`\*\*\s*\|)/;
  if (!rowRe.test(content)) return false;
  const updated = content.replace(rowRe, `$1${newKeyId}$2${createdDate}$3${nextRotationDate}$4`);
  fs.writeFileSync(docPath, updated, 'utf8');
  return true;
}

function extractKeyIdFromName(resourceName) {
  if (typeof resourceName !== 'string') return '';
  const parts = resourceName.trim().split('/');
  return parts[parts.length - 1] || '';
}

function rotateBackupKey(options = {}) {
  const project = options.project || DEFAULTS.project;
  const serviceAccount = options.serviceAccount || DEFAULTS.serviceAccount;
  const repo = options.repo || DEFAULTS.repo;
  const secretName = options.secretName || DEFAULTS.secretName;
  const workflowFile = options.workflowFile || DEFAULTS.workflowFile;
  const recoveryDocPath = options.recoveryDocPath || DEFAULTS.recoveryDocPath;
  const rotationDays = options.rotationDays ?? DEFAULTS.rotationDays;
  const dryRun = Boolean(options.dryRun);
  const skipWorkflow = Boolean(options.skipWorkflow);
  const updateDocs = options.updateDocs !== false;
  const now = options.now || new Date();
  const gcloudBin = options.gcloudBin || findGcloudBinary();
  const runCommand = options.runCommand || defaultRunCommand;
  const logger = options.logger || console.log;
  const tmpDir = options.tmpDir || os.tmpdir();
  const tmpKeyPath = path.join(tmpDir, `cs-backup-rot-${crypto.randomBytes(12).toString('hex')}.json`);

  // 1. List existing USER_MANAGED keys
  const listRes = runCommand(gcloudBin, [
    'iam',
    'service-accounts',
    'keys',
    'list',
    `--iam-account=${serviceAccount}`,
    `--project=${project}`,
    '--managed-by=user',
    '--format=json',
  ]);
  if (listRes.status !== 0) {
    throw new Error(`Failed to list existing keys (exit ${listRes.status}).`);
  }
  const existingKeys = JSON.parse(listRes.stdout || '[]');
  const oldKeyIds = existingKeys.map((k) => extractKeyIdFromName(k.name)).filter(Boolean);
  logger(`[1/6] Found ${oldKeyIds.length} existing user-managed key(s).`);

  if (dryRun) {
    logger(`[DRY-RUN] Would create a new key for ${serviceAccount}, update ${secretName}, run ${workflowFile}, delete old key(s): [${oldKeyIds.map((id) => id.slice(0, 8) + '...').join(', ')}]`);
    return { dryRun: true, oldKeyCount: oldKeyIds.length };
  }

  let newKeyId = '';
  try {
    // 2. Create new key in temp dir (outside repo)
    const createRes = runCommand(gcloudBin, [
      'iam',
      'service-accounts',
      'keys',
      'create',
      tmpKeyPath,
      `--iam-account=${serviceAccount}`,
      `--project=${project}`,
    ]);
    if (createRes.status !== 0 || !fs.existsSync(tmpKeyPath)) {
      throw new Error(`Failed to create new key (exit ${createRes.status}).`);
    }
    const keyJson = fs.readFileSync(tmpKeyPath, 'utf8');
    const parsed = JSON.parse(keyJson);
    newKeyId = String(parsed.private_key_id || '').trim();
    if (!newKeyId) throw new Error('Created key JSON missing private_key_id.');
    logger(`[2/6] Created new key (${newKeyId.slice(0, 8)}...) in temp dir.`);

    // 3. Set GitHub secret via stdin (never argv / never printed)
    const secretRes = runCommand(
      'gh',
      ['secret', 'set', secretName, '--repo', repo],
      { input: keyJson }
    );
    if (secretRes.status !== 0) {
      throw new Error(`Failed to set GitHub secret ${secretName} (exit ${secretRes.status}).`);
    }
    logger(`[3/6] Updated GitHub secret ${secretName} via stdin (redacted).`);
  } finally {
    // 4. Always delete temp key file
    if (fs.existsSync(tmpKeyPath)) {
      fs.rmSync(tmpKeyPath, { force: true });
      logger('[4/6] Deleted local temp key file.');
    }
  }

  // 5. Trigger firestore-backup.yml to confirm new key works BEFORE deleting old keys
  if (!skipWorkflow) {
    const dispatchRes = runCommand('gh', [
      'workflow',
      'run',
      workflowFile,
      '--repo',
      repo,
      '--ref',
      'main',
      '-f',
      'exclude_secrets=true',
    ]);
    if (dispatchRes.status !== 0) {
      throw new Error(`Failed to dispatch ${workflowFile} (exit ${dispatchRes.status}); old keys preserved.`);
    }
    const runListRes = runCommand('gh', [
      'run',
      'list',
      '--repo',
      repo,
      '--workflow',
      workflowFile,
      '--limit',
      '1',
      '--json',
      'databaseId',
      '--jq',
      '.[0].databaseId',
    ]);
    const runId = (runListRes.stdout || '').trim();
    if (!runId) {
      throw new Error(`Could not determine dispatched run ID for ${workflowFile}; old keys preserved.`);
    }
    const watchRes = runCommand('gh', [
      'run',
      'watch',
      runId,
      '--repo',
      repo,
      '--exit-status',
      '--interval',
      '10',
    ]);
    if (watchRes.status !== 0) {
      throw new Error(`${workflowFile} run ${runId} failed (exit ${watchRes.status}); old keys preserved.`);
    }
    logger(`[5/6] Confirmed ${workflowFile} run ${runId} passed with new key.`);
  } else {
    logger('[5/6] Skipped workflow confirmation (--skip-workflow).');
  }

  // 6. Delete prior USER_MANAGED keys (never deleting the newly created key!)
  const deletedKeyIds = [];
  for (const oldId of oldKeyIds) {
    if (oldId === newKeyId) continue;
    const delRes = runCommand(gcloudBin, [
      'iam',
      'service-accounts',
      'keys',
      'delete',
      oldId,
      `--iam-account=${serviceAccount}`,
      `--project=${project}`,
      '--quiet',
    ]);
    if (delRes.status !== 0) {
      throw new Error(`Failed to delete old key ${oldId.slice(0, 8)}... (exit ${delRes.status}).`);
    }
    deletedKeyIds.push(oldId);
  }
  logger(`[6/6] Deleted ${deletedKeyIds.length} old key(s).`);

  const createdDate = formatUtcDate(now);
  const nextRotationDate = formatUtcDate(addDays(now, rotationDays));
  const docUpdated = updateDocs
    ? updateRecoveryDoc(recoveryDocPath, newKeyId, createdDate, nextRotationDate)
    : false;

  return {
    newKeyId,
    deletedKeyIds,
    createdDate,
    nextRotationDate,
    docUpdated,
  };
}

function printHelp() {
  console.log(
    [
      'Usage: node scripts/rotate-backup-key.js [--dry-run] [--skip-workflow] [--no-update-docs] [--help]',
      '',
      'Rotates codesentinel-backup SA key, updates FIREBASE_BACKUP_SA_JSON via stdin,',
      'deletes the temp key file, confirms firestore-backup.yml passes, deletes old keys,',
      'and updates docs/RECOVERY.md. Never prints key contents.',
    ].join('\n')
  );
}

if (require.main === module) {
  const args = new Set(process.argv.slice(2));
  if (args.has('--help') || args.has('-h')) {
    printHelp();
    process.exit(0);
  }
  try {
    const res = rotateBackupKey({
      dryRun: args.has('--dry-run'),
      skipWorkflow: args.has('--skip-workflow'),
      updateDocs: !args.has('--no-update-docs'),
    });
    if (!res.dryRun) {
      console.log(
        `\nRotation complete: newKey=${res.newKeyId.slice(0, 8)}... created=${res.createdDate} nextRotation=${res.nextRotationDate} deletedOld=${res.deletedKeyIds.length} docUpdated=${res.docUpdated}`
      );
    }
  } catch (err) {
    console.error(`ERROR: ${err.message}`);
    process.exit(1);
  }
}

module.exports = {
  extractKeyIdFromName,
  formatUtcDate,
  addDays,
  updateRecoveryDoc,
  rotateBackupKey,
};
