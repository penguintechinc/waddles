/**
 * Regression tests for AdminInteractionChannels (Q5): snake_case channel normalization, single
 * Channel Type dropdown (disabled on edit), broadcast helper copy, Role Permissions array <-> grid
 * roundtrip, and structured error extraction.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import AdminInteractionChannels from '../AdminInteractionChannels';
import { adminApi, channelPermissionsApi, interactionApi, rolesApi } from '../../../services/api';

vi.mock('../../../services/api', () => ({
  interactionApi: {
    getChannels: vi.fn(),
    createChannel: vi.fn(),
    updateChannel: vi.fn(),
    deleteChannel: vi.fn(),
  },
  channelPermissionsApi: {
    getOverrides: vi.fn(),
    updateOverrides: vi.fn(),
  },
  rolesApi: {
    list: vi.fn(),
  },
  adminApi: {
    getSettings: vi.fn(),
    updateSettings: vi.fn(),
  },
}));

function mount() {
  return render(
    <MemoryRouter initialEntries={['/admin/comm-1/interaction-channels']}>
      <Routes>
        <Route path="/admin/:communityId/interaction-channels" element={<AdminInteractionChannels />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  adminApi.getSettings.mockResolvedValue({ data: { settings: { channelCreationPolicy: 'admin_only' } } });
  rolesApi.list.mockResolvedValue({
    data: {
      roles: [
        { id: 'role-member', name: 'member', display_name: 'Member', priority: 10 },
      ],
    },
  });
  channelPermissionsApi.getOverrides.mockResolvedValue({
    data: {
      overrides: [
        {
          community_role_id: 'role-member',
          grant_scopes: ['channels:read'],
          deny_scopes: ['channels:send_chat'],
          scope: 'permanent',
        },
      ],
    },
  });
  channelPermissionsApi.updateOverrides.mockResolvedValue({ data: { success: true } });
});

describe('AdminInteractionChannels', () => {
  it('groups snake_case channels returned by hub-api', async () => {
    interactionApi.getChannels.mockResolvedValue({
      data: {
        channels: [
          { id: 'ch-1', name: 'lobby', channel_type: 'chat', is_broadcast: true, sort_order: 1 },
          { id: 'ch-2', name: 'stage', channel_type: 'voice', allow_ad_hoc_voice: true, sort_order: 2 },
        ],
      },
    });

    mount();

    expect(await screen.findByText('lobby')).toBeInTheDocument();
    expect(screen.getByText('stage')).toBeInTheDocument();
    expect(screen.getByText('Broadcast')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Chat' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Voice' })).toBeInTheDocument();
  });

  it('shows a single Channel Type control, derives chat/voice on create, and disables type on edit', async () => {
    interactionApi.getChannels.mockResolvedValue({
      data: {
        channels: [{ id: 'ch-1', name: 'general', channel_type: 'chat', is_broadcast: false, sort_order: 0 }],
      },
    });
    interactionApi.createChannel.mockResolvedValue({ data: { channel: { id: 'ch-2' } } });

    mount();
    await screen.findByText('general');

    fireEvent.click(screen.getByRole('button', { name: /Create Channel/ }));
    expect(screen.queryByText('Capabilities')).not.toBeInTheDocument();
    expect(screen.getByText(/Members can read\/listen; only admins and moderators can post or speak/)).toBeInTheDocument();
    expect(screen.queryByLabelText('Allow ad-hoc voice rooms')).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'hangout' } });
    fireEvent.change(screen.getByTestId('channel-type-select'), { target: { value: 'voice' } });
    fireEvent.click(screen.getByLabelText('Allow ad-hoc voice rooms'));
    fireEvent.click(screen.getByLabelText(/Read-only \(announcements\)/));
    fireEvent.submit(screen.getByTestId('channel-type-select').closest('form'));

    await waitFor(() =>
      expect(interactionApi.createChannel).toHaveBeenCalledWith('comm-1', {
        name: 'hangout',
        channel_type: 'voice',
        description: '',
        sort_order: 0,
        allow_ad_hoc_voice: true,
        has_chat: false,
        has_voice: true,
        is_broadcast: true,
      }),
    );

    fireEvent.click(screen.getByTitle('Edit channel'));
    expect(screen.getByTestId('channel-type-select')).toBeDisabled();
    expect(screen.getByText(/Channel type cannot be changed after creation/)).toBeInTheDocument();
  });

  it('maps role permission override arrays into the grid and saves in hub-api array shape', async () => {
    interactionApi.getChannels.mockResolvedValue({
      data: {
        channels: [{ id: 'ch-1', name: 'general', channel_type: 'chat' }],
      },
    });

    mount();
    await screen.findByText('general');

    fireEvent.click(screen.getByTitle('Toggle permissions'));
    const readCell = await screen.findByTitle(/member — channels:read: grant/);
    const speakCell = screen.getByTitle(/member — channels:speak: inherit/);
    expect(readCell).toHaveTextContent('✓');

    // Cycle speak: inherit -> grant
    fireEvent.click(speakCell);
    const permsPanel = screen.getByText('Role Permissions').closest('div.mt-3');
    fireEvent.click(within(permsPanel).getByRole('button', { name: 'Save' }));

    await waitFor(() =>
      expect(channelPermissionsApi.updateOverrides).toHaveBeenCalledWith('comm-1', 'ch-1', [
        {
          communityRoleId: 'role-member',
          grantScopes: ['channels:read', 'channels:speak'],
          denyScopes: ['channels:send_chat'],
          scope: 'permanent',
        },
      ]),
    );
  });

  it('surfaces structured error envelopes via getErrorMessage', async () => {
    interactionApi.getChannels.mockRejectedValue({
      response: { status: 500, data: { error: { code: 'DB_ERR', message: 'Channels query failed' } } },
    });

    mount();
    expect(await screen.findByText('Channels query failed')).toBeInTheDocument();
  });
});
