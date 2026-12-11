import { describe, expect, it } from 'vitest';
import { estimate } from './estimate';
import type { Proposal } from '../api/types';

// Expected values come from running the backend's own edge_si/fusion/tools.py
// (estimate_shipping + calculate_gst) on the same three items, so a drift in either copy fails here.
const items = [
  { product_id: 'a', unit_price: 120, category: 'food', weight_g: 250, qty_per_hamper: 1 },
  { product_id: 'b', unit_price: 180, category: 'stationery', weight_g: 300, qty_per_hamper: 1 },
  { product_id: 'c', unit_price: 90, category: 'personal_care', weight_g: 920, qty_per_hamper: 1 },
] as unknown as Proposal['items'];
const p = (quantity: number) => ({ items, quantity, order_total: 390 * quantity });

describe('estimate matches the backend sample rates', () => {
  it('one hamper, same city: 2 kg billable, CGST + SGST', () => {
    const e = estimate(p(1), 'local');
    expect(e.shippingPerHamper).toBe(100);
    expect(e.gstPerHamper).toBe(72.6);
    expect(e.split).toEqual({ igst: 0, cgst: 36.3, sgst: 36.3 });
    expect(e.total).toBe(390 + 100 + 72.6);
  });
  it('150 hampers in the region get the 10% bulk discount', () => {
    const e = estimate(p(150), 'regional');
    expect(e.bulkDiscountPct).toBe(10);
    expect(e.shippingPerHamper).toBe(144);
    expect(e.shippingTotal).toBe(21600);
    expect(e.gstTotal).toBe(12078);
  });
  it('500 hampers across India: 18% off shipping, all IGST', () => {
    const e = estimate(p(500), 'national');
    expect(e.bulkDiscountPct).toBe(18);
    expect(e.shippingTotal).toBe(102500);
    expect(e.gstTotal).toBe(45750);
    expect(e.interstate).toBe(true);
    expect(e.split).toEqual({ igst: 45750, cgst: 0, sgst: 0 });
  });
  it('never bills less than 1 kg or fewer than one hamper', () => {
    const e = estimate({ items: [], quantity: 0, order_total: 0 }, 'local');
    expect(e.shippedWeightG).toBe(150);
    expect(e.shippingPerHamper).toBe(80);
  });
});
