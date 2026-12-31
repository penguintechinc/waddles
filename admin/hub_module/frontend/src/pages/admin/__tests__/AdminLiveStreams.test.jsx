import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import AdminLiveStreams from '../AdminLiveStreams';
import { adminApi } from '../../../services/api';

vi.mock('../../../services/api', () => ({
  adminApi: {
    getStreamConfig: vi.fn(),
    createStreamConfig: vi.fn(),
    regenerateStreamKey: vi.fn(),
    getStreamPresets: vi.fn(),
    getStreamDestinations: vi.fn(),
    addStreamDestination: vi.fn(),
    updateStreamDestination: vi.fn(),
    testStreamDestination: vi.fn(),
    removeStreamDestination: vi.fn(),
    toggleStreamForceCut: vi.fn(),
    authorizeStreamDestinationOAuth: vi.fn(),
    selectYoutubeStreamDestination: vi.fn(),
    importYoutubeStreamDestination: vi.fn(),
    getStreamStatus: vi.fn(),
  },
}));

const CID = '00000007-0000-4000-8000-000000000000';

const PRESETS = {
  success: true,
  youtube_import_available: true,
  platforms: [
    {
      platform: 'twitch',
      platform_code: 1,
      display_name: 'Twitch',
      endpoint_mode: 'catalog',
      oauth_autofill_supported: true,
      oauth_configured: true,
      recommended_url: 'rtmps://iad05.contribute.live-video.net:443/app',
      url_placeholder: 'rtmps://live.twitch.tv:443/app',
      help_url: 'https://dashboard.twitch.tv/settings/stream',
      notes: 'Select a Twitch ingest server.',
      source: 'live',
      servers: [
        {
          id: 'twitch-iad',
          label: 'US East: Ashburn, VA',
          region: 'US East',
          url: 'rtmps://iad05.contribute.live-video.net:443/app',
          recommended: true,
          protocol: 'rtmps',
        },
        {
          id: 'twitch-fra',
          label: 'Europe: Frankfurt',
          region: 'Europe',
          url: 'rtmps://fra05.contribute.live-video.net:443/app',
          recommended: false,
          protocol: 'rtmps',
        },
      ],
    },
    {
      platform: 'youtube',
      platform_code: 2,
      display_name: 'YouTube',
      endpoint_mode: 'static',
      oauth_autofill_supported: true,
      oauth_configured: true,
      recommended_url: 'rtmps://a.rtmps.youtube.com:443/live2',
      url_placeholder: 'rtmps://a.rtmps.youtube.com:443/live2',
      help_url: 'https://studio.youtube.com/',
      notes: 'Connect YouTube.',
      source: 'static',
      servers: [
        {
          id: 'yt-primary',
          label: 'Primary YouTube Ingest (RTMPS)',
          region: 'Global',
          url: 'rtmps://a.rtmps.youtube.com:443/live2',
          recommended: true,
          protocol: 'rtmps',
        },
      ],
    },
    {
      platform: 'kick',
      platform_code: 4,
      display_name: 'Kick',
      endpoint_mode: 'template_manual',
      oauth_autofill_supported: false,
      oauth_configured: false,
      recommended_url: null,
      url_placeholder: 'rtmps://fa723fc1b171.global-contribute.live-video.net:443/app',
      help_url: 'https://kick.com/dashboard/settings/stream',
      notes: 'Copy your URL from Kick Creator Dashboard.',
      source: 'static',
      servers: [],
    },
  ],
};

function renderPage() {
  return render(
    <MemoryRouter initialEntries={[`/admin/${CID}/live-streaming`]}>
      <Routes>
        <Route path="/admin/:communityId/live-streaming" element={<AdminLiveStreams />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('AdminLiveStreams', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    adminApi.getStreamConfig.mockResolvedValue({
      data: {
        config: {
          enabled: true,
          ingest_url: 'rtmp://ingest.example/live',
          stream_key_set: true,
          stream_key_fingerprint: 'abcd1234',
        },
      },
    });
    adminApi.getStreamPresets.mockResolvedValue({ data: PRESETS });
    adminApi.getStreamDestinations.mockResolvedValue({
      data: {
        destinations: [
          {
            id: 'dest-1',
            platform: 'twitch',
            rtmp_url: 'rtmps://iad05.contribute.live-video.net:443',
            max_resolution: '1080p',
            enabled: true,
            force_cut: false,
            key_reentry_required: true,
            last_result_code: 1,
            last_checked_at: '2026-12-01T12:00:00Z',
          },
        ],
      },
    });
    adminApi.getStreamStatus.mockResolvedValue({
      data: {
        status: {
          is_streaming: true,
          started_at: '2026-12-01T11:00:00Z',
          transcode_applied: true,
          destinations_enabled: 2,
        },
      },
    });
  });

  afterEach(() => vi.restoreAllMocks());

  it('renders real StreamStatusDTO fields, key_reentry_required banner, and destination actions', async () => {
    adminApi.updateStreamDestination.mockResolvedValue({ data: { success: true } });
    adminApi.testStreamDestination.mockResolvedValue({
      data: { success: true, result: { destination_id: 'dest-1', result_code: 1, message: 'Destination accepted the connection' } },
    });

    renderPage();

    expect(await screen.findByText(/Key re-entry required/)).toBeInTheDocument();
    const statusCard = screen.getByTestId('stream-status-card');
    expect(within(statusCard).getByText('Live')).toBeInTheDocument();
    expect(within(statusCard).getByText('Active')).toBeInTheDocument();
    expect(within(statusCard).getByText('2')).toBeInTheDocument();
    expect(statusCard).not.toHaveTextContent('kbps');
    expect(statusCard).not.toHaveTextContent('Viewers');

    fireEvent.click(screen.getByRole('button', { name: 'Disable twitch destination' }));
    await waitFor(() => {
      expect(adminApi.updateStreamDestination).toHaveBeenCalledWith(CID, 'dest-1', { enabled: false });
    });

    fireEvent.click(screen.getByRole('button', { name: 'Test twitch connection' }));
    expect(await screen.findByText('Destination accepted the connection')).toBeInTheDocument();
    expect(adminApi.testStreamDestination).toHaveBeenCalledWith(CID, 'dest-1');
  });

  it('surfaces 403 FEATURE_DISABLED clearly instead of an empty list', async () => {
    adminApi.getStreamDestinations.mockRejectedValue({
      response: { status: 403, data: { error: { code: 'FEATURE_DISABLED', message: 'Relay disabled' } } },
    });
    renderPage();
    expect(await screen.findByTestId('relay-disabled-notice')).toHaveTextContent('Relay disabled');
    expect(screen.queryByRole('button', { name: 'Add Destination' })).not.toBeInTheDocument();
  });

  it('surfaces 402 RELAY_DESTINATION_CAP_REACHED clearly on toggle', async () => {
    adminApi.getStreamDestinations.mockResolvedValue({
      data: {
        destinations: [
          {
            id: 'dest-2',
            platform: 'youtube',
            rtmp_url: 'rtmps://a.rtmps.youtube.com:443',
            max_resolution: '1080p',
            enabled: false,
            force_cut: false,
            key_reentry_required: false,
            last_result_code: null,
            last_checked_at: null,
          },
        ],
      },
    });
    adminApi.updateStreamDestination.mockRejectedValue({
      response: {
        status: 402,
        data: { error: { code: 'RELAY_DESTINATION_CAP_REACHED', message: 'Free cap reached' } },
      },
    });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Enable youtube destination' }));
    expect(await screen.findByTestId('relay-cap-notice')).toHaveTextContent('Free cap reached');
  });

  it('supports Twitch preset search, Kick help link + RTMPS warning, and YouTube multi-stream import picker', async () => {
    adminApi.importYoutubeStreamDestination.mockResolvedValue({
      data: {
        success: true,
        destination: null,
        selectionToken: 'sel-tok-1',
        candidates: [
          { id: 'c1', title: 'Main Stream', server_preview: 'rtmps://a.rtmps.youtube.com:443' },
          { id: 'c2', title: 'Alt Stream', server_preview: 'rtmps://b.rtmps.youtube.com:443' },
        ],
      },
    });
    adminApi.selectYoutubeStreamDestination.mockResolvedValue({ data: { success: true } });

    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Add Destination' }));
    const dialog = await screen.findByRole('dialog');

    // Search Twitch ingest servers.
    fireEvent.change(within(dialog).getByLabelText('Ingest Server'), { target: { value: 'Frankfurt' } });
    expect(within(dialog).getByText(/Europe: Frankfurt/)).toBeInTheDocument();
    expect(within(dialog).queryByText(/Ashburn/)).not.toBeInTheDocument();

    // Switch to Kick -> Creator Dashboard link + RTMPS warning for rtmp://.
    fireEvent.change(within(dialog).getByLabelText('Platform'), { target: { value: 'kick' } });
    expect(within(dialog).getByRole('link', { name: /Open Creator Dashboard/ })).toHaveAttribute(
      'href',
      'https://kick.com/dashboard/settings/stream',
    );
    fireEvent.change(within(dialog).getByLabelText(/Server URL/), { target: { value: 'rtmp://plain.kick.example/app' } });
    expect(within(dialog).getByText(/Kick requires an encrypted rtmps:\/\//)).toBeInTheDocument();

    // Switch to YouTube -> 1-click import -> picker -> select.
    fireEvent.change(within(dialog).getByLabelText('Platform'), { target: { value: 'youtube' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Import from connected YouTube' }));
    expect(await within(dialog).findByTestId('youtube-stream-picker')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: /Alt Stream/ }));
    await waitFor(() => {
      expect(adminApi.selectYoutubeStreamDestination).toHaveBeenCalledWith(CID, {
        selectionToken: 'sel-tok-1',
        candidateId: 'c2',
        maxResolution: '1080p',
      });
    });
  });

  it('ignores cross-origin postMessage events and accepts same-origin OAuth callback', async () => {
    const popup = { closed: false };
    vi.spyOn(window, 'open').mockReturnValue(popup);
    adminApi.authorizeStreamDestinationOAuth.mockResolvedValue({
      data: { success: true, authorizeUrl: 'https://id.twitch.tv/oauth2/authorize?state=s1' },
    });

    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Add Destination' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Connect with Twitch' }));

    await waitFor(() => {
      expect(adminApi.authorizeStreamDestinationOAuth).toHaveBeenCalledWith(CID, 'twitch', {
        maxResolution: '1080p',
        ingestUrl: 'rtmps://iad05.contribute.live-video.net:443/app',
      });
    });

    // Cross-origin message must be ignored.
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: 'https://evil.example',
        data: { type: 'STREAM_DEST_OAUTH_CALLBACK', platform: 'twitch', ok: true, destinationId: 'x' },
      }),
    );
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    // Same-origin success closes modal and shows confirmation.
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        data: { type: 'STREAM_DEST_OAUTH_CALLBACK', platform: 'twitch', ok: true, destinationId: 'dest-new' },
      }),
    );
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
    expect(await screen.findByText('Twitch destination connected')).toBeInTheDocument();
  });
});
