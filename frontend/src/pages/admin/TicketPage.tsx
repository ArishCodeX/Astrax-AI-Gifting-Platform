import { useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { Admin, parseBrief, reasonLabel, type HamperOut, type Ticket } from '../../api/admin';
import type { ApiError } from '../../api/client';
import type { Product } from '../../api/types';
import { useAuth } from '../../auth/AuthContext';
import { CategoryIcon } from '../../components/CategoryIcon';
import { Button, ErrorPanel, Notice, Spinner, Stamp, TextArea, TextField } from '../../components/ui';
import { useToast } from '../../components/toast';
import { useCatalogue } from '../../lib/catalogue';
import { count, dateTime, inr } from '../../lib/format';
import { useAsync } from '../../lib/useAsync';
import { waited } from './QueuePage';

const iso = (s: number) => new Date(s * 1000).toISOString();

export function TicketPage() {
  const { ticketId = '' } = useParams();
  const t = useAsync(() => Admin.ticket(ticketId), [ticketId]);
  const reqs = useAsync(() => Admin.withTeam(), []);
  if (t.error) return <ErrorPanel error={t.error} onRetry={t.reload} title="This ticket didn't load" />;
  if (!t.data) return <div className="dash-loading"><Spinner label="Loading ticket" /></div>;
  const d = t.data;
  const req = reqs.data?.items.find((r) => r.human_si_ticket_id === d.id);

  return (
    <div className="tk">
      <p><Link to="/admin">Back to the queue</Link></p>
      <div className="tk-grid">
        <div className="tk-main">
          <section className="tk-card">
            <div className="ticket-top"><span className="ticket-id">{d.id}</span><StatusStamp t={d} /></div>
            <h2 className="h2">{req ? `${req.occasion} for ${count(req.recipients_count)}, ${req.company}` : reasonLabel(d.reason)}</h2>
            <dl className="tk-dl">
              <dt>Buyer</dt><dd>{d.user_id}</dd>
              <dt>Asked</dt><dd>{d.prompt}</dd>
              <dt>Why it's here</dt><dd>{reasonLabel(d.reason)}{d.priority === 'high' ? ', urgent' : ''}</dd>
              <dt>Waiting</dt><dd>{d.status === 'RESOLVED' && d.resolved_at ? `Resolved after ${waited(d.created_at, d.resolved_at)}` : `${waited(d.created_at)}, since ${dateTime(iso(d.created_at))}`}</dd>
              {d.failed_agent && <><dt>Caught by</dt><dd>{d.detected_by} ({d.verse} verse), failed agent {d.failed_agent}</dd></>}
              {req && <><dt>Request</dt><dd><Link to={`/requests/${req.id}`}>{req.id}</Link>, about {inr(req.budget_per_gift)} a hamper{req.preferences.length ? `, ${req.preferences.join(', ').replace(/_/g, ' ')}` : ''}</dd></>}
            </dl>
            {d.ai_answer && <><strong>What the AI said</strong><p className="tk-evidence">{d.ai_answer}</p></>}
          </section>
          {d.status === 'OPEN' && d.kind !== 'approval' && <HandBuild ticket={d} onDone={t.setData} />}
          {d.status === 'OPEN' && d.kind === 'approval' && <ApprovalDecision ticket={d} onDone={t.setData} />}
          {d.status === 'PENDING_APPROVAL' && d.pending && <SecondApproval ticket={d} onDone={t.setData} />}
          {d.status === 'RESOLVED' && <Resolution t={d} />}
        </div>
      </div>
    </div>
  );
}

function StatusStamp({ t }: { t: Ticket }) {
  if (t.status === 'OPEN') return <Stamp tone={t.priority === 'high' ? 'marigold' : 'kraft'}>Open</Stamp>;
  if (t.status === 'PENDING_APPROVAL') return <Stamp tone="indigo">Needs second approval</Stamp>;
  return <Stamp tone="leaf">Resolved</Stamp>;
}

function HamperSummary({ h, title }: { h: HamperOut; title: string }) {
  return (
    <div className="stack">
      <strong>{title}</strong>
      <div className="mini-box">{h.items.map((i) => <span key={i.id} className="mb-item"><CategoryIcon size={22} />{i.name} <span className="muted">{inr(i.price)}</span></span>)}</div>
      <p>{inr(h.unit_price)} a hamper × {count(h.quantity)} = <strong>{inr(h.order_total)}</strong>{h.budget_per_hamper ? `, budget ${inr(h.budget_per_hamper)}` : ''}</p>
    </div>
  );
}

function Resolution({ t }: { t: Ticket }) {
  const r = t.resolution;
  if (!r) return null;
  return (
    <section className="tk-card">
      <h2 className="h3">Resolved by {r.by}{r.four_eyes ? `, approved by ${r.four_eyes.approved_by}` : ''}{r.decision ? `: ${r.decision}` : ''}</h2>
      {r.answer && <p>{r.answer}</p>}
      {r.hamper && <HamperSummary h={r.hamper} title="Hamper sent" />}
      {r.note && <p className="small muted">Internal note: {r.note}</p>}
      {r.ledger_block && <p className="small muted">Ledger block #{r.ledger_block.index}</p>}
      <Notice tone="info">The buyer sees this answer on their request page. Their request stays "with our team": the request itself isn't updated by a resolution.</Notice>
    </section>
  );
}

function HandBuild({ ticket, onDone }: { ticket: Ticket; onDone: (t: Ticket) => void }) {
  const toast = useToast();
  const cat = useCatalogue(true);
  const pre = parseBrief(ticket.prompt);
  const [picked, setPicked] = useState<string[]>([]);
  const [quantity, setQuantity] = useState(String(pre.quantity ?? ''));
  const [budget, setBudget] = useState(String(pre.budget ?? ''));
  const [answer, setAnswer] = useState('');
  const [note, setNote] = useState('');
  const [query, setQuery] = useState('');
  const [category, setCategory] = useState('');
  const [ecoOnly, setEcoOnly] = useState(true);
  const [ack, setAck] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [busy, setBusy] = useState(false);

  const byId = useMemo(() => new Map((cat.data ?? []).map((p) => [p.id, p])), [cat.data]);
  const items = picked.map((id) => byId.get(id)).filter(Boolean) as Product[];
  const per = items.reduce((s, p) => s + p.price, 0);
  const qty = Number(quantity) || 0;
  const bud = Number(budget) || 0;
  const categories = useMemo(() => [...new Set((cat.data ?? []).map((p) => p.category))].sort(), [cat.data]);
  const list = (cat.data ?? []).filter((p) => (!ecoOnly || p.tags.includes('eco')) && (!category || p.category === category)
    && (!query || `${p.name} ${p.tags.join(' ')} ${p.id}`.toLowerCase().includes(query.toLowerCase())));
  const toggle = (id: string) => setPicked((x) => (x.includes(id) ? x.filter((y) => y !== id) : [...x, id]));

  async function submit() {
    setError(null);
    if (!answer.trim() && picked.length === 0) { setError({ status: 0, message: 'Write an answer, pick items, or both.', warnings: [] } as unknown as ApiError); return; }
    setBusy(true);
    try {
      const out = await Admin.resolve({
        ticket_id: ticket.id, answer: answer.trim() || undefined, product_ids: picked.length ? picked : undefined,
        quantity: qty || undefined, budget_per_hamper: bud || undefined, note: note.trim(), acknowledge_warnings: ack,
      });
      onDone(out);
      toast(out.status === 'PENDING_APPROVAL' ? 'Sent for a second admin’s approval.' : 'Resolved. The buyer can see your answer.');
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <section className="tk-card picker" aria-labelledby="pick-h">
        <h2 id="pick-h" className="h3">Pack it by hand</h2>
        <div className="picker-tools">
          <label className="visually-hidden" htmlFor="pk-q">Search the catalogue</label>
          <input id="pk-q" placeholder="Search by name or tag" value={query} onChange={(e) => setQuery(e.target.value)} />
          <label className="visually-hidden" htmlFor="pk-c">Category</label>
          <select id="pk-c" value={category} onChange={(e) => setCategory(e.target.value)}>
            <option value="">All categories</option>{categories.map((c) => <option key={c}>{c}</option>)}
          </select>
          <label className="ack"><input type="checkbox" checked={ecoOnly} onChange={(e) => setEcoOnly(e.target.checked)} /> Eco only</label>
        </div>
        {cat.error ? <ErrorPanel error={cat.error} /> : !cat.data ? <Spinner label="Loading catalogue" /> : (
          <ul className="picker-list">
            {list.map((p) => {
              const inBox = picked.includes(p.id);
              return (
                <li key={p.id} data-in={inBox}>
                  <span className="pk-art"><CategoryIcon category={p.category} size={32} /></span>
                  <span className="pk-text"><span>{p.name}</span><small>{p.id}, {inr(p.price)}, {p.tags.filter((x) => x !== 'eco').join(', ')}, {count(p.stock)} in stock</small></span>
                  <Button variant={inBox ? 'danger' : 'quiet'} onClick={() => toggle(p.id)} aria-label={`${inBox ? 'Remove' : 'Add'} ${p.name}`}>{inBox ? 'Remove' : 'Add'}</Button>
                </li>
              );
            })}
          </ul>
        )}
      </section>

      <section className="tk-card tk-form" aria-labelledby="send-h">
        <h2 id="send-h" className="h3">Reply to the buyer</h2>
        <div className="mini-box" aria-label="Hand-built hamper">
          {items.length ? items.map((p) => (
            <button key={p.id} className="mb-item" onClick={() => toggle(p.id)} aria-label={`Remove ${p.name}`}><CategoryIcon category={p.category} size={22} />{p.name}</button>
          )) : <span className="mb-empty">Add items from the catalogue, or reply in words only.</span>}
        </div>
        <div className="tk-row">
          <TextField label="Hampers" inputMode="numeric" value={quantity} onChange={(e) => setQuantity(e.target.value.replace(/\D/g, ''))} hint="Prefilled from the brief" />
          <TextField label="Budget per hamper (₹)" inputMode="numeric" value={budget} onChange={(e) => setBudget(e.target.value.replace(/[^\d.]/g, ''))} />
        </div>
        {items.length > 0 && (
          <p>{inr(per)} a hamper{bud ? (per > bud ? `, ${inr(per - bud)} over budget` : `, ${inr(bud - per)} under budget`) : ''}. Order {qty ? inr(per * qty) : '—'}.</p>
        )}
        <TextArea label="Answer to the buyer" value={answer} onChange={(e) => setAnswer(e.target.value)} maxLength={4000}
          placeholder="Nothing handmade fits ₹150, so we raised it to ₹200 and packed a coconut soap." />
        <TextField label="Internal note" value={note} onChange={(e) => setNote(e.target.value)} maxLength={500} hint="Kept in the ledger, not shown to the buyer." />
        {error && <ErrorPanel error={error} title="Not sent" />}
        {error && error.warnings.length > 0 && (
          <label className="ack"><input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />
            Send anyway: I'm overriding these warnings on purpose. This is recorded in the ledger.</label>
        )}
        <Button onClick={submit} busy={busy}>Send to buyer</Button>
        <p className="small muted">Large orders wait for a second admin before the buyer sees them.</p>
      </section>
    </>
  );
}

function SecondApproval({ ticket, onDone }: { ticket: Ticket; onDone: (t: Ticket) => void }) {
  const { user } = useAuth();
  const toast = useToast();
  const p = ticket.pending!;
  const mine = p.proposed_by === user?.username;
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState<'approve' | 'reject' | null>(null);
  const [error, setError] = useState<ApiError | null>(null);

  async function decide(decision: 'approve' | 'reject') {
    setBusy(decision);
    setError(null);
    try {
      const out = await Admin.confirm(ticket.id, decision, note.trim());
      onDone(out);
      toast(decision === 'approve' ? 'Approved and sent to the buyer.' : 'Rejected. The ticket is open again.');
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(null);
    }
  }

  return (
    <section className="tk-card" aria-labelledby="four-h">
      <h2 id="four-h" className="h3">Second approval: {inr(p.value)} is above {inr(p.threshold_inr)}</h2>
      <p>Proposed by <strong>{p.proposed_by}</strong>, {dateTime(iso(p.proposed_at))}.</p>
      {p.hamper && <HamperSummary h={p.hamper} title="Proposed hamper" />}
      {p.answer && <p className="tk-evidence">{p.answer}</p>}
      {p.note && <p className="small muted">Their note: {p.note}</p>}
      {mine ? (
        <Notice tone="warn">You proposed this, so another admin has to approve or reject it.</Notice>
      ) : (
        <>
          <TextField label="Note for the ledger" value={note} onChange={(e) => setNote(e.target.value)} maxLength={500} />
          {error && <ErrorPanel error={error} title="Not recorded" />}
          <div className="receipt-actions">
            <Button onClick={() => decide('approve')} busy={busy === 'approve'} disabled={!!busy}>Approve and send</Button>
            <Button variant="danger" onClick={() => decide('reject')} busy={busy === 'reject'} disabled={!!busy}>Reject</Button>
          </div>
        </>
      )}
    </section>
  );
}

function ApprovalDecision({ ticket, onDone }: { ticket: Ticket; onDone: (t: Ticket) => void }) {
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  async function decide(decision: 'approve' | 'deny') {
    setBusy(true);
    try { onDone(await Admin.resolve({ ticket_id: ticket.id, decision, note })); } catch (e) { setError(e as ApiError); } finally { setBusy(false); }
  }
  return (
    <section className="tk-card">
      <h2 className="h3">{ticket.action || 'Approval needed'}</h2>
      {ticket.details && <pre className="tk-evidence">{JSON.stringify(ticket.details, null, 2)}</pre>}
      <TextField label="Note" value={note} onChange={(e) => setNote(e.target.value)} maxLength={500} />
      {error && <ErrorPanel error={error} />}
      <div className="receipt-actions">
        <Button busy={busy} onClick={() => decide('approve')}>Approve</Button>
        <Button variant="danger" disabled={busy} onClick={() => decide('deny')}>Deny</Button>
      </div>
    </section>
  );
}
