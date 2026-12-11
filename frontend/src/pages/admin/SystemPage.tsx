import type { ReactNode } from 'react';
import { System, type AgentReport } from '../../api/system';
import type { ApiError } from '../../api/client';
import { ErrorPanel, Spinner, Stamp } from '../../components/ui';
import { useAsync, type AsyncState } from '../../lib/useAsync';
import { pollMs, usePoll } from '../../lib/usePoll';
import { count, dateTime } from '../../lib/format';
import { waited } from './QueuePage';

const pct = (x: number) => `${Math.round(x * 100)}%`;
const agentName = (id: string) => id.replace(/_agent$/, '').replace(/_/g, ' ').replace(/^\w/, (c) => c.toUpperCase());

/** How the service is doing, for whoever is on call. Read-only: each panel loads on its own and refreshes every 30 seconds. */
export function SystemPage() {
  const health = useAsync(System.health, []);
  const load = useAsync(System.load, []);
  const tw = useAsync(System.treewinder, []);
  const devops = useAsync(System.devops, []);
  const sec = useAsync(() => System.security(25), []);
  const cyber = useAsync(System.cyber, []);
  const zenith = useAsync(System.zenith, []);
  usePoll(() => Promise.all([health, load, tw, devops, sec, cyber, zenith].map((s) => s.refresh())), pollMs(30000));

  const h = health.data, l = load.data;
  const healthy = h?.status === 'ok' && (!l || l.status === 'healthy');

  return (
    <div className="stack sys">
      <section className="sys-banner" data-ok={health.error ? 'false' : healthy ? 'true' : 'warn'} aria-live="polite">
        {health.error ? <><strong>The API isn't answering.</strong> <span>{health.error.message}</span></>
          : !h ? <Spinner label="Checking the API" />
          : <>
              <strong>{healthy ? 'Everything is running' : `The API reports ${l?.status ?? h.status}`}</strong>
              <span>Version {h.version}, {h.agents} agents, model {h.llm.provider} ({h.llm.model}){l ? `, up ${waited(0, l.traffic.uptime_s)}` : ''}.</span>
            </>}
      </section>

      <Panel title="Traffic" state={load}>
        {(d) => (
          <dl className="tally sys-tally">
            <div><dt>Requests in the last minute</dt><dd>{count(d.traffic.requests_last_minute)}</dd></div>
            <div><dt>Working on now</dt><dd>{d.active_requests}<small> {d.queued_requests} queued</small></dd></div>
            <div><dt>Response time, p95</dt><dd>{Math.round(d.traffic.latency_ms.p95)} ms<small> p50 {Math.round(d.traffic.latency_ms.p50)}</small></dd></div>
            <div><dt>Errors since start</dt><dd>{count(d.traffic.status_codes['5xx'] ?? 0)}<small> of {count(d.traffic.total_requests)}</small></dd></div>
            <div><dt>Model calls</dt><dd>{d.llm.in_flight} of {d.llm.max_concurrency}<small> {d.llm.waiting} waiting</small></dd></div>
            <div><dt>Answered from cache</dt><dd>{pct(d.cache_hit_rate.response_cache)}</dd></div>
          </dl>
        )}
      </Panel>

      <div className="sys-two">
        <Panel title="AI packing quality" state={tw} note="From the agents' own self-checks since the server started.">
          {(d) => (
            <>
              <p className="sys-lede">{pct(d.global_crag.pass_rate)} of {count(d.global_crag.runs)} answers passed their checks.</p>
              <table className="sys-table">
                <thead><tr><th scope="col">Agent</th><th scope="col">Runs</th><th scope="col">Passed</th><th scope="col">First try</th><th scope="col">State</th></tr></thead>
                <tbody>{Object.values(d.agents).map((a) => <AgentRow key={a.agent_id} a={a} fix={devops.data?.agents[a.agent_id]?.level_name} />)}</tbody>
              </table>
              {devops.data && !devops.data.monitor_running && <p className="small muted">The self-fixing monitor is off on this server, so failing agents won't be corrected automatically.</p>}
            </>
          )}
        </Panel>

        <Panel title="Capacity" state={zenith}>
          {(d) => (
            <dl className="tk-dl">
              <dt>Load</dt><dd>{pct(d.heat.utilisation)} of capacity, {d.heat.heated ? 'running hot' : d.heat.calm ? 'calm' : 'busy'}</dd>
              <dt>Workers</dt><dd>{d.pool_size} of up to {d.max_pool}</dd>
              <dt>Queued</dt><dd>{d.heat.queued}</dd>
              <dt>Scaling waiting for sign-off</dt><dd>{d.pending_approvals.length || 'none'}</dd>
              <dt>Auto-scaler</dt><dd>{d.running ? 'on' : 'off'}</dd>
            </dl>
          )}
        </Panel>
      </div>

      <Panel title="Security" state={sec}
        aside={cyber.data && <span className="small muted">Gateway: {count(cyber.data.stats.requests)} checked, {count(cyber.data.stats.blocked)} blocked, {count(cyber.data.stats.redacted)} redacted.</span>}>
        {(d) => (
          <>
            <p className="sys-lede">
              {count(d.summary.blocked)} blocked and {count(d.summary.flagged)} flagged out of {count(d.summary.total_events)} security events.
              {' '}{d.summary.ledger_valid ? 'The record of them is intact.' : 'The record of them fails verification: check the ledger.'}
            </p>
            {Object.keys(d.summary.by_event).length > 0 && (
              <ul className="sys-chips" aria-label="Events by type">
                {Object.entries(d.summary.by_event).sort((a, b) => b[1] - a[1]).map(([k, v]) => <li key={k}>{k.replace(/_/g, ' ')} <strong>{count(v)}</strong></li>)}
              </ul>
            )}
            {d.events.length === 0 ? <p className="muted">No security events yet.</p> : (
              <div className="sys-scroll" role="region" aria-label="Recent security events" tabIndex={0}>
                <table className="sys-table">
                  <thead><tr><th scope="col">When</th><th scope="col">What</th><th scope="col">Where</th><th scope="col">Who</th><th scope="col">Outcome</th></tr></thead>
                  <tbody>
                    {d.events.map((e) => (
                      <tr key={e.index}>
                        <td>{dateTime(new Date(e.ts * 1000).toISOString())}</td>
                        <td title={e.payload.reason}>{(e.payload.event ?? e.agent_id).replace(/_/g, ' ')}</td>
                        <td><code>{e.payload.path ?? '-'}</code></td>
                        <td>{e.payload.user_id && e.payload.user_id !== '-' ? e.payload.user_id : (e.payload.ip ?? 'unknown')}</td>
                        <td><Stamp tone={e.verdict === 'BLOCKED' ? 'marigold' : 'muted'}>{e.verdict === 'BLOCKED' ? 'Blocked' : e.verdict.toLowerCase()}</Stamp></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </>
        )}
      </Panel>
    </div>
  );
}

function AgentRow({ a, fix }: { a: AgentReport; fix?: string }) {
  const weak = a.pass_rate < 0.8;
  return (
    <tr>
      <th scope="row">{agentName(a.agent_id)}
        {weak && a.top_failure_reasons[0] && <small>Most often fails on: {a.top_failure_reasons[0].reason}</small>}</th>
      <td>{count(a.runs)}</td>
      <td>{pct(a.pass_rate)}</td>
      <td>{pct(a.first_try_pass_rate)}</td>
      <td><Stamp tone={a.status === 'healthy' ? 'leaf' : 'marigold'}>{a.status}{fix && fix !== 'none' ? `, ${fix}` : ''}</Stamp></td>
    </tr>
  );
}

function Panel<T>({ title, state, children, note, aside }: { title: string; state: AsyncState<T>; children: (d: T) => ReactNode; note?: string; aside?: ReactNode }) {
  return (
    <section className="tk-card sys-panel" aria-label={title}>
      <div className="sys-panel-head"><h2 className="h3">{title}</h2>{aside}</div>
      {state.error ? <ErrorPanel error={state.error as ApiError} onRetry={state.reload} title={`${title} didn't load`} />
        : state.data === undefined ? <Spinner label={`Loading ${title.toLowerCase()}`} />
        : children(state.data)}
      {note && <p className="small muted">{note}</p>}
    </section>
  );
}
