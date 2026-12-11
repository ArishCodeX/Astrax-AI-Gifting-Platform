import { useEffect, useMemo, useRef, useState } from 'react';
import type { ApiError } from '../../api/client';
import type { GiftRequest, Product, Proposal, ProposalItem } from '../../api/types';
import { Button, Chip, ErrorPanel, Spinner } from '../../components/ui';
import { ProductArt } from '../../components/CategoryIcon';
import { itemMeets, prefLabel, GRAMS_PER_BOTTLE } from '../../lib/domain';
import { inr, kg } from '../../lib/format';
import './drawer.css';

const RULE_TAGS = new Set(['local', 'handmade', 'plastic-free', 'organic', 'recycled', 'reusable', 'fair-trade', 'plantable', 'biodegradable', 'khadi', 'jute', 'bamboo']);

interface Props {
  item: ProposalItem;
  request: GiftRequest;
  proposal: Proposal;
  products: Product[] | undefined;
  productsError: ApiError | null;
  canEdit: boolean;
  swapping: string | null;
  swapError: ApiError | null;
  onSwap: (add: string) => void;
  onClose: () => void;
}

export function ItemDrawer({ item, request, proposal, products, productsError, canEdit, swapping, swapError, onSwap, onClose }: Props) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const [showAll, setShowAll] = useState(false);

  useEffect(() => {
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
      if (e.key === 'Tab' && panelRef.current) {       // keep focus inside the drawer
        const f = panelRef.current.querySelectorAll<HTMLElement>('button:not([disabled]), [href], select, input');
        if (!f.length) return;
        const first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose]);

  const product = products?.find((p) => p.id === item.product_id);
  const name = item.name ?? item.product_id;
  const share = Math.round(((item.unit_price * item.qty_per_hamper) / proposal.per_gift) * 100);
  const meets = request.preferences.filter((p) => itemMeets(p, item.tags));

  const alternatives = useMemo(() => {
    if (!products) return [];
    const inBox = new Set(proposal.items.map((i) => i.product_id));
    const base = proposal.per_gift - item.unit_price * item.qty_per_hamper;
    return products
      .filter((p) => !inBox.has(p.id) && p.stock >= proposal.quantity && p.tags.includes('eco'))   // non-eco items are never proposed
      .filter((p) => request.preferences.every((pref) => itemMeets(pref, p.tags)))
      .map((p) => ({ p, newPer: base + p.price * item.qty_per_hamper }))
      .filter((a) => showAll || a.newPer <= request.budget_per_gift)
      .sort((a, b) => (a.newPer <= request.budget_per_gift ? 0 : 1) - (b.newPer <= request.budget_per_gift ? 0 : 1)
        || (a.p.category === item.category ? -1 : 0) - (b.p.category === item.category ? -1 : 0)
        || b.p.value_score - a.p.value_score);
  }, [products, proposal, item, request, showAll]);

  return (
    <>
      {/* Mouse shortcut only: keyboard users close with Escape or the close button. */}
      <div className="scrim" aria-hidden="true" onClick={onClose} />
      <div className="drawer" role="dialog" aria-modal="true" aria-labelledby="drawer-title" ref={panelRef}>
        <button ref={closeRef} className="drawer-x" onClick={onClose} aria-label="Close">×</button>
        <div className="drawer-art"><ProductArt name={name} category={item.category} imageUrl={item.image_url} size={88} /></div>
        <h2 id="drawer-title" className="drawer-name">{name}</h2>
        <p>{inr(item.unit_price)}{item.qty_per_hamper > 1 && ` × ${item.qty_per_hamper}`}{product?.maker ? ` from ${product.maker}` : ''}</p>
        {product?.description && <p className="muted">{product.description}</p>}
        <div className="drawer-chips">
          {item.tags.filter((t) => t !== 'eco').map((t) => <Chip key={t} tone={RULE_TAGS.has(t) ? 'eco' : 'plain'}>{t}</Chip>)}
        </div>

        <div className="why">
          <strong>Why it's in the box</strong>
          <ul>
            {meets.length > 0 && <li>Meets your rules: {meets.map(prefLabel).join(', ').toLowerCase()}.</li>}
            <li>Takes {share}% of the hamper's {inr(proposal.per_gift)}.</li>
            {item.plastic_saved_g > 0 && <li>Avoids {kg(item.plastic_saved_g)} of plastic, about {Math.max(1, Math.round(item.plastic_saved_g / GRAMS_PER_BOTTLE))} single-use bottles.</li>}
            {item.carbon_saved_g > 0 && <li>Saves {kg(item.carbon_saved_g)} of CO₂ against the usual alternative.</li>}
          </ul>
        </div>

        {canEdit ? (
          <section aria-labelledby="swap-h">
            <div className="swap-head">
              <h3 id="swap-h" className="h3">Swap it for</h3>
              <label className="swap-toggle"><input type="checkbox" checked={showAll} onChange={(e) => setShowAll(e.target.checked)} /> Include over budget</label>
            </div>
            <p className="small muted">Only items that meet your rules and are in stock for {proposal.quantity} hampers. We re-check every swap.</p>
            {swapError && <ErrorPanel error={swapError} title="That swap wasn't made" />}
            {productsError ? <ErrorPanel error={productsError} title="The catalogue didn't load" />
              : !products ? <div className="drawer-loading"><Spinner label="Loading catalogue" /></div>
              : alternatives.length === 0 ? <p className="muted swap-none">Nothing else in the catalogue fits your rules and budget for this slot.</p>
              : (
                <ul className="alts">
                  {alternatives.map(({ p, newPer }) => {
                    const ok = newPer <= request.budget_per_gift;
                    return (
                      <li key={p.id}>
                        <span className="alt-art"><ProductArt name={p.name} category={p.category} imageUrl={p.image_url} size={36} /></span>
                        <span className="alt-text">
                          <span className="alt-name">{p.name}</span>
                          <small className={ok ? '' : 'over'}>{inr(p.price)}, hamper becomes {inr(newPer)}{ok ? '' : ' (over budget)'}</small>
                        </span>
                        <Button variant="quiet" busy={swapping === p.id} disabled={!!swapping} onClick={() => onSwap(p.id)}
                          aria-label={`Swap in ${p.name}`}>Swap in</Button>
                      </li>
                    );
                  })}
                </ul>
              )}
          </section>
        ) : <p className="muted small">This version can't be changed. Switch to the current version to swap items.</p>}
      </div>
    </>
  );
}
