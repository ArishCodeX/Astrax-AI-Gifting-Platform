import type { Proposal } from '../../api/types';
import { dateTime } from '../../lib/format';
import './versions.css';

const SOURCE: Record<string, string> = { ai: 'packed by Astrax', client: 'your swap', team: 'packed by our team' };

/** Version history, oldest first. `viewing` is the one shown; the last one is current. */
export function Versions({ versions, viewing, onView }: { versions: Proposal[]; viewing: string; onView: (id: string) => void }) {
  if (versions.length === 0) return null;
  const idx = versions.findIndex((v) => v.id === viewing);
  const v = versions[idx];
  return (
    <div className="versions">
      <div className="version-dots" role="group" aria-label="Versions">
        {versions.map((p, i) => (
          <button key={p.id} className="vdot" aria-pressed={p.id === viewing} onClick={() => onView(p.id)}
            title={`Version ${i + 1}, ${SOURCE[p.source] ?? p.source}`}
            aria-label={`Version ${i + 1}${i === versions.length - 1 ? ' (current)' : ''}, ${SOURCE[p.source] ?? p.source}`} />
        ))}
      </div>
      <span className="version-label">
        Version {idx + 1}{idx === versions.length - 1 ? '' : ` of ${versions.length}`}
        {v && <span className="muted">, {SOURCE[v.source] ?? v.source}, {dateTime(v.created_at)}</span>}
      </span>
    </div>
  );
}
