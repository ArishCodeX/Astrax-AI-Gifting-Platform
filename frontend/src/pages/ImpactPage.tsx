import { Link, useParams } from 'react-router-dom';
import { Requests } from '../api/endpoints';
import type { GiftRequestDetail, Proposal } from '../api/types';
import { Button, ButtonLink, ErrorPanel, Notice, Spinner } from '../components/ui';
import { ProductArt } from '../components/CategoryIcon';
import { useAsync } from '../lib/useAsync';
import { GRAMS_PER_BOTTLE, itemMeets, prefLabel } from '../lib/domain';
import { count, date, dateTime, kg, plural } from '../lib/format';
import { receipts } from '../lib/requestPrefs';
import './impact.css';

/**
 * A one-page impact report for a CSR or ESG file. Every number comes from the proposal the API returned
 * (per-product carbon_saved_g and plastic_saved_g from the catalogue), multiplied out by the hamper count.
 */
export function ImpactPage() {
  const { id = '' } = useParams();
  const d = useAsync(() => Requests.get(id), [id]);
  if (d.error) return <div className="page"><ErrorPanel error={d.error} onRetry={d.reload} title="The report didn't load" /></div>;
  if (!d.data) return <div className="boot"><Spinner size={28} label="Preparing the report" /></div>;
  const p = d.data.current_proposal;
  if (!p) {
    return (
      <div className="page">
        <Notice tone="info">There's no hamper yet, so there's nothing to report. <Link to={`/requests/${d.data.id}`}>Back to the request</Link></Notice>
      </div>
    );
  }
  return <Report r={d.data} p={p} />;
}

const RULES = ['eco_friendly', 'locally_made', 'handmade', 'plastic_free'] as const;

function Report({ r, p }: { r: GiftRequestDetail; p: Proposal }) {
  const approved = r.status === 'approved';
  const receipt = approved ? receipts.get(r.id) : null;
  const n = p.quantity;
  const plastic = p.plastic_saved_g * n;
  const co2 = p.co2_saved_g * n;
  const bottles = Math.round(plastic / GRAMS_PER_BOTTLE);
  const lines = p.items.map((i) => ({ ...i, plastic: i.plastic_saved_g * i.qty_per_hamper, co2: i.carbon_saved_g * i.qty_per_hamper }));
  const rules = RULES.map((rule) => ({ rule, met: p.items.filter((i) => itemMeets(rule, i.tags)).length }));

  return (
    <div className="page impact-page">
      <div className="impact-actions">
        <ButtonLink to={`/requests/${r.id}`} variant="ghost">Back to the hamper</ButtonLink>
        <Button variant="quiet" onClick={() => window.print()}>Print or save as PDF</Button>
      </div>

      <article className="impact-sheet" aria-labelledby="impact-h">
        <header className="impact-top">
          <div>
            <p className="impact-brand">Astrax gifting impact report</p>
            <h1 id="impact-h" className="impact-title">{r.company}, {r.occasion}</h1>
            <p className="impact-meta">{plural(n, 'hamper')} of {plural(p.items.length, 'item')} each. Hamper version packed {date(p.created_at)}.</p>
          </div>
          <div className={`impact-seal ${approved ? 'is-final' : 'is-draft'}`}>
            {approved ? 'Approved order' : 'Draft, not yet approved'}
          </div>
        </header>

        {n !== r.recipients_count && (
          <Notice tone="warn">This hamper is priced for {count(n)}, but the brief is for {count(r.recipients_count)} people. The figures follow the hamper as packed.</Notice>
        )}

        <section className="impact-hero" aria-label="Headline figures">
          <p className="impact-big"><span className="impact-num">{kg(plastic)}</span> less plastic</p>
          <p className="impact-lede">
            and {kg(co2)} of CO₂ avoided across {plural(n, 'hamper')}, compared with conventional versions of the same gifts.
            {bottles > 0 && <> That's about {count(bottles)} single-use plastic bottles.</>}
          </p>
          <dl className="impact-per">
            <div><dt>Per hamper</dt><dd>{kg(p.plastic_saved_g)} plastic, {kg(p.co2_saved_g)} CO₂</dd></div>
            {rules.map(({ rule, met }) => (
              <div key={rule}><dt>{prefLabel(rule)}</dt><dd>{met} of {p.items.length} items</dd></div>
            ))}
          </dl>
        </section>

        <section aria-labelledby="impact-items-h">
          <h2 id="impact-items-h" className="impact-h2">What's in each hamper</h2>
          <table className="impact-table">
            <thead>
              <tr><th scope="col">Item</th><th scope="col">Plastic avoided</th><th scope="col">CO₂ avoided</th><th scope="col">Across the order</th></tr>
            </thead>
            <tbody>
              {lines.map((i) => (
                <tr key={i.product_id}>
                  <th scope="row">
                    <span className="impact-item"><ProductArt name={i.name ?? i.product_id} category={i.category} imageUrl={null} size={32} />
                      <span>{i.name ?? i.product_id}{i.qty_per_hamper > 1 && ` × ${i.qty_per_hamper}`}
                        {i.tags.length > 0 && <small>{i.tags.filter((t) => t !== 'eco').map((t) => t.replace(/-/g, ' ')).join(', ')}</small>}</span>
                    </span>
                  </th>
                  <td>{i.plastic ? kg(i.plastic) : 'none'}</td>
                  <td>{i.co2 ? kg(i.co2) : 'none'}</td>
                  <td>{i.plastic || i.co2 ? `${kg(i.plastic * n)} plastic, ${kg(i.co2 * n)} CO₂` : 'none'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>

        <footer className="impact-foot">
          <h2 className="impact-h2">How these numbers are worked out</h2>
          <p>Each product in the Astrax catalogue carries an estimate of the plastic and CO₂ it saves against a conventional
            alternative. This report adds those estimates for one hamper and multiplies by the number of hampers. A bottle is
            counted as {GRAMS_PER_BOTTLE} g of plastic. The figures are supplier estimates and have not been independently audited.</p>
          {receipt ? (
            <p>Approval recorded in the Astrax ledger, block #{receipt.block_index}, on {dateTime(receipt.approved_at)}.
              Block hash <code>{receipt.block_hash}</code>.</p>
          ) : approved ? (
            <p>The approval is recorded in the Astrax ledger. Reference {r.id}.</p>
          ) : (
            <p>This order isn't approved yet, so the hamper and these figures can still change. Reference {r.id}.</p>
          )}
        </footer>
      </article>
    </div>
  );
}
