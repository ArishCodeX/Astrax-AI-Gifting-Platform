import { useState, type FormEvent } from 'react';
import { Admin, type Block, type ReceiptOut, type Verify } from '../../api/admin';
import type { ApiError } from '../../api/client';
import { Button, ErrorPanel, Spinner, TextField } from '../../components/ui';
import { dateTime } from '../../lib/format';
import { useAsync } from '../../lib/useAsync';

const KINDS = ['', 'human_approval', 'human_si', 'request', 'security', 'devops'];
const PAGE = 25;
const iso = (s: number) => new Date(s * 1000).toISOString();

export function LedgerPage() {
  const [verify, setVerify] = useState<Verify | null>(null);
  const [vBusy, setVBusy] = useState(false);
  const [vErr, setVErr] = useState<ApiError | null>(null);
  const [kind, setKind] = useState('');
  const [offset, setOffset] = useState(0);
  const [lookup, setLookup] = useState('');
  const [receipt, setReceipt] = useState<ReceiptOut | null>(null);
  const [rErr, setRErr] = useState<ApiError | null>(null);
  const [rBusy, setRBusy] = useState(false);
  const blocks = useAsync(() => Admin.ledger({ kind: kind || undefined, offset, limit: PAGE }), [kind, offset]);

  async function runVerify() {
    setVBusy(true); setVErr(null);
    try { setVerify(await Admin.verify()); } catch (e) { setVErr(e as ApiError); } finally { setVBusy(false); }
  }
  async function findReceipt(e: FormEvent) {
    e.preventDefault();
    if (!lookup.trim()) return;
    setRBusy(true); setRErr(null); setReceipt(null);
    try { setReceipt(await Admin.receipt(lookup.trim())); } catch (err) { setRErr(err as ApiError); } finally { setRBusy(false); }
  }

  return (
    <div className="stack">
      <section className="tk-card ledger-verify" aria-live="polite">
        <div>
          {verify ? (
            <>
              <p className={verify.valid ? 'ok' : 'bad'}>{verify.valid ? `Chain intact, ${verify.blocks} blocks` : `Tampering found at block #${verify.first_bad_index}`}</p>
              <p className="small muted">{verify.problem ?? `Head ${verify.head_hash.slice(0, 16)}…, ${verify.signed ? 'signed' : 'not signed (no ledger key set)'}, checked ${dateTime(iso(verify.checked_at))}`}</p>
            </>
          ) : <p>Recompute every block's hash from disk to prove nothing was changed.</p>}
          {vErr && <ErrorPanel error={vErr} />}
        </div>
        <Button onClick={runVerify} busy={vBusy}>{verify ? 'Verify again' : 'Verify the ledger'}</Button>
      </section>

      <section className="tk-card">
        <h2 className="h3">Find a receipt</h2>
        <form className="ledger-tools" onSubmit={findReceipt}>
          <TextField label="Request id" placeholder="gr_… or the AI request id" value={lookup} onChange={(e) => setLookup(e.target.value)} />
          <Button type="submit" variant="quiet" busy={rBusy}>Find</Button>
        </form>
        {rErr && <ErrorPanel error={rErr} title={rErr.status === 404 ? 'No ledger entries for that id' : 'Lookup failed'} />}
        {receipt && (
          <div>
            <p className="small">{receipt.blocks.length} blocks for {receipt.request_id}. Chain {receipt.chain_valid ? 'intact' : 'broken'}.</p>
            <BlockTable blocks={receipt.blocks} />
          </div>
        )}
      </section>

      <section className="stack">
        <div className="ledger-tools">
          <div className="field">
            <label htmlFor="kind">Kind</label>
            <select id="kind" value={kind} onChange={(e) => { setKind(e.target.value); setOffset(0); }}>
              {KINDS.map((k) => <option key={k} value={k}>{k || 'All kinds'}</option>)}
            </select>
          </div>
        </div>
        {blocks.error ? <ErrorPanel error={blocks.error} onRetry={blocks.reload} />
          : !blocks.data ? <Spinner label="Loading blocks" />
          : blocks.data.length === 0 ? <p className="muted">No blocks of this kind.</p>
          : <BlockTable blocks={blocks.data} />}
        <div className="receipt-actions">
          <Button variant="quiet" disabled={offset === 0} onClick={() => setOffset((o) => Math.max(0, o - PAGE))}>Newer</Button>
          <Button variant="quiet" disabled={(blocks.data?.length ?? 0) < PAGE} onClick={() => setOffset((o) => o + PAGE)}>Older</Button>
        </div>
      </section>
    </div>
  );
}

function BlockTable({ blocks }: { blocks: Block[] }) {
  const [open, setOpen] = useState<number | null>(null);
  return (
    <div className="table-wrap">
      <table className="blocks">
        <thead><tr><th scope="col">#</th><th scope="col">When</th><th scope="col">Kind</th><th scope="col">Verdict</th><th scope="col">Request</th><th scope="col">Hash</th></tr></thead>
        <tbody>
          {blocks.map((b) => (
            <tr key={b.index}>
              <td>{b.index}</td>
              <td>{dateTime(iso(b.ts))}</td>
              <td>{b.kind}<br /><span className="muted">{b.agent_id}</span></td>
              <td>{b.verdict}</td>
              <td><code>{b.request_id}</code></td>
              <td>
                <code>{b.hash.slice(0, 12)}…</code>{' '}
                <button className="link-btn" aria-expanded={open === b.index} onClick={() => setOpen(open === b.index ? null : b.index)}>{open === b.index ? 'Hide' : 'Details'}</button>
                {open === b.index && <pre>{JSON.stringify({ hash: b.hash, prev_hash: b.prev_hash, payload: b.payload }, null, 2)}</pre>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
