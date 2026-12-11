import { useEffect, useRef } from 'react';

/**
 * Call `tick` every `ms` while `enabled`. The backend has no push channel, so this is how
 * pages notice a team reply or a new ticket. Polling pauses while the tab is hidden and
 * catches up as soon as it is shown again.
 */
export function usePoll(tick: () => unknown, ms: number, enabled = true) {
  const fn = useRef(tick);
  fn.current = tick;
  useEffect(() => {
    if (!enabled) return;
    let timer: number | undefined;
    const start = () => { stop(); timer = window.setInterval(() => { if (!document.hidden) void fn.current(); }, ms); };
    const stop = () => { if (timer) window.clearInterval(timer); timer = undefined; };
    const onVisible = () => { if (!document.hidden) { void fn.current(); start(); } };
    start();
    document.addEventListener('visibilitychange', onVisible);
    return () => { stop(); document.removeEventListener('visibilitychange', onVisible); };
  }, [ms, enabled]);
}

/** Poll intervals, overridable in tests through localStorage (`astrax.pollMs`). */
export function pollMs(fallback: number) {
  const v = Number(typeof localStorage !== 'undefined' ? localStorage.getItem('astrax.pollMs') : NaN);
  return Number.isFinite(v) && v > 0 ? v : fallback;
}
