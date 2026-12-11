import { useEffect, useRef, useState } from 'react';
import { pollMs, usePoll } from '../../lib/usePoll';
import { useNow } from '../../lib/useNow';
import { Link } from 'react-router-dom';
import { Admin, reasonLabel, type Ticket, type TicketStatus } from '../../api/admin';
import type { GiftRequest } from '../../api/types';
import { EmptyBox } from '../../components/CategoryIcon';
import { EmptyState, ErrorPanel, Spinner, Stamp } from '../../components/ui';
import { useAsync } from '../../lib/useAsync';
import { count, inr } from '../../lib/format';

const TABS: { value: TicketStatus | 'ALL'; label: string }[] = [
  { value: 'OPEN', label: 'Open' },
  { value: 'PENDING_APPROVAL', label: 'Needs second approval' },
  { value: 'RESOLVED', label: 'Resolved' },
  { value: 'ALL', label: 'All' },
];

export function waited(fromSec: number, toSec = Date.now() / 1000) {
  const s = Math.max(0, toSec - fromSec);
  if (s < 90) return `${Math.round(s)}s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  if (s < 172800) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} days`;
}

export function QueuePage() {
  const [tab, setTab] = useState<TicketStatus | 'ALL'>('OPEN');
  const q = useAsync(() => Admin.queue(tab), [tab]);
  const reqs = useAsync(() => Admin.withTeam().then((r) => new Map(r.items.filter((x) => x.human_si_ticket_id).map((x) => [x.human_si_ticket_id!, x]))), []);
  const s = q.data?.stats;
  const every = pollMs(20000);
  usePoll(() => Promise.all([q.refresh(), reqs.refresh()]), every);

  // Count tickets that arrived since the admin opened this tab, for a quiet heads-up.
  const seen = useRef<Set<string> | null>(null);
  const [fresh, setFresh] = useState<Set<string>>(new Set());
  useEffect(() => { seen.current = null; setFresh(new Set()); }, [tab]);
  useEffect(() => {
    if (!q.data) return;
    const ids = q.data.tickets.map((t) => t.id);
    if (!seen.current) { seen.current = new Set(ids); return; }
    const added = ids.filter((id) => !seen.current!.has(id));
    if (added.length) { added.forEach((id) => seen.current!.add(id)); setFresh((f) => new Set([...f, ...added])); }
  }, [q.data]);
  const now = useNow(15000);

  return (
    <div className="stack">
      {s && (
        <dl className="tally admin-tally" aria-label="Queue overview">
          <div><dt>Open</dt><dd>{s.open}</dd></div>
          <div><dt>Waiting for a second admin</dt><dd>{s.pending_approval}{s.pending_approval_value_inr ? <small> {inr(s.pending_approval_value_inr)}</small> : null}</dd></div>
          <div><dt>Oldest open</dt><dd>{s.oldest_open_waiting_s != null ? waited(0, s.oldest_open_waiting_s) : 'none'}</dd></div>
          <div><dt>Second approval above</dt><dd>{inr(s.four_eyes_threshold_inr)}</dd></div>
        </dl>
      )}
      <div className="queue-bar">
        <div className="filters" role="tablist" aria-label="Ticket status">
          {TABS.map((t) => <button key={t.value} role="tab" aria-selected={tab === t.value} onClick={() => setTab(t.value)}>{t.label}</button>)}
        </div>
        <p className="queue-live" aria-live="polite">
          {fresh.size > 0 && <strong>{fresh.size} new since you opened this. </strong>}
          {q.fetchedAt && <span className="muted">Checks every {every >= 60000 ? `${Math.round(every / 60000)} min` : `${Math.round(every / 1000)} seconds`}. Updated {now - q.fetchedAt < 10000 ? 'just now' : `${waited(q.fetchedAt / 1000, now / 1000)} ago`}.</span>}
        </p>
      </div>
      {q.error ? <ErrorPanel error={q.error} onRetry={q.reload} title="The queue didn't load" />
        : !q.data ? <div className="dash-loading"><Spinner label="Loading the queue" /></div>
        : q.data.tickets.length === 0 ? (
          <EmptyState art={<EmptyBox size={120} />} title={tab === 'OPEN' ? 'Nothing waiting' : 'No tickets here'}>
            {tab === 'OPEN' ? 'When the AI can’t pack a hamper or an answer needs a person, it lands here.' : 'Tickets with this status will show here.'}
          </EmptyState>
        ) : (
          <ul className="tray">
            {q.data.tickets.map((t) => <TicketCard key={t.id} t={t} req={reqs.data?.get(t.id)} isNew={fresh.has(t.id)} />)}
          </ul>
        )}
    </div>
  );
}

function TicketCard({ t, req, isNew }: { t: Ticket; req?: GiftRequest; isNew?: boolean }) {
  const tone = t.status === 'OPEN' ? (t.priority === 'high' ? 'marigold' : 'kraft') : t.status === 'PENDING_APPROVAL' ? 'indigo' : 'leaf';
  const label = t.status === 'OPEN' ? (t.priority === 'high' ? 'Open, urgent' : 'Open') : t.status === 'PENDING_APPROVAL' ? 'Second approval' : 'Resolved';
  return (
    <li>
      <Link to={`/admin/tickets/${t.id}`} className={`ticket${isNew ? ' ticket-new' : ''}`}>
        <div className="ticket-top">
          <span className="ticket-id">{t.id}{isNew && <span className="new-dot">New</span>}</span>
          <Stamp tone={tone}>{label}</Stamp>
        </div>
        <h3 className="ticket-title">{req ? `${req.occasion} for ${count(req.recipients_count)}, ${req.company}` : t.kind === 'approval' ? 'Approval request' : reasonLabel(t.reason)}</h3>
        <p className="ticket-prompt">{t.prompt}</p>
        <div className="ticket-foot">
          <span>{reasonLabel(t.reason)}</span>
          <span className="muted">{t.user_id}, {t.status === 'RESOLVED' && t.resolved_at ? `resolved in ${waited(t.created_at, t.resolved_at)}` : `waiting ${waited(t.created_at)}`}</span>
        </div>
      </Link>
    </li>
  );
}
