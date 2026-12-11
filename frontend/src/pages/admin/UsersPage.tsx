import { useState, type FormEvent } from 'react';
import { Admin } from '../../api/admin';
import type { ApiError } from '../../api/client';
import { useAuth } from '../../auth/AuthContext';
import { Button, ErrorPanel, Spinner, Stamp, TextField } from '../../components/ui';
import { useToast } from '../../components/toast';
import { date } from '../../lib/format';
import { useAsync } from '../../lib/useAsync';

export function UsersPage() {
  const { user } = useAuth();
  const toast = useToast();
  const users = useAsync(() => Admin.users(), []);
  const [form, setForm] = useState({ username: '', password: '', company: '', role: 'buyer' as 'buyer' | 'admin' });
  const [error, setError] = useState<ApiError | null>(null);
  const [busy, setBusy] = useState(false);
  const [disabling, setDisabling] = useState<string | null>(null);

  async function create(e: FormEvent) {
    e.preventDefault();
    setBusy(true); setError(null);
    try {
      await Admin.createUser(form);
      toast(`Created ${form.username}.`);
      setForm({ username: '', password: '', company: '', role: 'buyer' });
      await users.reload();
    } catch (err) { setError(err as ApiError); } finally { setBusy(false); }
  }
  async function disable(u: string) {
    setDisabling(u);
    try { await Admin.disableUser(u); toast(`${u} can no longer log in.`); await users.reload(); }
    catch (err) { toast((err as ApiError).message, 'error'); } finally { setDisabling(null); }
  }

  return (
    <div className="users-grid">
      <section>
        {users.error ? <ErrorPanel error={users.error} onRetry={users.reload} />
          : !users.data ? <Spinner label="Loading people" />
          : (
            <div className="table-wrap">
              <table className="blocks">
                <thead><tr><th scope="col">Username</th><th scope="col">Company</th><th scope="col">Role</th><th scope="col">Since</th><th scope="col"><span className="visually-hidden">Actions</span></th></tr></thead>
                <tbody>
                  {users.data.map((u) => (
                    <tr key={u.username}>
                      <td>{u.username}</td>
                      <td>{u.company || <span className="muted">none</span>}</td>
                      <td>{u.role === 'admin' ? <Stamp tone="indigo">Admin</Stamp> : 'Buyer'}</td>
                      <td>{date(new Date(u.created_at * 1000).toISOString())}</td>
                      <td>{u.disabled ? <Stamp tone="muted">Disabled</Stamp>
                        : u.username !== user?.username && <Button variant="danger" busy={disabling === u.username} onClick={() => disable(u.username)}>Disable</Button>}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
      </section>
      <form className="tk-card tk-form" onSubmit={create}>
        <h2 className="h3">Add a person</h2>
        <TextField label="Username" value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} required />
        <TextField label="Company" value={form.company} onChange={(e) => setForm({ ...form, company: e.target.value })} />
        <TextField label="Temporary password" type="password" value={form.password} minLength={8} onChange={(e) => setForm({ ...form, password: e.target.value })} hint="At least 8 characters." required />
        <fieldset className="prefs"><legend>Role</legend>
          <label className="ack"><input type="radio" name="role" checked={form.role === 'buyer'} onChange={() => setForm({ ...form, role: 'buyer' })} /> Buyer</label>
          <label className="ack"><input type="radio" name="role" checked={form.role === 'admin'} onChange={() => setForm({ ...form, role: 'admin' })} /> Admin: sees every company, the ledger and the team queue</label>
        </fieldset>
        {error && <ErrorPanel error={error} title="Not created" />}
        <Button type="submit" busy={busy}>Add person</Button>
      </form>
    </div>
  );
}
