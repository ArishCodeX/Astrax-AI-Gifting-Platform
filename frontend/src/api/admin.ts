import { api } from './client';
import type { GiftRequest, Receipt, UserOut } from './types';

export type TicketStatus = 'OPEN' | 'PENDING_APPROVAL' | 'RESOLVED';
export interface HamperOut {
  items: { id: string; name: string; price: number; eco?: boolean; qty?: number }[];
  quantity: number; unit_price: number; order_total: number; budget_per_hamper?: number | null;
  all_eco?: boolean; warnings?: string[];
  esg?: { per_hamper?: { carbon_saved_g: number; plastic_saved_g: number }; total?: { carbon_saved_kg: number; plastic_saved_kg: number } };
}
export interface Ticket {
  id: string; request_id: string; session_id: string; user_id: string; agent_id: string;
  prompt: string; reason: string; reason_detail: string[]; ai_answer?: string;
  priority: 'high' | 'normal' | string; created_at: number; status: TicketStatus; resolved_at: number | null;
  kind: 'request' | 'approval' | string; action?: string; details?: Record<string, unknown>;
  verse?: string; trigger?: string; detected_by?: string; failed_agent?: string;
  resolution?: { by: string; answer?: string; hamper?: HamperOut; note?: string; decision?: string; four_eyes?: { proposed_by: string; approved_by: string }; ledger_block?: { index: number; hash: string } } | null;
  pending?: { proposed_by: string; proposed_at: number; answer?: string; hamper?: HamperOut; note?: string; value: number; threshold_inr: number } | null;
}
export interface QueueOut {
  stats: { open: number; resolved: number; pending_approval: number; four_eyes_threshold_inr: number; pending_approval_value_inr: number;
    high_priority_open: number; oldest_open_waiting_s: number | null; avg_resolution_s: number | null; open_by_reason: Record<string, number> };
  tickets: Ticket[];
}
export interface ResolveIn {
  ticket_id: string; answer?: string; product_ids?: string[]; quantity?: number; budget_per_hamper?: number;
  note?: string; acknowledge_warnings?: boolean; decision?: 'approve' | 'deny';
}
export interface Block { index: number; ts: number; kind: string; request_id: string; session_id: string; agent_id: string; verdict: string; payload: unknown; hash: string; prev_hash: string; signature?: string | null }
export interface Verify { valid: boolean; blocks: number; head_hash: string; first_bad_index: number | null; problem: string | null; signed: boolean; checked_at: number }
export interface ReceiptOut { request_id: string; blocks: Block[]; chain_valid: boolean; chain_head: string; signed: boolean }

export const Admin = {
  queue: (status: TicketStatus | 'ALL' = 'OPEN', limit = 100) => api<QueueOut>(`/v1/human_si/queue?status=${status}&limit=${limit}`),
  ticket: (id: string) => api<Ticket>(`/v1/human_si/tickets/${encodeURIComponent(id)}`),
  resolve: (body: ResolveIn) => api<Ticket>('/v1/human_si/resolve', { method: 'POST', json: body }),
  confirm: (ticket_id: string, decision: 'approve' | 'reject', note: string) =>
    api<Ticket>('/v1/human_si/confirm', { method: 'POST', json: { ticket_id, decision, note } }),
  ledger: (q: { limit?: number; offset?: number; kind?: string; request_id?: string }) => {
    const p = new URLSearchParams({ limit: String(q.limit ?? 25), offset: String(q.offset ?? 0) });
    if (q.kind) p.set('kind', q.kind);
    if (q.request_id) p.set('request_id', q.request_id);
    return api<Block[]>(`/v1/ledger?${p}`);
  },
  verify: () => api<Verify>('/v1/ledger/verify'),
  receipt: (requestId: string) => api<ReceiptOut>(`/v1/ledger/receipt/${encodeURIComponent(requestId)}`),
  users: () => api<UserOut[]>('/v1/auth/users'),
  createUser: (u: { username: string; password: string; company: string; role: 'buyer' | 'admin' }) =>
    api<UserOut>('/v1/auth/users', { method: 'POST', json: u }),
  disableUser: (username: string) => api<{ status: string }>(`/v1/auth/users/${encodeURIComponent(username)}/disable`, { method: 'POST' }),
  /** Requests waiting on the team, to show which buyer request a ticket belongs to. */
  withTeam: () => api<{ items: GiftRequest[] }>('/v1/requests?status=with_team&limit=100'),
};
export type { Receipt };

export const REASONS: Record<string, string> = {
  agent_crag_failed: 'No hamper met every rule',
  global_crag_failed: 'Answer failed the final check',
  dlp_withheld: 'Answer withheld for personal data',
  tool_lockout: 'A tool was locked out',
  compliance_review: 'Needs a compliance review',
  low_confidence: 'The AI was unsure',
};
export const reasonLabel = (r: string) => REASONS[r] ?? r.replace(/_/g, ' ');

/** The ticket prompt is the brief sentence ("I need 50 Onam gift hampers for ₹150 each…"). Prefill only. */
export function parseBrief(prompt: string) {
  const q = /I need ([\d,]+)/i.exec(prompt)?.[1];
  const b = /₹\s?([\d,.]+)/.exec(prompt)?.[1];
  return { quantity: q ? Number(q.replace(/,/g, '')) : undefined, budget: b ? Number(b.replace(/,/g, '')) : undefined };
}
