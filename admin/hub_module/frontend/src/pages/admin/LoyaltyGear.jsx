import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useParams } from 'react-router-dom';
import { Card, PageHeader } from '../../components/ui';
import { parseCommunityId } from '../../lib/communityId';
import { loyaltyShopApi } from '../../services/loyaltyShopApi';

const EMPTY_FORM = {
  sku: '',
  name: '',
  description: '',
  cost: '100',
  stock: '',
  enabled: true,
  requires_mod_approval: false,
};

function apiErrorMessage(err) {
  return err?.response?.data?.error?.message || err?.message || 'Request failed';
}

function LoyaltyGear() {
  const { communityId: cidParam } = useParams();
  const communityId = parseCommunityId(cidParam) ?? '';
  const qc = useQueryClient();

  const [tab, setTab] = useState('items');
  const [statusFilter, setStatusFilter] = useState('');
  const [editingId, setEditingId] = useState(null);
  const [form, setForm] = useState(EMPTY_FORM);
  const [feedback, setFeedback] = useState(null);

  const itemsQuery = useQuery({
    queryKey: ['loyalty-shop-items', communityId],
    queryFn: () => loyaltyShopApi.listItems(communityId),
    enabled: communityId !== '',
    retry: false,
  });

  const redemptionsQuery = useQuery({
    queryKey: ['loyalty-shop-redemptions', communityId, statusFilter],
    queryFn: () => loyaltyShopApi.listRedemptions(communityId, statusFilter || undefined),
    enabled: communityId !== '' && tab === 'redemptions',
    retry: false,
  });

  const saveMutation = useMutation({
    mutationFn: async () => {
      const payload = {
        sku: form.sku.trim(),
        name: form.name.trim(),
        description: form.description.trim() ? form.description.trim() : null,
        cost: Number(form.cost),
        stock: form.stock.trim() === '' ? null : Number(form.stock),
        enabled: form.enabled,
        requires_mod_approval: form.requires_mod_approval,
      };
      if (editingId !== null) {
        return loyaltyShopApi.updateItem(communityId, editingId, payload);
      }
      return loyaltyShopApi.createItem(communityId, payload);
    },
    onSuccess: () => {
      setFeedback({ type: 'success', text: editingId !== null ? 'Shop item updated.' : 'Shop item created.' });
      setEditingId(null);
      setForm(EMPTY_FORM);
      void qc.invalidateQueries({ queryKey: ['loyalty-shop-items', communityId] });
    },
    onError: (err) => setFeedback({ type: 'error', text: apiErrorMessage(err) }),
  });

  const toggleMutation = useMutation({
    mutationFn: (item) =>
      loyaltyShopApi.updateItem(communityId, item.id, { enabled: !item.enabled }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['loyalty-shop-items', communityId] });
    },
    onError: (err) => setFeedback({ type: 'error', text: apiErrorMessage(err) }),
  });

  const deleteMutation = useMutation({
    mutationFn: (itemId) => loyaltyShopApi.deleteItem(communityId, itemId),
    onSuccess: () => {
      setFeedback({ type: 'success', text: 'Shop item deleted.' });
      void qc.invalidateQueries({ queryKey: ['loyalty-shop-items', communityId] });
    },
    onError: (err) => setFeedback({ type: 'error', text: apiErrorMessage(err) }),
  });

  const startEdit = (item) => {
    setEditingId(item.id);
    setForm({
      sku: item.sku,
      name: item.name,
      description: item.description ?? '',
      cost: String(item.cost),
      stock: item.stock === null || item.stock === undefined ? '' : String(item.stock),
      enabled: Boolean(item.enabled),
      requires_mod_approval: Boolean(item.requires_mod_approval),
    });
    setFeedback(null);
  };

  const items = itemsQuery.data ?? [];
  const redemptions = redemptionsQuery.data ?? [];

  return (
    <div className="space-y-6" data-testid="loyalty-gear-page">
      <PageHeader
        title="Loyalty Gear Shop"
        subtitle="Manage redeemable rewards and inspect member redemptions."
      />

      <div role="tablist" aria-label="Gear shop sections" className="flex gap-2 border-b border-line pb-2">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'items'}
          onClick={() => setTab('items')}
          className={`rounded px-3 py-1.5 text-sm font-medium ${
            tab === 'items' ? 'bg-accent text-accent-fg' : 'text-fg-muted hover:text-fg'
          }`}
        >
          Shop Items ({items.length})
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'redemptions'}
          onClick={() => setTab('redemptions')}
          className={`rounded px-3 py-1.5 text-sm font-medium ${
            tab === 'redemptions' ? 'bg-accent text-accent-fg' : 'text-fg-muted hover:text-fg'
          }`}
        >
          Redemptions
        </button>
      </div>

      {feedback && (
        <p
          role={feedback.type === 'error' ? 'alert' : 'status'}
          className={feedback.type === 'error' ? 'text-red-300' : 'text-emerald-300'}
        >
          {feedback.text}
        </p>
      )}

      {tab === 'items' && (
        <>
          <Card>
            <h2 className="mb-4 text-base font-semibold text-fg">
              {editingId !== null ? 'Edit Shop Item' : 'Add Shop Item'}
            </h2>
            <form
              onSubmit={(e) => {
                e.preventDefault();
                saveMutation.mutate();
              }}
              className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3"
              data-testid="shop-item-form"
            >
              <label className="block text-xs text-fg-muted">
                SKU
                <input
                  required
                  value={form.sku}
                  onChange={(e) => setForm((f) => ({ ...f, sku: e.target.value }))}
                  className="mt-1 w-full rounded border border-line bg-surface px-3 py-1.5 text-sm text-fg"
                />
              </label>
              <label className="block text-xs text-fg-muted">
                Name
                <input
                  required
                  value={form.name}
                  onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                  className="mt-1 w-full rounded border border-line bg-surface px-3 py-1.5 text-sm text-fg"
                />
              </label>
              <label className="block text-xs text-fg-muted">
                Cost (points)
                <input
                  required
                  type="number"
                  min="0"
                  value={form.cost}
                  onChange={(e) => setForm((f) => ({ ...f, cost: e.target.value }))}
                  className="mt-1 w-full rounded border border-line bg-surface px-3 py-1.5 text-sm text-fg"
                />
              </label>
              <label className="block text-xs text-fg-muted sm:col-span-2">
                Description
                <input
                  value={form.description}
                  onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
                  className="mt-1 w-full rounded border border-line bg-surface px-3 py-1.5 text-sm text-fg"
                />
              </label>
              <label className="block text-xs text-fg-muted">
                Stock (blank = unlimited)
                <input
                  type="number"
                  min="0"
                  value={form.stock}
                  onChange={(e) => setForm((f) => ({ ...f, stock: e.target.value }))}
                  className="mt-1 w-full rounded border border-line bg-surface px-3 py-1.5 text-sm text-fg"
                />
              </label>
              <label className="flex items-center gap-2 text-sm text-fg">
                <input
                  type="checkbox"
                  checked={form.enabled}
                  onChange={(e) => setForm((f) => ({ ...f, enabled: e.target.checked }))}
                />
                Enabled
              </label>
              <label className="flex items-center gap-2 text-sm text-fg">
                <input
                  type="checkbox"
                  checked={form.requires_mod_approval}
                  onChange={(e) => setForm((f) => ({ ...f, requires_mod_approval: e.target.checked }))}
                />
                Requires moderator approval
              </label>
              <div className="flex items-center gap-2">
                <button type="submit" disabled={saveMutation.isPending} className="btn btn-primary text-sm">
                  {saveMutation.isPending ? 'Saving…' : editingId !== null ? 'Update Item' : 'Create Item'}
                </button>
                {editingId !== null && (
                  <button
                    type="button"
                    onClick={() => {
                      setEditingId(null);
                      setForm(EMPTY_FORM);
                    }}
                    className="btn btn-secondary text-sm"
                  >
                    Cancel
                  </button>
                )}
              </div>
            </form>
          </Card>

          <Card>
            {itemsQuery.isLoading && <p className="text-sm text-fg-muted">Loading shop items…</p>}
            {itemsQuery.isError && (
              <p role="alert" className="text-sm text-red-300">
                {apiErrorMessage(itemsQuery.error)}
              </p>
            )}
            {itemsQuery.isSuccess && items.length === 0 && (
              <p className="text-sm text-fg-muted">No shop items yet. Create one above.</p>
            )}
            {items.length > 0 && (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-sm" data-testid="shop-items-table">
                  <thead>
                    <tr className="border-b border-line text-xs text-fg-muted">
                      <th className="px-2 py-2">SKU</th>
                      <th className="px-2 py-2">Name</th>
                      <th className="px-2 py-2">Cost</th>
                      <th className="px-2 py-2">Stock</th>
                      <th className="px-2 py-2">Status</th>
                      <th className="px-2 py-2 text-right">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((item) => (
                      <tr key={item.id} className="border-b border-line/50">
                        <td className="px-2 py-2 font-mono text-xs">{item.sku}</td>
                        <td className="px-2 py-2">
                          <div className="font-medium text-fg">{item.name}</div>
                          {item.description && (
                            <div className="text-xs text-fg-muted">{item.description}</div>
                          )}
                        </td>
                        <td className="px-2 py-2">{item.cost}</td>
                        <td className="px-2 py-2">{item.stock ?? 'Unlimited'}</td>
                        <td className="px-2 py-2">
                          <span
                            className={`rounded px-2 py-0.5 text-xs ${
                              item.enabled ? 'bg-emerald-900/40 text-emerald-300' : 'bg-surface-raised text-fg-muted'
                            }`}
                          >
                            {item.enabled ? 'Enabled' : 'Disabled'}
                          </span>
                        </td>
                        <td className="px-2 py-2 text-right">
                          <div className="flex justify-end gap-2">
                            <button type="button" onClick={() => startEdit(item)} className="btn btn-secondary text-xs">
                              Edit
                            </button>
                            <button
                              type="button"
                              onClick={() => toggleMutation.mutate(item)}
                              className="btn btn-secondary text-xs"
                            >
                              {item.enabled ? 'Disable' : 'Enable'}
                            </button>
                            <button
                              type="button"
                              onClick={() => deleteMutation.mutate(item.id)}
                              className="btn btn-secondary text-xs text-red-300"
                            >
                              Delete
                            </button>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>
        </>
      )}

      {tab === 'redemptions' && (
        <Card>
          <div className="mb-4 flex items-center justify-between gap-3">
            <h2 className="text-base font-semibold text-fg">Recent Redemptions</h2>
            <select
              aria-label="Filter redemption status"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              className="rounded border border-line bg-surface px-2 py-1 text-xs text-fg"
            >
              <option value="">All statuses</option>
              <option value="pending">Pending</option>
              <option value="fulfilled">Fulfilled</option>
              <option value="refunded">Refunded</option>
            </select>
          </div>
          {redemptionsQuery.isLoading && <p className="text-sm text-fg-muted">Loading redemptions…</p>}
          {redemptionsQuery.isError && (
            <p role="alert" className="text-sm text-red-300">
              {apiErrorMessage(redemptionsQuery.error)}
            </p>
          )}
          {redemptionsQuery.isSuccess && redemptions.length === 0 && (
            <p className="text-sm text-fg-muted">No redemptions match this filter.</p>
          )}
          {redemptions.length > 0 && (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm" data-testid="shop-redemptions-table">
                <thead>
                  <tr className="border-b border-line text-xs text-fg-muted">
                    <th className="px-2 py-2">Item</th>
                    <th className="px-2 py-2">Member</th>
                    <th className="px-2 py-2">Platform</th>
                    <th className="px-2 py-2">Cost</th>
                    <th className="px-2 py-2">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {redemptions.map((r) => (
                    <tr key={r.id} className="border-b border-line/50">
                      <td className="px-2 py-2">{r.item_name}</td>
                      <td className="px-2 py-2 font-mono text-xs">{r.user_uuid ?? 'Unlinked'}</td>
                      <td className="px-2 py-2">{r.platform}</td>
                      <td className="px-2 py-2">{r.cost}</td>
                      <td className="px-2 py-2">{r.status}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      )}
    </div>
  );
}

export default LoyaltyGear;
