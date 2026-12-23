// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

const SAFE_PROTOCOLS = new Set(['https:', 'http:']);
const SCHEME_PREFIX_RE = /^([a-zA-Z][a-zA-Z0-9+.-]*):/;
const MAILTO_RE = /^mailto:[^\s<>]+$/i;

function hasControlChars(str) {
  for (let i = 0; i < str.length; i += 1) {
    const code = str.charCodeAt(i);
    if (code < 0x20 || code === 0x7F) return true;
  }
  return false;
}

/**
 * Strict URL transform for ReactMarkdown `urlTransform`.
 *
 * Allows only `https:`, `http:`, `mailto:`, same-document `#fragment`, and
 * single-slash relative `/path` URLs. Rejects `javascript:`, `data:`, `vbscript:`,
 * protocol-relative `//host`, and control-character obfuscated schemes.
 */
export function safeMarkdownUrlTransform(rawUrl) {
  if (typeof rawUrl !== 'string') return '';
  if (hasControlChars(rawUrl)) return '';
  const cleaned = rawUrl.trim();
  if (!cleaned) return '';

  // Remove ASCII whitespace when probing for obfuscated schemes
  const schemeProbe = cleaned.replace(/\s+/g, '');
  if (!schemeProbe) return '';

  if (schemeProbe.startsWith('#')) {
    return cleaned;
  }

  if (schemeProbe.startsWith('/')) {
    // Reject protocol-relative //evil.com and /\evil.com
    if (schemeProbe.startsWith('//') || schemeProbe.startsWith('/\\')) {
      return '';
    }
    return cleaned;
  }

  const schemeMatch = SCHEME_PREFIX_RE.exec(schemeProbe);
  if (!schemeMatch) {
    return '';
  }

  const scheme = `${schemeMatch[1].toLowerCase()}:`;
  if (scheme === 'mailto:') {
    return MAILTO_RE.test(cleaned) ? cleaned : '';
  }

  if (!SAFE_PROTOCOLS.has(scheme)) {
    return '';
  }

  try {
    const parsed = new URL(cleaned);
    if (!SAFE_PROTOCOLS.has(parsed.protocol)) {
      return '';
    }
    return cleaned;
  } catch {
    return '';
  }
}

export function isExternalHttpUrl(safeUrl) {
  return typeof safeUrl === 'string' && (safeUrl.startsWith('https://') || safeUrl.startsWith('http://'));
}

/**
 * Strip an outer markdown code fence (```markdown ... ``` or ``` ... ```) when it
 * wraps the entire summary. Only strips when the fence covers the whole string,
 * so inner code blocks are never affected.
 */
export function stripMarkdownFence(raw) {
  if (typeof raw !== 'string') return raw;
  const trimmed = raw.trim();
  const fenceRe = /^```(\w+)?\n([\s\S]*?)\n```\s*$/;
  const m = fenceRe.exec(trimmed);
  if (m) return m[2];
  return raw;
}

/**
 * Fix headings missing a space after the # markers (e.g. "###Heading" -> "### Heading").
 * Only applied when the line is not inside a code block.
 */
export function fixHeadingSpacing(raw) {
  if (typeof raw !== 'string') return raw;
  return raw.split('\n').map((line) => {
    // Don't touch indented lines (possible code block content)
    if (/^\s/.test(line)) return line;
    return line.replace(/^(#{1,6})([^\s#])/, '$1 $2');
  }).join('\n');
}
