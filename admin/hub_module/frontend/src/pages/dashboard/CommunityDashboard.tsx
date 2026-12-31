import { useMemo, useState, type FormEvent } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import {
  ChatBubbleLeftRightIcon,
  GlobeAltIcon,
  MapPinIcon,
  MegaphoneIcon,
  PaperAirplaneIcon,
  SignalIcon,
  UserPlusIcon,
  UsersIcon,
  VideoCameraIcon,
} from '@heroicons/react/24/outline';
import { AnnouncementsPanel } from '../../components/dashboard/AnnouncementsPanel';
import { CommunityHeader } from '../../components/dashboard/CommunityHeader';
import CommunityReputationPanel from '../../components/dashboard/CommunityReputationPanel';
import QuickActionsWidget from '../../components/dashboard/QuickActionsWidget';
import { LeaderboardCard } from '../../components/leaderboard/LeaderboardCard';
import { StreamsPanel } from '../../components/dashboard/StreamsPanel';
import { Badge, Card, CardHeader, EmptyState, ErrorState, QueryBoundary } from '../../components/ui';
import { isNotFoundError } from '../../components/ui/errors';
import { useMyActivityStats, useRecentActivity } from '../../hooks/useCommunityActivity';
import { useCommunityScopes } from '../../hooks/useCommunityScopes';
import {
  useActiveVoiceRooms,
  useCommunityProfile,
  useForumChannels,
  useLiveStreams,
} from '../../hooks/useCommunityPanels';
import { useMyCommunities, usePublicCommunity } from '../../hooks/useMyCommunities';
import { COMMUNITY_SCOPES, hasAdminSurface } from '../../lib/communityScopes';
import { parseCommunityId } from '../../lib/communityId';
import {
  RECENT_ACTIVITY_KIND,
  type LeaderboardType,
  type RecentActivityItem,
} from '../../services/communityActivityApi';
import {
  createQuickForumPost,
  safeExternalUrl,
  type CommunityProfile,
  type ForumChannelSummary,
  type LiveStream,
} from '../../services/communityOverviewApi';
import type { MyCommunity, PublicCommunity } from '../../services/myCommunitiesApi';

type ActivityFilter = 'all' | 'discussions' | 'announcements' | 'members';

const FILTER_OPTIONS: readonly { key: ActivityFilter; label: string }[] = [
  { key: 'all', label: 'All' },
  { key: 'discussions', label: 'Discussions' },
  { key: 'announcements', label: 'Announcements' },
  { key: 'members', label: 'Members' },
];

function relativeTime(iso: string): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return iso;
  const diffSec = Math.max(0, Math.floor((Date.now() - then) / 1000));
  if (diffSec < 60) return 'just now';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
  if (diffSec < 604800) return `${Math.floor(diffSec / 86400)}d ago`;
  return new Date(then).toLocaleDateString();
}

function initials(name: string | null): string {
  const clean = (name ?? '').trim();
  if (!clean) return '?';
  const parts = clean.split(/\s+/).slice(0, 2);
  return parts.map((p) => p.charAt(0).toUpperCase()).join('');
}

function matchesFilter(item: RecentActivityItem, filter: ActivityFilter): boolean {
  if (filter === 'all') return true;
  if (filter === 'discussions') return item.kind === RECENT_ACTIVITY_KIND.forumPost;
  if (filter === 'announcements') return item.kind === RECENT_ACTIVITY_KIND.announcement;
  if (filter === 'members') return item.kind === RECENT_ACTIVITY_KIND.memberJoined;
  return true;
}

function QuickPostComposer({
  communityId,
  channels,
}: {
  communityId: string;
  channels: ForumChannelSummary[];
}) {
  const queryClient = useQueryClient();
  const [selectedChannel, setSelectedChannel] = useState(channels[0]?.id ?? '');
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [posted, setPosted] = useState<{ title: string; channelId: string } | null>(null);
  const [formError, setFormError] = useState<string | null>(null);

  const channelId = channels.some((c) => c.id === selectedChannel)
    ? selectedChannel
    : (channels[0]?.id ?? '');

  const mutation = useMutation({
    mutationFn: () => createQuickForumPost(communityId, channelId, { title: title.trim(), body: body.trim() }),
    onSuccess: (created) => {
      setPosted({ title: created.title, channelId });
      setTitle('');
      setBody('');
      setFormError(null);
      void queryClient.invalidateQueries({ queryKey: ['community', communityId, 'recent-activity'] });
    },
    onError: (err: unknown) => {
      const maybeAxios = err as { response?: { data?: { error?: string | { message?: string } } } };
      const serverErr = maybeAxios.response?.data?.error;
      const msg = typeof serverErr === 'string' ? serverErr : serverErr?.message;
      setFormError(msg || 'Could not publish your post.');
    },
  });

  if (channels.length === 0) {
    return (
      <Card as="section" className="p-4" aria-label="Start a conversation">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="font-semibold text-fg">Start a conversation</h2>
            <p className="text-sm text-fg-secondary">Jump into community channels, live threads, and voice discussions.</p>
          </div>
          <Link to={`/community/${communityId}/interact`} className="btn btn-primary inline-flex items-center gap-1.5 text-sm">
            <ChatBubbleLeftRightIcon className="h-4 w-4" aria-hidden="true" />
            Open Chat &amp; Forums
          </Link>
        </div>
      </Card>
    );
  }

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!title.trim()) {
      setFormError('Please enter a post title.');
      return;
    }
    setFormError(null);
    mutation.mutate();
  };

  return (
    <Card as="section" className="p-4" aria-label="Quick post composer" data-testid="quick-post-composer">
      <form onSubmit={onSubmit} className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-fg">Share with the community</h2>
          {channels.length > 1 ? (
            <select
              aria-label="Forum channel"
              value={channelId}
              onChange={(e) => setSelectedChannel(e.target.value)}
              className="input h-8 py-0 text-xs"
            >
              {channels.map((ch) => (
                <option key={ch.id} value={ch.id}>
                  #{ch.name}
                </option>
              ))}
            </select>
          ) : (
            <span className="rounded-full bg-surface-raised px-2.5 py-0.5 text-xs text-fg-secondary">
              #{channels[0]?.name}
            </span>
          )}
        </div>
        <input
          type="text"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="Start a discussion…"
          aria-label="Post title"
          className="input w-full text-sm"
          maxLength={200}
        />
        <textarea
          value={body}
          onChange={(e) => setBody(e.target.value)}
          placeholder="Add details (optional)"
          aria-label="Post details"
          rows={2}
          className="input w-full text-sm"
        />
        {formError ? <p className="text-xs text-danger">{formError}</p> : null}
        {posted ? (
          <p className="text-xs text-success">
            Posted “{posted.title}”.{' '}
            <Link to={`/community/${communityId}/interact/${posted.channelId}`} className="underline">
              View thread
            </Link>
          </p>
        ) : null}
        <div className="flex justify-end">
          <button
            type="submit"
            disabled={mutation.isPending || !channelId}
            className="btn btn-primary btn-sm inline-flex items-center gap-1.5"
          >
            <PaperAirplaneIcon className="h-4 w-4" aria-hidden="true" />
            {mutation.isPending ? 'Posting…' : 'Post'}
          </button>
        </div>
      </form>
    </Card>
  );
}

function ActivityRow({ communityId, item }: { communityId: string; item: RecentActivityItem }) {
  const who = item.actorName ?? 'Someone';
  const stamp = item.createdAt || item.at;
  const isDiscussion = item.kind === RECENT_ACTIVITY_KIND.forumPost;
  const isAnnouncement = item.kind === RECENT_ACTIVITY_KIND.announcement;

  const badge = isDiscussion ? (
    <Badge tone="sky">Discussion</Badge>
  ) : isAnnouncement ? (
    <Badge tone={item.announcementType === 'important' ? 'red' : 'gold'}>Announcement</Badge>
  ) : (
    <Badge tone="gray">Member</Badge>
  );

  const icon = isDiscussion ? (
    <ChatBubbleLeftRightIcon className="h-3.5 w-3.5" aria-hidden="true" />
  ) : isAnnouncement ? (
    <MegaphoneIcon className="h-3.5 w-3.5" aria-hidden="true" />
  ) : (
    <UserPlusIcon className="h-3.5 w-3.5" aria-hidden="true" />
  );

  const deepLink = isDiscussion && item.channelId
    ? `/community/${communityId}/interact/${item.channelId}`
    : isDiscussion
      ? `/community/${communityId}/interact`
      : null;

  return (
    <li className="py-4" data-testid="activity-item">
      <div className="flex gap-3">
        <div
          aria-hidden="true"
          className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-surface-raised text-sm font-semibold text-fg-accent"
        >
          {initials(who)}
        </div>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span className="font-semibold text-fg">{who}</span>
            <span className="inline-flex items-center gap-1 text-xs text-fg-muted">{icon}</span>
            {badge}
            {item.isPinned ? (
              <span className="inline-flex items-center gap-1 text-xs text-fg-accent">
                <MapPinIcon className="h-3.5 w-3.5" aria-label="Pinned" />
                Pinned
              </span>
            ) : null}
            <time
              dateTime={stamp}
              title={new Date(stamp).toLocaleString()}
              className="ml-auto text-xs text-fg-muted"
            >
              {relativeTime(stamp)}
            </time>
          </div>

          {item.kind === RECENT_ACTIVITY_KIND.memberJoined ? (
            <p className="mt-1 text-sm text-fg-secondary">{who} joined the community</p>
          ) : isAnnouncement ? (
            <>
              <p className="mt-1 font-medium text-fg">
                {item.title ? `Announcement: ${item.title}` : 'New announcement'}
              </p>
              {item.excerpt ? (
                <p className="mt-1 line-clamp-2 text-sm text-fg-secondary">{item.excerpt}</p>
              ) : null}
            </>
          ) : (
            <>
              <p className="mt-1 font-medium text-fg">
                {deepLink ? (
                  <Link to={deepLink} className="hover:text-interactive">
                    {item.title ?? 'New discussion'}
                  </Link>
                ) : (
                  item.title ?? who
                )}
              </p>
              {item.excerpt ? (
                <p className="mt-1 line-clamp-2 text-sm text-fg-secondary">{item.excerpt}</p>
              ) : null}
              <div className="mt-2 flex flex-wrap items-center gap-3 text-xs text-fg-muted">
                {item.channelName ? <span>#{item.channelName}</span> : null}
                {item.replyCount !== null ? (
                  <span>
                    {item.replyCount} {item.replyCount === 1 ? 'reply' : 'replies'}
                  </span>
                ) : null}
                {deepLink ? (
                  <Link to={deepLink} className="text-interactive hover:text-interactive-hover">
                    Open discussion
                  </Link>
                ) : null}
              </div>
            </>
          )}
        </div>
      </div>
    </li>
  );
}

function AboutLinksCard({
  profile,
  details,
}: {
  profile: CommunityProfile | undefined;
  details: PublicCommunity | undefined;
}) {
  const about = profile?.aboutExtended ?? profile?.description ?? details?.description ?? null;
  const websiteUrl = safeExternalUrl(profile?.websiteUrl);
  const discordInviteUrl = safeExternalUrl(profile?.discordInviteUrl);
  const socials = Object.entries(profile?.socialLinks ?? {});
  const memberCount = profile?.memberCount ?? details?.memberCount ?? null;

  return (
    <Card as="section" aria-label="About and links">
      <CardHeader title="About" />
      <div className="space-y-3 p-4 text-sm">
        <p className="whitespace-pre-line text-fg-secondary">
          {about || 'Welcome to our community hub.'}
        </p>
        <div className="flex items-center gap-2 text-xs text-fg-muted">
          <UsersIcon className="h-4 w-4" aria-hidden="true" />
          <span>{memberCount !== null ? `${memberCount.toLocaleString()} members` : '—'}</span>
        </div>
        {(websiteUrl || discordInviteUrl || socials.length > 0) ? (
          <div className="flex flex-wrap gap-2 border-t border-line pt-3">
            {websiteUrl ? (
              <a
                href={websiteUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 rounded-md bg-surface-raised px-2.5 py-1 text-xs text-interactive hover:text-interactive-hover"
              >
                <GlobeAltIcon className="h-3.5 w-3.5" aria-hidden="true" />
                Website
              </a>
            ) : null}
            {discordInviteUrl ? (
              <a
                href={discordInviteUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="rounded-md bg-indigo-500/15 px-2.5 py-1 text-xs font-medium text-indigo-300 hover:bg-indigo-500/25"
              >
                Discord Invite
              </a>
            ) : null}
            {socials.map(([label, href]) => (
              <a
                key={label}
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                className="rounded-md bg-surface-raised px-2.5 py-1 text-xs capitalize text-fg-secondary hover:text-fg"
              >
                {label}
              </a>
            ))}
          </div>
        ) : null}
      </div>
    </Card>
  );
}

function ActiveVoiceCallsCard({ communityId }: { communityId: string }) {
  const rooms = useActiveVoiceRooms(communityId);
  if (rooms.isPending || rooms.isError || !rooms.data) return null;
  return (
    <Card as="section" aria-label="Active voice calls" data-testid="voice-calls-card">
      <CardHeader
        title={
          <span className="flex items-center gap-2">
            <VideoCameraIcon className="h-4 w-4 text-interactive" aria-hidden="true" />
            Town Hall &amp; Voice
          </span>
        }
        actions={
          <Link to={`/community/${communityId}/town-hall`} className="text-xs text-interactive hover:text-interactive-hover">
            Open
          </Link>
        }
      />
      <div className="space-y-2 p-4 text-sm">
        {rooms.data.length === 0 ? (
          <p className="text-fg-secondary">No active voice rooms right now.</p>
        ) : (
          rooms.data.slice(0, 3).map((room) => (
            <div key={room.roomId} className="flex items-center justify-between gap-2 rounded-lg bg-surface-raised p-2.5">
              <div className="min-w-0">
                <p className="truncate font-medium text-fg">{room.label || 'Voice Room'}</p>
                <p className="text-xs text-fg-muted">
                  {room.publisherIds.length + room.subscriberCount} in call
                </p>
              </div>
              <Link to={`/community/${communityId}/town-hall`} className="btn btn-secondary btn-sm">
                Join
              </Link>
            </div>
          ))
        )}
      </div>
    </Card>
  );
}

function CompactLiveCard({
  communityId,
  streams,
  canManage,
}: {
  communityId: string;
  streams: LiveStream[] | undefined;
  canManage: boolean;
}) {
  const count = streams?.length ?? 0;
  return (
    <Card as="section" aria-label="Live status" data-testid="compact-live-card">
      <CardHeader
        title={
          <span className="flex items-center gap-2">
            <SignalIcon className={`h-4 w-4 ${count > 0 ? 'text-danger' : 'text-fg-muted'}`} aria-hidden="true" />
            Live Now
          </span>
        }
        actions={<span className="text-xs font-medium text-fg-muted">{streams ? count : '—'}</span>}
      />
      <div className="p-4 text-sm">
        {count > 0 && streams ? (
          <ul className="space-y-2">
            {streams.slice(0, 3).map((s) => (
              <li key={s.entityId} className="flex items-center justify-between gap-2">
                <div className="min-w-0">
                  <p className="truncate font-medium text-fg">{s.channelName}</p>
                  <p className="truncate text-xs text-fg-muted">{s.title || s.game || s.platform}</p>
                </div>
                <span className="shrink-0 text-xs text-fg-secondary">{s.viewerCount.toLocaleString()}</span>
              </li>
            ))}
          </ul>
        ) : (
          <div className="space-y-2">
            <p className="text-fg-secondary">No one is live right now.</p>
            {canManage ? (
              <Link
                to={`/admin/${communityId}/live-streaming`}
                className="inline-block text-xs text-interactive hover:text-interactive-hover"
              >
                Configure live streaming
              </Link>
            ) : null}
          </div>
        )}
      </div>
    </Card>
  );
}

function MyStatsCard({ communityId }: { communityId: string }) {
  const stats = useMyActivityStats(communityId);
  if (stats.isPending || stats.isError || !stats.data) return null;
  return (
    <Card as="section" aria-label="My stats" data-testid="my-stats-card">
      <CardHeader title="My Stats" />
      <div className="grid grid-cols-2 gap-3 p-4 text-center">
        <div className="rounded-lg bg-surface-raised p-3">
          <div className="text-lg font-bold text-fg">{stats.data.weekly.watchTimeFormatted}</div>
          <div className="text-xs text-fg-muted">Watch Time (7d)</div>
        </div>
        <div className="rounded-lg bg-surface-raised p-3">
          <div className="text-lg font-bold text-fg">{stats.data.weekly.messageCount.toLocaleString()}</div>
          <div className="text-xs text-fg-muted">Messages (7d)</div>
        </div>
      </div>
    </Card>
  );
}

function TabbedLeaderboardCard({
  communityId,
  connectTo,
}: {
  communityId: string;
  connectTo?: string;
}) {
  const [tab, setTab] = useState<LeaderboardType>('watch-time');
  return (
    <div className="space-y-2" data-testid="tabbed-leaderboard">
      <div className="flex gap-1 rounded-lg bg-surface-raised p-1" role="tablist" aria-label="Leaderboard metric">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'watch-time'}
          onClick={() => setTab('watch-time')}
          className={`flex-1 rounded-md px-3 py-1.5 text-xs font-medium transition-colors ${
            tab === 'watch-time' ? 'bg-surface text-fg shadow-sm' : 'text-fg-secondary hover:text-fg'
          }`}
        >
          Watch Time
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'messages'}
          onClick={() => setTab('messages')}
          className={`flex-1 rounded-md px-3 py-1.5 text-xs font-medium transition-colors ${
            tab === 'messages' ? 'bg-surface text-fg shadow-sm' : 'text-fg-secondary hover:text-fg'
          }`}
        >
          Messages
        </button>
      </div>
      <LeaderboardCard
        communityId={communityId}
        type={tab}
        title={tab === 'watch-time' ? 'Top Viewers' : 'Top Chatters'}
        limit={5}
        {...(connectTo ? { connectTo } : {})}
      />
    </div>
  );
}

/** Everything on the dashboard that needs the caller to be a member. */
function DashboardBody({ membership }: { membership: MyCommunity }) {
  const communityId = membership.id;
  const [filter, setFilter] = useState<ActivityFilter>('all');
  const { has, scopes } = useCommunityScopes(communityId);
  const details = usePublicCommunity(communityId);
  const profile = useCommunityProfile(communityId);
  const streams = useLiveStreams(communityId);
  const activity = useRecentActivity(communityId, 20);
  const activityQuery =
    activity.isError && isNotFoundError(activity.error)
      ? {
          data: [] as RecentActivityItem[],
          isPending: false,
          isError: false,
          error: null,
          refetch: activity.refetch,
        }
      : activity;
  const forumChannels = useForumChannels(communityId);
  const canConnect = has(COMMUNITY_SCOPES.providerConnections);
  const canManageStreams = has(COMMUNITY_SCOPES.streamConfig) || canConnect;
  const canAdminister = has(COMMUNITY_SCOPES.admin) || hasAdminSurface([...scopes]);
  const live = streams.data;

  const filteredCount = useMemo(() => {
    const items = activity.data ?? [];
    return {
      all: items.length,
      discussions: items.filter((i) => i.kind === RECENT_ACTIVITY_KIND.forumPost).length,
      announcements: items.filter((i) => i.kind === RECENT_ACTIVITY_KIND.announcement).length,
      members: items.filter((i) => i.kind === RECENT_ACTIVITY_KIND.memberJoined).length,
    };
  }, [activity.data]);

  return (
    <div>
      <CommunityHeader
        membership={membership}
        details={details.data}
        profile={profile.data}
        liveCount={live?.length ?? 0}
        canAdminister={canAdminister}
      />

      <StreamsPanel communityId={communityId} query={streams} canManage={canManageStreams} />

      <div className="grid gap-6 lg:grid-cols-3">
        <div className="space-y-6 lg:col-span-2">
          <AnnouncementsPanel
            communityId={communityId}
            canManage={has(COMMUNITY_SCOPES.announcementsRead)}
          />

          <QuickPostComposer
            communityId={communityId}
            channels={forumChannels.data ?? []}
          />

          <Card as="section" aria-label="Latest activity">
            <CardHeader
              title="Latest Activity"
              actions={
                <div className="flex flex-wrap gap-1" role="group" aria-label="Filter activity">
                  {FILTER_OPTIONS.map((opt) => (
                    <button
                      key={opt.key}
                      type="button"
                      onClick={() => setFilter(opt.key)}
                      aria-pressed={filter === opt.key}
                      className={`rounded-full px-2.5 py-1 text-xs font-medium transition-colors ${
                        filter === opt.key
                          ? 'bg-interactive text-white'
                          : 'bg-surface-raised text-fg-secondary hover:text-fg'
                      }`}
                    >
                      {opt.label}
                      {activity.data ? ` (${filteredCount[opt.key]})` : ''}
                    </button>
                  ))}
                </div>
              }
            />
            <QueryBoundary
              query={activityQuery}
              loadingLabel="Loading latest activity"
              errorTitle="We could not load recent activity"
              isEmpty={(items: RecentActivityItem[]) => items.filter((i) => matchesFilter(i, filter)).length === 0}
              empty={<p className="py-10 text-center text-fg-secondary">Nobody here yet</p>}
            >
              {(items) => (
                <ul className="divide-y divide-line px-4" aria-label="Latest activity items">
                  {items
                    .filter((item) => matchesFilter(item, filter))
                    .map((item) => (
                      <ActivityRow
                        key={`${item.kind}-${item.at}-${item.postId ?? item.actorId ?? ''}-${item.title ?? ''}`}
                        communityId={communityId}
                        item={item}
                      />
                    ))}
                </ul>
              )}
            </QueryBoundary>
          </Card>
        </div>

        <aside className="space-y-6" aria-label="Community sidebar">
          <AboutLinksCard profile={profile.data} details={details.data} />
          <ActiveVoiceCallsCard communityId={communityId} />
          <CompactLiveCard
            communityId={communityId}
            streams={live}
            canManage={canManageStreams}
          />
          <CommunityReputationPanel communityId={communityId} />
          <MyStatsCard communityId={communityId} />
          <TabbedLeaderboardCard
            communityId={communityId}
            {...(canConnect ? { connectTo: `/admin/${communityId}/connections` } : {})}
          />
          <QuickActionsWidget id={String(communityId)} />
        </aside>
      </div>
    </div>
  );
}

/** Member dashboard for one community, composed only from routes hub-api serves. */
function DashboardView({ communityId }: { communityId: string }) {
  const mine = useMyCommunities();
  return (
    <QueryBoundary
      query={mine}
      loadingLabel="Loading your community"
      errorTitle="We could not load this community"
      isEmpty={(communities: MyCommunity[]) => !communities.some((c) => c.id === communityId)}
      empty={
        <div data-testid="not-a-member">
          <EmptyState
            title="You are not a member of this community"
            description="Join it first to see its dashboard."
            action={
              <Link to={`/communities/${communityId}`} className="btn btn-primary">
                View community
              </Link>
            }
          />
        </div>
      }
    >
      {(communities) => {
        const membership = communities.find((c) => c.id === communityId);
        return membership ? <DashboardBody membership={membership} /> : null;
      }}
    </QueryBoundary>
  );
}

/** Route wrapper: validates `:id` before any query runs. */
export default function CommunityDashboard() {
  const { id } = useParams<{ id: string }>();
  const communityId = parseCommunityId(id);
  if (communityId === null) {
    return <ErrorState title="Unknown community" message="This community link is not valid." />;
  }
  return <DashboardView communityId={communityId} />;
}
