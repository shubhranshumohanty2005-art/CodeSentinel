// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useContext } from 'react';
import { ConsentContext } from './consentContext';

/**
 * ConsentContext — manages cookie/storage consent state.
 *
 * Storage keys (documented in Cookie Policy):
 *   cs_consent          – current preferences { essential, functional, analytics, version, timestamp }
 *   cs_consent_records  – array of past consent records for audit
 *
 * Any component can use `useConsent()` to:
 *   - check `hasConsent('functional')` before loading optional scripts
 *   - call `updateConsent({ functional: true, analytics: false })` to save choices
 *   - call `openPreferences()` to show the banner
 */
export function useConsent() {
  const ctx = useContext(ConsentContext);
  if (!ctx) throw new Error('useConsent must be used within ConsentProvider');
  return ctx;
}
