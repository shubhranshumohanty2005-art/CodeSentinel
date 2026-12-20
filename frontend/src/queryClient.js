// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { QueryClient } from '@tanstack/react-query';
import { createSyncStoragePersister } from '@tanstack/query-sync-storage-persister';
import { shouldDehydrateSuccessQuery } from './utils/authRetry';

export const RQ_STORAGE_KEY = 'codesentinel_rq_cache_v1';

export const PERSIST_DEHYDRATE_OPTIONS = {
  shouldDehydrateQuery: shouldDehydrateSuccessQuery,
};

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 5 * 60 * 1000, // 5 minutes
      gcTime: 30 * 60 * 1000,   // 30 minutes
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

export const queryPersister = createSyncStoragePersister({
  storage: typeof window !== 'undefined' ? window.localStorage : undefined,
  key: RQ_STORAGE_KEY,
});

export function clearPersistedQueryCache() {
  queryClient.clear();
  if (typeof window !== 'undefined' && window.localStorage) {
    try {
      window.localStorage.removeItem(RQ_STORAGE_KEY);
      // Also clean up any legacy custom-cache keys
      for (let i = window.localStorage.length - 1; i >= 0; i--) {
        const k = window.localStorage.key(i);
        if (k && k.startsWith('cs_qcache_v1:')) {
          window.localStorage.removeItem(k);
        }
      }
    } catch {
      // Ignore storage errors
    }
  }
}
