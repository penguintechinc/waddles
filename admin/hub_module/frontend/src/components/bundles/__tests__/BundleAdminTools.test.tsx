/**
 * Tests for BundleSettingsPanel Data Views / Admin Actions tabs, CommunityModulePage,
 * and legacy AdminTranslation / AdminAIResearcherConfig redirects.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import BundleSettingsPanel from '../BundleSettingsPanel';
import CommunityModulePage from '../../../pages/community/CommunityModulePage';
import AdminTranslation from '../../../pages/admin/AdminTranslation';
import AdminAIResearcherConfig from '../../../pages/admin/AdminAIResearcherConfig';
import {
  bundleAdminApi,
  fetchBundleAdminData,
  invokeBundleAdminAction,
} from '../../../services/bundleAdminApi';

vi.mock('../../../services/bundleAdminApi', async (orig) => {
  const real = await orig<typeof import('../../../services/bundleAdminApi')>();
  return {
    ...real,
    bundleAdminApi: {
      ...real.bundleAdminApi,
      descriptor: vi.fn(),
      getConfig: vi.fn(),
      saveConfig: vi.fn(),
      history: vi.fn(),
      listMemberModules: vi.fn(),
      memberDescriptor: vi.fn(),
      fetchMemberData: vi.fn(),
      invokeMemberAction: vi.fn(),
    },
    fetchBundleAdminData: vi.fn(),
    invokeBundleAdminAction: vi.fn(),
  };
});

const CID = '00000007-0000-4000-8000-000000000000';
const APP = 'penguintechinc.waddles.music-requests';

function withClient(node: React.ReactNode, initialEntry = '/', path = '/') {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path={path} element={node} />
          <Route path="/admin/:communityId/settings/:appId" element={<div data-testid="redirected-settings" />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(bundleAdminApi.descriptor).mockResolvedValue({
    success: true,
    appId: APP,
    version: '1.0.6',
    configSchema: {
      type: 'object',
      properties: { max_queue: { type: 'integer', title: 'Max Queue', default: 100 } },
    },
    tools: [
      {
        name: 'top_stats',
        kind: 'read',
        scope: 'community:moderate',
        permitted: true,
        targetAppId: APP,
        inputSchema: {
          type: 'object',
          properties: {
            kind: { type: 'string', enum: ['artist', 'song'] },
            limit: { type: 'integer' },
          },
        },
        outputSchema: { type: 'object' },
      },
      {
        name: 'set_dj_mode',
        kind: 'action',
        scope: 'community:moderate',
        permitted: true,
        targetAppId: APP,
        inputSchema: {
          type: 'object',
          properties: { enabled: { type: 'boolean', title: 'DJ Enabled' } },
          required: ['enabled'],
        },
        outputSchema: { type: 'object' },
      },
    ],
  });
  vi.mocked(bundleAdminApi.getConfig).mockResolvedValue({
    success: true,
    appId: APP,
    version: 1,
    config: { max_queue: 100 },
    updatedBy: 1,
    createdAt: null,
  });
  vi.mocked(bundleAdminApi.history).mockResolvedValue([]);
  vi.mocked(fetchBundleAdminData).mockResolvedValue({
    success: true,
    result: { entries: [{ name: 'Daft Punk', plays: 4 }] },
    nextCursor: 'cursor-2',
  });
  vi.mocked(invokeBundleAdminAction).mockResolvedValue({
    success: true,
    result: { enabled: true },
  });
  vi.mocked(bundleAdminApi.listMemberModules).mockResolvedValue([
    {
      appId: APP,
      version: '1.0.6',
      title: 'Music Requests',
      description: 'Browse queue and request tracks.',
      icon: 'musical-note',
      category: 'music',
      toolCount: 2,
    },
  ]);
  vi.mocked(bundleAdminApi.memberDescriptor).mockResolvedValue({
    success: true,
    appId: APP,
    version: '1.0.6',
    userPage: {
      title: 'Music Requests',
      description: 'Browse queue and request tracks.',
      icon: 'musical-note',
      category: 'music',
    },
    publicConfig: { max_per_user: 3 },
    tools: [
      {
        name: 'requests',
        kind: 'read',
        description: 'Upcoming tracks',
        targetAppId: APP,
        inputSchema: { type: 'object', properties: { limit: { type: 'integer' } } },
      },
      {
        name: 'request_song',
        kind: 'action',
        description: 'Add a song',
        targetAppId: APP,
        inputSchema: {
          type: 'object',
          properties: { title: { type: 'string', title: 'Song Title' } },
          required: ['title'],
        },
      },
    ],
  });
  vi.mocked(bundleAdminApi.fetchMemberData).mockResolvedValue({
    success: true,
    result: { entries: [{ title: 'Around the World' }] },
  });
  vi.mocked(bundleAdminApi.invokeMemberAction).mockResolvedValue({
    success: true,
    result: { queued: true },
  });
});

describe('BundleSettingsPanel admin_tools tabs', () => {
  it('renders Data Views table with filter/pagination and Admin Actions form', async () => {
    withClient(
      <BundleSettingsPanel communityId={CID} appId={APP} canEdit={true} onClose={vi.fn()} />,
    );

    fireEvent.click(await screen.findByRole('tab', { name: 'Data Views (1)' }));
    expect(await screen.findByText('Daft Punk')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Kind'), { target: { value: 'artist' } });
    fireEvent.click(screen.getByRole('button', { name: 'Apply' }));
    await waitFor(() =>
      expect(fetchBundleAdminData).toHaveBeenCalledWith(CID, APP, 'top_stats', {
        limit: 25,
        args: { kind: 'artist' },
      }),
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Next page' }));
    await waitFor(() =>
      expect(fetchBundleAdminData).toHaveBeenCalledWith(CID, APP, 'top_stats', {
        limit: 25,
        cursor: 'cursor-2',
        args: { kind: 'artist' },
      }),
    );

    fireEvent.click(screen.getByRole('tab', { name: 'Admin Actions (1)' }));
    fireEvent.click(await screen.findByLabelText(/DJ Enabled/));
    fireEvent.click(screen.getByRole('button', { name: 'Execute' }));
    await waitFor(() =>
      expect(invokeBundleAdminAction).toHaveBeenCalledWith(CID, APP, 'set_dj_mode', {
        enabled: true,
      }),
    );
    expect(await screen.findByText('Action succeeded.')).toBeInTheDocument();
  });
});

describe('CommunityModulePage', () => {
  it('renders module index cards', async () => {
    withClient(<CommunityModulePage />, `/community/${CID}/modules`, '/community/:communityId/modules');
    expect(await screen.findByText('Music Requests')).toBeInTheDocument();
    expect(screen.getByText('Browse queue and request tracks.')).toBeInTheDocument();
  });

  it('renders module detail with public config, data view, and action form', async () => {
    withClient(
      <CommunityModulePage />,
      `/community/${CID}/modules/${APP}`,
      '/community/:communityId/modules/:appId',
    );
    expect(await screen.findByText('Around the World')).toBeInTheDocument();
    expect(screen.getByText('max per user')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/Song Title/), { target: { value: 'One More Time' } });
    fireEvent.click(screen.getByRole('button', { name: 'Execute' }));
    await waitFor(() =>
      expect(bundleAdminApi.invokeMemberAction).toHaveBeenCalledWith(CID, APP, 'request_song', {
        title: 'One More Time',
      }),
    );
    expect(await screen.findByText('Action succeeded.')).toBeInTheDocument();
  });
});

describe('Legacy bundle-superseded admin redirects', () => {
  it('AdminTranslation redirects to translate bundle settings', async () => {
    withClient(<AdminTranslation />, `/admin/${CID}/translation`, '/admin/:communityId/translation');
    expect(await screen.findByTestId('redirected-settings')).toBeInTheDocument();
  });

  it('AdminAIResearcherConfig redirects to ai-teammates bundle settings', async () => {
    withClient(
      <AdminAIResearcherConfig />,
      `/admin/${CID}/ai-config`,
      '/admin/:communityId/ai-config',
    );
    expect(await screen.findByTestId('redirected-settings')).toBeInTheDocument();
  });
});
