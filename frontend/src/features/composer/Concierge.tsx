import { useEffect, useRef, useState, type FormEvent } from 'react';
import type { ApiError } from '../../api/client';
import type { RequestMessage } from '../../api/types';
import { Button, ErrorPanel } from '../../components/ui';
import { dateTime } from '../../lib/format';
import { RichText } from './RichText';
import './concierge.css';

const WHO: Record<string, string> = { client: 'You', ai: 'Astrax', team: 'Gifting team', system: 'Update' };

interface Props {
  messages: RequestMessage[];
  canAsk: boolean;
  cantAskReason?: string;
  sending: boolean;
  error: ApiError | null;
  onSend: (text: string) => Promise<boolean>;
  versionOf: (proposalId: string) => number | null;
}

/** The conversation with the AI concierge, and "ask for changes" in plain words. */
export function Concierge({ messages, canAsk, cantAskReason, sending, error, onSend, versionOf }: Props) {
  const [text, setText] = useState('');
  const [open, setOpen] = useState(false);
  const listRef = useRef<HTMLOListElement>(null);
  const shown = open ? messages : messages.slice(-3);

  useEffect(() => { listRef.current?.lastElementChild?.scrollIntoView({ block: 'nearest' }); }, [messages.length]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    const t = text.trim();
    if (!t) return;
    if (await onSend(t)) setText('');
  }

  return (
    <section className="concierge" aria-labelledby="ask-h">
      <h2 id="ask-h" className="h3">Ask for changes</h2>
      {messages.length > 3 && (
        <button className="link-btn" onClick={() => setOpen((o) => !o)}>{open ? 'Show recent only' : `Show all ${messages.length} messages`}</button>
      )}
      <ol className="thread" ref={listRef}>
        {shown.map((m) => {
          const v = m.proposal_id ? versionOf(m.proposal_id) : null;
          return (
            <li key={m.id} className={`msg msg-${m.role}`}>
              <div className="msg-head">
                <strong>{WHO[m.role] ?? m.author}</strong>
                <span className="muted small">{dateTime(m.created_at)}{v ? `, version ${v}` : ''}</span>
              </div>
              <RichText text={m.content} />
            </li>
          );
        })}
        {sending && <li className="msg msg-ai msg-pending"><div className="msg-head"><strong>Astrax</strong></div><p>Repacking<span className="dots" aria-hidden="true" /></p></li>}
      </ol>
      {error && <ErrorPanel error={error} title="That message wasn't handled" />}
      {canAsk ? (
        <form className="ask" onSubmit={submit}>
          <label className="visually-hidden" htmlFor="ask">Ask for changes</label>
          <input id="ask" value={text} onChange={(e) => setText(e.target.value)} maxLength={4000} disabled={sending}
            placeholder="Swap the snacks for something for the desk" />
          <Button type="submit" busy={sending} disabled={!text.trim()}>Send</Button>
        </form>
      ) : <p className="muted small">{cantAskReason}</p>}
      {canAsk && <p className="small muted">Plain words work. Each change makes a new version; earlier ones stay in the history.</p>}
    </section>
  );
}
