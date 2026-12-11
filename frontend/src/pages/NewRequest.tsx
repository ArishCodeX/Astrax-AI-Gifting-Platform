import { useEffect, useRef, useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { Requests } from '../api/endpoints';
import { ApiError } from '../api/client';
import type { Preference } from '../api/types';
import { EmptyBox } from '../components/CategoryIcon';
import { Button, Chip, ErrorPanel, TextArea } from '../components/ui';
import { useToast } from '../components/toast';
import { PREFERENCES } from '../lib/domain';
import { count, inr } from '../lib/format';
import './new-request.css';

const OCCASIONS = ['Diwali', 'New Year', 'Pongal', 'Holi', 'Eid', 'Onam', 'Work anniversary', 'Welcome kit'];

export function NewRequestPage() {
  const nav = useNavigate();
  const toast = useToast();
  const [occasion, setOccasion] = useState('');
  const [people, setPeople] = useState('');
  const [budget, setBudget] = useState('');
  const [prefs, setPrefs] = useState<Preference[]>(['eco_friendly']);
  const [notes, setNotes] = useState('');
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [apiError, setApiError] = useState<ApiError | null>(null);
  const [busy, setBusy] = useState(false);

  const n = Number(people), b = Number(budget);
  const valid = { people: Number.isInteger(n) && n >= 1 && n <= 100000, budget: b > 0 && b <= 10_000_000 };

  function toggle(p: Preference) { setPrefs((x) => (x.includes(p) ? x.filter((y) => y !== p) : [...x, p])); }

  async function submit(e: FormEvent) {
    e.preventDefault();
    const errs: Record<string, string> = {};
    if (!occasion.trim()) errs.occasion = 'Name the occasion, for example Diwali.';
    else if (occasion.trim().length > 80) errs.occasion = 'Keep the occasion under 80 characters.';
    if (!valid.people) errs.recipients_count = 'Enter how many people, from 1 to 1,00,000.';
    if (!valid.budget) errs.budget_per_gift = 'Enter a budget per hamper in rupees.';
    if (notes.length > 2000) errs.notes = 'Keep notes under 2,000 characters.';
    setErrors(errs);
    setApiError(null);
    if (Object.keys(errs).length) return;

    setBusy(true);
    try {
      const r = await Requests.create({ occasion: occasion.trim(), recipients_count: n, budget_per_gift: b, preferences: prefs, notes: notes.trim() });
      if (r.status === 'with_team') toast('This one needs a person. Our gifting team is packing it.');
      nav(`/requests/${r.id}`, { state: { fresh: true } });
    } catch (err) {
      const e2 = err as ApiError;
      if (Object.keys(e2.fieldErrors).length) setErrors(e2.fieldErrors);
      else setApiError(e2);
      setBusy(false);
    }
  }

  if (busy) return <Composing people={n} budget={b} occasion={occasion} />;

  return (
    <div className="page brief">
      <form className="brief-form" onSubmit={submit} noValidate>
        <h1 className="h1">Start a hamper</h1>
        <p className="muted brief-intro">Describe it in one line. The hamper comes back packed, and you can change anything before you approve.</p>

        <p className="sentence">
          <label className="visually-hidden" htmlFor="occasion">Occasion</label>
          <input id="occasion" className="blank blank-wide" placeholder="Diwali" value={occasion} maxLength={80}
            onChange={(e) => setOccasion(e.target.value)} aria-invalid={!!errors.occasion} aria-describedby="occasion-err" autoFocus />
          <span> for </span>
          <label className="visually-hidden" htmlFor="people">Number of people</label>
          <input id="people" className="blank blank-num" inputMode="numeric" placeholder="120" value={people}
            onChange={(e) => setPeople(e.target.value.replace(/[^\d]/g, ''))} aria-invalid={!!errors.recipients_count} aria-describedby="people-err" />
          <span> people, about </span>
          <span className="blank-money">
            <span aria-hidden="true">₹</span>
            <label className="visually-hidden" htmlFor="budget">Budget per hamper in rupees</label>
            <input id="budget" className="blank blank-num" inputMode="numeric" placeholder="1,200" value={budget}
              onChange={(e) => setBudget(e.target.value.replace(/[^\d.]/g, ''))} aria-invalid={!!errors.budget_per_gift} aria-describedby="budget-err" />
          </span>
          <span> a hamper.</span>
        </p>
        <div className="sentence-errors" aria-live="polite">
          {errors.occasion && <p id="occasion-err" className="field-error">{errors.occasion}</p>}
          {errors.recipients_count && <p id="people-err" className="field-error">{errors.recipients_count}</p>}
          {errors.budget_per_gift && <p id="budget-err" className="field-error">{errors.budget_per_gift}</p>}
        </div>

        <div className="occasions" aria-label="Common occasions">
          {OCCASIONS.map((o) => (
            <button type="button" key={o} className="occasion-pick" aria-pressed={occasion === o} onClick={() => setOccasion(o)}>{o}</button>
          ))}
        </div>

        <fieldset className="prefs">
          <legend>Every item should be</legend>
          <div className="prefs-row">
            {PREFERENCES.map((p) => <Chip key={p.value} pressed={prefs.includes(p.value)} onClick={() => toggle(p.value)}>{p.label}</Chip>)}
          </div>
        </fieldset>

        <TextArea label="Anything else" placeholder="No food items. Several of the team are vegan." value={notes}
          onChange={(e) => setNotes(e.target.value)} error={errors.notes} maxLength={2000}
          hint="Dietary needs, things to avoid, delivery timing." />

        {apiError && <CreateError error={apiError} />}

        <div className="brief-actions">
          <Button type="submit">Pack my hamper</Button>
        </div>
      </form>

      <aside className="brief-preview" aria-label="Summary">
        <EmptyBox size={220} />
        <div className="brief-slip">
          <p className="muted small">Before shipping and GST</p>
          <p className="brief-total">{valid.people && valid.budget ? inr(n * b) : '₹ —'}</p>
          <p>{valid.people ? `${count(n)} hampers` : 'How many people?'}{valid.budget ? ` at up to ${inr(b)} each` : ''}</p>
          {prefs.length > 0 && <p className="brief-rules">{PREFERENCES.filter((p) => prefs.includes(p.value)).map((p) => p.label).join(', ')}</p>}
        </div>
      </aside>
    </div>
  );
}

function CreateError({ error }: { error: ApiError }) {
  const [left, setLeft] = useState(error.retryAfter ?? 0);
  useEffect(() => {
    if (!left) return;
    const t = window.setTimeout(() => setLeft((s) => s - 1), 1000);
    return () => window.clearTimeout(t);
  }, [left]);
  const titles: Record<number, string> = {
    403: 'Our security checks stopped this brief',
    429: "You've sent a lot of requests in a short time",
    503: 'The packing service is busy right now',
  };
  const extra = error.status === 403 ? ' Rephrase the notes (leave out links, code or personal details) and try again.' : '';
  return (
    <ErrorPanel error={{ ...error, message: error.message + extra + (left > 0 ? ` You can try again in ${left}s.` : '') } as ApiError}
      title={titles[error.status] ?? "The hamper wasn't packed"} />
  );
}

/** Shown while POST /v1/requests runs. The API reports no progress, so this shows elapsed time, not fake steps. */
function Composing({ people, budget, occasion }: { people: number; budget: number; occasion: string }) {
  const [s, setS] = useState(0);
  const start = useRef(Date.now());
  useEffect(() => {
    const t = window.setInterval(() => setS(Math.floor((Date.now() - start.current) / 1000)), 1000);
    return () => window.clearInterval(t);
  }, []);
  return (
    <div className="page composing" role="status" aria-live="polite">
      <div className="composing-box"><EmptyBox size={260} /><span className="composing-sweep" aria-hidden="true" /></div>
      <h1 className="h2">Packing {occasion} hampers for {count(people)}</h1>
      <p className="muted">Choosing items that fit {inr(budget)} and checking each one against your rules and the catalogue.</p>
      <div className="composing-bar" aria-hidden="true"><i /></div>
      <p className="small muted">{s < 3 ? 'Usually under a minute.' : `${s}s so far. Usually under a minute.`}</p>
    </div>
  );
}
