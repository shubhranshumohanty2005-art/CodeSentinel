#!/usr/bin/env node
/**
 * Open a headed Chromium browser so you can sign in once with GitHub,
 * then save Playwright storageState + Firebase IndexedDB session to auth.json
 * (gitignored) for authenticated performance runs.
 *
 * Usage:
 *   node scripts/save-auth-state.mjs
 *   node scripts/save-auth-state.mjs --url https://code-sentinel-seven.vercel.app --out auth.json
 */

const args = process.argv.slice(2);
function getArg(name, fallback) {
  const idx = args.indexOf(name);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : fallback;
}

const BASE_URL = getArg('--url', process.env.FRONTEND_URL || 'https://code-sentinel-seven.vercel.app');
const OUT_FILE = getArg('--out', 'auth.json');
const TIMEOUT_MS = Number(getArg('--timeout-ms', '180000'));

let chromium;
try {
  ({ chromium } = await import('playwright'));
} catch {
  console.error('Playwright is not installed. Run:\n  npm install --no-save playwright && npx playwright install chromium');
  process.exit(1);
}

console.log(`Launching headed Chromium for ${BASE_URL}/login ...`);
console.log('Complete the GitHub sign-in flow in the browser window. Waiting up to 3 minutes...');

const browser = await chromium.launch({ headless: false });
try {
  const context = await browser.newContext();
  const page = await context.newPage();

  await page.goto(`${BASE_URL}/login`, { waitUntil: 'domcontentloaded' });

  // Wait until navigated past /login AND Firebase IndexedDB has an authUser entry
  await page.waitForFunction(
    async () => {
      if (window.location.pathname === '/login') return false;
      try {
        const hasAuth = await new Promise((resolve) => {
          const req = indexedDB.open('firebaseLocalStorageDb');
          req.onerror = () => resolve(false);
          req.onsuccess = () => {
            const db = req.result;
            if (!db.objectStoreNames.contains('firebaseLocalStorage')) {
              resolve(false);
              return;
            }
            const tx = db.transaction('firebaseLocalStorage', 'readonly');
            const getAll = tx.objectStore('firebaseLocalStorage').getAll();
            getAll.onerror = () => resolve(false);
            getAll.onsuccess = () => {
              const items = getAll.result || [];
              resolve(items.some((item) => item?.value?.stsTokenManager?.accessToken));
            };
          };
        });
        return hasAuth;
      } catch {
        return false;
      }
    },
    undefined,
    { timeout: TIMEOUT_MS }
  );

  // Give initial repos fetch / persistence a moment to settle
  await page.waitForTimeout(1500);
  await context.storageState({ path: OUT_FILE, indexedDB: true });

  console.log(`\nSaved authenticated browser state (including Firebase IndexedDB) to: ${OUT_FILE}`);
  console.log('Next, run authenticated Playwright perf checks:');
  console.log(`  node scripts/playwright-perf.mjs --url ${BASE_URL} --storage-state ${OUT_FILE} --network both`);
} finally {
  await browser.close();
}
