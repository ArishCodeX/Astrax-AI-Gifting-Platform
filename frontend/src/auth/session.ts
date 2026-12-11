import type { Role } from '../api/types';

export interface Session { token: string; username: string; role: Role; expiresAt: number }
const KEY = 'astrax.session';

// Kept in sessionStorage: closing the tab signs you out, and the token never outlives its 2-hour expiry.
export const session = {
  get(): Session | null {
    try {
      const s = JSON.parse(sessionStorage.getItem(KEY) ?? 'null') as Session | null;
      if (!s || s.expiresAt <= Date.now()) return null;
      return s;
    } catch {
      return null;
    }
  },
  set(s: Session) { sessionStorage.setItem(KEY, JSON.stringify(s)); },
  clear() { sessionStorage.removeItem(KEY); },
};
