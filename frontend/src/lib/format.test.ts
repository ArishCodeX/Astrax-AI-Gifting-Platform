import { describe, expect, it } from 'vitest';
import { count, inr, plural } from './format';
import { parseBrief } from '../api/admin';
import { quantityPrompt, repackPrompt, itemMeets } from './domain';
import { waited } from '../pages/admin/QueuePage';

describe('Indian number formatting', () => {
  it('groups lakhs and crores', () => {
    expect(inr(1234567)).toBe('₹12,34,567');
    expect(count(150000)).toBe('1,50,000');
    expect(inr(149.6)).toBe('₹150');
  });
  it('pluralises with grouped counts', () => {
    expect(plural(1, 'hamper')).toBe('1 hamper');
    expect(plural(1500, 'hamper')).toBe('1,500 hampers');
  });
});

describe('brief parsing and prompts', () => {
  it('reads quantity and budget from the ticket sentence', () => {
    expect(parseBrief('I need 1,200 Onam gift hampers for ₹1,500 each, eco-friendly')).toEqual({ quantity: 1200, budget: 1500 });
    expect(parseBrief('Something else entirely')).toEqual({ quantity: undefined, budget: undefined });
  });
  it('builds the recovery prompts the backend understands', () => {
    expect(quantityPrompt(250)).toBe('I need 250 hampers');
    expect(repackPrompt({ recipients_count: 40, budget_per_gift: 800, preferences: [] })).toMatch(/40 hampers at ₹800/);
  });
  it('checks item tags against a preference', () => {
    expect(itemMeets('eco_friendly', ['eco', 'food'])).toBe(true);
    expect(itemMeets('eco_friendly', ['food'])).toBe(false);
  });
});

describe('waited', () => {
  it('reads like a person would say it', () => {
    expect(waited(0, 45)).toBe('45s');
    expect(waited(0, 600)).toBe('10 min');
    expect(waited(0, 7200)).toBe('2 h');
    expect(waited(0, 3 * 86400)).toBe('3 days');
  });
});
