import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  assertFails,
  assertSucceeds,
  initializeTestEnvironment,
} from '@firebase/rules-unit-testing';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ID = 'demo-codesentinel';

// Ensure Node gRPC / WebSocket / fetch talk directly to local 127.0.0.1 emulators
delete process.env.HTTP_PROXY;
delete process.env.HTTPS_PROXY;
delete process.env.http_proxy;
delete process.env.https_proxy;
process.env.NO_PROXY = '127.0.0.1,localhost';

const firestoreRules = fs.readFileSync(path.join(__dirname, 'firestore.rules'), 'utf8');
const databaseRules = fs.readFileSync(path.join(__dirname, 'database.rules.json'), 'utf8');

let testEnv;

test.before(async () => {
  const fsHostPort = (process.env.FIRESTORE_EMULATOR_HOST || '127.0.0.1:8085').split(':');
  const dbHostPort = (process.env.FIREBASE_DATABASE_EMULATOR_HOST || '127.0.0.1:9000').split(':');

  testEnv = await initializeTestEnvironment({
    projectId: PROJECT_ID,
    firestore: {
      rules: firestoreRules,
      host: fsHostPort[0],
      port: Number(fsHostPort[1]),
    },
    database: {
      rules: databaseRules,
      host: dbHostPort[0],
      port: Number(dbHostPort[1]),
    },
  });
});

test.after(async () => {
  await testEnv?.cleanup();
});

test.beforeEach(async () => {
  await testEnv.clearFirestore();
  await testEnv.clearDatabase();
});

test('Firestore locks down all direct client reads and writes (server-mediated Admin SDK only)', async () => {
  await testEnv.withSecurityRulesDisabled(async (ctx) => {
    const db = ctx.firestore();
    await db.doc('users/alice').set({ githubLogin: 'alice', email: 'alice@example.com' });
    await db.doc('users/alice/repos/octo_app').set({ fullName: 'octo/app' });
    await db.doc('users/alice/pr_reviews/pr_1').set({ risk_score: 2 });
    await db.doc('repos/legacy_shared').set({ secret: true });
  });

  const aliceDb = testEnv.authenticatedContext('alice').firestore();
  const bobDb = testEnv.authenticatedContext('bob').firestore();
  const anonDb = testEnv.unauthenticatedContext().firestore();

  // Direct client access is denied even for the signed-in owner (Django Admin SDK handles Firestore)
  await assertFails(aliceDb.doc('users/alice').get());
  await assertFails(aliceDb.doc('users/alice/repos/octo_app').get());
  await assertFails(aliceDb.doc('users/alice/pr_reviews/pr_1').set({ risk_score: 3 }));

  // Another user and anonymous are blocked
  await assertFails(bobDb.doc('users/alice').get());
  await assertFails(bobDb.doc('users/alice').set({ hacked: true }));
  await assertFails(bobDb.doc('users/alice/repos/octo_app').get());
  await assertFails(bobDb.doc('users/alice/pr_reviews/pr_1').get());
  await assertFails(anonDb.doc('users/alice').get());

  // Legacy shared collection and unknown roots deny everyone
  await assertFails(aliceDb.doc('repos/legacy_shared').get());
  await assertFails(bobDb.doc('repos/legacy_shared').get());
  await assertFails(anonDb.doc('repos/legacy_shared').get());
  await assertFails(aliceDb.doc('other_collection/doc1').set({ ok: true }));
});

test('RTDB enforces owner read-only job_status and uid-scoped presence writes', async () => {
  await testEnv.withSecurityRulesDisabled(async (ctx) => {
    const rtdb = ctx.database();
    await rtdb.ref('job_status/alice/octo_app/job_1').set({ status: 'calling_ai', percent: 50 });
  });

  const aliceRtdb = testEnv.authenticatedContext('alice').database();
  const bobRtdb = testEnv.authenticatedContext('bob').database();
  const anonRtdb = testEnv.unauthenticatedContext().database();

  // Owner can read own job_status, but clients cannot forge job_status writes
  await assertSucceeds(aliceRtdb.ref('job_status/alice/octo_app/job_1').get());
  await assertFails(aliceRtdb.ref('job_status/alice/octo_app/job_1').set({ status: 'forged' }));
  await assertFails(aliceRtdb.ref('job_status/alice').get());
  await assertFails(aliceRtdb.ref('job_status/alice/octo_app').get());

  // Bob and anon cannot read or write Alice's job_status
  await assertFails(bobRtdb.ref('job_status/alice/octo_app/job_1').get());
  await assertFails(bobRtdb.ref('job_status/alice/octo_app/job_1').set({ status: 'forged' }));
  await assertFails(anonRtdb.ref('job_status/alice/octo_app/job_1').get());
  await assertFails(anonRtdb.ref('job_status/alice/octo_app/job_1').set({ status: 'forged' }));

  // Presence is scoped to /$repoId/$uid with validated { online: bool, lastActive: number }
  // Matches setupPresence(): set({ online: true, lastActive: serverTimestamp() }), cleanup set(null), onDisconnect.remove()
  await assertSucceeds(
    aliceRtdb.ref('presence/octo_app/alice').set({ online: true, lastActive: { '.sv': 'timestamp' } }),
  );
  await assertSucceeds(aliceRtdb.ref('presence/octo_app/alice').get());
  await assertSucceeds(aliceRtdb.ref('presence/octo_app/alice').set(null));
  await assertSucceeds(aliceRtdb.ref('presence/octo_app/alice').set({ online: true, lastActive: 1700000000000 }));
  await assertSucceeds(aliceRtdb.ref('presence/octo_app/alice').remove());

  // Parent node subscribeToPresence(repoId) is denied under per-uid rules (no cross-user enumeration)
  await assertFails(aliceRtdb.ref('presence/octo_app').get());
  await assertFails(bobRtdb.ref('presence/octo_app').get());
  await assertFails(anonRtdb.ref('presence/octo_app').get());

  // Invalid presence schema, cross-user access, unauthenticated access, and root reads/writes fail
  await assertFails(aliceRtdb.ref('presence/octo_app/alice').set({ active: true }));
  await assertFails(aliceRtdb.ref('presence/octo_app/alice').set({ online: 'yes', lastActive: 1700000000000 }));
  await assertFails(bobRtdb.ref('presence/octo_app/alice').get());
  await assertFails(bobRtdb.ref('presence/octo_app/alice').set({ online: false, lastActive: 1700000000000 }));
  await assertFails(anonRtdb.ref('presence/octo_app/alice').get());
  await assertFails(anonRtdb.ref('presence/octo_app/alice').set({ online: true, lastActive: 1700000000000 }));
  await assertFails(aliceRtdb.ref('/').get());
  await assertFails(aliceRtdb.ref('unknown_root/item').set({ ok: true }));
});
