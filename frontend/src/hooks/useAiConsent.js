// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useEffect, useCallback } from 'react';
import { useAuth } from './useAuth';
import { readAiConsent, writeAiConsent } from '../utils/aiConsent';

const CONSENT_EVENT = 'cs-consent-updated';

export function useAiConsent() {
  const { user } = useAuth();
  const uid = user?.uid || null;
  const [consentRecord, setConsentRecord] = useState(() => (uid ? readAiConsent(uid) : null));

  useEffect(() => {
    setConsentRecord(uid ? readAiConsent(uid) : null);
  }, [uid]);

  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    const sync = () => setConsentRecord(uid ? readAiConsent(uid) : null);
    window.addEventListener(CONSENT_EVENT, sync);
    return () => window.removeEventListener(CONSENT_EVENT, sync);
  }, [uid]);

  const setConsented = useCallback(
    (checked) => {
      const next = writeAiConsent(uid, Boolean(checked));
      setConsentRecord(next);
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent(CONSENT_EVENT));
      }
      return next;
    },
    [uid]
  );

  const withdrawConsent = useCallback(() => setConsented(false), [setConsented]);

  return {
    consented: Boolean(consentRecord?.consented),
    consentRecord,
    setConsented,
    withdrawConsent,
  };
}
