/**
 * BuddyGroup-style Community Dashboard composed from SERVED routes only, gated on `/auth/me`
 * SCOPES (never role names). Member announcements are visible to all members; Manage/Admin entry
 * points remain scope-gated.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import CommunityDashboard from '../CommunityDashboard';
import { apiClient } from '../../../lib/apiClient';
import { httpError, mockApiGet, ok, unexpectedUrl } from '../../../test/api';
import { renderWithProviders } from '../../../test/renderWithProviders';

vi.mock('../../../contexts/AuthContext', () => ({
  useAuth: () => ({ user: { username: 'tux' }, isAuthenticated: true, isSuperAdmin: false, refreshUser: vi.fn() }),
}));

// Reputation panel talks to the legacy axios instance and has its own tests.
vi.mock('../../../components/dashboard/CommunityReputationPanel', () => ({
  default: () => <div data-testid="reputation-panel" />,
}));

const CID = '00000007-0000-4000-8000-000000000000';
const FORUM_CH_ID = '000000f1-0000-4000-8000-000000000000';
const POST_ID = '000000d1-0000-4000-8000-000000000000';
const ADMIN_SCOPES = ['community:admin', 'provider.connections:manage', 'stream:config.manage', 'community.announcements:read'];

const me = (role: string, scopes: string[]) => ({
  success: true,
  user: {
    id: 1,
    communities: [{ id: CID, name: 'acme', displayName: 'Acme', role, roleId: null, scopes }],
  },
});

const ACTIVITY = {
  success: true,
  items: [
    {
      kind: 3,
      at: '2026-11-22T10:00:00Z',
      createdAt: '2026-11-22T10:00:00Z',
      actorId: '0000000b-0000-4000-8000-000000000000',
      actorName: 'Sam',
      title: 'Friday Raid Strategy',
      excerpt: 'Bring cryo gear and meet at port.',
      isPinned: false,
      announcementType: null,
      channelId: FORUM_CH_ID,
      channelName: 'raids',
      postId: POST_ID,
      replyCount: 5,
    },
    {
      kind: 2,
      at: '2026-11-21T10:00:00Z',
      createdAt: '2026-11-21T10:00:00Z',
      actorId: null,
      actorName: null,
      title: 'Patch notes',
      excerpt: 'Version 3.0 is live.',
      isPinned: true,
      announcementType: 'important',
      channelId: null,
      channelName: null,
      postId: null,
      replyCount: null,
    },
    {
      kind: 1,
      at: '2026-11-20T10:00:00Z',
      createdAt: '2026-11-20T10:00:00Z',
      actorId: '0000000a-0000-4000-8000-000000000000',
      actorName: 'Dana',
      title: null,
      excerpt: null,
      isPinned: false,
      announcementType: null,
      channelId: null,
      channelName: null,
      postId: null,
      replyCount: null,
    },
  ],
};

const PUBLIC = {
  success: true,
  community: {
    id: CID,
    name: 'acme',
    displayName: 'Acme HQ',
    description: 'Space guild hub',
    logoUrl: null,
    bannerUrl: 'https://cdn.example.com/banner.jpg',
    platform: 'discord',
    memberCount: 1234,
    joinMode: 'open',
    createdAt: '2025-01-01T00:00:00Z',
  },
};

const PROFILE = {
  success: true,
  community: {
    id: CID,
    name: 'acme',
    displayName: 'Acme HQ',
    description: 'Space guild hub',
    aboutExtended: 'Extended community bio here.',
    socialLinks: { twitch: 'https://twitch.tv/acme', bad: 'javascript:alert(1)' },
    websiteUrl: 'https://acme.example',
    discordInviteUrl: 'https://discord.gg/acme',
    platform: 'discord',
    memberCount: 1234,
    isPublic: true,
    joinMode: 'open',
    visibility: 'public',
    logoUrl: null,
    bannerUrl: 'https://cdn.example.com/banner.jpg',
    ownerUsername: 'tux',
    createdAt: '2025-01-01T00:00:00Z',
    restricted: false,
  },
};

const STREAM = {
  entityId: 'twitch-1',
  platform: 'twitch',
  channelId: '1',
  channelName: 'penguinzplays',
  isLive: true,
  liveSince: '2026-10-21T10:00:00Z',
  viewerCount: 42,
  title: 'Friday night',
  game: 'Star Citizen',
  thumbnailUrl: '',
};

const ANNOUNCEMENT = {
  id: '22222222-2222-4222-8222-222222222222',
  community_id: CID,
  title: 'Maintenance window',
  content: 'Server restarts at noon',
  announcement_type: 'important',
  is_pinned: true,
  created_by_name: 'admin',
  created_at: '2026-10-20T10:00:00Z',
  published_at: '2026-10-20T10:00:00Z',
};

const ZERO_STATS = { watch_time_seconds: 3600, watch_time_formatted: '1h', message_count: 18 };

type Handler = (url: string) => unknown;

function serve(scopes: string[], overrides: Handler = () => undefined, role = 'member') {
  return mockApiGet((url) => {
    const custom = overrides(url);
    if (custom !== undefined) return custom;
    if (url === '/api/v1/auth/me') return me(role, scopes);
    if (url === `/api/v1/communities/${CID}/activity`) return ACTIVITY;
    if (url === `/api/v1/public/communities/${CID}`) return PUBLIC;
    if (url === `/api/v1/public/communities/${CID}/profile`) return PROFILE;
    if (url === `/api/v1/communities/${CID}/streams`) return { success: true, streams: [STREAM] };
    if (url === `/api/v1/communities/${CID}/announcements`) return { success: true, data: [ANNOUNCEMENT], pagination: { page: 1, limit: 5, total: 1, total_pages: 1 } };
    if (url === `/api/v1/community/${CID}/interact/channels`) {
      return {
        success: true,
        channels: [{ id: FORUM_CH_ID, name: 'raids', description: '', channel_type: 'forum', is_active: true }],
      };
    }
    if (url === `/api/v1/community/${CID}/interact/voice/rooms`) {
      return {
        rooms: [
          {
            room_id: '33333333-3333-4333-8333-333333333333',
            community_id: CID,
            label: 'Main Town Hall',
            max_publishers: 10,
            created_at: 1700000000,
            publisher_ids: ['u1'],
            subscriber_count: 3,
            locked: false,
          },
        ],
      };
    }
    if (url === `/api/v1/community/${CID}/activity/my-stats`) {
      return {
        stats: {
          all_time: ZERO_STATS,
          weekly: ZERO_STATS,
          monthly: ZERO_STATS,
          ranks: { watch_time: 2, messages: 3 },
        },
      };
    }
    if (url.startsWith(`/api/v1/community/${CID}/leaderboard/`)) {
      return { success: true, leaderboard: [], pagination: { offset: 0, limit: 5, total: 0, has_more: false }, period: 'weekly' };
    }
    return unexpectedUrl(url);
  });
}

function renderPage(route = `/dashboard/community/${CID}`) {
  return renderWithProviders(<CommunityDashboard />, { route, path: '/dashboard/community/:id' });
}

describe('CommunityDashboard', () => {
  beforeEach(() => vi.spyOn(console, 'error').mockImplementation(() => {}));
  afterEach(() => vi.restoreAllMocks());

  it('composes the upgraded BuddyGroup-style admin view with hero, composer, feed filters, and sidebar', async () => {
    const get = serve(ADMIN_SCOPES, undefined, 'Warden');
    renderPage();

    expect(await screen.findByRole('heading', { level: 1, name: 'Acme HQ' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Admin Panel' })).toHaveAttribute('href', `/admin/${CID}`);
    expect(screen.getByRole('link', { name: 'Manage' })).toHaveAttribute('href', `/admin/${CID}/announcements`);
    expect(await within(screen.getByRole('banner')).findByText('1,234 members')).toBeInTheDocument();
    expect(await screen.findByText('Maintenance window')).toBeInTheDocument();
    expect(await within(screen.getByTestId('streams-panel')).findByText('penguinzplays')).toBeInTheDocument();
    expect(within(screen.getByTestId('compact-live-card')).getByText('penguinzplays')).toBeInTheDocument();
    expect(await screen.findByTestId('header-live-pill')).toHaveTextContent('1 Live');
    expect(await screen.findByTestId('voice-calls-card')).toHaveTextContent('Main Town Hall');
    expect(await screen.findByTestId('my-stats-card')).toHaveTextContent('1h');
    expect(screen.getByText('Extended community bio here.')).toBeInTheDocument();
    // Unsafe javascript: social link is stripped.
    expect(screen.queryByRole('link', { name: 'bad' })).not.toBeInTheDocument();
    expect(screen.getAllByRole('link', { name: 'twitch' })[0]).toHaveAttribute('href', 'https://twitch.tv/acme');
    expect(screen.getByTestId('reputation-panel')).toBeInTheDocument();
    expect(screen.getByTestId('quick-post-composer')).toBeInTheDocument();

    // Single tabbed leaderboard card.
    expect(screen.getByTestId('leaderboard-card-watch-time')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: 'Messages' }));
    expect(await screen.findByTestId('leaderboard-card-messages')).toBeInTheDocument();

    // Enriched activity feed + filters.
    const items = await screen.findAllByTestId('activity-item');
    expect(items).toHaveLength(3);
    expect(items[0]).toHaveTextContent('Friday Raid Strategy');
    expect(items[0]).toHaveTextContent('5 replies');
    expect(items[1]).toHaveTextContent('Announcement: Patch notes');
    expect(items[2]).toHaveTextContent('Dana joined the community');

    const filterGroup = screen.getByRole('group', { name: 'Filter activity' });
    fireEvent.click(within(filterGroup).getByRole('button', { name: /Discussions/ }));
    expect(screen.getAllByTestId('activity-item')).toHaveLength(1);
    fireEvent.click(within(filterGroup).getByRole('button', { name: /All/ }));
    expect(screen.getAllByTestId('activity-item')).toHaveLength(3);

    const urls = get.mock.calls.map(([url]) => url);
    expect(urls).toContain(`/api/v1/communities/${CID}/announcements`);
    expect(urls).not.toContain(`/api/v1/admin/${CID}/announcements`);
    expect(urls).not.toContain(`/api/v1/communities/${CID}/dashboard`);
  });

  it('shows published announcements to plain members without Manage or Admin Panel links', async () => {
    serve([]);
    renderPage();
    await screen.findByRole('heading', { level: 1, name: 'Acme HQ' });
    expect(await screen.findByText('Maintenance window')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Admin Panel' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Manage' })).not.toBeInTheDocument();
  });

  it('collapses StreamsPanel when nobody is live and hides voice card on 402', async () => {
    serve([], (url) => {
      if (url === `/api/v1/communities/${CID}/streams`) return { success: true, streams: [] };
      if (url === `/api/v1/community/${CID}/interact/voice/rooms`) {
        throw httpError(402, { success: false, error: { code: 'FEATURE_NOT_ENABLED', message: 'RTC off' } });
      }
      return undefined;
    });
    renderPage();
    await screen.findByRole('heading', { level: 1, name: 'Acme HQ' });
    expect(screen.queryByTestId('streams-panel')).not.toBeInTheDocument();
    expect(screen.queryByTestId('voice-calls-card')).not.toBeInTheDocument();
    expect(screen.getByTestId('compact-live-card')).toHaveTextContent('No one is live right now.');
  });

  it('shows Nobody here yet when activity is empty', async () => {
    serve([], (url) => {
      if (url === `/api/v1/communities/${CID}/activity`) return { success: true, items: [] };
      return undefined;
    });
    renderPage();
    expect(await screen.findByText('Nobody here yet')).toBeInTheDocument();
  });

  it('submits quick forum post from the composer', async () => {
    serve([]);
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue(
      ok({ success: true, post: { id: POST_ID, title: 'Hello crew', created_at: '2026-11-22T12:00:00Z' } }, 201),
    );
    renderPage();
    const titleInput = await screen.findByLabelText('Post title');
    fireEvent.change(titleInput, { target: { value: 'Hello crew' } });
    fireEvent.change(screen.getByLabelText('Post details'), { target: { value: 'Anyone on tonight?' } });
    fireEvent.click(screen.getByRole('button', { name: 'Post' }));
    expect(await screen.findByText(/Posted “Hello crew”/)).toBeInTheDocument();
    expect(post).toHaveBeenCalledWith(
      `/api/v1/community/${CID}/interact/forum/${FORUM_CH_ID}/posts`,
      { title: 'Hello crew', body: 'Anyone on tonight?' },
    );
  });

  it('gates admin entry points on scopes, not role names', async () => {
    serve([], undefined, 'community-owner');
    const first = renderPage();
    await screen.findByRole('heading', { level: 1, name: 'Acme HQ' });
    expect(screen.queryByRole('link', { name: 'Admin Panel' })).not.toBeInTheDocument();
    first.unmount();

    serve(ADMIN_SCOPES, undefined, 'Warden');
    renderPage();
    expect(await screen.findByRole('link', { name: 'Admin Panel' })).toBeInTheDocument();
  });

  it('shows a recent-activity error visibly without breaking the page', async () => {
    serve([], (url) => {
      if (url === `/api/v1/communities/${CID}/activity`) throw httpError(500, { error: 'Activity exploded' });
      return undefined;
    });
    renderPage();
    expect(await screen.findByText('We could not load recent activity')).toBeInTheDocument();
    expect(screen.getByText('Activity exploded')).toBeInTheDocument();
    expect(screen.getByTestId('leaderboard-card-watch-time')).toBeInTheDocument();
  });

  it('shows Nobody here yet when recent activity returns 404', async () => {
    serve([], (url) => {
      if (url === `/api/v1/communities/${CID}/activity`) throw httpError(404, { error: 'Not found' });
      return undefined;
    });
    renderPage();
    const activity = await screen.findByRole('region', { name: 'Latest activity' });
    expect(await within(activity).findByText('Nobody here yet')).toBeInTheDocument();
    await waitFor(() => expect(screen.getAllByText('Nobody here yet').length).toBeGreaterThanOrEqual(2));
    expect(screen.queryByText('We could not load recent activity')).not.toBeInTheDocument();
  });

  it('isolates a live-streams 402 failure while keeping the rest of the page intact', async () => {
    serve([], (url) => {
      if (url === `/api/v1/communities/${CID}/streams`) {
        throw httpError(402, { success: false, error: { code: 'FEATURE_NOT_ENABLED', message: 'Live streams are not enabled for this plan' } });
      }
      return undefined;
    });
    renderPage();
    const state = await screen.findByTestId('panel-upgrade');
    expect(within(state).getByText('Live streams are not enabled for this plan')).toBeInTheDocument();
    expect(screen.getByTestId('leaderboard-card-watch-time')).toBeInTheDocument();
  });

  it('tells a non-member they are not a member, with a way forward', async () => {
    serve([], (url) => (url === '/api/v1/auth/me' ? { success: true, user: { id: 1, communities: [] } } : undefined));
    renderPage();
    const state = await screen.findByTestId('not-a-member');
    expect(within(state).getByRole('link', { name: 'View community' })).toHaveAttribute('href', `/communities/${CID}`);
  });

  it('still renders from /auth/me when the public record and profile are unavailable', async () => {
    serve([], (url) => {
      if (url === `/api/v1/public/communities/${CID}` || url === `/api/v1/public/communities/${CID}/profile`) {
        throw httpError(404, { error: 'Community not found' });
      }
      return undefined;
    });
    renderPage();
    expect(await screen.findByRole('heading', { level: 1, name: 'Acme' })).toBeInTheDocument();
    expect(within(screen.getByRole('banner')).getByText('Members')).toBeInTheDocument();
  });

  it('rejects an invalid id without querying', () => {
    const get = serve([]);
    renderPage('/dashboard/community/abc');
    expect(screen.getByText('This community link is not valid.')).toBeInTheDocument();
    expect(get).not.toHaveBeenCalled();
  });
});
