import { Fragment, type ReactNode } from 'react';

/** Renders the AI's plain-text answers: **bold**, bullet lines (• or -), and simple | tables |. No HTML is ever injected. */
export function RichText({ text }: { text: string }) {
  const lines = text.split('\n');
  const out: ReactNode[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^\s*\|/.test(line)) {
      const rows: string[][] = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) {
        const cells = lines[i].trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
        if (!cells.every((c) => /^-+$/.test(c))) rows.push(cells);
        i++;
      }
      out.push(
        <table key={`t${i}`} className="rt-table"><tbody>
          {rows.map((r, ri) => <tr key={ri}>{r.map((c, ci) => ri === 0 ? <th key={ci}>{inline(c)}</th> : <td key={ci}>{inline(c)}</td>)}</tr>)}
        </tbody></table>,
      );
      continue;
    }
    if (/^\s*[•\-*]\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*[•\-*]\s+/.test(lines[i])) { items.push(lines[i].replace(/^\s*[•\-*]\s+/, '')); i++; }
      out.push(<ul key={`u${i}`}>{items.map((t, k) => <li key={k}>{inline(t)}</li>)}</ul>);
      continue;
    }
    if (line.trim()) out.push(<p key={`p${i}`}>{inline(line)}</p>);
    i++;
  }
  return <div className="rt">{out}</div>;
}

function inline(s: string): ReactNode {
  const parts = s.split(/(\*\*[^*]+\*\*)/g);
  return parts.map((p, k) => (p.startsWith('**') && p.endsWith('**') ? <strong key={k}>{p.slice(2, -2)}</strong> : <Fragment key={k}>{p}</Fragment>));
}
