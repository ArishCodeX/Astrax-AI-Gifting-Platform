import { NavLink, Outlet } from 'react-router-dom';
import './admin.css';

export function AdminLayout() {
  return (
    <div className="page admin">
      <header className="admin-head">
        <h1 className="h1">Admin console</h1>
        <nav className="admin-nav" aria-label="Admin">
          <NavLink to="/admin" end>Team queue</NavLink>
          <NavLink to="/admin/ledger">Ledger</NavLink>
          <NavLink to="/admin/users">People</NavLink>
          <NavLink to="/admin/system">System</NavLink>
        </nav>
      </header>
      <Outlet />
    </div>
  );
}
