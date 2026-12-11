import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { Requests } from '../api/endpoints';
import type { ApiError } from '../api/client';
import type { GiftRequestDetail, Receipt } from '../api/types';
import { Button, ButtonLink, ErrorPanel, Notice, Spinner } from '../components/ui';
import { ProductArt } from '../components/CategoryIcon';
import { useToast } from '../components/toast';
import { useAsync } from '../lib/useAsync';
import { estimate, ZONES, type Zone } from '../lib/estimate';
import { prefLabel, GRAMS_PER_BOTTLE } from '../lib/domain';
import { count, dateTime, inr, kg, plural } from '../lib/format';
import { receipts, useZone } from '../lib/requestPrefs';
import { Steps } from '../features/composer/Steps';
import { NoteCard, useNote } from '../features/composer/NoteCard';
import './review.css';

export function ReviewPage() {
  const { id = '' } = useParams();
  const d = useAsync(() => Requests.get(id), [id]);
  if (d.error) return <div className="page"><ErrorPanel error={d.error} onRetry={d.reload} /></div>;
  if (!d.data) return <div className="boot"><Spinner size={28} label="Loading the order" /></div>;
  return <Review r={d.data} onChange={d.setData} />;
}

function Review({ r, onChange }: { r: GiftRequestDetail; onChange: (d: GiftRequestDetail) => void }) {
  const toast = useToast();
  const [zone, setZone] = useZone(r.id);
  const [note] = useNote(r.id, r.company, r.occasion);
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [receipt, setReceipt] = useState<Receipt | null>(() => receipts.get(r.id));
  const p = r.current_proposal;

  if (!p) {
    return (
      <div className="page">
        <Notice tone="info">There's no hamper to review yet. <Link to={`/requests/${r.id}`}>Back to the request</Link></Notice>
      </div>
    );
  }
  const est = estimate(p, zone);
  const approved = r.status === 'approved';
  const wrongQty = p.quantity !== r.recipients_count;

  async function approve() {
    setBusy(true);
    setError(null);
    try {
      const out = await Requests.approve(r.id, p!.id);
      receipts.set(r.id, out.receipt);
      setReceipt(out.receipt);
      onChange({ ...r, status: 'approved' });
      toast('Approved. The order is in the ledger.');
      window.scrollTo({ top: 0, behavior: 'smooth' });
    } catch (e) {
      const err = e as ApiError;
      if (err.status === 409) err.message += ' Go back to the hamper to see the latest version.';
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="page review">
      <Steps current={approved ? 'Approve' : 'Review'} requestId={r.id} done={approved} />
      {approved ? (
        <ReceiptSlip r={r} receipt={receipt} total={est.total} />
      ) : (
        <header className="review-head">
          <h1 className="h1">Review your order</h1>
          <p className="muted">Check the items, numbers and note card. Approving records the order in the ledger; it can't be changed afterwards.</p>
        </header>
      )}

      <div className="review-grid">
        <section className="order" aria-labelledby="order-h">
          <h2 id="order-h" className="h2">{r.occasion}, {plural(p.quantity, 'hamper')}</h2>
          <p className="muted">{r.company}{r.preferences.length ? `. Every item ${r.preferences.map(prefLabel).join(', ').toLowerCase()}.` : '.'}</p>

          <table className="order-table">
            <caption className="visually-hidden">Order summary</caption>
            <thead><tr><th scope="col">Item</th><th scope="col">Each</th><th scope="col">Per hamper</th><th scope="col">For {count(p.quantity)}</th></tr></thead>
            <tbody>
              {p.items.map((i) => (
                <tr key={i.product_id}>
                  <th scope="row"><span className="order-item"><ProductArt name={i.name ?? i.product_id} category={i.category} imageUrl={i.image_url} size={32} />{i.name ?? i.product_id}{i.qty_per_hamper > 1 && ` × ${i.qty_per_hamper}`}</span></th>
                  <td>{inr(i.unit_price)}</td>
                  <td>{inr(i.unit_price * i.qty_per_hamper)}</td>
                  <td>{inr(i.unit_price * i.qty_per_hamper * p.quantity)}</td>
                </tr>
              ))}
            </tbody>
            <tbody className="order-sums">
              <tr><th scope="row">Hampers</th><td /><td>{inr(p.per_gift)}</td><td>{inr(p.order_total)}</td></tr>
              <tr>
                <th scope="row">
                  Shipping, estimate
                  <select className="zone" value={zone} onChange={(e) => setZone(e.target.value as Zone)} aria-label="Delivery area" disabled={approved}>
                    {(Object.keys(ZONES) as Zone[]).map((z) => <option key={z} value={z}>{ZONES[z].label}</option>)}
                  </select>
                </th>
                <td />
                <td>{inr(est.shippingPerHamper)}</td><td>{inr(est.shippingTotal)}</td>
              </tr>
              <tr>
                <th scope="row">GST, estimate {est.interstate ? '(IGST)' : `(CGST ${inr(est.split.cgst)} + SGST ${inr(est.split.sgst)})`}</th>
                <td /><td>{inr(est.gstPerHamper)}</td><td>{inr(est.gstTotal)}</td>
              </tr>
            </tbody>
            <tfoot><tr><th scope="row">Estimated total</th><td /><td>{inr(est.total / p.quantity)}</td><td className="order-total">{inr(est.total)}</td></tr></tfoot>
          </table>
          <p className="small muted">
            Hamper prices come from the approved proposal and are exact. Shipping ({est.deliveryDays} days{est.bulkDiscountPct ? `, ${est.bulkDiscountPct}% bulk discount` : ''})
            and GST are estimates from sample courier and GST rates; your invoice will confirm them.
          </p>

          <div className="review-impact">
            <strong>{kg(p.plastic_saved_g * p.quantity)} less plastic</strong>
            <span>and {kg(p.co2_saved_g * p.quantity)} of CO₂ avoided across the order, about {count(Math.round(p.plastic_saved_g * p.quantity / GRAMS_PER_BOTTLE))} single-use bottles.</span>
            <Link to={`/requests/${r.id}/impact`}>Open the impact report for your CSR file</Link>
          </div>
        </section>

        <aside className="review-side">
          <NoteCard note={note} editable={false} />
          {!approved && <p className="small"><Link to={`/requests/${r.id}`}>Change the hamper or note card</Link></p>}

          {!approved && (
            <div className="approve-box">
              <label className="approve-check">
                <input type="checkbox" checked={checked} onChange={(e) => setChecked(e.target.checked)} />
                <span>I've checked the items and the {plural(p.quantity, 'hamper')}, at {inr(p.order_total)} before shipping and GST.</span>
              </label>
              {wrongQty && <Notice tone="warn">This hamper is priced for {count(p.quantity)}, but your brief is for {count(r.recipients_count)} people. <Link to={`/requests/${r.id}`}>Fix the quantity</Link> before approving.</Notice>}
              {error && <ErrorPanel error={error} title="The order wasn't approved" />}
              <Button onClick={approve} busy={busy} disabled={!checked || r.status !== 'ready' || wrongQty}>Approve order</Button>
              {r.status !== 'ready' && <p className="small muted">Only a hamper that's ready to review can be approved.</p>}
            </div>
          )}
        </aside>
      </div>
    </div>
  );
}

function ReceiptSlip({ r, receipt, total }: { r: GiftRequestDetail; receipt: Receipt | null; total: number }) {
  const [copied, setCopied] = useState(false);
  return (
    <section className="receipt" aria-labelledby="receipt-h">
      <div className="receipt-stamp" aria-hidden="true">Approved</div>
      <h1 id="receipt-h" className="h1">Order approved</h1>
      <p className="muted">{r.occasion} for {count(r.recipients_count)}, estimated {inr(total)} with shipping and GST.</p>
      {receipt ? (
        <dl className="receipt-dl">
          <div><dt>Ledger block</dt><dd>#{receipt.block_index}</dd></div>
          <div><dt>Approved</dt><dd>{dateTime(receipt.approved_at)}</dd></div>
          <div><dt>Signed</dt><dd>{receipt.signed ? 'Yes' : 'No'}</dd></div>
          <div className="receipt-hash"><dt>Block hash</dt><dd><code>{receipt.block_hash}</code>
            <button className="link-btn" onClick={() => { void navigator.clipboard?.writeText(receipt.block_hash); setCopied(true); }}>{copied ? 'Copied' : 'Copy'}</button></dd></div>
        </dl>
      ) : (
        <p className="small muted">The approval is recorded in the ledger. The receipt is shown once, when you approve; ask an admin for a copy.</p>
      )}
      <div className="receipt-actions">
        <Button variant="quiet" onClick={() => window.print()}>Print</Button>
        <ButtonLink to="/" variant="ghost">Back to requests</ButtonLink>
      </div>
    </section>
  );
}
