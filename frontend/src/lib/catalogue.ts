import { useEffect, useState } from 'react';
import { Catalogue } from '../api/endpoints';
import { ApiError } from '../api/client';
import type { Product } from '../api/types';

let cache: Promise<Product[]> | null = null;

/** The catalogue, fetched once per page load and only when first needed. */
export function useCatalogue(enabled: boolean) {
  const [data, setData] = useState<Product[]>();
  const [error, setError] = useState<ApiError | null>(null);
  useEffect(() => {
    if (!enabled) return;
    if (!cache) cache = Catalogue.products().catch((e) => { cache = null; throw e; });
    let live = true;
    cache.then((d) => live && setData(d), (e) => live && setError(e));
    return () => { live = false; };
  }, [enabled]);
  return { data, error };
}
