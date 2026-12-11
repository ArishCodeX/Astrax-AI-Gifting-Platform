import { useState } from 'react';
import { Requests } from '../api/endpoints';
import type { RequestList, RequestStatus } from '../api/types';
import { useAuth } from '../auth/AuthContext';
import { EmptyBox } from '../components/CategoryIcon';
import { RequestCard } from '../components/RequestCard';
import { Button, ButtonLink, EmptyState, ErrorPanel, Spinner } from '../components/ui';
import { STATUS } from '../lib/domain';
import { useAsync } from '../lib/useAsync';
import './dashboard.css';

const FILTERS: { value: RequestStatus | 'all'; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'ready', label: STATUS.ready.label },
  { value: 'with_team', label: STATUS.with_team.label },
  { value: 'approved', label: STATUS.approved.label },
  { value: 'cancelled', label: STATUS.cancelled.label },
];
const PAGE = 12;

export function DashboardPage() {
  const { user } = useAuth();
  const [filter, setFilter] = useState<RequestStatus | 'all'>('all');
  const [extra, setExtra] = useState<RequestList['items']>([]);
  const [loadingMore, setLoadingMore] = useState(false);

  const list = useAsync(() => {
    setExtra([]);
    return Requests.list({ status: filter === 'all' ? undefined : filter, limit: PAGE });
  }, [filter]);

  // Per-status counts: the API returns `total` for a filtered list, so one tiny call per status.
  const counts = useAsync(async () => {
    const st: RequestStatus[] = ['ready', 'with_team', 'approved'];
    const res = await Promise.all(st.map((s) => Requests.list({ status: s, limit: 1 })));
    return Object.fromEntries(st.map((s, i) => [s, res[i].total])) as Record<string, number>;
  }, []);

  const items = [...(list.data?.items ?? []), ...extra];
  const total = list.data?.total ?? 0;

  async function more() {
    setLoadingMore(true);
    try {
      const next = await Requests.list({ status: filter === 'all' ? undefined : filter, limit: PAGE, offset: items.length });
      setExtra((e) => [...e, ...next.items]);
    } finally {
      setLoadingMore(false);
    }
  }

  const neverStarted = !list.loading && !list.error && filter === 'all' && total === 0;

  return (
    <div className="page dash">
      <header className="dash-head">
        <div>
          <h1 className="h1">{neverStarted ? 'Your first hamper' : 'Your requests'}</h1>
          {user?.role === 'admin' && <p className="muted">As an admin you see every company's requests.</p>}
        </div>
        {!neverStarted && <ButtonLink to="/new">Start a hamper</ButtonLink>}
      </header>

      {counts.data && !neverStarted && (
        <dl className="tally" aria-label="Overview">
          <div><dt>Ready for you to review</dt><dd>{counts.data.ready}</dd></div>
          <div><dt>With our gifting team</dt><dd>{counts.data.with_team}</dd></div>
          <div><dt>Approved</dt><dd>{counts.data.approved}</dd></div>
        </dl>
      )}

      {neverStarted ? (
        <EmptyState art={<EmptyBox />} title="Nothing packed yet"
          action={<ButtonLink to="/new">Start a hamper</ButtonLink>}>
          Tell us the occasion, how many people and a budget. You'll get a packed hamper back in under a minute,
          and you can swap anything before you approve.
        </EmptyState>
      ) : (
        <>
          <div className="filters" role="tablist" aria-label="Filter by status">
            {FILTERS.map((f) => (
              <button key={f.value} role="tab" aria-selected={filter === f.value} onClick={() => setFilter(f.value)}>{f.label}</button>
            ))}
          </div>

          {list.error ? <ErrorPanel error={list.error} onRetry={list.reload} title="Your requests didn't load" />
            : list.loading && !list.data ? <div className="dash-loading"><Spinner label="Loading requests" /></div>
            : items.length === 0 ? (
              <p className="dash-none">No requests with this status.</p>
            ) : (
              <>
                <div className="label-grid" aria-busy={list.loading}>
                  {items.map((r) => <RequestCard key={r.id} r={r} />)}
                </div>
                {items.length < total && (
                  <div className="dash-more"><Button variant="quiet" busy={loadingMore} onClick={more}>Show more ({total - items.length} left)</Button></div>
                )}
              </>
            )}
        </>
      )}
    </div>
  );
}
