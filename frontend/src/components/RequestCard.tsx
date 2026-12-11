import { Link } from 'react-router-dom';
import type { GiftRequest } from '../api/types';
import { STATUS, prefLabel } from '../lib/domain';
import { count, date, inr } from '../lib/format';
import { CategoryIcon } from './CategoryIcon';
import { Stamp } from './ui';
import './request-card.css';

/** A request shown as a shipping label: occasion, headcount, budget, status stamp, and what's in the box. */
export function RequestCard({ r }: { r: GiftRequest }) {
  const s = STATUS[r.status] ?? { label: r.status, tone: 'muted' };
  const p = r.current_proposal;
  return (
    <Link to={`/requests/${r.id}`} className="label-card">
      <div className="label-top">
        <h3 className="label-occasion">{r.occasion}</h3>
        <Stamp tone={s.tone}>{s.label}</Stamp>
      </div>
      <p className="label-line">
        {count(r.recipients_count)} hampers at about {inr(r.budget_per_gift)} each
      </p>
      {r.preferences.length > 0 && <p className="label-prefs">{r.preferences.map(prefLabel).join(', ')}</p>}
      <div className="label-box" aria-label={p ? `${p.items.length} items in the box` : 'No hamper yet'}>
        {p ? p.items.slice(0, 5).map((i) => (
          <span key={i.product_id} className="label-tile" title={i.name ?? i.product_id}><CategoryIcon category={i.category} size={28} /></span>
        )) : <span className="label-empty">{r.status === 'with_team' ? 'Our team is packing this one' : 'No hamper yet'}</span>}
      </div>
      <div className="label-foot">
        <span>{p ? `${inr(p.per_gift)} a hamper, ${inr(p.order_total)} for all` : `Started by ${r.created_by}`}</span>
        <span className="muted">{date(r.updated_at)}</span>
      </div>
    </Link>
  );
}
