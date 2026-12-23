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

test('Firestore denies unauthenticated and cross-user/own-user reads and writes across standard paths', async () => {
  await testEnv.withSecurityRulesDisabled(async (ctx) => {
    const db = ctx.firestore();
    await db.doc('users/alice').set({ githubLogin: 'alice' });
    await db.doc('users/bob').set({ githubLogin: 'bob' });
    await db.doc('repos/r1').set({ fullName: 'octo/r1' });
    await db.doc('other/doc').set({ value: 'secret' });
  });

  const aliceDb = testEnv.authenticatedContext('alice').firestore();
  const anonDb = testEnv.unauthenticatedContext().firestore();

  // Unauthenticated read & write denied on /users/alice, /repos/r1, /other/doc
  await assertFails(anonDb.doc('users/alice').get());
  await assertFails(anonDb.doc('users/alice').set({ hacked: true }));
  await assertFails(anonDb.doc('repos/r1').get());
  await assertFails(anonDb.doc('repos/r1').set({ hacked: true }));
  await assertFails(anonDb.doc('other/doc').get());
  await assertFails(anonDb.doc('other/doc').set({ hacked: true }));

  // Authenticated User A (alice) read & write denied on /users/alice and /users/bob
  await assertFails(aliceDb.doc('users/alice').get());
  await assertFails(aliceDb.doc('users/alice').set({ updated: true }));
  await assertFails(aliceDb.doc('users/bob').get());
  await assertFails(aliceDb.doc('users/bob').set({ hacked: true }));
});

test('Firestore denies client writes to run_states and health_reports (server-mediated only)', async () => {
  await testEnv.withSecurityRulesDisabled(async (ctx) => {
    const db = ctx.firestore();
    await db.doc('users/alice/repo_data/octo_app/run_states/run_1').set({ status: 'running', expireAt: '2030-01-01T00:00:00Z' });
    await db.doc('users/alice/repo_data/octo_app/health_reports/rep_1').set({ score: 90 });
  });

  const aliceDb = testEnv.authenticatedContext('alice').firestore();
  const bobDb = testEnv.authenticatedContext('bob').firestore();
  const anonDb = testEnv.unauthenticatedContext().firestore();

  // Owner cannot create/update/delete run state directly.
  await assertFails(aliceDb.doc('users/alice/repo_data/octo_app/run_states/run_1').set({ status: 'hacked' }));
  await assertFails(aliceDb.doc('users/alice/repo_data/octo_app/run_states/run_1').update({ status: 'hacked' }));
  await assertFails(aliceDb.doc('users/alice/repo_data/octo_app/run_states/run_2').set({ status: 'running' }));
  await assertFails(aliceDb.doc('users/alice/repo_data/octo_app/run_states/run_1').delete());

  // Owner cannot create/update/delete health reports directly.
  await assertFails(aliceDb.doc('users/alice/repo_data/octo_app/health_reports/rep_1').set({ score: 1 }));
  await assertFails(aliceDb.doc('users/alice/repo_data/octo_app/health_reports/rep_1').update({ score: 1 }));
  await assertFails(aliceDb.doc('users/alice/repo_data/octo_app/health_reports/rep_2').set({ score: 1 }));
  await assertFails(aliceDb.doc('users/alice/repo_data/octo_app/health_reports/rep_1').delete());

  // Other users and anonymous clients are denied too.
  await assertFails(bobDb.doc('users/alice/repo_data/octo_app/run_states/run_1').set({ status: 'hacked' }));
  await assertFails(bobDb.doc('users/alice/repo_data/octo_app/health_reports/rep_1').set({ score: 1 }));
  await assertFails(anonDb.doc('users/alice/repo_data/octo_app/run_states/run_1').set({ status: 'hacked' }));
  await assertFails(anonDb.doc('users/alice/repo_data/octo_app/health_reports/rep_1').set({ score: 1 }));
});

test('RTDB enforces owner read-only job_status and denies all presence and other client paths', async () => {
  await testEnv.withSecurityRulesDisabled(async (ctx) => {
    const rtdb = ctx.database();
    await rtdb.ref('job_status/alice/octo_app/job_1').set({ status: 'calling_ai', percent: 50 });
    await rtdb.ref('presence/octo_app/alice').set({ online: true, lastActive: 1700000000000 });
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

  // Presence rules removed alongside unused client setupPresence/usePresence: all access denied
  await assertFails(aliceRtdb.ref('presence/octo_app/alice').get());
  await assertFails(aliceRtdb.ref('presence/octo_app/alice').set({ online: true, lastActive: 1700000000000 }));
  await assertFails(bobRtdb.ref('presence/octo_app/alice').get());
  await assertFails(anonRtdb.ref('presence/octo_app/alice').get());
  await assertFails(aliceRtdb.ref('/').get());
  await assertFails(aliceRtdb.ref('unknown_root/item').set({ ok: true }));
});

test('RTDB denies unauthenticated access everywhere and enforces strict per-user read-only job_status', async () => {
  await testEnv.withSecurityRulesDisabled(async (ctx) => {
    const rtdb = ctx.database();
    await rtdb.ref('job_status/alice/repo1/job1').set({ status: 'running', percent: 40 });
    await rtdb.ref('job_status/bob/repo1/job1').set({ status: 'running', percent: 70 });
    await rtdb.ref('presence/repo1/alice').set({ online: true });
    await rtdb.ref('other/path').set({ secret: true });
  });

  const aliceRtdb = testEnv.authenticatedContext('alice').database();
  const anonRtdb = testEnv.unauthenticatedContext().database();

  // Unauthenticated read & write denied on job_status, presence, and root
  await assertFails(anonRtdb.ref('job_status/alice/repo1/job1').get());
  await assertFails(anonRtdb.ref('job_status/alice/repo1/job1').set({ status: 'forged' }));
  await assertFails(anonRtdb.ref('presence/repo1/alice').get());
  await assertFails(anonRtdb.ref('presence/repo1/alice').set({ online: false }));
  await assertFails(anonRtdb.ref('/').get());
  await assertFails(anonRtdb.ref('/').set({ wiped: true }));

  // Authenticated User A can read own job_status, cannot write to it or nested child
  await assertSucceeds(aliceRtdb.ref('job_status/alice/repo1/job1').get());
  await assertFails(aliceRtdb.ref('job_status/alice/repo1/job1').set({ status: 'forged' }));
  await assertFails(aliceRtdb.ref('job_status/alice/repo1/job1/status').set('forged'));

  // Authenticated User A cannot read or write User B's job_status
  await assertFails(aliceRtdb.ref('job_status/bob/repo1/job1').get());
  await assertFails(aliceRtdb.ref('job_status/bob/repo1/job1').set({ status: 'forged' }));

  // Authenticated User A cannot read or write any other RTDB path
  await assertFails(aliceRtdb.ref('presence/repo1/alice').get());
  await assertFails(aliceRtdb.ref('presence/repo1/alice').set({ online: false }));
  await assertFails(aliceRtdb.ref('/').get());
  await assertFails(aliceRtdb.ref('/').set({ wiped: true }));
  await assertFails(aliceRtdb.ref('other/path').get());
  await assertFails(aliceRtdb.ref('other/path').set({ tampered: true }));
});
