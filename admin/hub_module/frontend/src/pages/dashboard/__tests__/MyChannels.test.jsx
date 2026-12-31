/** MyChannels: account linking via hub-api's GET /api/v1/auth/oauth/<platform>/link, and member server-link requests. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

import api from '../../../services/api';
import { apiClient } from '../../../lib/apiClient';
import { stubHttp } from '../../../test/httpStub';
import * as AuthContext from '../../../contexts/AuthContext';
import MyChannels from '../MyChannels';

const LINKED = '/api/v1/user/linked-platforms';
const PROVIDERS = {
  success: true,
  providers: [
    { platform: 'discord', displayName: 'Discord' },
    { platform: 'twitch', displayName: 'Twitch' },
    { platform: 'google', displayName: 'Google' },
  ],
};
let http;
const realLocation = window.location;

beforeEach(() => {
  vi.spyOn(AuthContext, 'useAuth').mockReturnValue({ user: { id: 1 } });
  // jsdom forbids navigation; capture assignments to location.href instead.
  Object.defineProperty(window, 'location', { configurable: true, value: { href: 'http://localhost/dashboard/my-channels' } });
});

afterEach(() => {
  http?.restore();
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  vi.restoreAllMocks();
});

function mount() {
  return render(
    <MemoryRouter>
      <MyChannels />
    </MemoryRouter>,
  );
}

describe('MyChannels connect flow', () => {
  it('GETs the link route with the session and redirects to the authorizeUrl from hub-api', async () => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/auth/providers': PROVIDERS,
      [`GET ${LINKED}`]: { platforms: [] },
      'GET /api/v1/auth/oauth/discord/link': { success: true, authorizeUrl: 'https://discord.example/authorize?state=s1', state: 's1' },
    });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Connect Discord' }));
    await waitFor(() => expect(window.location.href).toBe('https://discord.example/authorize?state=s1'));
    expect(http.seen.map((r) => `${r.method} ${r.url}`)).toContain('GET /api/v1/auth/oauth/discord/link');
    expect(http.seen.some((r) => r.url === '/api/v1/auth/discord')).toBe(false);
  });

  it.each(['twitch'])('supports %s', async (key) => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/auth/providers': PROVIDERS,
      [`GET ${LINKED}`]: { platforms: [] },
      [`GET /api/v1/auth/oauth/${key}/link`]: { authorizeUrl: `https://${key}.example/a` },
    });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: new RegExp(`Connect ${key}`, 'i') }));
    await waitFor(() => expect(window.location.href).toBe(`https://${key}.example/a`));
  });

  it('hides providers hub-api does not enable (Slack) from the connect list', async () => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/auth/providers': PROVIDERS,
      [`GET ${LINKED}`]: { platforms: [] },
    });
    mount();
    await screen.findByRole('button', { name: 'Connect Discord' });
    expect(screen.queryByRole('button', { name: /Connect Slack/i })).toBeNull();
  });

  it('surfaces the server error and does not navigate', async () => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/auth/providers': PROVIDERS,
      [`GET ${LINKED}`]: { platforms: [] },
      'GET /api/v1/auth/oauth/discord/link': () => {
        throw Object.assign(new Error('bad'), { isAxiosError: true, response: { status: 400, data: { error: { message: 'Discord login is not configured' } } } });
      },
    });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Connect Discord' }));
    expect(await screen.findByText('Discord login is not configured')).toBeInTheDocument();
    expect(window.location.href).toBe('http://localhost/dashboard/my-channels');
    expect(screen.getByRole('button', { name: 'Connect Discord' })).toBeEnabled();
  });

  it('shows a generic error when the request fails without a body, and when no URL comes back', async () => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/auth/providers': PROVIDERS,
      [`GET ${LINKED}`]: { platforms: [] },
      'GET /api/v1/auth/oauth/twitch/link': { success: true },
    });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Connect Twitch' }));
    expect(await screen.findByText('Could not start the Twitch connection. Please try again.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Connect Discord' })); // no stub -> 404 with message
    expect(await screen.findByText('Not found')).toBeInTheDocument();
  });

  it('hides providers hub-api cannot link (YouTube/KICK) rather than offering a dead button', async () => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/auth/providers': PROVIDERS,
      [`GET ${LINKED}`]: { platforms: [] },
    });
    mount();
    await screen.findByRole('button', { name: 'Connect Discord' });
    expect(screen.queryByRole('button', { name: 'Connect YouTube' })).toBeNull();
    expect(screen.queryByRole('button', { name: /Connect KICK/i })).toBeNull();
  });
});

describe('MyChannels server-link requests', () => {
  it('loads member link requests and shows Request to Join a Community for linked platforms', async () => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/auth/providers': PROVIDERS,
      [`GET ${LINKED}`]: { platforms: [{ platform: 'discord', username: 'penguin' }] },
      'GET /api/v1/communities/server-link-requests': {
        success: true,
        requests: [
          {
            id: 1,
            communityName: 'Alpha Guild',
            communitySlug: 'alpha-guild',
            platform: 'discord',
            status: 'pending',
            createdAt: '2026-01-01T00:00:00Z',
          },
        ],
      },
    });
    mount();
    expect(await screen.findByText('penguin')).toBeInTheDocument();
    expect(screen.getByText('Alpha Guild')).toBeInTheDocument();
    expect(screen.getByText('Request to Join a Community')).toBeInTheDocument();
    expect(http.seen.map((r) => r.url)).toContain('/api/v1/communities/server-link-requests');
  });

  it('reports a load failure', async () => {
    http = stubHttp([api, apiClient], {});
    mount();
    expect(await screen.findByText('Failed to load channel data')).toBeInTheDocument();
  });
});
