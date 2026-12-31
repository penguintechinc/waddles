import { apiClient } from '../lib/apiClient';

export interface LoyaltyShopItem {
  id: number;
  community_id: string;
  sku: string;
  name: string;
  description: string | null;
  cost: number;
  stock: number | null;
  enabled: boolean;
  requires_mod_approval: boolean;
}

export interface LoyaltyShopItemInput {
  sku: string;
  name: string;
  description?: string | null;
  cost: number;
  stock?: number | null;
  enabled?: boolean;
  requires_mod_approval?: boolean;
}

export interface LoyaltyRedemption {
  id: number;
  community_id: string;
  item_id: number;
  item_name: string;
  platform: string;
  user_uuid: string | null;
  cost: number;
  status: string;
  note: string | null;
  currency_name: string;
  currency_symbol: string;
  created_at: string | null;
  fulfilled_at: string | null;
}

const base = (communityId: string) => `/api/v1/admin/${communityId}/loyalty/shop`;

export const loyaltyShopApi = {
  listItems: (communityId: string) =>
    apiClient
      .get<{ success: boolean; items: LoyaltyShopItem[] }>(`${base(communityId)}/items`)
      .then((res) => res.data.items),

  createItem: (communityId: string, body: LoyaltyShopItemInput) =>
    apiClient
      .post<{ success: boolean; item: LoyaltyShopItem }>(`${base(communityId)}/items`, body)
      .then((res) => res.data.item),

  updateItem: (communityId: string, itemId: number, body: Partial<LoyaltyShopItemInput>) =>
    apiClient
      .put<{ success: boolean; item: LoyaltyShopItem }>(`${base(communityId)}/items/${itemId}`, body)
      .then((res) => res.data.item),

  deleteItem: (communityId: string, itemId: number) =>
    apiClient
      .delete<{ success: boolean; deleted_id: number }>(`${base(communityId)}/items/${itemId}`)
      .then((res) => res.data),

  listRedemptions: (communityId: string, status?: string, limit = 50) =>
    apiClient
      .get<{ success: boolean; redemptions: LoyaltyRedemption[] }>(`${base(communityId)}/redemptions`, {
        params: {
          limit,
          ...(status ? { status } : {}),
        },
      })
      .then((res) => res.data.redemptions),
};
