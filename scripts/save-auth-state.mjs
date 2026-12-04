#!/usr/bin/env node
/**
 * Open a headed Chromium browser so you can sign in once with GitHub,
 * then save Playwright storageState + Firebase IndexedDB session to auth.json
 * (gitignored) for authenticated performance runs.
 *
 * Usage:
 *   node scripts/save-auth-state.mjs
 *   node scripts/save-auth-state.mjs --url https://code-sentinel-seven.vercel.app --out auth.json --timeout-ms 600000
 *   node scripts/save-auth-state.mjs --cdp http://127.0.0.1:9222
 */

import fs from 'node:fs';

const args = process.argv.slice(2);
function getArg(name, fallback) {
  const idx = args.indexOf(name);
  return idx !== -1 && args[idx + 1] && !args[idx + 1].startsWith('--') ? args[idx + 1] : fallback;
}
function getCdpUrl() {
  const idx = args.indexOf('--cdp');
  if (idx === -1) return process.env.CDP_URL || '';
  const next = args[idx + 1];
  return next && !next.startsWith('--') ? next : 'http://127.0.0.1:9222';
}

const BASE_URL = getArg('--url', process.env.FRONTEND_URL || 'https://code-sentinel-seven.vercel.app');
const OUT_FILE = getArg('--out', 'auth.json');
const TIMEOUT_MS = Number(getArg('--timeout-ms', '600000'));
const CDP_URL = getCdpUrl();

function hasFirebaseTokenInState(saved) {
  return (saved.origins || []).some((o) =>
    (o.indexedDB || []).some((db) =>
      (db.stores || db.objectStores || []).some((st) =>
        (st.records || []).some((rec) =>
          Boolean(rec?.value?.value?.stsTokenManager?.accessToken || rec?.value?.stsTokenManager?.accessToken)
        )
      )
    )
  );
}

async function captureViaDirectCdp() {
  const cdpOrigin = CDP_URL.replace(/\/+$/, '');
  console.log(`Attaching to existing Chrome via direct CDP at ${cdpOrigin} ...`);
  const list = await fetch(`${cdpOrigin}/json/list`).then((r) => r.json());
  let target = list.find((t) => t.type === 'page' && t.url && t.url.startsWith(BASE_URL));
  if (!target) {
    target = await fetch(`${cdpOrigin}/json/new?${encodeURIComponent(`${BASE_URL}/login`)}`, { method: 'PUT' }).then((r) =>
      r.json()
    );
  }
  await fetch(`${cdpOrigin}/json/activate/${target.id}`).catch(() => {});

  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = () => reject(new Error(`Failed to connect CDP WebSocket at ${target.webSocketDebuggerUrl}`));
  });

  let nextId = 1;
  const pending = new Map();
  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(msg.error.message));
      else resolve(msg.result);
    }
  };
  const send = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const id = nextId++;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params }));
    });

  await send('Page.bringToFront').catch(() => {});
  console.log(`Complete the GitHub sign-in flow in the browser window. Waiting up to ${Math.round(TIMEOUT_MS / 1000)}s...`);

  const deadline = Date.now() + TIMEOUT_MS;
  let lastLogAt = 0;
  let extracted = null;
  const evalExpr = `(async () => {
    try {
      return await new Promise((resolve) => {
        const req = indexedDB.open('firebaseLocalStorageDb');
        req.onerror = () => resolve(null);
        req.onsuccess = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains('firebaseLocalStorage')) return resolve(null);
          const getAll = db.transaction('firebaseLocalStorage', 'readonly').objectStore('firebaseLocalStorage').getAll();
          getAll.onerror = () => resolve(null);
          getAll.onsuccess = () => {
            const records = getAll.result || [];
            const hit = records.find((item) => item?.value?.stsTokenManager?.accessToken);
            if (!hit) return resolve(null);
            const ls = Object.entries(localStorage).map(([name, value]) => ({ name, value }));
            resolve({
              uid: hit.value.uid,
              origin: window.location.origin,
              localStorage: ls,
              records: records.map((r) => ({ value: r })),
            });
          };
        };
      });
    } catch {
      return null;
    }
  })()`;

  try {
    while (Date.now() < deadline) {
      try {
        const res = await send('Runtime.evaluate', { expression: evalExpr, awaitPromise: true, returnByValue: true });
        if (res?.result?.value?.uid) {
          extracted = res.result.value;
          break;
        }
      } catch {}
      const now = Date.now();
      if (lastLogAt === 0 || now - lastLogAt >= 15000) {
        const secsLeft = Math.max(0, Math.ceil((deadline - now) / 1000));
        console.log(`waiting for sign-in... ${secsLeft}s left`);
        lastLogAt = now;
      }
      await new Promise((r) => setTimeout(r, 750));
    }

    if (!extracted) {
      throw new Error(`Timed out after ${Math.round(TIMEOUT_MS / 1000)}s waiting for GitHub sign-in.`);
    }

    await new Promise((r) => setTimeout(r, 1500));
    const { cookies = [] } = await send('Network.getAllCookies').catch(() => ({ cookies: [] }));
    const saved = {
      cookies: cookies.map((c) => ({
        name: c.name,
        value: c.value,
        domain: c.domain,
        path: c.path,
        expires: typeof c.expires === 'number' && c.expires > 0 ? c.expires : -1,
        httpOnly: Boolean(c.httpOnly),
        secure: Boolean(c.secure),
        sameSite: c.sameSite === 'Strict' || c.sameSite === 'Lax' || c.sameSite === 'None' ? c.sameSite : 'Lax',
      })),
      origins: [
        {
          origin: extracted.origin,
          localStorage: extracted.localStorage,
          indexedDB: [
            {
              name: 'firebaseLocalStorageDb',
              version: 1,
              stores: [
                {
                  name: 'firebaseLocalStorage',
                  keyPath: 'fbase_key',
                  autoIncrement: false,
                  records: extracted.records,
                  indexes: [],
                },
              ],
            },
          ],
        },
      ],
    };

    if (!hasFirebaseTokenInState(saved)) {
      throw new Error(`Extracted CDP session for uid=${extracted.uid}, but Firebase IndexedDB token record was missing.`);
    }
    fs.writeFileSync(OUT_FILE, JSON.stringify(saved, null, 2));
    console.log(`\nSaved authenticated browser state (uid=${extracted.uid}) to: ${OUT_FILE}`);
    console.log('Next, run authenticated Playwright perf checks:');
    console.log(`  node scripts/playwright-perf.mjs --url ${BASE_URL} --storage-state ${OUT_FILE} --network both`);
  } finally {
    ws.close();
  }
}

if (CDP_URL) {
  await captureViaDirectCdp();
  process.exit(0);
}

let chromium;
try {
  ({ chromium } = await import('playwright'));
} catch {
  console.error('Playwright is not installed. Run:\n  npm install --no-save playwright && npx playwright install chromium');
  process.exit(1);
}

console.log(`Launching headed Chromium for ${BASE_URL}/login ...`);
console.log(`Complete the GitHub sign-in flow in the browser window. Waiting up to ${Math.round(TIMEOUT_MS / 1000)}s...`);

const browser = await chromium.launch({ headless: false });
try {
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.goto(`${BASE_URL}/login`, { waitUntil: 'commit', timeout: 60000 });
  await page.bringToFront().catch(() => {});

  // Poll from Node using page.evaluate (Playwright waitForFunction treats unawaited Promises as truthy)
  const deadline = Date.now() + TIMEOUT_MS;
  let lastLogAt = 0;
  let signedInUid = null;
  while (Date.now() < deadline) {
    if (page.isClosed()) {
      throw new Error('Browser window was closed before sign-in completed.');
    }
    signedInUid = await page
      .evaluate(async () => {
        if (window.location.pathname === '/login') return null;
        try {
          return await new Promise((resolve) => {
            const req = indexedDB.open('firebaseLocalStorageDb');
            req.onerror = () => resolve(null);
            req.onsuccess = () => {
              const db = req.result;
              if (!db.objectStoreNames.contains('firebaseLocalStorage')) {
                resolve(null);
                return;
              }
              const tx = db.transaction('firebaseLocalStorage', 'readonly');
              const getAll = tx.objectStore('firebaseLocalStorage').getAll();
              getAll.onerror = () => resolve(null);
              getAll.onsuccess = () => {
                const items = getAll.result || [];
                const hit = items.find((item) => item?.value?.stsTokenManager?.accessToken);
                resolve(hit?.value?.uid || null);
              };
            };
          });
        } catch {
          return null;
        }
      })
      .catch(() => null);

    if (signedInUid) break;
    const now = Date.now();
    if (lastLogAt === 0 || now - lastLogAt >= 15000) {
      const secsLeft = Math.max(0, Math.ceil((deadline - now) / 1000));
      console.log(`waiting for sign-in... ${secsLeft}s left`);
      lastLogAt = now;
    }
    await page.waitForTimeout(750);
  }

  if (!signedInUid) {
    throw new Error(`Timed out after ${Math.round(TIMEOUT_MS / 1000)}s waiting for GitHub sign-in.`);
  }

  // Give initial repos fetch / localStorage persistence a moment to settle
  await page.waitForTimeout(2000);
  await context.storageState({ path: OUT_FILE, indexedDB: true });

  const saved = JSON.parse(fs.readFileSync(OUT_FILE, 'utf8'));
  const hasIdbToken = (saved.origins || []).some((o) =>
    (o.indexedDB || []).some((db) =>
      (db.stores || db.objectStores || []).some((st) =>
        (st.records || []).some((rec) =>
          Boolean(rec?.value?.value?.stsTokenManager?.accessToken || rec?.value?.stsTokenManager?.accessToken)
        )
      )
    )
  );
  if (!hasIdbToken) {
    throw new Error(`Saved ${OUT_FILE}, but Firebase IndexedDB token record was missing.`);
  }

  console.log(`\nSaved authenticated browser state (uid=${signedInUid}) to: ${OUT_FILE}`);
  console.log('Next, run authenticated Playwright perf checks:');
  console.log(`  node scripts/playwright-perf.mjs --url ${BASE_URL} --storage-state ${OUT_FILE} --network both`);
} finally {
  if (!CDP_URL) {
    await browser.close();
  } else {
    await browser.close().catch(() => {});
  }
}
