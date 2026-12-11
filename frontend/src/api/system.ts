import { api } from './client';

// Only the fields the System page reads. Shapes from edge_si/api/server.py (all admin-only except /health).

export interface Health { status: string; version: string; agents: number; llm: { provider: string; model: string } }
export interface Load {
  status: string; active_requests: number; queued_requests: number;
  cache_hit_rate: { response_cache: number; route_cache: number };
  traffic: { total_requests: number; requests_last_minute: number; uptime_s: number; peak_active_requests: number;
    latency_ms: { p50: number; p95: number; p99: number }; status_codes: Record<string, number> };
  gate: { utilisation: number; shed: number; queued: number; standard_slots: number };
  llm: { provider: string; model: string; in_flight: number; waiting: number; max_concurrency: number; queue_timeouts: number };
}
export interface AgentReport { agent_id: string; runs: number; pass_rate: number; first_try_pass_rate: number; avg_corrections: number; status: string;
  top_failure_reasons: { reason: string; count: number }[] }
export interface Treewinder {
  agents: Record<string, AgentReport>;
  global_crag: { runs: number; pass_rate: number };
  ledger: { blocks: number; valid: boolean; signed: boolean; first_bad_index: number | null; problem: string | null };
}
export interface DevopsAgent { status: string; level: number; level_name: string; actions: number }
export interface Devops { monitor_running: boolean; agents: Record<string, DevopsAgent>; recent_actions: { agent_id?: string; action?: string; ts?: number; reason?: string }[] }
export interface SecurityEvent { index: number; ts: number; verdict: string; agent_id: string; payload: { event?: string; ip?: string; path?: string; reason?: string; user_id?: string } }
export interface SecurityLogs {
  summary: { total_events: number; blocked: number; flagged: number; by_event: Record<string, number>; top_blocked_users: { user_id: string; count: number }[]; ledger_valid: boolean };
  events: SecurityEvent[];
}
export interface CyberStatus { stats: { requests: number; blocked: number; redacted: number; flagged: number } }
export interface Zenith { running: boolean; pool_size: number; max_pool: number; heat: { utilisation: number; heated: boolean; calm: boolean; queued: number }; pending_approvals: unknown[] }

export const System = {
  health: () => api<Health>('/health', { auth: false }),
  load: () => api<Load>('/v1/system/load'),
  treewinder: () => api<Treewinder>('/v1/treewinder/report'),
  devops: () => api<Devops>('/v1/devops/status'),
  security: (limit = 25) => api<SecurityLogs>(`/v1/security/logs?limit=${limit}`),
  cyber: () => api<CyberStatus>('/v1/cyber_verse/status'),
  zenith: () => api<Zenith>('/v1/zenith/status'),
};
