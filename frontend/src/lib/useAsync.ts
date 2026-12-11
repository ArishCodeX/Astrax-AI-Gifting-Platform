import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '../api/client';

export interface AsyncState<T> {
  data: T | undefined; error: ApiError | null; loading: boolean; reload: () => Promise<void>; setData: (d: T) => void;
  /** Re-fetch quietly: no loading state, and a failure keeps the data already shown. */
  refresh: () => Promise<void>;
  /** When data last arrived from the server. */
  fetchedAt: number | null;
}

/** Load data on mount (and when deps change). Keeps the last good data while reloading. */
export function useAsync<T>(fn: () => Promise<T>, deps: unknown[]): AsyncState<T> {
  const [data, setData] = useState<T>();
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(true);
  const [fetchedAt, setFetchedAt] = useState<number | null>(null);
  const seq = useRef(0);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const run = useCallback(fn, deps);

  const reload = useCallback(async () => {
    const me = ++seq.current;
    setLoading(true);
    try {
      const d = await run();
      if (me === seq.current) { setData(d); setError(null); setFetchedAt(Date.now()); }
    } catch (e) {
      if (me === seq.current) setError(e instanceof ApiError ? e : new ApiError(0, String(e)));
    } finally {
      if (me === seq.current) setLoading(false);
    }
  }, [run]);

  const refresh = useCallback(async () => {
    const me = ++seq.current;
    try {
      const d = await run();
      if (me === seq.current) { setData(d); setError(null); setFetchedAt(Date.now()); }
    } catch {
      /* keep what is on screen; the next poll or a manual reload will try again */
    }
  }, [run]);

  useEffect(() => { void reload(); }, [reload]);
  return { data, error, loading, reload, setData, refresh, fetchedAt };
}
