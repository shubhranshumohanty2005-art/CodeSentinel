const SAFE_PROTOCOLS = new Set(['https:', 'http:']);
// eslint-disable-next-line no-control-regex
const CONTROL_CHARS_RE = /[\u0000-\u001F\u007F]/g;
const SCHEME_PREFIX_RE = /^([a-zA-Z][a-zA-Z0-9+.-]*):/;
const MAILTO_RE = /^mailto:[^\s<>]+$/i;

/**
 * Strict URL transform for ReactMarkdown `urlTransform`.
 *
 * Allows only `https:`, `http:`, `mailto:`, same-document `#fragment`, and
 * single-slash relative `/path` URLs. Rejects `javascript:`, `data:`, `vbscript:`,
 * protocol-relative `//host`, and control-character obfuscated schemes.
 */
export function safeMarkdownUrlTransform(rawUrl) {
  if (typeof rawUrl !== 'string') return '';
  if (CONTROL_CHARS_RE.test(rawUrl)) return '';
  const cleaned = rawUrl.trim();
  if (!cleaned) return '';

  // Remove ASCII whitespace when probing for obfuscated schemes
  const schemeProbe = cleaned.replace(/[\u0000-\u0020]+/g, '');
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
