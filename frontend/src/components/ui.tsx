import { forwardRef, useId, type ButtonHTMLAttributes, type InputHTMLAttributes, type ReactNode, type TextareaHTMLAttributes } from 'react';
import { Link } from 'react-router-dom';
import type { ApiError } from '../api/client';
import './ui.css';

type Variant = 'primary' | 'quiet' | 'ghost' | 'danger';

export function Button({ variant = 'primary', busy, children, className = '', ...rest }:
  ButtonHTMLAttributes<HTMLButtonElement> & { variant?: Variant; busy?: boolean }) {
  return (
    <button className={`btn btn-${variant} ${className}`} aria-busy={busy || undefined} disabled={busy || rest.disabled} {...rest}>
      {busy && <Spinner size={16} />}
      <span>{children}</span>
    </button>
  );
}

export function ButtonLink({ to, variant = 'primary', children }: { to: string; variant?: Variant; children: ReactNode }) {
  return <Link to={to} className={`btn btn-${variant}`}><span>{children}</span></Link>;
}

interface FieldProps { label: string; hint?: ReactNode; error?: string }

export const TextField = forwardRef<HTMLInputElement, FieldProps & InputHTMLAttributes<HTMLInputElement>>(
  function TextField({ label, hint, error, id, className = '', ...rest }, ref) {
    const auto = useId();
    const fid = id ?? auto;
    return (
      <div className={`field ${error ? 'has-error' : ''} ${className}`}>
        <label htmlFor={fid}>{label}</label>
        <input ref={ref} id={fid} aria-invalid={!!error} aria-describedby={`${fid}-msg`} {...rest} />
        <FieldMsg id={`${fid}-msg`} hint={hint} error={error} />
      </div>
    );
  });

export function TextArea({ label, hint, error, id, ...rest }: FieldProps & TextareaHTMLAttributes<HTMLTextAreaElement>) {
  const auto = useId();
  const fid = id ?? auto;
  return (
    <div className={`field ${error ? 'has-error' : ''}`}>
      <label htmlFor={fid}>{label}</label>
      <textarea id={fid} aria-invalid={!!error} aria-describedby={`${fid}-msg`} {...rest} />
      <FieldMsg id={`${fid}-msg`} hint={hint} error={error} />
    </div>
  );
}

function FieldMsg({ id, hint, error }: { id: string; hint?: ReactNode; error?: string }) {
  if (!hint && !error) return <span id={id} hidden />;
  return <p id={id} className={error ? 'field-error' : 'field-hint'}>{error ?? hint}</p>;
}

export function Chip({ children, tone = 'plain', pressed, onClick }:
  { children: ReactNode; tone?: 'plain' | 'eco' | 'warn'; pressed?: boolean; onClick?: () => void }) {
  if (onClick) {
    return (
      <button type="button" className={`chip chip-${tone} chip-toggle`} aria-pressed={!!pressed} onClick={onClick}>
        {pressed && <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8.5l3 3 7-7" /></svg>}
        {children}
      </button>
    );
  }
  return <span className={`chip chip-${tone}`}>{children}</span>;
}

export function Spinner({ size = 20, label }: { size?: number; label?: string }) {
  return (
    <span className="spinner" style={{ width: size, height: size }} role={label ? 'status' : undefined}>
      {label && <span className="visually-hidden">{label}</span>}
    </span>
  );
}

export function Stamp({ tone, children }: { tone: string; children: ReactNode }) {
  return <span className={`stamp stamp-${tone}`}>{children}</span>;
}

export function EmptyState({ art, title, children, action }: { art?: ReactNode; title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="empty">
      {art}
      <h2 className="h2">{title}</h2>
      {children && <p className="muted">{children}</p>}
      {action}
    </div>
  );
}

export function ErrorPanel({ error, onRetry, title = "This didn't load" }: { error: ApiError; onRetry?: () => void; title?: string }) {
  return (
    <div className="error-panel" role="alert">
      <div>
        <strong>{title}</strong>
        <p>{error.message}</p>
        {error.warnings.length > 0 && <ul>{error.warnings.map((w) => <li key={w}>{w}</li>)}</ul>}
      </div>
      {onRetry && <Button variant="quiet" onClick={onRetry}>Try again</Button>}
    </div>
  );
}

export function Notice({ tone = 'info', children }: { tone?: 'info' | 'warn' | 'eco'; children: ReactNode }) {
  return <div className={`notice notice-${tone}`}>{children}</div>;
}
