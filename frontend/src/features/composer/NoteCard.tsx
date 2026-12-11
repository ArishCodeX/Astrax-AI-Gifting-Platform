import { useEffect, useState } from 'react';
import './notecard.css';

const key = (id: string) => `astrax.note.${id}`;
export interface Note { from: string; message: string; greeting: string }

export function useNote(requestId: string, company: string, occasion: string): [Note, (n: Note) => void] {
  const [note, setNote] = useState<Note>(() => {
    try {
      const s = localStorage.getItem(key(requestId));
      if (s) return JSON.parse(s) as Note;
    } catch { /* ignore */ }
    return { from: company, message: 'Thank you for a year of showing up for each other. Here’s to a bright one ahead.', greeting: greetingFor(occasion) };
  });
  useEffect(() => { localStorage.setItem(key(requestId), JSON.stringify(note)); }, [requestId, note]);
  return [note, setNote];
}

function greetingFor(occasion: string) {
  const o = occasion.toLowerCase();
  if (o.includes('diwali') || o.includes('deepavali')) return 'शुभ दीपावली';
  if (o.includes('holi')) return 'होली की शुभकामनाएँ';
  if (o.includes('eid')) return 'ईद मुबारक';
  if (o.includes('pongal')) return 'இனிய பொங்கல் வாழ்த்துகள்';
  if (o.includes('onam')) return 'ഓണാശംസകൾ';
  if (o.includes('new year')) return 'Happy New Year';
  return '';
}

/** The card that goes in the box. Saved on this device only: the API has nowhere to store it yet. */
export function NoteCard({ note, onChange, editable = true }: { note: Note; onChange?: (n: Note) => void; editable?: boolean }) {
  const [editing, setEditing] = useState(false);
  return (
    <section className="note-wrap" aria-labelledby="note-h">
      <div className="note-head">
        <h2 id="note-h" className="h3">Note card</h2>
        {editable && onChange && <button className="link-btn" onClick={() => setEditing((e) => !e)}>{editing ? 'Done' : 'Edit'}</button>}
      </div>
      {editing && onChange ? (
        <div className="note-edit">
          <label>From<input value={note.from} maxLength={60} onChange={(e) => onChange({ ...note, from: e.target.value })} /></label>
          <label>Message<textarea value={note.message} maxLength={240} rows={3} onChange={(e) => onChange({ ...note, message: e.target.value })} /></label>
          <label>Greeting, any script<input value={note.greeting} maxLength={40} onChange={(e) => onChange({ ...note, greeting: e.target.value })} /></label>
        </div>
      ) : (
        <div className="note-card">
          <div className="note-from">{note.from}</div>
          <p className="note-msg">{note.message}</p>
          {note.greeting && <p className="note-greet">{note.greeting}</p>}
        </div>
      )}
      <p className="small muted">Saved on this device only, not yet sent with the order.</p>
    </section>
  );
}
