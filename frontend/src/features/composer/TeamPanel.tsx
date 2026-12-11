import { api } from '../../api/client';
import { useEffect, useRef } from 'react';
import { useAsync } from '../../lib/useAsync';
import { pollMs, usePoll } from '../../lib/usePoll';
import { useToast } from '../../components/toast';
import { inr, dateTime } from '../../lib/format';
import { ErrorPanel, Spinner, Stamp } from '../../components/ui';
import { CategoryIcon } from '../../components/CategoryIcon';

interface Ticket {
  id: string; status: 'OPEN' | 'PENDING_APPROVAL' | 'RESOLVED' | string; created_at: number; resolved_at: number | null;
  resolution?: { answer?: string; hamper?: { items: { id: string; name: string; price: number }[]; unit_price: number; quantity: number; order_total: number } } | null;
}

/** Shown when the AI handed the request to a person. Reads the Human SI ticket the buyer is allowed to see. */
export function TeamPanel({ ticketId }: { ticketId: string }) {
  const t = useAsync(() => api<Ticket>(`/v1/human_si/tickets/${encodeURIComponent(ticketId)}`), [ticketId]);
  const toast = useToast();
  // The request itself doesn't change when the team answers, so watch the ticket.
  usePoll(t.refresh, pollMs(20000), !!t.data && t.data.status !== 'RESOLVED');
  const was = useRef<string | undefined>(undefined);
  useEffect(() => {
    const now = t.data?.status;
    if (was.current && was.current !== 'RESOLVED' && now === 'RESOLVED') toast('Our gifting team replied.');
    if (now) was.current = now;
  }, [t.data?.status, toast]);
  if (t.loading && !t.data) return <div className="team"><Spinner label="Checking with the team" /></div>;
  if (t.error) return <ErrorPanel error={t.error} onRetry={t.reload} title="We couldn't check on your request" />;
  const d = t.data!;
  const res = d.resolution;
  return (
    <section className="team" aria-labelledby="team-h">
      <div className="team-top">
        <h2 id="team-h" className="h2">{d.status === 'RESOLVED' ? 'Our gifting team replied' : 'Our gifting team is packing this one'}</h2>
        <Stamp tone={d.status === 'RESOLVED' ? 'leaf' : 'kraft'}>{d.status === 'RESOLVED' ? 'Replied' : 'In progress'}</Stamp>
      </div>
      {d.status !== 'RESOLVED' ? (
        <p>The brief needed a person: nothing in the catalogue met every rule within budget. Someone from the team will pack it by hand
          and reply here. Reference {d.id}, raised {dateTime(new Date(d.created_at * 1000).toISOString())}.</p>
      ) : (
        <>
          {res?.answer && <p className="team-answer">{res.answer}</p>}
          {res?.hamper && (
            <div className="team-hamper">
              <ul>{res.hamper.items.map((i) => (
                <li key={i.id}><CategoryIcon size={28} /> <span>{i.name}</span> <span className="muted">{inr(i.price)}</span></li>
              ))}</ul>
              <p><strong>{inr(res.hamper.unit_price)} a hamper</strong>, {inr(res.hamper.order_total)} for {res.hamper.quantity}.</p>
            </div>
          )}
          <p className="small muted">To go ahead with the team's hamper, reply to your Astrax contact with reference {d.id}. It can't be approved from this page yet.</p>
        </>
      )}
      <button className="link-btn" onClick={() => void t.reload()}>Check again</button>
    </section>
  );
}
