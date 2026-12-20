// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useEffect } from 'react';
import { subscribeToJobStatus } from '../firebase';
import { useAuth } from './useAuth';

export function useJobStatus(repoId, jobId, enabled = true) {
  const { user } = useAuth();
  const [status, setStatus] = useState(null);

  useEffect(() => {
    if (!enabled || !user?.uid || !repoId || !jobId) return;

    const unsubscribe = subscribeToJobStatus(user.uid, repoId, jobId, (data) => {
      setStatus(data);
    });

    return () => {
      if (typeof unsubscribe === 'function') unsubscribe();
    };
  }, [enabled, user?.uid, repoId, jobId]);

  return status;
}
