#!/usr/bin/env node
/**
 * Playwright Performance Audit for /dashboard and /pr-review
 *
 * Launches headless Chromium under throttled network (Fast 3G), measures
 * First Paint / First Contentful Paint, checks perf.js marks
 * (repos-fetch, dashboard-repos-dropdown-render, pr-review-repos-dropdown-render),
 * and verifies that BlackHoleBackground, three, and markdown chunks are NOT
 * loaded on initial render.
 *
 * Usage:
 *   npm install --no-save playwright && npx playwright install chromium
 *   node scripts/playwright-perf.mjs --url http://localhost:5173
 */

const args = process.argv.slice(2);
const urlIdx = args.indexOf('--url');
const BASE_URL = (urlIdx !== -1 && args[urlIdx + 1]) || process.env.FRONTEND_URL || 'http://localhost:5173';

let chromium;
try {
  ({ chromium } = await import('playwright'));
} catch {
  console.error('Playwright is not installed. Run:\n  npm install --no-save playwright && npx playwright install chromium');
  process.exit(1);
}

async function auditRoute(browser, path) {
  const context = await browser.newContext();
  const page = await context.newPage();

  const cdp = await context.newCDPSession(page);
  await cdp.send('Network.enable');
  // Fast 3G throttling (~1.6 Mbps down, 750 Kbps up, 150ms RTT)
  await cdp.send('Network.emulateNetworkConditions', {
    offline: false,
    downloadThroughput: (1.6 * 1024 * 1024) / 8,
    uploadThroughput: (750 * 1024) / 8,
    latency: 150,
  });

  const requestedChunks = [];
  page.on('request', (req) => {
    const u = req.url();
    if (u.includes('/assets/') && u.endsWith('.js')) {
      requestedChunks.push({ file: u.split('/').pop(), t: Math.round(performance.now() - navStart) });
    }
  });

  const navStart = performance.now();
  await page.goto(`${BASE_URL}${path}`, { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1200);

  const metrics = await page.evaluate(() => {
    const paints = performance.getEntriesByType('paint').reduce((acc, p) => {
      acc[p.name] = Math.round(p.startTime);
      return acc;
    }, {});
    const marks = performance.getEntriesByType('mark').map((m) => ({
      name: m.name,
      startTime: Math.round(m.startTime),
    }));
    const measures = performance.getEntriesByType('measure').map((m) => ({
      name: m.name,
      duration: Math.round(m.duration),
    }));
    return { paints, marks, measures };
  });

  const elapsedMs = Math.round(performance.now() - navStart);
  const fcp = metrics.paints['first-contentful-paint'] ?? Infinity;
  const beforeFcpChunks = requestedChunks.filter((c) => c.t <= fcp).map((c) => c.file);
  const forbiddenOnFirstPaint = beforeFcpChunks.filter((c) =>
    /BlackHoleBackground|three|markdown/i.test(c)
  );

  console.log(`\n=== Route: ${path} (${elapsedMs}ms under Fast 3G) ===`);
  console.log('  Paints:', metrics.paints);
  console.log('  perf.js marks:', metrics.marks);
  console.log('  perf.js measures:', metrics.measures);
  console.log('  Loaded JS chunks:', requestedChunks.map((c) => c.file));
  console.log('  Forbidden heavy chunks before FCP:', forbiddenOnFirstPaint);

  await context.close();
}

const browser = await chromium.launch({ headless: true });
try {
  await auditRoute(browser, '/dashboard');
  await auditRoute(browser, '/pr-review');
} finally {
  await browser.close();
}
