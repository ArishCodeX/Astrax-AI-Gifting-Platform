import { Link } from 'react-router-dom';
import './steps.css';

const STEPS = ['Brief', 'Proposals', 'Refine', 'Review', 'Approve'] as const;
export type Step = (typeof STEPS)[number];

/** Where this request is in the flow. Done steps before the current one; links only where they make sense. */
export function Steps({ current, requestId, done = false }: { current: Step; requestId: string; done?: boolean }) {
  const at = STEPS.indexOf(current);
  const href: Partial<Record<Step, string>> = { Refine: `/requests/${requestId}`, Review: `/requests/${requestId}/review` };
  return (
    <ol className="steps" aria-label="Progress">
      {STEPS.map((s, i) => {
        const state = done || i < at ? 'done' : i === at ? 'now' : 'todo';
        const link = state === 'done' && href[s];
        const body = (
          <>
            <span className="step-dot" aria-hidden="true">{state === 'done' ? '✓' : i + 1}</span>
            <span className="step-name">{s}</span>
            {state === 'done' && <span className="visually-hidden"> (done)</span>}
          </>
        );
        return (
          <li key={s} className={`step step-${state}`} aria-current={state === 'now' ? 'step' : undefined}>
            {link ? <Link to={link}>{body}</Link> : <span>{body}</span>}
          </li>
        );
      })}
    </ol>
  );
}
