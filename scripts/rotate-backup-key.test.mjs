// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import rotateMod from './rotate-backup-key.js';

const { rotateBackupKey, updateRecoveryDoc, extractKeyIdFromName } = rotateMod;

test('extractKeyIdFromName parses full GCP key resource name', () => {
  assert.equal(
    extractKeyIdFromName('projects/p/serviceAccounts/sa/keys/1111222233334444'),
    '1111222233334444'
  );
});

test('rotateBackupKey creates new key, sets secret via stdin, deletes temp file, verifies backup, deletes old key, updates doc', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cs-rot-test-'));
  try {
    const oldId = 'a'.repeat(40);
    const newId = 'b'.repeat(40);
    const fakeMaterial = crypto.randomBytes(16).toString('hex');
    const docPath = path.join(dir, 'RECOVERY.md');
    fs.writeFileSync(
      docPath,
      `| \`FIREBASE_BACKUP_SA_JSON\` | \`codesentinel-backup@example.com\` | \`roles/datastore.viewer\` | \`${oldId}\` | \`2026-09-01\` | **\`2026-11-30\`** |\n`
    );

    const calls = [];
    const logs = [];
    let createdTmpPath = '';

    const mockRun = (cmd, args, opts = {}) => {
      calls.push({ cmd, args, hasInput: Boolean(opts.input) });
      if (args.includes('list') && args.includes('keys')) {
        return { status: 0, stdout: JSON.stringify([{ name: `projects/p/serviceAccounts/sa/keys/${oldId}` }]), stderr: '' };
      }
      if (args.includes('create') && args.includes('keys')) {
        createdTmpPath = args[4];
        fs.writeFileSync(
          createdTmpPath,
          JSON.stringify({ private_key_id: newId, synthetic: fakeMaterial })
        );
        return { status: 0, stdout: '', stderr: '' };
      }
      if (cmd === 'gh' && args[0] === 'secret' && args[1] === 'set') {
        assert.ok(opts.input && opts.input.includes(newId));
        assert.equal(args.join(' ').includes(fakeMaterial), false);
        return { status: 0, stdout: '', stderr: '' };
      }
      if (cmd === 'gh' && args[0] === 'workflow' && args[1] === 'run') {
        return { status: 0, stdout: '', stderr: '' };
      }
      if (cmd === 'gh' && args[0] === 'run' && args[1] === 'list') {
        return { status: 0, stdout: '123456\n', stderr: '' };
      }
      if (cmd === 'gh' && args[0] === 'run' && args[1] === 'watch') {
        return { status: 0, stdout: '', stderr: '' };
      }
      if (args.includes('delete') && args.includes('keys')) {
        assert.equal(args[4], oldId);
        return { status: 0, stdout: '', stderr: '' };
      }
      throw new Error(`Unexpected command: ${cmd} ${args.join(' ')}`);
    };

    const res = rotateBackupKey({
      gcloudBin: 'gcloud',
      tmpDir: dir,
      recoveryDocPath: docPath,
      now: new Date('2026-12-20T00:00:00Z'),
      runCommand: mockRun,
      logger: (m) => logs.push(m),
    });

    assert.equal(res.newKeyId, newId);
    assert.deepEqual(res.deletedKeyIds, [oldId]);
    assert.equal(res.createdDate, '2026-12-20');
    assert.equal(res.nextRotationDate, '2027-03-20');
    assert.equal(res.docUpdated, true);
    assert.equal(fs.existsSync(createdTmpPath), false);
    assert.equal(logs.join('\n').includes(fakeMaterial), false);
    const updatedDoc = fs.readFileSync(docPath, 'utf8');
    assert.ok(updatedDoc.includes(`\`${newId}\``));
    assert.ok(updatedDoc.includes('**`2027-03-20`**'));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('rotateBackupKey preserves old key and deletes temp file if backup workflow fails', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cs-rot-fail-'));
  try {
    const oldId = 'c'.repeat(40);
    const newId = 'd'.repeat(40);
    let createdTmpPath = '';
    let deletedOld = false;

    const mockRun = (cmd, args) => {
      if (args.includes('list') && args.includes('keys')) {
        return { status: 0, stdout: JSON.stringify([{ name: `projects/p/serviceAccounts/sa/keys/${oldId}` }]), stderr: '' };
      }
      if (args.includes('create') && args.includes('keys')) {
        createdTmpPath = args[4];
        fs.writeFileSync(createdTmpPath, JSON.stringify({ private_key_id: newId }));
        return { status: 0, stdout: '', stderr: '' };
      }
      if (cmd === 'gh' && args[0] === 'secret') return { status: 0, stdout: '', stderr: '' };
      if (cmd === 'gh' && args[0] === 'workflow') return { status: 0, stdout: '', stderr: '' };
      if (cmd === 'gh' && args[0] === 'run' && args[1] === 'list') return { status: 0, stdout: '999\n', stderr: '' };
      if (cmd === 'gh' && args[0] === 'run' && args[1] === 'watch') return { status: 1, stdout: '', stderr: 'boom' };
      if (args.includes('delete')) {
        deletedOld = true;
        return { status: 0, stdout: '', stderr: '' };
      }
      throw new Error(`Unexpected command: ${cmd} ${args.join(' ')}`);
    };

    assert.throws(
      () => rotateBackupKey({ gcloudBin: 'gcloud', tmpDir: dir, updateDocs: false, runCommand: mockRun, logger: () => {} }),
      /old keys preserved/
    );
    assert.equal(fs.existsSync(createdTmpPath), false);
    assert.equal(deletedOld, false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('updateRecoveryDoc returns false cleanly when row not present', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cs-rot-nodoc-'));
  try {
    const p = path.join(dir, 'RECOVERY.md');
    fs.writeFileSync(p, '# empty\n');
    assert.equal(updateRecoveryDoc(p, 'e'.repeat(40), '2026-12-20', '2027-03-20'), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
