import { useState, useEffect } from 'react';
import { subscribeToJobStatus } from '../firebase';
import { useAuth } from './useAuth';

export function useJobStatus(repoId, jobId) {
  const { user } = useAuth();
  const [status, setStatus] = useState(null);

  useEffect(() => {
    if (!user?.uid || !repoId || !jobId) return;

    const unsubscribe = subscribeToJobStatus(user.uid, repoId, jobId, (data) => {
      setStatus(data);
    });

    return () => {
      if (typeof unsubscribe === 'function') unsubscribe();
    };
  }, [user?.uid, repoId, jobId]);

  return status;
}
