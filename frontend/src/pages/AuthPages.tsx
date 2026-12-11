import { useState, type FormEvent } from 'react';
import { Link, Navigate, useLocation, useNavigate } from 'react-router-dom';
import { Auth } from '../api/endpoints';
import { ApiError } from '../api/client';
import { useAuth } from '../auth/AuthContext';
import { Button, Notice, TextField } from '../components/ui';
import { CategoryIcon } from '../components/CategoryIcon';
import './auth.css';

function AuthLayout({ title, intro, children }: { title: string; intro: string; children: React.ReactNode }) {
  return (
    <div className="auth">
      <section className="auth-side" aria-hidden="true">
        <div className="auth-word">Astrax</div>
        <div className="auth-box">
          <div className="auth-tile tall"><CategoryIcon category="drinkware" size={84} /></div>
          <div className="auth-tile"><CategoryIcon category="food" size={52} /></div>
          <div className="auth-tile"><CategoryIcon category="home" size={52} /></div>
        </div>
        <p className="auth-line">Eco-hampers from Indian makers, packed to your budget and checked item by item.</p>
      </section>
      <section className="auth-main">
        <div className="auth-card">
          <h1 className="h2">{title}</h1>
          <p className="muted">{intro}</p>
          {children}
        </div>
      </section>
    </div>
  );
}

export function LoginPage() {
  const { user, login, endReason } = useAuth();
  const nav = useNavigate();
  const loc = useLocation() as { state?: { from?: string; justSignedUp?: string } };
  const [username, setUsername] = useState(loc.state?.justSignedUp ?? '');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (user) return <Navigate to={loc.state?.from ?? '/'} replace />;

  async function submit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    if (!username.trim() || !password) { setError('Enter your username and password.'); return; }
    setBusy(true);
    try {
      await login(username.trim(), password);
      nav(loc.state?.from ?? '/', { replace: true });
    } catch (err) {
      const e2 = err as ApiError;
      setError(e2.status === 401 ? 'That username and password don’t match.' :
        e2.status === 429 ? 'Too many attempts. This account is locked for a few minutes.' : e2.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthLayout title="Log in" intro="Pick up where you left off with your hampers.">
      {endReason === 'expired' && <Notice tone="warn">Your session ended. Log in again to continue.</Notice>}
      {loc.state?.justSignedUp && <Notice tone="eco">Account created. Log in to start your first hamper.</Notice>}
      <form className="auth-form" onSubmit={submit} noValidate>
        <TextField label="Username" autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} autoFocus />
        <TextField label="Password" type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} />
        {error && <p className="field-error" role="alert">{error}</p>}
        <Button type="submit" busy={busy}>Log in</Button>
      </form>
      <p className="auth-switch">New to Astrax? <Link to="/signup">Create an account</Link></p>
    </AuthLayout>
  );
}

export function SignupPage() {
  const { user, login } = useAuth();
  const nav = useNavigate();
  const [form, setForm] = useState({ username: '', company: '', password: '' });
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  if (user) return <Navigate to="/" replace />;
  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement>) => setForm((f) => ({ ...f, [k]: e.target.value }));

  async function submit(e: FormEvent) {
    e.preventDefault();
    const errs: Record<string, string> = {};
    if (!form.username.trim()) errs.username = 'Choose a username.';
    if (!form.company.trim()) errs.company = 'Add your company, so your team sees the same requests.';
    if (form.password.length < 8) errs.password = 'Use at least 8 characters.';
    setErrors(errs);
    setFormError(null);
    if (Object.keys(errs).length) return;
    setBusy(true);
    try {
      await Auth.signup(form.username.trim(), form.password, form.company.trim());
      try {
        await login(form.username.trim(), form.password);
        nav('/', { replace: true });
      } catch {
        nav('/login', { replace: true, state: { justSignedUp: form.username.trim() } });
      }
    } catch (err) {
      const e2 = err as ApiError;
      if (Object.keys(e2.fieldErrors).length) setErrors(e2.fieldErrors);
      else if (e2.status === 403) setFormError('Sign-up is turned off. Ask your Astrax admin for an account.');
      else setFormError(e2.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthLayout title="Create an account" intro="Everyone at your company who signs up with the same company name sees the same requests.">
      <form className="auth-form" onSubmit={submit} noValidate>
        <TextField label="Username" autoComplete="username" value={form.username} onChange={set('username')} error={errors.username} autoFocus />
        <TextField label="Company" autoComplete="organization" value={form.company} onChange={set('company')} error={errors.company} />
        <TextField label="Password" type="password" autoComplete="new-password" value={form.password} onChange={set('password')}
          error={errors.password} hint="At least 8 characters." />
        {formError && <p className="field-error" role="alert">{formError}</p>}
        <Button type="submit" busy={busy}>Create account</Button>
      </form>
      <p className="auth-switch">Already have an account? <Link to="/login">Log in</Link></p>
    </AuthLayout>
  );
}
