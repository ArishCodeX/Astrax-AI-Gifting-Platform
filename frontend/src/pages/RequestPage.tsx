import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom';
import { Requests } from '../api/endpoints';
import { ApiError } from '../api/client';
import type { GiftRequestDetail, Proposal, ProposalItem } from '../api/types';
import { useAuth } from '../auth/AuthContext';
import { Button, ButtonLink, ErrorPanel, Notice, Spinner, Stamp } from '../components/ui';
import { useToast } from '../components/toast';
import { useAsync } from '../lib/useAsync';
import { pollMs, usePoll } from '../lib/usePoll';
import { useCatalogue } from '../lib/catalogue';
import { STATUS, prefLabel, quantityPrompt, repackPrompt } from '../lib/domain';
import { count, inr } from '../lib/format';
import { receipts, useZone } from '../lib/requestPrefs';
import { Steps } from '../features/composer/Steps';
import { HamperBox } from '../features/composer/HamperBox';
import { PackingSlip } from '../features/composer/PackingSlip';
import { ItemDrawer } from '../features/composer/ItemDrawer';
import { Versions } from '../features/composer/Versions';
import { Concierge } from '../features/composer/Concierge';
import { NoteCard, useNote } from '../features/composer/NoteCard';
import { TeamPanel } from '../features/composer/TeamPanel';
import './request.css';

export function RequestPage() {
  const { id = '' } = useParams();
  const detail = useAsync(() => Requests.get(id), [id]);
  const waiting = !!detail.data && ['curating', 'with_team', 'team_replied'].includes(detail.data.status);
  usePoll(detail.refresh, pollMs(20000), waiting && !detail.error);
  if (detail.error) {
    return (
      <div className="page">
        <ErrorPanel error={detail.error} onRetry={detail.reload}
          title={detail.error.status === 404 ? "This request doesn't exist or isn't shared with your company" : "This request didn't load"} />
        <p style={{ marginTop: 16 }}><Link to="/">Back to your requests</Link></p>
      </div>
    );
  }
  if (!detail.data) return <div className="boot"><Spinner size={28} label="Loading the hamper" /></div>;
  return <Composer request={detail.data} setRequest={detail.setData} reload={detail.reload} />;
}

function Composer({ request: r, setRequest, reload }: { request: GiftRequestDetail; setRequest: (d: GiftRequestDetail) => void; reload: () => Promise<void> }) {
  const { user } = useAuth();
  const toast = useToast();
  const nav = useNavigate();
  const loc = useLocation() as ReturnType<typeof useLocation> & { state?: { fresh?: boolean } };
  const versions = useAsync(() => Requests.proposals(r.id).then((v) => [...v].reverse()), [r.id, r.current_proposal?.id]);
  const [zone, setZone] = useZone(r.id);
  const [note, setNote] = useNote(r.id, r.company, r.occasion);

  // Tell the buyer when something changed while they were looking (a team reply, a new version).
  const prevStatus = useRef(r.status);
  const ownChange = useRef(false);   // set while this page itself changes the request, which toasts on its own
  useEffect(() => {
    const was = prevStatus.current;
    prevStatus.current = r.status;
    if (was === r.status) return;
    if (ownChange.current) { ownChange.current = false; return; }
    if (r.status === 'team_replied') toast('Our gifting team replied.');
    else if (r.status === 'ready' && (was === 'with_team' || was === 'curating')) toast('Your hamper is ready to look over.');
    else if (r.status === 'approved' && was !== 'ready') toast('This hamper was approved.');
    else if (r.status === 'cancelled') toast('This request was cancelled.');
  }, [r.status, toast]);

  const current = r.current_proposal;
  const [viewingId, setViewingId] = useState<string | null>(current?.id ?? null);
  useEffect(() => { setViewingId(current?.id ?? null); }, [current?.id]);
  const list = useMemo(() => versions.data ?? (current ? [current] : []), [versions.data, current]);
  const viewing: Proposal | null = list.find((p) => p.id === viewingId) ?? current;
  const isCurrent = !!viewing && viewing.id === current?.id;

  // Items that should drop into the box: all of them on a fresh request, then only what a change brought in.
  const [dropping, setDropping] = useState<Set<string>>(() => new Set(loc.state?.fresh && current ? current.items.map((i) => i.product_id) : []));
  const prevItems = useRef<string[]>(current?.items.map((i) => i.product_id) ?? []);
  useEffect(() => {
    if (loc.state?.fresh) nav(loc.pathname, { replace: true, state: {} });   // don't replay on reload
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  useEffect(() => {
    const now = current?.items.map((i) => i.product_id) ?? [];
    const added = now.filter((x) => !prevItems.current.includes(x));
    if (added.length && prevItems.current.length) setDropping(new Set(added));
    prevItems.current = now;
  }, [current]);

  const [selected, setSelected] = useState<{ item: ProposalItem; el: HTMLElement } | null>(null);
  const [swapping, setSwapping] = useState<string | null>(null);
  const [swapError, setSwapError] = useState<ApiError | null>(null);
  const [sending, setSending] = useState(false);
  const [msgError, setMsgError] = useState<ApiError | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const catalogue = useCatalogue(!!selected);

  const editable = r.status === 'ready' && isCurrent;
  const isCreator = user?.username === r.created_by || user?.role === 'admin';

  const closeDrawer = useCallback(() => {
    selected?.el.focus();
    setSelected(null);
    setSwapError(null);
  }, [selected]);

  async function swap(add: string) {
    if (!selected || !current) return;
    setSwapping(add);
    setSwapError(null);
    try {
      const next = await Requests.swap(r.id, current.id, selected.item.product_id, add);
      setRequest({ ...r, current_proposal: next, updated_at: next.created_at });
      setSelected(null);
      const name = next.items.find((i) => i.product_id === add)?.name ?? add;
      toast(`Swapped in ${name}.`);
    } catch (e) {
      const err = e as ApiError;
      if (err.status === 409 && !err.warnings.length) { await reload(); err.message = 'The hamper changed since you opened it. It has been refreshed; try the swap again.'; }
      setSwapError(err);
    } finally {
      setSwapping(null);
    }
  }

  async function send(text: string) {
    setSending(true);
    setMsgError(null);
    try {
      ownChange.current = true;
      const d = await Requests.message(r.id, text);
      if (d.status === r.status) ownChange.current = false;   // no status change, so the effect won't consume it
      setRequest(d);
      if (d.status === 'with_team') toast('That change needs a person. Our gifting team has it now.');
      else if (d.current_proposal?.id !== current?.id) toast('New version packed.');
      return true;
    } catch (e) {
      ownChange.current = false;
      setMsgError(e as ApiError);
      return false;
    } finally {
      setSending(false);
    }
  }

  async function cancel() {
    setCancelling(true);
    try {
      ownChange.current = true;
      setRequest(await Requests.cancel(r.id));
      toast('Request cancelled.');
      setConfirmCancel(false);
    } catch (e) {
      ownChange.current = false;
      toast((e as ApiError).message, 'error');
    } finally {
      setCancelling(false);
    }
  }

  const versionOf = useMemo(() => (pid: string) => { const i = list.findIndex((p) => p.id === pid); return i < 0 ? null : i + 1; }, [list]);
  const status = STATUS[r.status];
  const receipt = r.status === 'approved' ? receipts.get(r.id) : null;

  return (
    <div className="page request">
      <Steps current={r.status === 'approved' ? 'Approve' : current ? 'Refine' : 'Proposals'} requestId={r.id} done={r.status === 'approved'} />

      <div className="request-grid">
        <section className="request-main">
          <header className="request-head">
            <div>
              <h1 className="h1">{r.occasion}, for {count(r.recipients_count)} people</h1>
              <p className="request-sub">
                About {inr(r.budget_per_gift)} a hamper{r.preferences.length ? `, ${r.preferences.map(prefLabel).join(', ').toLowerCase()}` : ''}.
                {editable && ' Click any item to see why it’s in the box or swap it.'}
              </p>
            </div>
            <div className="request-status">
              <Stamp tone={status.tone}>{status.label}</Stamp>
              {current && <Versions versions={list} viewing={viewing?.id ?? ''} onView={setViewingId} />}
            </div>
          </header>

          {r.notes && <p className="request-notes"><strong>Your notes:</strong> {r.notes}</p>}

          {r.status === 'approved' && (
            <Notice tone="eco">
              Approved. {receipt ? <>Recorded in the ledger as block #{receipt.block_index}. <Link to={`/requests/${r.id}/review`}>See the receipt</Link></> : 'The approval is recorded in the ledger.'}
            </Notice>
          )}
          {r.status === 'cancelled' && <Notice tone="warn">This request was cancelled. Start a new one to pack again.</Notice>}
          {!isCurrent && viewing && (
            <Notice tone="info">
              You're looking at version {versionOf(viewing.id)}. Only the current version can be changed or approved.{' '}
              <button className="link-btn" onClick={() => setViewingId(current!.id)}>Back to the current version</button>
            </Notice>
          )}

          {(r.status === 'with_team' || r.status === 'team_replied') && r.human_si_ticket_id && <TeamPanel ticketId={r.human_si_ticket_id} />}

          {r.status === 'curating' && !current && (
            <section className="fix-panel" aria-labelledby="unpacked-h">
              <h2 id="unpacked-h" className="h2">The hamper isn't packed yet</h2>
              <p>Astrax answered your brief but didn't pack a hamper. Ask it to pack one for {count(r.recipients_count)} people at {inr(r.budget_per_gift)} each.</p>
              {isCreator && <Button busy={sending} onClick={() => void send(repackPrompt(r))}>Pack the hamper</Button>}
            </section>
          )}
          {editable && current && current.quantity !== r.recipients_count && (
            <section className="fix-panel fix-warn" role="alert" aria-labelledby="qty-h">
              <h2 id="qty-h" className="h3">This hamper was priced for {count(current.quantity)} {current.quantity === 1 ? 'hamper' : 'hampers'}, not {count(r.recipients_count)}</h2>
              <p>The totals below follow the hamper as packed. Fix it before you approve, so the order covers everyone.</p>
              {isCreator && <Button variant="quiet" busy={sending} onClick={() => void send(quantityPrompt(r.recipients_count))}>Price it for {count(r.recipients_count)}</Button>}
            </section>
          )}

          {viewing && (
            <HamperBox items={viewing.items} budget={r.budget_per_gift} perGift={viewing.per_gift}
              selected={selected?.item.product_id} dropping={isCurrent ? dropping : new Set()}
              readOnly={!editable} onSelect={(item, el) => setSelected({ item, el })} />
          )}

          <div className="request-lower">
            <Concierge messages={r.messages} versionOf={versionOf} sending={sending} error={msgError} onSend={send}
              canAsk={r.status === 'ready' && isCreator}
              cantAskReason={r.status === 'ready' ? `Only ${r.created_by}, who started this request, can ask for changes.`
                : r.status === 'approved' ? 'This hamper is approved, so it can no longer change.'
                : r.status === 'cancelled' ? 'This request is cancelled.' : 'Our team is handling this request.'} />
            <NoteCard note={note} onChange={setNote} editable={r.status !== 'cancelled'} />
          </div>
        </section>

        {viewing && (
          <aside className="request-side">
            <PackingSlip proposal={viewing} budget={r.budget_per_gift} zone={zone} onZone={setZone}>
              {editable && <ButtonLink to={`/requests/${r.id}/review`}>Review and approve</ButtonLink>}
              {r.status === 'approved' && <ButtonLink to={`/requests/${r.id}/review`} variant="quiet">See order summary</ButtonLink>}
              {isCurrent && <Link className="slip-link" to={`/requests/${r.id}/impact`}>Impact report</Link>}
            </PackingSlip>
            {(r.status === 'ready' || r.status === 'with_team') && (
              <div className="cancel-zone">
                {confirmCancel ? (
                  <div className="cancel-confirm" role="alertdialog" aria-labelledby="cancel-q">
                    <p id="cancel-q">Cancel this request? It can't be reopened.</p>
                    <div><Button variant="danger" busy={cancelling} onClick={cancel}>Cancel request</Button>
                      <Button variant="ghost" onClick={() => setConfirmCancel(false)}>Keep it</Button></div>
                  </div>
                ) : <button className="link-btn muted-link" onClick={() => setConfirmCancel(true)}>Cancel this request</button>}
              </div>
            )}
          </aside>
        )}
      </div>

      {editable && current && (
        <div className="mobile-bar" aria-hidden="false">
          <span><strong>{inr(current.per_gift)}</strong> a hamper, {current.per_gift <= r.budget_per_gift ? `${inr(r.budget_per_gift - current.per_gift)} under budget` : 'over budget'}</span>
          <ButtonLink to={`/requests/${r.id}/review`}>Review</ButtonLink>
        </div>
      )}

      {selected && viewing && (
        <ItemDrawer item={selected.item} request={r} proposal={viewing} products={catalogue.data} productsError={catalogue.error}
          canEdit={editable} swapping={swapping} swapError={swapError} onSwap={swap} onClose={closeDrawer} />
      )}
    </div>
  );
}
