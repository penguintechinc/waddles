/**
 * Tests covering all 3 tabs of AdminStreamOverlays (Q8):
 * - Tab 1: masks `?key=<64-hex>` and `/<64-hex>`, reads `stats.total_access_count`, shows Retry on load failure
 * - Tab 2: OverlayBuilderTab renders widgets and reads `{ error: { message } }` object errors cleanly
 * - Tab 3: shows non-402 errors, masks keys by default with show/hide toggle, confirms shared-key regenerate and refreshes Tab 1, awaits clipboard copy
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import AdminStreamOverlays from '../AdminStreamOverlays';
import { adminApi } from '../../../services/api';

vi.mock('../../../services/api', () => ({
  adminApi: {
    getOverlay: vi.fn(),
    getOverlayStats: vi.fn(),
    updateOverlay: vi.fn(),
    rotateOverlayKey: vi.fn(),
    getBrowserSources: vi.fn(),
    regenerateBrowserSources: vi.fn(),
    getOverlayLayout: vi.fn(),
    getOverlayWidgets: vi.fn(),
    addOverlayComponent: vi.fn(),
    updateOverlayComponent: vi.fn(),
    removeOverlayComponent: vi.fn(),
    clearOverlayLayout: vi.fn(),
    setOverlayCanvas: vi.fn(),
  },
}));

const KEY = 'a'.repeat(64);
const OVERLAY_URL = `https://overlay.example.test/0123456789abcdef/alert_box?key=${KEY}`;

function mount() {
  return render(
    <MemoryRouter initialEntries={['/admin/comm-1/overlays']}>
      <Routes>
        <Route path="/admin/:communityId/overlays" element={<AdminStreamOverlays />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(console, 'error').mockImplementation(() => {});
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
    configurable: true,
  });
  adminApi.getOverlay.mockResolvedValue({
    data: {
      overlay: {
        id: 1,
        community_id: 'comm-1',
        overlay_key: KEY,
        is_active: true,
        overlayUrl: OVERLAY_URL,
      },
    },
  });
  adminApi.getOverlayStats.mockResolvedValue({
    data: { stats: { total_access_count: 42, daily: [{ date: '2026-01-01', access_count: 5, unique_ips: 2 }] } },
  });
  adminApi.getBrowserSources.mockResolvedValue({
    data: {
      sources: [
        { sourceType: 'ticker', url: `https://overlay.example.test/0123456789abcdef/ticker?key=${KEY}` },
      ],
    },
  });
  adminApi.regenerateBrowserSources.mockResolvedValue({ data: { success: true } });
  adminApi.getOverlayLayout.mockResolvedValue({
    data: { layout: { canvas: { resolution: '1080p', width: 1920, height: 1080 }, components: [] } },
  });
  adminApi.getOverlayWidgets.mockResolvedValue({
    data: {
      widgets: [
        {
          widget_id: 'alert_box',
          bundle_app_id: 'penguintechinc.waddles.presentation',
          display_name: 'Alert Box',
          description: 'Stream alerts',
          category: 'alerts',
          default_width: 600,
          default_height: 220,
        },
      ],
    },
  });
});

describe('AdminStreamOverlays', () => {
  it('Tab 1 masks query-param keys and reads total_access_count', async () => {
    mount();
    expect(await screen.findByText('42')).toBeInTheDocument();
    expect(screen.queryByText(OVERLAY_URL)).not.toBeInTheDocument();
    expect(screen.getByText(/alert_box\?key=aaaaaaaa•••/)).toBeInTheDocument();

    fireEvent.click(screen.getByTitle('Show key'));
    expect(screen.getByText(OVERLAY_URL)).toBeInTheDocument();
  });

  it('Tab 1 shows error alert with Retry button when overlay load fails', async () => {
    adminApi.getOverlay.mockRejectedValueOnce({
      response: { status: 500, data: { error: { code: 'ERR', message: 'Overlay DB unavailable' } } },
    });

    mount();
    expect(await screen.findByText('Overlay DB unavailable')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Retry' }).length).toBeGreaterThanOrEqual(1);

    fireEvent.click(screen.getAllByRole('button', { name: 'Retry' })[0]);
    expect(await screen.findByText('Active')).toBeInTheDocument();
  });

  it('Tab 2 loads built-in widgets and extracts structured object errors cleanly', async () => {
    mount();
    await screen.findByText('42');
    fireEvent.click(screen.getByRole('button', { name: 'Overlay Builder' }));
    expect(await screen.findByText('Alert Box')).toBeInTheDocument();

    adminApi.addOverlayComponent.mockRejectedValueOnce({
      response: { status: 400, data: { error: { code: 'BAD_GEOM', message: 'Widget out of bounds' } } },
    });
    fireEvent.click(screen.getByRole('button', { name: /Add to Canvas/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Widget out of bounds');
  });

  it('Tab 3 shows non-402 errors, masks keys by default, confirms regenerate and reloads Tab 1', async () => {
    adminApi.getBrowserSources.mockRejectedValueOnce({
      response: { status: 503, data: { error: { code: 'UNAVAILABLE', message: 'Sources offline' } } },
    });

    mount();
    await screen.findByText('42');
    fireEvent.click(screen.getByRole('button', { name: 'Individual Sources' }));
    expect(await screen.findByText('Sources offline')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    const input = await screen.findByLabelText('Ticker browser source URL');
    expect(input.value).not.toContain(KEY);

    fireEvent.click(screen.getByLabelText('Show Ticker key'));
    expect(input.value).toContain(KEY);

    fireEvent.click(screen.getByRole('button', { name: 'Copy' }));
    await waitFor(() =>
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
        `https://overlay.example.test/0123456789abcdef/ticker?key=${KEY}`,
      ),
    );

    const callsBeforeRegen = adminApi.getOverlay.mock.calls.length;
    fireEvent.click(screen.getByLabelText('Regenerate Ticker URL'));
    expect(screen.getByRole('dialog')).toHaveTextContent(/share one overlay key/i);
    fireEvent.click(screen.getByRole('button', { name: 'Regenerate Key' }));

    await waitFor(() => expect(adminApi.regenerateBrowserSources).toHaveBeenCalledWith('comm-1', 'ticker'));
    await waitFor(() => expect(adminApi.getOverlay.mock.calls.length).toBe(callsBeforeRegen + 1));
  });
});
