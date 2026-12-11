import { NavLink, Outlet, Link, useNavigate } from 'react-router-dom';
import { useAuth } from '../auth/AuthContext';
import { Button } from './ui';
import './shell.css';

export function AppShell() {
  const { user, logout } = useAuth();
  const nav = useNavigate();
  // An explicit log-out shouldn't send the next person back to this page.
  const out = async () => { await logout(); nav('/login', { replace: true, state: {} }); };
  return (
    <div className="shell">
      <a className="skip" href="#main">Skip to content</a>
      <header className="topbar">
        <Link to="/" className="wordmark" aria-label="Astrax home">Astrax</Link>
        <nav aria-label="Main" className="mainnav">
          <NavLink to="/" end>Requests</NavLink>
          <NavLink to="/new">New hamper</NavLink>
          {user?.role === 'admin' && <NavLink to="/admin">Admin console</NavLink>}
        </nav>
        <div className="who">
          <span className="who-name" title={user?.username}>{user?.username}{user?.role === 'admin' && <em> admin</em>}</span>
          <Button variant="ghost" onClick={() => void out()}>Log out</Button>
        </div>
      </header>
      <main id="main" tabIndex={-1}>
        <Outlet />
      </main>
    </div>
  );
}
