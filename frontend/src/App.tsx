import { Navigate, Route, Routes, useLocation } from 'react-router-dom';
import type { ReactNode } from 'react';
import { useAuth } from './auth/AuthContext';
import { AppShell } from './components/AppShell';
import { Spinner } from './components/ui';
import { LoginPage, SignupPage } from './pages/AuthPages';
import { DashboardPage } from './pages/Dashboard';
import { NotFound } from './pages/NotFound';
import { NewRequestPage } from './pages/NewRequest';
import { RequestPage } from './pages/RequestPage';
import { ReviewPage } from './pages/ReviewPage';
import { ImpactPage } from './pages/ImpactPage';
import { AdminLayout } from './pages/admin/AdminLayout';
import { QueuePage } from './pages/admin/QueuePage';
import { TicketPage } from './pages/admin/TicketPage';
import { LedgerPage } from './pages/admin/LedgerPage';
import { UsersPage } from './pages/admin/UsersPage';
import { SystemPage } from './pages/admin/SystemPage';

function RequireAuth({ children, admin }: { children: ReactNode; admin?: boolean }) {
  const { user, checking } = useAuth();
  const loc = useLocation();
  if (checking) return <div className="boot"><Spinner size={28} label="Checking your session" /></div>;
  if (!user) return <Navigate to="/login" replace state={{ from: loc.pathname + loc.search }} />;
  if (admin && user.role !== 'admin') return <Navigate to="/" replace />;
  return <>{children}</>;
}

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/signup" element={<SignupPage />} />
      <Route element={<RequireAuth><AppShell /></RequireAuth>}>
        <Route index element={<DashboardPage />} />
        <Route path="new" element={<NewRequestPage />} />
        <Route path="requests/:id" element={<RequestPage />} />
        <Route path="requests/:id/review" element={<ReviewPage />} />
        <Route path="requests/:id/impact" element={<ImpactPage />} />
        <Route path="admin" element={<RequireAuth admin><AdminLayout /></RequireAuth>}>
          <Route index element={<QueuePage />} />
          <Route path="tickets/:ticketId" element={<TicketPage />} />
          <Route path="ledger" element={<LedgerPage />} />
          <Route path="users" element={<UsersPage />} />
          <Route path="system" element={<SystemPage />} />
        </Route>
        <Route path="*" element={<NotFound />} />
      </Route>
    </Routes>
  );
}
