import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToString } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { safeMarkdownUrlTransform, isExternalHttpUrl, stripMarkdownFence, fixHeadingSpacing } from './markdownSafety.js';
import { AI_CONSENT_VERSION } from './aiConsent.js';

test('safeMarkdownUrlTransform allows https, http, mailto, hash fragments, and safe relative paths', () => {
  assert.equal(safeMarkdownUrlTransform('https://github.com/octo/app'), 'https://github.com/octo/app');
  assert.equal(safeMarkdownUrlTransform('http://localhost:8000/docs'), 'http://localhost:8000/docs');
  assert.equal(safeMarkdownUrlTransform('mailto:security@codesentinel.dev'), 'mailto:security@codesentinel.dev');
  assert.equal(safeMarkdownUrlTransform('#privacy-policy'), '#privacy-policy');
  assert.equal(safeMarkdownUrlTransform('/docs/getting-started'), '/docs/getting-started');
});

test('safeMarkdownUrlTransform blocks javascript, data, vbscript, file, protocol-relative, and obfuscated URLs', () => {
  const dangerous = [
    'javascript:alert(1)',
    'JAVASCRIPT:alert(document.cookie)',
    '  javascript:alert(1)  ',
    'java\tscript:alert(1)',
    'java\nscript:alert(1)',
    'java\u0000script:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'data:image/svg+xml,<svg onload=alert(1)>',
    'vbscript:msgbox(1)',
    'file:///etc/passwd',
    'blob:https://example.com/123',
    '//evil.example.com/phish',
    '/\\evil.example.com/phish',
    'mailto:bad\nheader@example.com',
    '',
    null,
    undefined,
    123,
  ];

  for (const url of dangerous) {
    assert.equal(safeMarkdownUrlTransform(url), '', `Expected URL to be blocked: ${String(url)}`);
  }
});

test('isExternalHttpUrl detects http and https URLs only', () => {
  assert.equal(isExternalHttpUrl('https://example.com'), true);
  assert.equal(isExternalHttpUrl('http://example.com'), true);
  assert.equal(isExternalHttpUrl('/local/path'), false);
  assert.equal(isExternalHttpUrl('#section'), false);
  assert.equal(isExternalHttpUrl('mailto:a@b.com'), false);
  assert.equal(isExternalHttpUrl(''), false);
});

test('AI_CONSENT_VERSION is the expected version string', () => {
  assert.equal(AI_CONSENT_VERSION, '2026-12-23');
});

test('remarkGfm renders GitHub-flavored markdown: tables, task lists, strikethrough, autolinks', () => {
  const gfm = `
| PR | Status |
|----|--------|
| #1 | Open   |
| #2 | Merged |

- [x] Done item
- [ ] Pending item

~~strikethrough~~

See https://github.com/octo/app for details.
`;

  const html = renderToString(
    React.createElement(ReactMarkdown, {
      urlTransform: safeMarkdownUrlTransform,
      remarkPlugins: [remarkGfm],
    }, gfm)
  );

  assert.ok(html.includes('<table>'), 'Should render GFM tables');
  assert.ok(html.includes('<input type="checkbox" disabled="" checked=""'), 'Should render checked task list');
  assert.ok(html.includes('<input type="checkbox" disabled=""'), 'Should render unchecked task list');
  assert.ok(html.includes('<del>strikethrough</del>'), 'Should render strikethrough');
  assert.ok(html.includes('<a href="https://github.com/octo/app">'), 'Should render autolink');
});

test('stripMarkdownFence strips outer markdown code fence', () => {
  assert.equal(
    stripMarkdownFence('```markdown\n# Hello\n\nSome text.\n```'),
    '# Hello\n\nSome text.'
  );
  assert.equal(
    stripMarkdownFence('```\n# Hello\n\nSome text.\n```'),
    '# Hello\n\nSome text.'
  );
  assert.equal(stripMarkdownFence('# Hello\n\nSome text.'), '# Hello\n\nSome text.');
  assert.equal(stripMarkdownFence('```markdown\n# Only opening fence\n'), '```markdown\n# Only opening fence\n');
  assert.equal(stripMarkdownFence(''), '');
});

test('stripMarkdownFence does not affect inner code blocks', () => {
  const input = 'Here is inline `code`.\n\n```\nconst x = 1;\n```\n\nMore text.';
  assert.equal(stripMarkdownFence(input), input);
});

test('fixHeadingSpacing adds space after # markers', () => {
  assert.equal(fixHeadingSpacing('###Heading'), '### Heading');
  assert.equal(fixHeadingSpacing('#Heading'), '# Heading');
  assert.equal(fixHeadingSpacing('##  Heading'), '##  Heading');
  assert.equal(fixHeadingSpacing('### Heading'), '### Heading');
  assert.equal(fixHeadingSpacing('Not a heading'), 'Not a heading');
  assert.equal(fixHeadingSpacing('   Indented code'), '   Indented code');
});

test('stripMarkdownFence + fixHeadingSpacing work together', () => {
  const input = '```markdown\n###Heading\n\nSome **bold** text.\n\n- [x] Task\n```';
  const stripped = stripMarkdownFence(input);
  assert.equal(stripped, '###Heading\n\nSome **bold** text.\n\n- [x] Task');
  const fixed = fixHeadingSpacing(stripped);
  assert.equal(fixed, '### Heading\n\nSome **bold** text.\n\n- [x] Task');
});
