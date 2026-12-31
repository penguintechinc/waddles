import { useCallback, useEffect, useState } from 'react';
import { useParams } from 'react-router-dom';
import {
  KeyIcon,
  TrashIcon,
  CheckCircleIcon,
  ExclamationTriangleIcon,
  ChartBarIcon,
} from '@heroicons/react/24/outline';
import { adminApi } from '../../services/api';

const PROVIDER = 'gemini';

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export default function AdminMediaByok() {
  const { communityId } = useParams();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [keys, setKeys] = useState([]);
  const [configured, setConfigured] = useState(false);
  const [usage, setUsage] = useState(null);
  const [apiKeyInput, setApiKeyInput] = useState('');
  const [error, setError] = useState(null);
  const [message, setMessage] = useState(null);

  const loadData = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      const [keysRes, usageRes] = await Promise.all([
        adminApi.getMediaByokKeys(communityId),
        adminApi.getMediaUsage(communityId),
      ]);
      setKeys(keysRes.data?.keys || []);
      setConfigured(Boolean(keysRes.data?.configured));
      setUsage(usageRes.data?.usage || null);
    } catch (err) {
      setError(err.response?.data?.error?.message || 'Failed to load media BYOK settings');
    } finally {
      setLoading(false);
    }
  }, [communityId]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleSaveKey = async (e) => {
    e.preventDefault();
    const trimmed = apiKeyInput.trim();
    if (!trimmed) {
      setError('Enter a Gemini API key to save');
      return;
    }
    try {
      setSaving(true);
      setError(null);
      setMessage(null);
      await adminApi.setMediaByokKey(communityId, { provider: PROVIDER, api_key: trimmed });
      setApiKeyInput('');
      setMessage('Gemini API key saved and verified');
      await loadData();
    } catch (err) {
      setError(err.response?.data?.error?.message || 'Failed to save Gemini API key');
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteKey = async () => {
    try {
      setDeleting(true);
      setError(null);
      setMessage(null);
      await adminApi.deleteMediaByokKey(communityId, PROVIDER);
      setConfirmDelete(false);
      setMessage('Gemini API key removed');
      await loadData();
    } catch (err) {
      setError(err.response?.data?.error?.message || 'Failed to remove Gemini API key');
    } finally {
      setDeleting(false);
    }
  };

  const activeKey = keys.find((k) => k.provider === PROVIDER && k.is_active) || null;
  const hourly = usage?.hourly || [];

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-gold-400" />
      </div>
    );
  }

  return (
    <section data-testid="admin-media-byok" className="space-y-6 max-w-4xl">
      <div>
        <h1 className="text-2xl font-bold text-sky-100">Media Generation (Gemini BYOK)</h1>
        <p className="text-navy-400 mt-1">
          Manage your community&apos;s bring-your-own Gemini API key and review media usage.
        </p>
      </div>

      {error && (
        <div role="alert" className="bg-red-500/10 border border-red-500/30 rounded-lg p-4 flex items-center gap-3 text-red-300">
          <ExclamationTriangleIcon className="w-5 h-5 flex-shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {message && (
        <div className="bg-emerald-500/15 border border-emerald-500/30 rounded-lg p-4 flex items-center gap-3 text-emerald-300">
          <CheckCircleIcon className="w-5 h-5 flex-shrink-0" />
          <span>{message}</span>
        </div>
      )}

      {/* Key Status & Management */}
      <div className="card p-6 space-y-5">
        <div className="flex items-center justify-between flex-wrap gap-3">
          <div className="flex items-center gap-3">
            <KeyIcon className="w-6 h-6 text-gold-400" />
            <div>
              <h2 className="text-lg font-semibold text-sky-100">Gemini API Key</h2>
              <p className="text-sm text-navy-400">
                Keys are encrypted at rest and never returned in full after saving.
              </p>
            </div>
          </div>
          <span
            className={`px-3 py-1 rounded-full text-xs font-medium border ${
              configured
                ? 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30'
                : 'bg-navy-700 text-navy-300 border-navy-600'
            }`}
          >
            {configured ? 'Configured' : 'Not configured'}
          </span>
        </div>

        {activeKey && (
          <div className="bg-navy-900 border border-navy-700 rounded-lg p-4 flex items-center justify-between flex-wrap gap-3">
            <div>
              <div className="text-sm font-mono text-sky-100">
                •••• •••• {activeKey.key_last4}
              </div>
              <div className="text-xs text-navy-400 mt-1">
                {activeKey.rotated_at
                  ? `Last rotated ${new Date(activeKey.rotated_at).toLocaleString()}`
                  : activeKey.updated_at
                    ? `Updated ${new Date(activeKey.updated_at).toLocaleString()}`
                    : 'Active'}
              </div>
            </div>
            <button
              type="button"
              onClick={() => setConfirmDelete(true)}
              className="inline-flex items-center gap-2 px-3 py-2 text-sm text-red-300 bg-red-500/15 hover:bg-red-500/25 border border-red-500/30 rounded-lg transition-colors"
            >
              <TrashIcon className="w-4 h-4" />
              <span>Remove Key</span>
            </button>
          </div>
        )}

        <form onSubmit={handleSaveKey} className="space-y-4">
          <div>
            <label htmlFor="gemini-api-key" className="block text-sm font-medium text-navy-300 mb-2">
              {activeKey ? 'Rotate Gemini API Key' : 'Set Gemini API Key'}
            </label>
            <input
              id="gemini-api-key"
              type="password"
              autoComplete="off"
              value={apiKeyInput}
              onChange={(e) => setApiKeyInput(e.target.value)}
              placeholder="Paste your Gemini API key"
              className="w-full px-4 py-2 bg-navy-900 border border-navy-600 rounded-lg text-sky-100 placeholder-navy-500 focus:border-gold-400"
            />
          </div>
          <div className="flex justify-end">
            <button
              type="submit"
              disabled={saving || !apiKeyInput.trim()}
              className="btn btn-primary disabled:opacity-50"
            >
              {saving ? 'Validating & Saving...' : activeKey ? 'Rotate Key' : 'Save Key'}
            </button>
          </div>
        </form>
      </div>

      {/* Usage Summary */}
      <div className="card p-6 space-y-5">
        <div className="flex items-center gap-3">
          <ChartBarIcon className="w-6 h-6 text-sky-400" />
          <div>
            <h2 className="text-lg font-semibold text-sky-100">Media Usage</h2>
            <p className="text-sm text-navy-400">Hourly streaming and generation activity for this community.</p>
          </div>
        </div>

        <div className="grid sm:grid-cols-2 lg:grid-cols-4 gap-4">
          <div className="bg-navy-900 rounded-lg p-4 border border-navy-700">
            <div className="text-xs text-navy-400 uppercase">Media Minutes</div>
            <div className="text-2xl font-bold text-sky-100 mt-1">
              {Number(usage?.totalMediaMinutes || 0).toFixed(1)}
            </div>
          </div>
          <div className="bg-navy-900 rounded-lg p-4 border border-navy-700">
            <div className="text-xs text-navy-400 uppercase">Host Calls</div>
            <div className="text-2xl font-bold text-sky-100 mt-1">
              {Number(usage?.totalHostCalls || 0).toLocaleString()}
            </div>
          </div>
          <div className="bg-navy-900 rounded-lg p-4 border border-navy-700">
            <div className="text-xs text-navy-400 uppercase">Invocations</div>
            <div className="text-2xl font-bold text-sky-100 mt-1">
              {Number(usage?.totalInvocations || 0).toLocaleString()}
            </div>
          </div>
          <div className="bg-navy-900 rounded-lg p-4 border border-navy-700">
            <div className="text-xs text-navy-400 uppercase">Outbound Data</div>
            <div className="text-2xl font-bold text-sky-100 mt-1">
              {formatBytes(usage?.totalOutboundBytes)}
            </div>
          </div>
        </div>

        {hourly.length === 0 ? (
          <div className="bg-navy-900 rounded-lg p-8 text-center text-navy-400 text-sm">
            No media usage recorded yet.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-navy-400 border-b border-navy-700">
                <tr>
                  <th className="text-left py-2 px-3">Hour</th>
                  <th className="text-right py-2 px-3">Media Min</th>
                  <th className="text-right py-2 px-3">Host Calls</th>
                  <th className="text-right py-2 px-3">Invocations</th>
                  <th className="text-right py-2 px-3">Outbound</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-navy-800">
                {hourly.map((row, idx) => (
                  <tr key={`${row.hour}-${row.appId || 'all'}-${idx}`}>
                    <td className="py-2 px-3 text-sky-100 font-mono text-xs">
                      {new Date(row.hour).toLocaleString()}
                    </td>
                    <td className="py-2 px-3 text-right text-navy-200">{Number(row.mediaMinutes || 0).toFixed(2)}</td>
                    <td className="py-2 px-3 text-right text-navy-200">{Number(row.hostCalls || 0).toLocaleString()}</td>
                    <td className="py-2 px-3 text-right text-navy-200">{Number(row.invocations || 0).toLocaleString()}</td>
                    <td className="py-2 px-3 text-right text-navy-200">{formatBytes(row.outboundBytes)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Delete Confirmation Modal */}
      {confirmDelete && (
        <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="media-byok-delete-title"
            className="bg-navy-800 border border-navy-700 rounded-xl p-6 max-w-md w-full"
          >
            <h3 id="media-byok-delete-title" className="text-lg font-semibold text-sky-100 mb-2">
              Remove Gemini API Key?
            </h3>
            <p className="text-sm text-navy-300 mb-5">
              Removing the key immediately disables media generation for this community until a new key is saved.
            </p>
            <div className="flex justify-end gap-3">
              <button
                type="button"
                onClick={() => setConfirmDelete(false)}
                className="px-4 py-2 text-sm text-navy-300 hover:text-sky-100"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={deleting}
                onClick={handleDeleteKey}
                className="px-4 py-2 text-sm bg-red-600 hover:bg-red-700 text-white rounded-lg disabled:opacity-50"
              >
                {deleting ? 'Removing...' : 'Remove Key'}
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
