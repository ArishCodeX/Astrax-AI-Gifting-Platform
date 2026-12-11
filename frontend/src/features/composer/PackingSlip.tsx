import type { ReactNode } from 'react';
import type { Proposal } from '../../api/types';
import { GRAMS_PER_BOTTLE } from '../../lib/domain';
import { estimate, ZONES, type Zone } from '../../lib/estimate';
import { count, inr, kg, plural } from '../../lib/format';
import './slip.css';

interface Props {
  proposal: Proposal;
  budget: number;
  zone: Zone;
  onZone?: (z: Zone) => void;
  children?: ReactNode;          // the call to action under the impact block
  title?: string;
}

/** The packing slip: per-hamper lines, budget meter, order totals with an estimated shipping and GST, impact. */
export function PackingSlip({ proposal: p, budget, zone, onZone, children, title = 'What goes in each box' }: Props) {
  const est = estimate(p, zone);
  const over = p.per_gift > budget;
  const pct = Math.min(100, (p.per_gift / budget) * 100);
  const bottles = Math.round(p.plastic_saved_g / GRAMS_PER_BOTTLE);
  return (
    <section className="slip" aria-label="Packing slip">
      <h2 className="slip-title">{title}</h2>
      <ul className="slip-lines">
        {p.items.map((i) => (
          <li key={i.product_id}>
            <span>{i.name ?? i.product_id}{i.qty_per_hamper > 1 && ` × ${i.qty_per_hamper}`}</span>
            <span>{inr(i.unit_price * i.qty_per_hamper)}</span>
          </li>
        ))}
        <li className="slip-sub"><strong>Per hamper</strong><strong>{inr(p.per_gift)}</strong></li>
      </ul>
      <div className={`meter ${over ? 'over' : ''}`} role="meter" aria-valuemin={0} aria-valuemax={budget} aria-valuenow={p.per_gift}
        aria-label="Budget used"><i style={{ width: `${pct}%` }} /></div>
      <p className="meter-note">{over ? `${inr(p.per_gift - budget)} over your ${inr(budget)} budget` : `${inr(budget - p.per_gift)} under your ${inr(budget)} budget`}</p>

      <div className="slip-row"><span>× {plural(p.quantity, 'hamper')}</span><span>{inr(p.order_total)}</span></div>
      <div className="slip-row">
        <span>
          Shipping
          {onZone ? (
            <select className="zone" value={zone} onChange={(e) => onZone(e.target.value as Zone)} aria-label="Delivery area">
              {(Object.keys(ZONES) as Zone[]).map((z) => <option key={z} value={z}>{ZONES[z].label}</option>)}
            </select>
          ) : <span className="muted"> ({ZONES[zone].label.toLowerCase()})</span>}
        </span>
        <span>{inr(est.shippingTotal)}</span>
      </div>
      <div className="slip-row"><span>GST {est.interstate ? '(IGST)' : '(CGST + SGST)'}</span><span>{inr(est.gstTotal)}</span></div>
      <div className="slip-total"><span>Estimated total</span><b>{inr(est.total)}</b></div>
      <p className="slip-fine">
        Shipping {inr(est.shippingPerHamper)} a hamper{est.bulkDiscountPct ? ` after a ${est.bulkDiscountPct}% bulk discount` : ''}, {est.deliveryDays} days.
        Shipping and GST are estimates from sample courier and GST rates; the hamper price is exact.
      </p>
      <div className="perf" aria-hidden="true" />
      <div className="impact" aria-live="polite">
        <strong>{kg(p.plastic_saved_g)} less plastic</strong>
        <p>
          {p.plastic_saved_g > 0 ? `In every hamper, about ${count(bottles)} single-use bottles' worth. ` : ''}
          {kg(p.plastic_saved_g * p.quantity)} of plastic and {kg(p.co2_saved_g * p.quantity)} of CO₂ avoided across all {count(p.quantity)}.
        </p>
      </div>
      {children && <div className="slip-cta">{children}</div>}
    </section>
  );
}
