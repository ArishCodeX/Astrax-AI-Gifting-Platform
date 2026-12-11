import { useEffect, useState } from 'react';

/** The current time, re-read every `ms`, for "updated 2 min ago" labels. */
export function useNow(ms: number) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => { const t = window.setInterval(() => setNow(Date.now()), ms); return () => window.clearInterval(t); }, [ms]);
  return now;
}
