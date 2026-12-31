import { Link } from 'react-router-dom';
import { MapPinIcon, MegaphoneIcon } from '@heroicons/react/24/outline';
import { useAnnouncements } from '../../hooks/useCommunityPanels';
import type { Announcement } from '../../services/communityOverviewApi';
import { Badge, Card, CardHeader, PanelState, type BadgeTone } from '../ui';

const TYPE_TONE: Record<string, BadgeTone> = { important: 'red', event: 'gold', update: 'sky' };

function relativeTime(iso: string): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return '';
  const diffSec = Math.max(0, Math.floor((Date.now() - then) / 1000));
  if (diffSec < 60) return 'just now';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
  if (diffSec < 604800) return `${Math.floor(diffSec / 86400)}d ago`;
  return new Date(then).toLocaleDateString();
}

function AnnouncementItem({ announcement }: { announcement: Announcement }) {
  const stamp = announcement.publishedAt ?? announcement.createdAt;
  return (
    <li className="p-4" data-testid="announcement">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            {announcement.isPinned ? (
              <MapPinIcon className="h-4 w-4 shrink-0 text-fg-accent" aria-label="Pinned" />
            ) : null}
            <h3 className="font-medium text-fg">{announcement.title}</h3>
          </div>
          <p className="mt-1 line-clamp-2 text-sm text-fg-secondary">{announcement.content}</p>
          <p className="mt-2 text-xs text-fg-muted">
            {announcement.createdByName ?? 'Admin'}
            {stamp ? (
              <span title={new Date(stamp).toLocaleString()}>
                {` · ${relativeTime(stamp)}`}
              </span>
            ) : null}
          </p>
        </div>
        <Badge tone={TYPE_TONE[announcement.type] ?? 'gray'}>
          {announcement.type.charAt(0).toUpperCase() + announcement.type.slice(1)}
        </Badge>
      </div>
    </li>
  );
}

/**
 * Published announcements strip visible to all active community members (served by
 * `GET /api/v1/communities/:id/announcements`, pinned-first, newest-first). The Manage
 * link and admin empty-state CTA remain gated on `canManage`.
 */
export function AnnouncementsPanel({
  communityId,
  canManage,
}: {
  communityId: string;
  canManage: boolean;
}) {
  const query = useAnnouncements(communityId, 5, true);
  return (
    <Card as="section" className="mb-6" aria-label="Announcements" data-testid="announcements-panel">
      <CardHeader
        title={
          <span className="flex items-center gap-2">
            <MegaphoneIcon className="h-5 w-5 text-fg-accent" aria-hidden="true" />
            Pinned &amp; Announcements
          </span>
        }
        actions={
          canManage ? (
            <Link
              to={`/admin/${communityId}/announcements`}
              className="text-sm text-interactive hover:text-interactive-hover"
            >
              Manage
            </Link>
          ) : undefined
        }
      />
      <PanelState
        query={query}
        feature="Announcements"
        isEmpty={(items) => items.length === 0}
        emptyTitle="No announcements yet"
        emptyDescription={
          canManage
            ? 'Published announcements appear here for every member. Create one in Announcements management.'
            : 'Published announcements from community moderators will appear here.'
        }
        {...(canManage
          ? { emptyAction: { to: `/admin/${communityId}/announcements`, label: 'Create announcement' } }
          : {})}
        className="py-6"
      >
        {(items) => (
          <ul className="divide-y divide-line">
            {items.slice(0, 3).map((announcement) => (
              <AnnouncementItem key={announcement.id} announcement={announcement} />
            ))}
          </ul>
        )}
      </PanelState>
    </Card>
  );
}
