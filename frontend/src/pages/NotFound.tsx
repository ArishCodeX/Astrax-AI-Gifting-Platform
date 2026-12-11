import { ButtonLink, EmptyState } from '../components/ui';
import { EmptyBox } from '../components/CategoryIcon';

export function NotFound() {
  return (
    <div className="page">
      <EmptyState art={<EmptyBox size={120} />} title="Nothing packed here"
        action={<ButtonLink to="/">Go to your requests</ButtonLink>}>
        This page doesn't exist, or the link is out of date.
      </EmptyState>
    </div>
  );
}
