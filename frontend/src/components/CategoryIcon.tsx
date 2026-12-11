// One line-drawing per catalogue category. The catalogue has no photos yet (image_url is null), so these are
// the product imagery; when a photo exists it is shown instead.
const PATHS: Record<string, string> = {
  drinkware: '<path d="M26 6h12v8l4 6v36a4 4 0 0 1-4 4H26a4 4 0 0 1-4-4V20l4-6z"/><path d="M22 30h20M22 44h20"/>',
  food: '<path d="M14 18h36v34a6 6 0 0 1-6 6H20a6 6 0 0 1-6-6z"/><path d="M14 26h36"/><path d="M28 36c4-6 10-4 10 0s-6 8-10 8c0-4 0-6 0-8z"/>',
  'personal care': '<rect x="10" y="22" width="44" height="26" rx="10"/><path d="M20 30c6 4 18 4 24 0"/><circle cx="46" cy="14" r="3"/><circle cx="38" cy="10" r="2"/>',
  bags: '<path d="M12 22h40l-3 32H15z"/><path d="M24 22v-6a8 8 0 0 1 16 0v6"/><path d="M20 34h24"/>',
  stationery: '<rect x="14" y="8" width="36" height="48" rx="2"/><path d="M20 8v48M26 20h18M26 28h14"/><circle cx="38" cy="44" r="4"/><path d="M38 40v-4"/>',
  kitchen: '<path d="M10 26h44v6a20 20 0 0 1-20 20h-4a20 20 0 0 1-20-20z"/><path d="M18 18c4-4 8 4 12 0s8 4 12 0 8 4 12 0"/>',
  tech: '<rect x="18" y="8" width="28" height="48" rx="5"/><path d="M28 14h8M30 50h4"/><path d="M32 24l-4 8h8l-4 8"/>',
  home: '<path d="M16 34h32l-4 22H20z"/><path d="M32 34V18M32 24c-6-6-12-4-12 0 0 4 8 4 12 0zM32 22c6-8 14-6 14-2s-10 6-14 2z"/>',
  apparel: '<path d="M22 8l10 6 10-6 14 10-6 10-6-4v32H20V24l-6 4-6-10z"/>',
};
const FALLBACK = '<rect x="10" y="20" width="44" height="34" rx="3"/><path d="M10 30h44M32 20v34"/><path d="M32 20c-4-8-14-8-12-2s12 2 12 2c0 0 10 4 12-2s-8-6-12 2"/>';

export function CategoryIcon({ category, size = 64, className }: { category?: string | null; size?: number; className?: string }) {
  const d = PATHS[(category ?? '').toLowerCase()] ?? FALLBACK;
  return (
    <svg className={`cat-icon ${className ?? ''}`} width={size} height={size} viewBox="0 0 64 64" aria-hidden="true"
      fill="none" stroke="currentColor" strokeWidth={1.6} strokeLinecap="round" strokeLinejoin="round"
      dangerouslySetInnerHTML={{ __html: d }} />
  );
}

export function ProductArt({ name, category, imageUrl, size = 64 }: { name: string; category?: string | null; imageUrl?: string | null; size?: number }) {
  if (imageUrl) return <img src={imageUrl} alt="" width={size} height={size} style={{ objectFit: 'contain' }} loading="lazy" />;
  return <CategoryIcon category={category} size={size} aria-label={name} />;
}

/** An empty kraft box, drawn from above. Used for empty and composing states. */
export function EmptyBox({ size = 160 }: { size?: number }) {
  return (
    <svg width={size} height={size * 0.75} viewBox="0 0 160 120" aria-hidden="true">
      <path d="M20 30h120v80H20z" fill="#C49A6C" />
      <path d="M20 30h120v80H20z" fill="none" stroke="#9E7548" strokeWidth="6" />
      <path d="M20 30L4 12h60l16 18M140 30l16-18H96L80 30" fill="#D9B88F" stroke="#9E7548" strokeWidth="2" strokeLinejoin="round" />
      <path d="M80 30v80" stroke="rgba(90,60,30,.25)" strokeWidth="2" strokeDasharray="5 5" />
    </svg>
  );
}
