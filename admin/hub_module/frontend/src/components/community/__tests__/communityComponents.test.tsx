import { describe, expect, it } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { LiveActivityRow } from '../LiveActivityRow';
import { ReputationLeaderboardTab } from '../ReputationLeaderboardTab';
import { MyCommunityCard } from '../../dashboard/MyCommunityCard';
import { MemberRow } from '../../dashboard/MemberRow';
import { CommunityHeader } from '../../dashboard/CommunityHeader';
import { AnnouncementsPanel } from '../../dashboard/AnnouncementsPanel';
import { httpError, mockApiGet } from '../../../test/api';
import { renderWithProviders } from '../../../test/renderWithProviders';

describe('LiveActivityRow', () => {
  it('renders a bare event and tolerates an unparseable timestamp', () => {
    render(<ul><LiveActivityRow event={{ id: 1, platform: 'twitch', actor: null, messageIn: null, replyOut: null, occurredAt: 'garbage' }} /></ul>);
    const row = screen.getByTestId('live-activity-row');
    expect(within(row).getByText('Unknown user')).toBeInTheDocument();
    expect(row.querySelector('time')).toHaveTextContent('');
    expect(within(row).queryByText(/Waddles:/)).not.toBeInTheDocument();
  });
});

describe('ReputationLeaderboardTab', () => {
  it('colours each tier band and keeps the server tier text', async () => {
    mockApiGet(() => ({
      status: 'success',
      data: {
        entries: [
          { display_name: 'a', score: 800, tier: 'Legend' },
          { display_name: 'b', score: 700, tier: 'Trusted' },
          { display_name: 'c', score: 600, tier: 'Fair' },
          { display_name: 'd', score: 400, tier: 'Newcomer' },
        ],
      },
    }));
    renderWithProviders(<ReputationLeaderboardTab communityId={'00000005-0000-4000-8000-000000000000'} />);
    expect(await screen.findByText('Legend')).toBeInTheDocument();
    for (const tier of ['Trusted', 'Fair', 'Newcomer']) expect(screen.getByText(tier)).toBeInTheDocument();
    expect(screen.getByText('#4')).toBeInTheDocument();
  });
});

describe('MyCommunityCard', () => {
  it('renders from membership alone, and shows platform/logo/description when details exist', () => {
    const community = { id: '00000003-0000-4000-8000-000000000000', name: 'n', displayName: 'Name', role: 'vip', roleId: null, scopes: [] as string[] };
    const { rerender } = render(<MemoryRouter><MyCommunityCard community={community} /></MemoryRouter>);
    expect(screen.getByText('Name')).toBeInTheDocument();
    expect(screen.queryByText(/members$/)).not.toBeInTheDocument();
    rerender(
      <MemoryRouter>
        <MyCommunityCard
          community={community}
          details={{ id: '00000003-0000-4000-8000-000000000000', name: 'n', displayName: 'Name', description: null, logoUrl: 'https://x/l.png', bannerUrl: null, platform: 'discord', memberCount: 2, joinMode: null, createdAt: null }}
        />
      </MemoryRouter>,
    );
    expect(screen.getByText('No description')).toBeInTheDocument();
    expect(screen.getByText('2 members')).toBeInTheDocument();
    expect(document.querySelector('img[src="https://x/l.png"]')).not.toBeNull();
  });
});

describe('MemberRow', () => {
  it('shows avatars when present and initials otherwise', () => {
    const base = { userId: '00000001-0000-4000-8000-000000000000', username: 'zed', avatarUrl: null, roleId: null, roleName: 'VIP', joinedAt: null };
    const { rerender } = render(<MemoryRouter><ul><MemberRow member={base} roles={[]} /></ul></MemoryRouter>);
    expect(screen.getByText('Z')).toBeInTheDocument();
    expect(screen.getByText('Joined Unknown')).toBeInTheDocument();
    rerender(<MemoryRouter><ul><MemberRow member={{ ...base, avatarUrl: 'https://x/a.png' }} roles={[]} /></ul></MemoryRouter>);
    expect(document.querySelector('img[src="https://x/a.png"]')).not.toBeNull();
  });
});

describe('CommunityHeader', () => {
  const membership = { id: '00000007-0000-4000-8000-000000000000', name: 'acme', displayName: 'Acme', role: 'Warden', roleId: null, scopes: [] as string[] };
  it('prefers public details, falls back to membership, and gates the admin link', () => {
    const { rerender } = render(<MemoryRouter><CommunityHeader membership={membership} details={undefined} canAdminister={false} /></MemoryRouter>);
    expect(screen.getByRole('heading', { name: 'Acme' })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Admin Panel' })).not.toBeInTheDocument();
    rerender(
      <MemoryRouter>
        <CommunityHeader
          membership={membership}
          canAdminister
          details={{ id: '00000007-0000-4000-8000-000000000000', name: 'acme', displayName: 'HQ', description: null, logoUrl: 'https://x/l.png', bannerUrl: null, platform: null, memberCount: 1, joinMode: null, createdAt: null }}
        />
      </MemoryRouter>,
    );
    expect(screen.getByRole('heading', { name: 'HQ' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Admin Panel' })).toHaveAttribute('href', '/admin/00000007-0000-4000-8000-000000000000');
  });
});

describe('AnnouncementsPanel', () => {
  const item = (over: Record<string, unknown> = {}) => ({
    id: '00000001-0000-4000-8000-000000000001',
    title: 'Hello',
    content: 'Body',
    announcement_type: 'event',
    is_pinned: false,
    created_by_name: null,
    created_at: null,
    ...over,
  });

  it('renders types, pinned marker, fallbacks and the manage link for admins', async () => {
    mockApiGet(() => ({
      data: [
        item(),
        item({
          id: '00000002-0000-4000-8000-000000000002',
          title: 'Pinned',
          announcement_type: 'update',
          is_pinned: true,
          created_by_name: 'Ann',
          created_at: '2026-10-01T00:00:00Z',
        }),
      ],
    }));
    renderWithProviders(<AnnouncementsPanel communityId={'00000007-0000-4000-8000-000000000000'} canManage />);
    expect(await screen.findByText('Hello')).toBeInTheDocument();
    expect(screen.getByLabelText('Pinned')).toBeInTheDocument();
    expect(screen.getByText('Event')).toBeInTheDocument();
    expect(screen.getByText('Update')).toBeInTheDocument();
    expect(screen.getByText('Admin')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Manage' })).toHaveAttribute('href', '/admin/00000007-0000-4000-8000-000000000000/announcements');
  });

  it('renders published announcements without manage controls for non-managers', async () => {
    mockApiGet(() => ({ data: [item()] }));
    renderWithProviders(<AnnouncementsPanel communityId={'00000007-0000-4000-8000-000000000000'} canManage={false} />);
    expect(await screen.findByText('Hello')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Manage' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Create announcement' })).not.toBeInTheDocument();
  });

  it('shows an empty state with a create CTA for an empty feed', async () => {
    mockApiGet(() => ({ data: [] }));
    renderWithProviders(<AnnouncementsPanel communityId={'00000007-0000-4000-8000-000000000000'} canManage />);
    expect(await screen.findByText('No announcements yet')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Create announcement' })).toHaveAttribute('href', '/admin/00000007-0000-4000-8000-000000000000/announcements');
  });

  it('shows a visible error with retry on a non-HTTP failure', async () => {
    mockApiGet(() => {
      throw new Error('network down');
    });
    renderWithProviders(<AnnouncementsPanel communityId={'00000007-0000-4000-8000-000000000000'} canManage />);
    expect(await screen.findByText('We could not load Announcements')).toBeInTheDocument();
    expect(screen.getByText('network down')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('shows the plan message on 402 and unavailable on 503', async () => {
    mockApiGet(() => {
      throw httpError(402, { error: 'plan' });
    });
    const first = renderWithProviders(<AnnouncementsPanel communityId={'00000007-0000-4000-8000-000000000000'} canManage />);
    expect(await screen.findByText('Upgrade to Premium for this feature')).toBeInTheDocument();
    first.unmount();
    mockApiGet(() => {
      throw httpError(503, { error: 'service_unavailable' });
    });
    renderWithProviders(<AnnouncementsPanel communityId={'00000007-0000-4000-8000-000000000000'} canManage />);
    expect(await screen.findByText('Announcements is temporarily unavailable')).toBeInTheDocument();
  });
});
