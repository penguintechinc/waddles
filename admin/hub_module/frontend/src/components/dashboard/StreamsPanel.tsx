import type { UseQueryResult } from '@tanstack/react-query';
import LiveStreamGrid from '../streams/LiveStreamGrid';
import { PanelState } from '../ui';
import type { LiveStream } from '../../services/communityOverviewApi';

export interface StreamsPanelProps {
  communityId: string;
  query: Pick<UseQueryResult<LiveStream[]>, 'data' | 'isPending' | 'isError' | 'error' | 'refetch'>;
  /** Offer the connection-settings CTA (only for users allowed to manage connections). */
  canManage: boolean;
}

/**
 * Live streams spotlight for the dashboard. Collapses completely when nobody is live
 * (instead of rendering an oversized empty banner above the feed), while still surfacing
 * plan-gated (402), unavailable (503), and error states clearly with retry.
 */
export function StreamsPanel({ communityId, query, canManage }: StreamsPanelProps) {
  if (query.isPending) return null;
  if (!query.isError && (!query.data || query.data.length === 0)) {
    return null;
  }
  return (
    <section className="mb-6" aria-label="Live streams" data-testid="streams-panel">
      <PanelState
        query={query}
        feature="Live streams"
        isEmpty={(streams) => streams.length === 0}
        emptyTitle="Nobody is live right now"
        emptyDescription="Live streams appear here once someone starts broadcasting."
        {...(canManage ? { emptyAction: { to: `/admin/${communityId}/connections`, label: 'Connect Twitch or Discord' } } : {})}
        className="py-6"
      >
        {(streams) => (
          <LiveStreamGrid streams={streams} onRefresh={() => void query.refetch()} loading={false} error={null} />
        )}
      </PanelState>
    </section>
  );
}
