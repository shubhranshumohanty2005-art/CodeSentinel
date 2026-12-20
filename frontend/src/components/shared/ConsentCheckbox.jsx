// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useId } from 'react';
import { Link } from 'react-router-dom';
import { AI_CONSENT_VERSION } from '../../utils/aiConsent';

export default function ConsentCheckbox({
  checked = false,
  onChange,
  error = null,
  inputRef = null,
  className = '',
}) {
  const baseId = useId();
  const checkboxId = `${baseId}-consent`;
  const descId = `${baseId}-consent-desc`;
  const errorId = `${baseId}-consent-err`;

  return (
    <div
      className={`rounded-xl border transition-colors p-3 ${
        error
          ? 'border-red-500/70 bg-red-500/10'
          : 'border-white/10 bg-white/[0.02]'
      } ${className}`}
    >
      <label
        htmlFor={checkboxId}
        className="flex items-start gap-2.5 text-xs text-white/70 cursor-pointer"
      >
        <input
          id={checkboxId}
          ref={inputRef}
          type="checkbox"
          data-testid="ai-consent-checkbox"
          checked={checked}
          onChange={(e) => onChange?.(e.target.checked)}
          aria-invalid={Boolean(error)}
          aria-describedby={error ? `${descId} ${errorId}` : descId}
          className="mt-0.5 accent-accent focus:ring-2 focus:ring-accent focus:outline-none"
        />
        <span id={descId}>
          I consent to sending this repository&apos;s code diffs, file snippets, and metadata to
          third-party AI providers (NVIDIA NIM, Google Gemini, or Groq) for analysis (not used for
          model training,{' '}
          <Link to="/privacy" className="text-accent hover:underline">
            Privacy Policy
          </Link>
          , v{AI_CONSENT_VERSION}). Free shared AI quota (~25 analyses/day per user).
        </span>
      </label>

      {error && (
        <p id={errorId} role="alert" className="text-xs text-red-300 mt-1.5 font-medium pl-6">
          {error}
        </p>
      )}
    </div>
  );
}
