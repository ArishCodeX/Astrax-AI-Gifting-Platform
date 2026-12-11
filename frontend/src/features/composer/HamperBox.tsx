import type { ProposalItem } from '../../api/types';
import { inr } from '../../lib/format';
import { ProductArt } from '../../components/CategoryIcon';
import './hamper-box.css';

interface Props {
  items: ProposalItem[];
  budget: number;
  perGift: number;
  selected?: string | null;
  /** Product ids that should drop in (newly arrived). Others render still. */
  dropping: Set<string>;
  readOnly?: boolean;
  onSelect?: (item: ProposalItem, el: HTMLElement) => void;
}

/** The kraft box, seen from above. The first (most valuable) item gets the tall slot. */
export function HamperBox({ items, budget, perGift, selected, dropping, readOnly, onSelect }: Props) {
  const ordered = [...items].sort((a, b) => b.unit_price * b.qty_per_hamper - a.unit_price * a.qty_per_hamper);
  const left = budget - perGift;
  let delay = 0;
  return (
    <div className="box" aria-label="Hamper contents">
      <ul className="box-grid" data-count={ordered.length}>
        {ordered.map((it, i) => {
          const drop = dropping.has(it.product_id);
          const style = drop ? { animationDelay: `${(delay++) * 160}ms` } : undefined;
          const label = it.name ?? it.product_id;
          return (
            <li key={it.product_id} className={`box-slot ${i === 0 ? 'box-tall' : ''}`}>
              <button type="button" className={`box-item ${drop ? 'drop' : ''}`} style={style}
                aria-pressed={selected === it.product_id} disabled={readOnly && !onSelect}
                onClick={(e) => onSelect?.(it, e.currentTarget)}
                aria-label={`${label}, ${inr(it.unit_price)}${it.qty_per_hamper > 1 ? ` × ${it.qty_per_hamper}` : ''}. Details and swap`}>
                <span className="box-art"><ProductArt name={label} category={it.category} imageUrl={it.image_url} size={i === 0 ? 120 : 64} /></span>
                <span className="box-meta">
                  <span className="box-name">{label}</span>
                  <span className="box-price">{inr(it.unit_price)}{it.qty_per_hamper > 1 && ` × ${it.qty_per_hamper}`}</span>
                </span>
              </button>
            </li>
          );
        })}
        {left > 0 && (
          <li className={`box-room ${dropping.size ? 'drop' : ''}`} style={dropping.size ? { animationDelay: `${delay * 160}ms` } : undefined}>
            Room for {inr(left)} more
          </li>
        )}
      </ul>
    </div>
  );
}
