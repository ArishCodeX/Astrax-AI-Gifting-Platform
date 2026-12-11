import { useEffect, useState } from 'react';
import type { Zone } from './estimate';
import type { Receipt } from '../api/types';

/** Delivery area chosen for the shipping estimate, remembered per request on this device. */
export function useZone(requestId: string): [Zone, (z: Zone) => void] {
  const k = `astrax.zone.${requestId}`;
  const [z, setZ] = useState<Zone>(() => (localStorage.getItem(k) as Zone) || 'regional');
  useEffect(() => { localStorage.setItem(k, z); }, [k, z]);
  return [z, setZ];
}

/** The approve call is the only time a buyer receives the ledger receipt (the receipt endpoint is admin-only),
 *  so keep it for this tab. */
export const receipts = {
  get: (id: string): Receipt | null => { try { return JSON.parse(sessionStorage.getItem(`astrax.receipt.${id}`) ?? 'null'); } catch { return null; } },
  set: (id: string, r: Receipt) => sessionStorage.setItem(`astrax.receipt.${id}`, JSON.stringify(r)),
};
