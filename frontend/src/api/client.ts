import { session } from '../auth/session';

/** An error answer from the API, with the parts the UI needs to explain it. */
export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public warnings: string[] = [],
    public retryAfter: number | null = null,
    public fieldErrors: Record<string, string> = {},
  ) {
    super(message);
  }
}

type Listener = () => void;
const unauthorizedListeners = new Set<Listener>();
/** Called when a signed-in call comes back 401 (token expired or revoked). */
export function onUnauthorized(fn: Listener) {
  unauthorizedListeners.add(fn);
  return () => unauthorizedListeners.delete(fn);
}

function readDetail(status: number, body: unknown): Pick<ApiError, 'message' | 'warnings' | 'fieldErrors'> {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === 'string') return { message: detail, warnings: [], fieldErrors: {} };
  if (Array.isArray(detail)) {
    // FastAPI validation errors: [{loc: ['body', 'field'], msg}]
    const fieldErrors: Record<string, string> = {};
    for (const e of detail as { loc?: unknown[]; msg?: string }[]) {
      const field = String(e.loc?.[e.loc.length - 1] ?? 'form');
      fieldErrors[field] = (e.msg ?? 'Invalid value').replace(/^Value error, /, '');
    }
    return { message: 'Some fields need fixing.', warnings: [], fieldErrors };
  }
  if (detail && typeof detail === 'object') {
    const d = detail as { error?: string; warnings?: string[] };
    return { message: d.error ?? 'The request was refused.', warnings: d.warnings ?? [], fieldErrors: {} };
  }
  const fallback: Record<number, string> = {
    401: 'You need to log in.',
    403: "You don't have access to this.",
    404: 'Not found.',
    429: 'Too many requests. Wait a moment and try again.',
    503: 'The service is busy. Try again in a few seconds.',
  };
  return { message: fallback[status] ?? `Something went wrong (error ${status}).`, warnings: [], fieldErrors: {} };
}

export async function api<T>(path: string, init: RequestInit & { json?: unknown; auth?: boolean } = {}): Promise<T> {
  const { json, auth = true, headers, ...rest } = init;
  const h = new Headers(headers);
  if (json !== undefined) h.set('Content-Type', 'application/json');
  const token = session.get()?.token;
  if (auth && token) h.set('Authorization', `Bearer ${token}`);

  let res: Response;
  try {
    res = await fetch(path, { ...rest, headers: h, body: json !== undefined ? JSON.stringify(json) : rest.body });
  } catch {
    throw new ApiError(0, "Can't reach the Astrax server. Check your connection and try again.");
  }
  const text = await res.text();
  let body: unknown = null;
  if (text) {
    try { body = JSON.parse(text); } catch { body = null; }
  }
  if (!res.ok) {
    if (res.status === 401 && auth && token) unauthorizedListeners.forEach((fn) => fn());
    const ra = res.headers.get('Retry-After');
    const d = readDetail(res.status, body);
    throw new ApiError(res.status, d.message, d.warnings, ra ? Number(ra) : null, d.fieldErrors);
  }
  return body as T;
}
