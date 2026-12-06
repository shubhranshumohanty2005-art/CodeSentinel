import test from 'node:test';
import assert from 'node:assert/strict';
import { DEFAULT_PUBLIC_STATUS_PAGE_URL, getPublicStatusPageUrl } from './statusConfig.js';

test('getPublicStatusPageUrl returns the default UptimeRobot status page URL when env is unset', () => {
  assert.equal(DEFAULT_PUBLIC_STATUS_PAGE_URL, 'https://stats.uptimerobot.com/hn7iVIOolF');
  assert.equal(getPublicStatusPageUrl(undefined), DEFAULT_PUBLIC_STATUS_PAGE_URL);
  assert.equal(getPublicStatusPageUrl({}), DEFAULT_PUBLIC_STATUS_PAGE_URL);
  assert.equal(getPublicStatusPageUrl({ VITE_STATUS_PAGE_URL: '   ' }), DEFAULT_PUBLIC_STATUS_PAGE_URL);
});

test('getPublicStatusPageUrl honors a valid VITE_STATUS_PAGE_URL override and rejects unsafe schemes', () => {
  assert.equal(
    getPublicStatusPageUrl({ VITE_STATUS_PAGE_URL: ' https://status.example.com/custom ' }),
    'https://status.example.com/custom'
  );
  assert.equal(
    getPublicStatusPageUrl({ VITE_STATUS_PAGE_URL: 'javascript:alert(1)' }),
    DEFAULT_PUBLIC_STATUS_PAGE_URL
  );
});
