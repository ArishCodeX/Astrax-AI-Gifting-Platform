/**
 * Shipping and GST ESTIMATE for a proposal.
 *
 * The API returns only the goods total (order_total = per_gift × quantity). Product decision (11 Dec 2026):
 * show shipping and GST as an estimate using the backend's own sample rates, copied verbatim from
 * edge_si/fusion/tools.py (estimate_shipping, calculate_gst). If those tables change, change them here too,
 * or replace this module with a quote endpoint when the backend offers one.
 */
import type { Proposal } from '../api/types';

export const PACKAGING_G = 150;
export const ZONES = {
  local: { base: 60, per_kg: 20, days: '1-2', label: 'Same city' },
  regional: { base: 90, per_kg: 35, days: '2-4', label: 'Same region' },
  national: { base: 140, per_kg: 55, days: '4-7', label: 'Across India' },
} as const;
export type Zone = keyof typeof ZONES;
const BULK_DISCOUNTS: [number, number][] = [[500, 0.18], [100, 0.10]];
const GST_RATES: Record<string, number> = { food: 5.0 };
const DEFAULT_GST = 18.0;
const SHIPPING_GST = 18.0;

const r2 = (n: number) => Math.round(n * 100) / 100;

export interface Estimate {
  zone: Zone;
  deliveryDays: string;
  shippedWeightG: number;
  shippingPerHamper: number;
  bulkDiscountPct: number;
  shippingTotal: number;
  gstPerHamper: number;
  gstTotal: number;
  goodsTotal: number;
  total: number;
  interstate: boolean;
  split: { igst: number; cgst: number; sgst: number };
}

export function estimate(p: Pick<Proposal, 'items' | 'quantity' | 'order_total'>, zone: Zone = 'regional'): Estimate {
  const quantity = Math.max(1, Math.floor(p.quantity));
  const weight = p.items.reduce((s, i) => s + (i.weight_g || 0) * (i.qty_per_hamper || 1), 0);
  const shipped = weight + PACKAGING_G;
  const billableKg = Math.max(1, Math.ceil(shipped / 1000));
  const z = ZONES[zone];
  const per = z.base + z.per_kg * billableKg;
  const discount = BULK_DISCOUNTS.find(([q]) => quantity >= q)?.[1] ?? 0;
  const shipPer = r2(per * (1 - discount));

  let tax = 0;
  for (const it of p.items) {
    const rate = GST_RATES[it.category ?? ''] ?? DEFAULT_GST;
    tax += r2(it.unit_price * (it.qty_per_hamper || 1) * rate / 100);
  }
  tax += r2(shipPer * SHIPPING_GST / 100);
  tax = r2(tax);
  const interstate = zone === 'national';
  const gstTotal = r2(tax * quantity);
  const shippingTotal = r2(shipPer * quantity);
  return {
    zone, deliveryDays: z.days, shippedWeightG: shipped, shippingPerHamper: shipPer,
    bulkDiscountPct: Math.round(discount * 100), shippingTotal, gstPerHamper: tax, gstTotal,
    goodsTotal: p.order_total, total: r2(p.order_total + shippingTotal + gstTotal), interstate,
    split: interstate ? { igst: gstTotal, cgst: 0, sgst: 0 } : { igst: 0, cgst: r2(gstTotal / 2), sgst: r2(gstTotal - r2(gstTotal / 2)) },
  };
}
