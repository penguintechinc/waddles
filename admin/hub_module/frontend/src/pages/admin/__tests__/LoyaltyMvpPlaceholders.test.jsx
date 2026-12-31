/**
 * Tests for LoyaltyGiveaways, LoyaltyGames, and LoyaltyGear admin pages.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { useCommunityScopes } from '../../../hooks/useCommunityScopes';
import { bundleActivationApi } from '../../../services/bundleActivationApi';
import { bundleAdminApi } from '../../../services/bundleAdminApi';
import { loyaltyShopApi } from '../../../services/loyaltyShopApi';
import LoyaltyGames from '../LoyaltyGames';
import LoyaltyGear from '../LoyaltyGear';
import LoyaltyGiveaways from '../LoyaltyGiveaways';

vi.mock('../../../hooks/useCommunityScopes', () => ({ useCommunityScopes: vi.fn() }));
vi.mock('../../../services/bundleActivationApi', () => ({
  bundleActivationApi: { list: vi.fn(), accessGrants: vi.fn(), activate: vi.fn() },
}));
vi.mock('../../../services/bundleAdminApi', async (orig) => {
  const real = await orig();
  return {
    ...real,
    bundleAdminApi: {
      ...real.bundleAdminApi,
      descriptor: vi.fn(),
      getConfig: vi.fn(),
      saveConfig: vi.fn(),
      history: vi.fn(),
    },
  };
});
vi.mock('../../../services/loyaltyShopApi', () => ({
  loyaltyShopApi: {
    listItems: vi.fn(),
    createItem: vi.fn(),
    updateItem: vi.fn(),
    deleteItem: vi.fn(),
    listRedemptions: vi.fn(),
  },
}));

const CID = '00000007-0000-4000-8000-000000000000';

function mount(element, routePath, entry) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path={routePath} element={element} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  const held = new Set(['bundles.admin:moderate', 'bundles.admin:admin']);
  vi.mocked(useCommunityScopes).mockReturnValue({
    scopes: held,
    has: (s) => held.has(s),
    hasAny: (...wanted) => wanted.some((s) => held.has(s)),
    isLoading: false,
    error: null,
    membership: undefined,
  });
  vi.mocked(bundleActivationApi.list).mockResolvedValue([
    {
      appId: 'penguintechinc.waddles.giveaway',
      communityId: CID,
      tenantId: 1,
      versionId: 1,
      version: '1.0.9',
      activatedAt: null,
    },
  ]);
  vi.mocked(bundleActivationApi.accessGrants).mockResolvedValue({
    success: true,
    requestedIds: [],
    approvedIds: [],
    dangerousIds: [],
    tableAccess: [],
  });
  vi.mocked(bundleActivationApi.activate).mockResolvedValue({
    success: true,
    message: 'activated',
  });
  vi.mocked(bundleAdminApi.descriptor).mockResolvedValue({
    success: true,
    appId: 'penguintechinc.waddles.giveaway',
    version: '1.0.9',
    configSchema: {
      type: 'object',
      properties: { enabled: { type: 'boolean', title: 'Enabled', default: true } },
    },
    tools: [],
  });
  vi.mocked(bundleAdminApi.getConfig).mockResolvedValue({
    success: true,
    appId: 'penguintechinc.waddles.giveaway',
    version: 1,
    config: { enabled: true },
    updatedBy: 1,
    createdAt: null,
  });
  vi.mocked(bundleAdminApi.history).mockResolvedValue([]);
  vi.mocked(loyaltyShopApi.listItems).mockResolvedValue([
    {
      id: 5,
      community_id: CID,
      sku: 'mug-01',
      name: 'Waddles Mug',
      description: 'Ceramic',
      cost: 250,
      stock: 4,
      enabled: true,
      requires_mod_approval: false,
    },
  ]);
  vi.mocked(loyaltyShopApi.createItem).mockResolvedValue({
    id: 6,
    community_id: CID,
    sku: 'hat-01',
    name: 'Waddles Hat',
    description: null,
    cost: 150,
    stock: null,
    enabled: true,
    requires_mod_approval: false,
  });
  vi.mocked(loyaltyShopApi.updateItem).mockResolvedValue({
    id: 5,
    community_id: CID,
    sku: 'mug-01',
    name: 'Waddles Mug',
    description: 'Ceramic',
    cost: 250,
    stock: 4,
    enabled: false,
    requires_mod_approval: false,
  });
  vi.mocked(loyaltyShopApi.deleteItem).mockResolvedValue({ success: true, deleted_id: 5 });
  vi.mocked(loyaltyShopApi.listRedemptions).mockResolvedValue([
    {
      id: 1,
      community_id: CID,
      item_id: 5,
      item_name: 'Waddles Mug',
      platform: 'twitch',
      user_uuid: '11111111-1111-4111-8111-111111111111',
      cost: 250,
      status: 'pending',
      note: null,
      currency_name: 'Points',
      currency_symbol: '🪙',
      created_at: null,
      fulfilled_at: null,
    },
  ]);
});

describe('Loyalty Giveaway, Games, and Gear Shop admin pages', () => {
  it('LoyaltyGiveaways shows active/inactive bundles, activates one, and opens settings panel', async () => {
    mount(
      <LoyaltyGiveaways />,
      '/admin/:communityId/loyalty/giveaways',
      `/admin/${CID}/loyalty/giveaways`,
    );
    expect(await screen.findByTestId('configure-penguintechinc.waddles.giveaway')).toBeInTheDocument();
    expect(screen.getByTestId('activate-penguintechinc.waddles.raffle')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('configure-penguintechinc.waddles.giveaway'));
    expect(await screen.findByTestId('bundle-settings-panel')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('activate-penguintechinc.waddles.raffle'));
    await waitFor(() =>
      expect(bundleActivationApi.activate).toHaveBeenCalledWith(
        CID,
        'penguintechinc.waddles.raffle',
        [],
      ),
    );
  });

  it('LoyaltyGames lists game bundles for activation and configuration', async () => {
    mount(
      <LoyaltyGames />,
      '/admin/:communityId/loyalty/games',
      `/admin/${CID}/loyalty/games`,
    );
    expect(await screen.findByTestId('category-bundle-penguintechinc.waddles.slots')).toBeInTheDocument();
    expect(screen.getByTestId('category-bundle-penguintechinc.waddles.wheel')).toBeInTheDocument();
    expect(screen.getByTestId('category-bundle-penguintechinc.waddles.blackjack')).toBeInTheDocument();
  });

  it('LoyaltyGear supports shop item listing, creation, delete, and redemptions view', async () => {
    mount(
      <LoyaltyGear />,
      '/admin/:communityId/loyalty/gear',
      `/admin/${CID}/loyalty/gear`,
    );
    expect(await screen.findByText('Waddles Mug')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('SKU'), { target: { value: 'hat-01' } });
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Waddles Hat' } });
    fireEvent.change(screen.getByLabelText('Cost (points)'), { target: { value: '150' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create Item' }));
    await waitFor(() =>
      expect(loyaltyShopApi.createItem).toHaveBeenCalledWith(
        CID,
        expect.objectContaining({ sku: 'hat-01', name: 'Waddles Hat', cost: 150 }),
      ),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(loyaltyShopApi.deleteItem).toHaveBeenCalledWith(CID, 5));

    fireEvent.click(screen.getByRole('tab', { name: 'Redemptions' }));
    expect(await screen.findByTestId('shop-redemptions-table')).toHaveTextContent(
      '11111111-1111-4111-8111-111111111111',
    );
  });
});
