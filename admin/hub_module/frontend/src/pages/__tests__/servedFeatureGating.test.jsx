/**
 * Pages that would otherwise show broken screens while hub-api lacks their routes render the
 * ServedFeature fallback ("not available yet") and never fire the dead calls.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import { FRONTEND_ROOT } from '../../../scripts/lib/backend-routes.mjs';
import api from '../../services/api';
import { apiClient } from '../../lib/apiClient';
import { stubHttp } from '../../test/httpStub';
import * as AuthContext from '../../contexts/AuthContext';
import { ServedFeature } from '../../components/ui';
import { UNSERVED_FEATURES } from '../../lib/unservedFeatures';
import AdminHome from '../admin/AdminHome';
import AccountSettings from '../dashboard/AccountSettings';

let http;
afterEach(() => {
  http?.restore();
  vi.restoreAllMocks();
});

function at(ui, route, path) {
  return render(
    <MemoryRouter initialEntries={[route]}>
      <Routes>
        <Route path={path} element={ui} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('App.jsx route gates', () => {
  const app = readFileSync(join(FRONTEND_ROOT, 'src/App.jsx'), 'utf8');
  const gated = [...app.matchAll(/<ServedFeature feature="([^"]+)"><(\w+) \/><\/ServedFeature>/g)].map((m) => [m[2], m[1]]);

  it('wraps every contract-gap page in a registered ServedFeature', () => {
    const byPage = Object.fromEntries(gated.map(([page, feature]) => [page, feature]));
    for (const page of ['AdminConnectedPlatforms']) {
      expect(byPage[page], `${page} must be gated`).toBeDefined();
      expect(UNSERVED_FEATURES[byPage[page]], `${page} -> ${byPage[page]} must be in unservedFeatures.json`).toBeDefined();
    }
    expect(Object.keys(UNSERVED_FEATURES).sort()).toEqual([
      'community-oauth-credentials',
      'user-oauth-credentials',
    ]);
  });

  it.each(gated)('%s renders the fallback, not the page, for %s', (_page, feature) => {
    const Boom = () => {
      throw new Error('page must not mount while its routes are unserved');
    };
    render(
      <ServedFeature feature={feature}>
        <Boom />
      </ServedFeature>,
    );
    expect(screen.getByTestId('not-available-yet')).toHaveAttribute('data-feature', feature);
  });
});

describe('AdminHome', () => {
  it('counts members, browser sources, active bundles, domains, join requests, tickets, and live activity', async () => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/admin/7/members': { pagination: { total: 12 } },
      'GET /api/v1/admin/7/browser-sources': { sources: [{}, {}] },
      'GET /api/v1/apps/community/7/activation': { bundles: [{}, {}, {}] },
      'GET /api/v1/admin/7/domains': { domains: [{ id: 1 }] },
      'GET /api/v1/admin/7/join-requests': { pagination: { total: 4 } },
      'GET /api/v1/admin/7/support/stats': { stats: { open: 5 } },
      'GET /api/v1/community/7/live-activity': { events: [] },
    });
    at(<AdminHome />, '/admin/7', '/admin/:communityId');
    expect(await screen.findByText('12')).toBeInTheDocument();
    expect(screen.getByText('3')).toBeInTheDocument();
    expect(screen.getByText('2')).toBeInTheDocument();
    expect(screen.getByText('1')).toBeInTheDocument();
    expect(screen.getByText('4')).toBeInTheDocument();
    expect(screen.getByText('5')).toBeInTheDocument();
    expect(screen.queryByTestId('not-available-yet')).not.toBeInTheDocument();
  });
});

describe('AdminHome resilience', () => {
  it('tolerates empty payloads (counts fall back to dash placeholder)', async () => {
    http = stubHttp([api, apiClient], {
      'GET /api/v1/admin/7/members': {},
      'GET /api/v1/admin/7/browser-sources': {},
      'GET /api/v1/apps/community/7/activation': {},
      'GET /api/v1/admin/7/domains': {},
      'GET /api/v1/admin/7/join-requests': {},
      'GET /api/v1/admin/7/support/stats': {},
      'GET /api/v1/community/7/live-activity': {},
    });
    at(<AdminHome />, '/admin/7', '/admin/:communityId');
    expect((await screen.findAllByText('—')).length).toBeGreaterThanOrEqual(4);
  });

  it('still renders gracefully when served calls return errors', async () => {
    http = stubHttp([api, apiClient], {});
    at(<AdminHome />, '/admin/7', '/admin/:communityId');
    expect(await screen.findByText('Community Admin')).toBeInTheDocument();
    expect(await screen.findByText('Unable to load recent live activity.')).toBeInTheDocument();
  });
});

describe('AccountSettings', () => {
  it('gates the personal OAuth credentials section and never calls /user/oauth/credentials', async () => {
    vi.spyOn(AuthContext, 'useAuth').mockReturnValue({ user: { id: 1, username: 'p', email: 'p@example.com' } });
    http = stubHttp([api, apiClient], {
      'GET /api/v1/auth/me': { success: true, user: { linkedPlatforms: [] } },
      'GET /api/v1/user/passkeys': { credentials: [] },
    });
    at(<AccountSettings />, '/dashboard/settings', '/dashboard/settings');
    await waitFor(() => expect(screen.getByTestId('not-available-yet')).toHaveAttribute('data-feature', 'user-oauth-credentials'));
    await waitFor(() => expect(http.seen.length).toBeGreaterThan(0));
    expect(http.seen.some((r) => r.url.includes('/user/oauth/credentials'))).toBe(false);
    expect(screen.queryByText('Add Credential')).not.toBeInTheDocument();
  });
});

