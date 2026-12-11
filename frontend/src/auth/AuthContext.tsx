import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Auth } from '../api/endpoints';
import { onUnauthorized } from '../api/client';
import { session, type Session } from './session';

type EndReason = 'expired' | 'logged_out' | null;

interface AuthValue {
  user: Session | null;
  /** True while the stored token is being checked with the server on first load. */
  checking: boolean;
  endReason: EndReason;
  login: (username: string, password: string) => Promise<Session>;
  logout: () => Promise<void>;
}

const Ctx = createContext<AuthValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<Session | null>(() => session.get());
  const [checking, setChecking] = useState(() => session.get() !== null);
  const [endReason, setEndReason] = useState<EndReason>(null);

  const end = useCallback((reason: EndReason) => {
    session.clear();
    setUser(null);
    setEndReason(reason);
  }, []);

  // A stored token may have been revoked server-side: confirm it once.
  useEffect(() => {
    if (!checking) return;
    Auth.me()
      .then((me) => setUser((u) => (u ? { ...u, username: me.username, role: me.role } : u)))
      .catch(() => end('expired'))
      .finally(() => setChecking(false));
  }, [checking, end]);

  useEffect(() => { const off = onUnauthorized(() => end("expired")); return () => { off(); }; }, [end]);

  // Sign out when the token expires, so the user never meets a wall of 401s.
  useEffect(() => {
    if (!user) return;
    const ms = user.expiresAt - Date.now();
    const t = window.setTimeout(() => end('expired'), Math.max(0, ms));
    return () => window.clearTimeout(t);
  }, [user, end]);

  const login = useCallback(async (username: string, password: string) => {
    const out = await Auth.login(username, password);
    const s: Session = { token: out.access_token, username, role: out.role, expiresAt: Date.now() + out.expires_in * 1000 };
    session.set(s);
    setUser(s);
    setEndReason(null);
    return s;
  }, []);

  const logout = useCallback(async () => {
    try { await Auth.logout(); } catch { /* the token is dropped locally either way */ }
    end('logged_out');
  }, [end]);

  const value = useMemo(() => ({ user, checking, endReason, login, logout }), [user, checking, endReason, login, logout]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useAuth() {
  const v = useContext(Ctx);
  if (!v) throw new Error('useAuth outside AuthProvider');
  return v;
}
