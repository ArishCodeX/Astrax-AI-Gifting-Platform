import type { Preference, RequestStatus } from '../api/types';

export const PREFERENCES: { value: Preference; label: string; tag: { require?: string; exclude?: string; eco?: boolean } }[] = [
  { value: 'eco_friendly', label: 'Eco-friendly', tag: { eco: true } },
  { value: 'plastic_free', label: 'Plastic-free', tag: { exclude: 'plastic' } },
  { value: 'locally_made', label: 'Locally made', tag: { require: 'local' } },
  { value: 'handmade', label: 'Handmade', tag: { require: 'handmade' } },
];

export const prefLabel = (p: string) => PREFERENCES.find((x) => x.value === p)?.label ?? p.replace(/_/g, ' ');

export const STATUS: Record<RequestStatus, { label: string; tone: 'indigo' | 'marigold' | 'kraft' | 'leaf' | 'muted' }> = {
  curating: { label: 'Being packed', tone: 'indigo' },
  ready: { label: 'Ready to review', tone: 'marigold' },
  with_team: { label: 'With our team', tone: 'kraft' },
  team_replied: { label: 'Team replied', tone: 'kraft' },
  approved: { label: 'Approved', tone: 'leaf' },
  cancelled: { label: 'Cancelled', tone: 'muted' },
};

/** Single-use bottle equivalent used in the brief: a steel bottle (1,100 g plastic saved) replaces ~50 bottles. */
export const GRAMS_PER_BOTTLE = 22;

/** Does an item meet one of the request's preferences? Mirrors the backend's documented tag mapping. */
export function itemMeets(pref: string, tags: string[]) {
  const p = PREFERENCES.find((x) => x.value === pref);
  if (!p) return false;
  if (p.tag.eco) return tags.includes('eco');
  if (p.tag.require) return tags.includes(p.tag.require);
  if (p.tag.exclude) return !tags.includes(p.tag.exclude);
  return false;
}

/** Words the concierge reliably understands to (re)pack the hamper for the brief. Used to recover from two
 *  backend behaviours: a first answer with no hamper (status `curating`), and a hamper priced for the wrong
 *  number of people (proposal.quantity ≠ recipients_count). */
export function repackPrompt(r: { recipients_count: number; budget_per_gift: number; preferences: string[] }) {
  const prefs = r.preferences.map((p) => prefLabel(p).toLowerCase());
  return `Pack a gift hamper: ${r.recipients_count} hampers at ₹${Math.round(r.budget_per_gift)} each${prefs.length ? `, ${prefs.join(', ')}` : ''}.`;
}
export const quantityPrompt = (n: number) => `I need ${n} hampers`;
