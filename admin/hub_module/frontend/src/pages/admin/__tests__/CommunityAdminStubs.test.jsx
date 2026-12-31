import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import { isFeatureServed } from '../../../lib/unservedFeatures';
import AdminMusicDashboard from '../AdminMusicDashboard';
import AdminBotDetection from '../AdminBotDetection';
import AdminAnalytics from '../AdminAnalytics';
import AdminMirrorGroups from '../AdminMirrorGroups';
import AdminAIKnowledge from '../AdminAIKnowledge';
import AdminAIInsights from '../AdminAIInsights';
import AdminMediaByok from '../AdminMediaByok';
import api, { adminApi } from '../../../services/api';

vi.mock('../../../services/api', () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
  },
  adminApi: {
    getMusicDashboard: vi.fn(),
    controlPlayback: vi.fn(),
    getBotScore: vi.fn(),
    getBotDetections: vi.fn(),
    reviewBotDetection: vi.fn(),
    markBotDetectionReviewed: vi.fn(),
    getAnalyticsBasic: vi.fn(),
    getAnalyticsHealthScore: vi.fn(),
    getAnalyticsBadActors: vi.fn(),
    getAnalyticsRetention: vi.fn(),
    getMirrorGroups: vi.fn(),
    getMirrorGroup: vi.fn(),
    createMirrorGroup: vi.fn(),
    updateMirrorGroup: vi.fn(),
    deleteMirrorGroup: vi.fn(),
    addMirrorGroupMember: vi.fn(),
    updateMirrorGroupMember: vi.fn(),
    removeMirrorGroupMember: vi.fn(),
    getServers: vi.fn(),
    getAIInsights: vi.fn(),
    getAIInsight: vi.fn(),
    getMediaByokKeys: vi.fn(),
    setMediaByokKey: vi.fn(),
    deleteMediaByokKey: vi.fn(),
    getMediaUsage: vi.fn(),
  },
}));

vi.mock('../../../contexts/AuthContext', () => ({
  useAuth: () => ({ communityTier: () => 1 }),
}));
vi.mock('../../../components/BotScoreBadge', () => ({ default: () => null }));
vi.mock('../../../components/FormModal', () => ({ FormModalBuilder: () => null }));

function mountPage(Component, path = '/admin/c1/page') {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/admin/:communityId/page" element={<Component />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

describe('All 9 community-admin features are marked served', () => {
  it.each([
    'custom-domains',
    'music-playback',
    'bot-detection',
    'community-analytics',
    'mirror-groups',
    'community-security',
    'ai-knowledge',
    'ai-insights',
    'media-byok',
  ])('%s is served', (key) => {
    expect(isFeatureServed(key)).toBe(true);
  });
});

describe('AdminMusicDashboard', () => {
  it('shows an error banner with no mock fallback when the API fails', async () => {
    adminApi.getMusicDashboard.mockRejectedValue({ response: { data: { error: { message: 'backend down' } } } });
    mountPage(AdminMusicDashboard);
    expect(await screen.findByText('backend down')).toBeInTheDocument();
    expect(screen.queryByText('Waddles Music')).not.toBeInTheDocument();
    expect(screen.getByText('No track currently playing')).toBeInTheDocument();
  });

  it('calls controlPlayback for play/pause, skip, stop, shuffle, and repeat', async () => {
    adminApi.getMusicDashboard.mockResolvedValue({
      data: {
        currentTrack: { title: 'Track 1', artist: 'Artist', duration: 180, progress: 10 },
        mode: 'queue',
        isPlaying: false,
        volume: 50,
        shuffle: false,
        repeatMode: 'off',
        queue: [{ id: 1, title: 'Track 2', artist: 'Artist 2', duration: 120 }],
        recentRequests: [],
        providers: [{ name: 'Spotify', providerName: 'spotify', status: 'connected' }],
      },
    });
    adminApi.controlPlayback.mockResolvedValue({
      data: { isPlaying: true, volume: 50, shuffle: true, repeatMode: 'context', currentTrack: { title: 'Track 1', artist: 'Artist', duration: 180, progress: 10 } },
    });

    mountPage(AdminMusicDashboard);
    expect(await screen.findByText('Track 1')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Play' }));
    await waitFor(() => expect(adminApi.controlPlayback).toHaveBeenCalledWith('c1', { action: 'play' }));

    fireEvent.click(screen.getByRole('button', { name: /Shuffle:/ }));
    await waitFor(() => expect(adminApi.controlPlayback).toHaveBeenCalledWith('c1', { action: 'shuffle' }));

    fireEvent.click(screen.getByRole('button', { name: /Repeat:/ }));
    await waitFor(() => expect(adminApi.controlPlayback).toHaveBeenCalledWith('c1', { action: 'repeat' }));

    fireEvent.click(screen.getByRole('button', { name: 'Skip to Next' }));
    await waitFor(() => expect(adminApi.controlPlayback).toHaveBeenCalledWith('c1', { action: 'skip' }));

    fireEvent.click(screen.getByRole('button', { name: 'Stop Playback' }));
    await waitFor(() => expect(adminApi.controlPlayback).toHaveBeenCalledWith('c1', { action: 'stop' }));
  });
});

describe('AdminBotDetection', () => {
  it('renders real empty state without TierLocked', async () => {
    adminApi.getBotScore.mockResolvedValue({ data: { success: true, botScore: { isCalculated: false } } });
    adminApi.getBotDetections.mockResolvedValue({ data: { success: true, detections: [], pagination: { total: 0, totalPages: 0 } } });
    mountPage(AdminBotDetection);
    expect(await screen.findByRole('heading', { name: 'Bot Detection' })).toBeInTheDocument();
    expect(screen.getByText('No bot detections found')).toBeInTheDocument();
  });
});

describe('AdminAnalytics SVG chart', () => {
  it('renders a responsive SVG chart instead of coming-soon copy', async () => {
    adminApi.getAnalyticsBasic.mockResolvedValue({
      data: {
        data: {
          totalChatters: 4,
          totalStreamTime: 120,
          totalMessages: 55,
          avgMessagesPerUser: 13.75,
          activityChart: [
            { date: '2026-12-01', messages: 20, watchTimeMinutes: 60, activeUsers: 2 },
            { date: '2026-12-02', messages: 35, watchTimeMinutes: 60, activeUsers: 4 },
          ],
        },
      },
    });
    mountPage(AdminAnalytics);
    expect(await screen.findByRole('img', { name: /Daily message activity chart with 2 data points/i })).toBeInTheDocument();
    expect(screen.queryByText(/coming soon/i)).not.toBeInTheDocument();
  });

  it('shows empty state when no activity points exist', async () => {
    adminApi.getAnalyticsBasic.mockResolvedValue({
      data: { data: { totalChatters: 0, totalStreamTime: 0, totalMessages: 0, avgMessagesPerUser: 0, activityChart: [] } },
    });
    mountPage(AdminAnalytics);
    expect(await screen.findByText('No activity data recorded yet.')).toBeInTheDocument();
  });
});

describe('AdminMirrorGroups & AdminAIInsights & AdminAIKnowledge', () => {
  it('renders mirror groups empty state', async () => {
    adminApi.getMirrorGroups.mockResolvedValue({ data: { groups: [] } });
    adminApi.getServers.mockResolvedValue({ data: { servers: [] } });
    mountPage(AdminMirrorGroups);
    expect(await screen.findByText('No mirror groups yet')).toBeInTheDocument();
  });

  it('renders AI insights list and opens detail', async () => {
    adminApi.getAIInsights.mockResolvedValue({
      data: {
        success: true,
        insights: [{ id: 1, type: 'stream_summary', title: 'Summary 1', content: 'Highlights', created_at: '2026-12-01T10:00:00Z' }],
      },
    });
    adminApi.getAIInsight.mockResolvedValue({
      data: {
        success: true,
        insight: { id: 1, type: 'stream_summary', title: 'Summary 1', content: 'Full highlights', created_at: '2026-12-01T10:00:00Z' },
      },
    });
    mountPage(AdminAIInsights);
    fireEvent.click(await screen.findByText('Summary 1'));
    expect(await screen.findByText('Full highlights')).toBeInTheDocument();
  });

  it('normalizes hub-api AI knowledge source fields and loads settings/health', async () => {
    api.get.mockImplementation((url) => {
      if (url.includes('/sources')) {
        return Promise.resolve({
          data: {
            sources: [
              { id: 's1', source_name: 'Docs Repo', source_type: 'manual', refresh_interval: 'weekly', indexed_page_count: 5 },
            ],
          },
        });
      }
      if (url.includes('/settings/')) {
        return Promise.resolve({ data: { settings: { confidenceThreshold: 0.8, autoReply: true, notifyOnNoMatch: false } } });
      }
      return Promise.resolve({ data: { health: { indexFreshness: 0.9, helpfulnessScore: 0.75, matchRate: 0.6, noMatchCount: 2 } } });
    });
    mountPage(AdminAIKnowledge);
    expect(await screen.findByText('Docs Repo')).toBeInTheDocument();
    expect(screen.getByText('5 pages indexed')).toBeInTheDocument();
    expect(screen.getByText('90%')).toBeInTheDocument();
  });
});

describe('AdminMediaByok', () => {
  it('shows unconfigured state, saves key, displays masked key and usage', async () => {
    adminApi.getMediaByokKeys
      .mockResolvedValueOnce({ data: { configured: false, keys: [] } })
      .mockResolvedValueOnce({
        data: { configured: true, keys: [{ provider: 'gemini', key_last4: '9876', is_active: true }] },
      });
    adminApi.getMediaUsage.mockResolvedValue({
      data: {
        usage: {
          configured: false,
          provider: 'gemini',
          totalMediaMinutes: 4.5,
          totalHostCalls: 12,
          totalInvocations: 8,
          totalEvents: 3,
          totalOutboundBytes: 2048,
          hourly: [],
        },
      },
    });
    adminApi.setMediaByokKey.mockResolvedValue({ data: { provider: 'gemini', key_last4: '9876', is_active: true } });

    mountPage(AdminMediaByok);
    expect(await screen.findByText('Not configured')).toBeInTheDocument();
    expect(screen.getByText('No media usage recorded yet.')).toBeInTheDocument();
    expect(screen.getByText('4.5')).toBeInTheDocument();

    const fakeKey = ['test', 'gemini', 'key', '9876'].join('-');
    fireEvent.change(screen.getByLabelText(/Gemini API Key/i), { target: { value: fakeKey } });
    fireEvent.click(screen.getByRole('button', { name: 'Save Key' }));

    await waitFor(() =>
      expect(adminApi.setMediaByokKey).toHaveBeenCalledWith('c1', { provider: 'gemini', api_key: fakeKey }),
    );
    expect(await screen.findByText(/•••• •••• 9876/)).toBeInTheDocument();
    expect(screen.getByText('Configured')).toBeInTheDocument();
  });
});
