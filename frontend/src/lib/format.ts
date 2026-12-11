const inrFmt = new Intl.NumberFormat('en-IN', { maximumFractionDigits: 0 });

/** ₹1,33,200 (Indian digit grouping). */
export const inr = (n: number) => `₹${inrFmt.format(Math.round(n))}`;

export const kg = (grams: number) => {
  if (grams >= 1_000_000) return `${new Intl.NumberFormat('en-IN', { maximumFractionDigits: 1 }).format(grams / 1_000_000)} t`;
  if (grams >= 1000) return `${new Intl.NumberFormat('en-IN', { maximumFractionDigits: 1 }).format(grams / 1000)} kg`;
  return `${Math.round(grams)} g`;
};

export const count = (n: number) => new Intl.NumberFormat('en-IN').format(n);

export const date = (iso: string) =>
  new Date(iso).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' });

export const dateTime = (iso: string) =>
  new Date(iso).toLocaleString('en-IN', { day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });

export const plural = (n: number, one: string, many = `${one}s`) => `${count(n)} ${n === 1 ? one : many}`;
