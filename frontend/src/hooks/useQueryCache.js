import { useEffect, useState, useCallback } from 'react';

const STORAGE_PREFIX = 'cs_qcache_v1:';
const memoryCache = new Map(); // key -> { data, updatedAt }
const inFlight = new Map();    // key -> Promise
const listeners = new Map();   // key -> Set<fn>

function serializeKey(queryKey) {
  return Array.isArray(queryKey) ? JSON.stringify(queryKey) : String(queryKey);
}

function readPersisted(key, gcTime) {
  if (typeof window === 'undefined' || !window.localStorage) return null;
  try {
    const raw = window.localStorage.getItem(`${STORAGE_PREFIX}${key}`);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed.updatedAt !== 'number') return null;
    if (Date.now() - parsed.updatedAt > gcTime) {
      window.localStorage.removeItem(`${STORAGE_PREFIX}${key}`);
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

function writePersisted(key, entry) {
  if (typeof window === 'undefined' || !window.localStorage) return;
  try {
    window.localStorage.setItem(`${STORAGE_PREFIX}${key}`, JSON.stringify(entry));
  } catch {
    // Ignore storage quota errors
  }
}

function getEntry(key, gcTime) {
  const mem = memoryCache.get(key);
  if (mem) {
    if (Date.now() - mem.updatedAt <= gcTime) return mem;
    memoryCache.delete(key);
  }
  const disk = readPersisted(key, gcTime);
  if (disk) {
    memoryCache.set(key, disk);
    return disk;
  }
  return null;
}

function notify(key) {
  const subs = listeners.get(key);
  if (!subs) return;
  const entry = memoryCache.get(key) || null;
  subs.forEach((fn) => fn(entry));
}

export async function fetchQuery(queryKey, queryFn, { staleTime = 300000, gcTime = 1800000, force = false } = {}) {
  const key = serializeKey(queryKey);
  const existing = getEntry(key, gcTime);
  const isFresh = existing && (Date.now() - existing.updatedAt < staleTime);

  if (!force && isFresh) {
    return existing.data;
  }

  if (inFlight.has(key)) {
    return inFlight.get(key);
  }

  const promise = Promise.resolve()
    .then(() => queryFn())
    .then((data) => {
      const entry = { data, updatedAt: Date.now() };
      memoryCache.set(key, entry);
      writePersisted(key, entry);
      notify(key);
      return data;
    })
    .finally(() => {
      inFlight.delete(key);
    });

  inFlight.set(key, promise);
  return promise;
}

export function prefetchQuery(queryKey, queryFn, options) {
  return fetchQuery(queryKey, queryFn, options).catch(() => null);
}

export function setQueryData(queryKey, updater) {
  const key = serializeKey(queryKey);
  const prev = memoryCache.get(key)?.data;
  const nextData = typeof updater === 'function' ? updater(prev) : updater;
  const entry = { data: nextData, updatedAt: Date.now() };
  memoryCache.set(key, entry);
  writePersisted(key, entry);
  notify(key);
}

export function clearQueryCache(prefix = '') {
  for (const key of Array.from(memoryCache.keys())) {
    if (!prefix || key.includes(prefix)) {
      memoryCache.delete(key);
      notify(key);
    }
  }
  if (typeof window !== 'undefined' && window.localStorage) {
    try {
      for (let i = window.localStorage.length - 1; i >= 0; i--) {
        const k = window.localStorage.key(i);
        if (k && k.startsWith(STORAGE_PREFIX) && (!prefix || k.includes(prefix))) {
          window.localStorage.removeItem(k);
        }
      }
    } catch {
      // Ignore storage access errors
    }
  }
}

export function useQueryCache(queryKey, queryFn, { enabled = true, staleTime = 300000, gcTime = 1800000 } = {}) {
  const key = serializeKey(queryKey);
  const initial = enabled ? getEntry(key, gcTime) : null;

  const [data, setData] = useState(() => initial?.data);
  const [isLoading, setIsLoading] = useState(() => Boolean(enabled && !initial));
  const [isFetching, setIsFetching] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!enabled) return;

    const existing = getEntry(key, gcTime);
    if (existing) {
      setData(existing.data);
      setIsLoading(false);
    } else {
      setIsLoading(true);
    }

    const onUpdate = (entry) => {
      setData(entry?.data);
      setIsLoading(false);
    };

    if (!listeners.has(key)) listeners.set(key, new Set());
    listeners.get(key).add(onUpdate);

    const isStale = !existing || (Date.now() - existing.updatedAt >= staleTime);
    if (isStale) {
      setIsFetching(true);
      setError(null);
      fetchQuery(key, queryFn, { staleTime, gcTime })
        .catch((e) => {
          if (!existing) {
            setError(e?.message || 'Failed to fetch');
          }
        })
        .finally(() => {
          setIsFetching(false);
          setIsLoading(false);
        });
    }

    return () => {
      listeners.get(key)?.delete(onUpdate);
    };
  }, [key, enabled, staleTime, gcTime]);

  const refetch = useCallback(async () => {
    if (!enabled) return null;
    setIsFetching(true);
    setError(null);
    try {
      return await fetchQuery(key, queryFn, { staleTime, gcTime, force: true });
    } catch (e) {
      setError(e?.message || 'Failed to fetch');
      return null;
    } finally {
      setIsFetching(false);
      setIsLoading(false);
    }
  }, [key, enabled, staleTime, gcTime]);

  return { data, isLoading, isFetching, error, refetch };
}
