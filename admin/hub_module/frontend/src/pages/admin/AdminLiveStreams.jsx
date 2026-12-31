import { useState, useEffect, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import {
  VideoCameraIcon,
  ArrowPathIcon,
  PlusIcon,
  TrashIcon,
  ClipboardIcon,
  EyeIcon,
  StopIcon,
  SignalIcon,
  PencilSquareIcon,
  ExclamationTriangleIcon,
  CheckCircleIcon,
  PlayCircleIcon,
} from '@heroicons/react/24/outline';
import { adminApi } from '../../services/api';
import { AddDestinationModal } from '../../components/streams/AddDestinationModal';

const RESULT_CODE_META = {
  1: { label: 'OK', className: 'bg-emerald-500/20 text-emerald-300' },
  2: { label: 'Unreachable', className: 'bg-red-500/20 text-red-300' },
  3: { label: 'Auth rejected', className: 'bg-red-500/20 text-red-300' },
  4: { label: 'Key unavailable', className: 'bg-amber-500/20 text-amber-300' },
  5: { label: 'Timed out', className: 'bg-amber-500/20 text-amber-300' },
  6: { label: 'Not found', className: 'bg-red-500/20 text-red-300' },
  7: { label: 'Blocked', className: 'bg-red-500/20 text-red-300' },
  8: { label: 'Re-enter key', className: 'bg-amber-500/20 text-amber-300' },
};

const PLATFORM_BADGE = {
  twitch: 'bg-purple-500/20 text-purple-300',
  youtube: 'bg-red-500/20 text-red-300',
  facebook: 'bg-blue-500/20 text-blue-300',
  kick: 'bg-green-500/20 text-green-300',
};

function errorEnvelope(err) {
  const e = err?.response?.data?.error;
  return {
    status: err?.response?.status,
    code: typeof e === 'object' ? e?.code : undefined,
    message: typeof e === 'object' ? e?.message : typeof e === 'string' ? e : undefined,
  };
}

function AdminLiveStreams() {
  const { communityId } = useParams();
  const [config, setConfig] = useState(null);
  const [destinations, setDestinations] = useState([]);
  const [presets, setPresets] = useState([]);
  const [youtubeImportAvailable, setYoutubeImportAvailable] = useState(false);
  const [status, setStatus] = useState(null);
  const [relayNotice, setRelayNotice] = useState(null);
  const [testingId, setTestingId] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [message, setMessage] = useState(null);
  const [revealedKey, setRevealedKey] = useState(null);
  const [showKey, setShowKey] = useState(false);
  const [showModal, setShowModal] = useState(false);
  const [editingDest, setEditingDest] = useState(null);

  const errorText = (err, fallback) => errorEnvelope(err).message || fallback;

  const loadStreamConfig = useCallback(async () => {
    try {
      setLoading(true);
      setRelayNotice(null);
      const [configRes, destResult, presetsResult, statusRes] = await Promise.all([
        adminApi.getStreamConfig(communityId),
        adminApi.getStreamDestinations(communityId).then(
          (res) => ({ ok: true, res }),
          (err) => ({ ok: false, err }),
        ),
        adminApi.getStreamPresets(communityId).then(
          (res) => ({ ok: true, res }),
          () => ({ ok: false }),
        ),
        adminApi.getStreamStatus(communityId).catch(() => ({ data: null })),
      ]);

      setConfig(configRes.data?.config || null);
      setStatus(statusRes.data?.status || null);

      if (destResult.ok) {
        setDestinations(destResult.res.data?.destinations || []);
      } else {
        setDestinations([]);
        const info = errorEnvelope(destResult.err);
        if (info.code === 'FEATURE_DISABLED' || info.status === 403) {
          setRelayNotice({
            tone: 'disabled',
            message: info.message || 'Stream relay destinations are currently disabled for this deployment.',
          });
        } else if (info.code === 'RELAY_DESTINATION_CAP_REACHED' || info.status === 402) {
          setRelayNotice({
            tone: 'cap',
            message: info.message || 'Relay destination limit reached. Upgrade to Premium for unlimited destinations.',
          });
        } else {
          setError(info.message || 'Failed to load relay destinations');
        }
      }

      if (presetsResult.ok) {
        setPresets(presetsResult.res.data?.platforms || []);
        setYoutubeImportAvailable(Boolean(presetsResult.res.data?.youtube_import_available));
      }
    } catch (err) {
      setError(errorText(err, 'Failed to load stream configuration'));
    } finally {
      setLoading(false);
    }
  }, [communityId]);

  useEffect(() => {
    setRevealedKey(null);
    loadStreamConfig();
  }, [communityId, loadStreamConfig]);

  const createConfig = async () => {
    try {
      setLoading(true);
      const res = await adminApi.createStreamConfig(communityId);
      setRevealedKey(res.data?.streamKey || null);
      setShowKey(true);
      setMessage({ type: 'success', text: 'Stream configuration created' });
      await loadStreamConfig();
    } catch (err) {
      setError(errorText(err, 'Failed to create configuration'));
    } finally {
      setLoading(false);
    }
  };

  const regenerateKey = async () => {
    if (!window.confirm('Regenerating will invalidate the current key. Continue?')) return;
    try {
      const res = await adminApi.regenerateStreamKey(communityId);
      setRevealedKey(res.data?.streamKey || null);
      setShowKey(true);
      setMessage({ type: 'success', text: 'Stream key regenerated' });
      await loadStreamConfig();
    } catch (err) {
      setError(errorText(err, 'Failed to regenerate key'));
    }
  };

  const copyToClipboard = (text) => {
    navigator.clipboard.writeText(text);
    setMessage({ type: 'success', text: 'Copied to clipboard' });
  };

  const removeDestination = async (destId) => {
    if (!window.confirm('Remove this destination?')) return;
    try {
      await adminApi.removeStreamDestination(communityId, destId);
      setMessage({ type: 'success', text: 'Destination removed' });
      await loadStreamConfig();
    } catch (err) {
      setError(errorText(err, 'Failed to remove destination'));
    }
  };

  const toggleForceCut = async (destId) => {
    try {
      await adminApi.toggleStreamForceCut(communityId, destId);
      setMessage({ type: 'success', text: 'Force cut toggled' });
      await loadStreamConfig();
    } catch (err) {
      setError(errorText(err, 'Failed to toggle force cut'));
    }
  };

  const toggleEnabled = async (dest) => {
    try {
      await adminApi.updateStreamDestination(communityId, dest.id, { enabled: !dest.enabled });
      setMessage({ type: 'success', text: dest.enabled ? 'Destination disabled' : 'Destination enabled' });
      await loadStreamConfig();
    } catch (err) {
      const info = errorEnvelope(err);
      if (info.code === 'RELAY_DESTINATION_CAP_REACHED' || info.status === 402) {
        setRelayNotice({
          tone: 'cap',
          message: info.message || 'Free destination limit reached. Upgrade to Premium to enable more destinations.',
        });
      } else {
        setError(info.message || 'Failed to update destination');
      }
    }
  };

  const testDestination = async (dest) => {
    setTestingId(dest.id);
    setError(null);
    try {
      const res = await adminApi.testStreamDestination(communityId, dest.id);
      const outcome = res.data?.result;
      setMessage({
        type: outcome?.result_code === 1 ? 'success' : 'error',
        text: outcome?.message || 'Test completed',
      });
      await loadStreamConfig();
    } catch (err) {
      setError(errorText(err, 'Failed to test destination'));
    } finally {
      setTestingId(null);
    }
  };

  const openAddModal = () => {
    setEditingDest(null);
    setShowModal(true);
  };

  const openEditModal = (dest) => {
    setEditingDest(dest);
    setShowModal(true);
  };

  if (loading) {
    return (
      <div className="flex justify-center items-center h-64">
        <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-sky-500"></div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex justify-between items-center">
        <h1 className="text-2xl font-bold text-white flex items-center gap-2">
          <VideoCameraIcon className="h-8 w-8 text-sky-500" />
          Live Streaming
        </h1>
        {status?.is_streaming && (
          <span className="flex items-center gap-2 px-3 py-1 bg-red-500/20 text-red-400 rounded-full">
            <SignalIcon className="h-4 w-4 animate-pulse" />
            LIVE
          </span>
        )}
      </div>

      {error && (
        <div role="alert" className="bg-red-500/20 border border-red-500 text-red-300 px-4 py-3 rounded">
          {error}
          <button onClick={() => setError(null)} className="float-right" aria-label="Dismiss error">&times;</button>
        </div>
      )}

      {message && (
        <div className={`px-4 py-3 rounded ${message.type === 'success' ? 'bg-green-500/20 text-green-300' : 'bg-red-500/20 text-red-300'}`}>
          {message.text}
          <button onClick={() => setMessage(null)} className="float-right" aria-label="Dismiss message">&times;</button>
        </div>
      )}

      {!config ? (
        <div className="card p-8 text-center">
          <VideoCameraIcon className="h-16 w-16 text-fg-muted mx-auto mb-4" />
          <h2 className="text-xl font-semibold text-white mb-2">No Stream Configuration</h2>
          <p className="text-fg-muted mb-4">Set up streaming to multicast to multiple destinations.</p>
          <button onClick={createConfig} className="btn btn-primary">
            <PlusIcon className="h-5 w-5 mr-2" />
            Create Stream Configuration
          </button>
        </div>
      ) : (
        <>
          {/* Stream Key Card */}
          <div className="card p-6">
            <h2 className="text-lg font-semibold text-white mb-4">Stream Key</h2>
            <div className="space-y-4">
              <div>
                <label htmlFor="admin-live-streams-ingest-url" className="block text-sm text-fg-muted mb-1">Ingest URL</label>
                <div className="flex gap-2">
                  <input
                    id="admin-live-streams-ingest-url"
                    type="text"
                    value={config.ingest_url || ''}
                    readOnly
                    className="input flex-1 bg-surface-raised"
                  />
                  <button aria-label="Copy ingest URL" onClick={() => copyToClipboard(config.ingest_url)} className="btn btn-secondary">
                    <ClipboardIcon className="h-5 w-5" />
                  </button>
                </div>
              </div>
              <div>
                <label htmlFor="admin-live-streams-stream-key" className="block text-sm text-fg-muted mb-1">Stream Key</label>
                {revealedKey ? (
                  <>
                    <div className="flex gap-2">
                      <input
                        id="admin-live-streams-stream-key"
                        type={showKey ? 'text' : 'password'}
                        value={revealedKey}
                        readOnly
                        className="input flex-1 bg-surface-raised"
                      />
                      <button aria-label={showKey ? 'Hide stream key' : 'Show stream key'} onClick={() => setShowKey(!showKey)} className="btn btn-secondary">
                        <EyeIcon className="h-5 w-5" />
                      </button>
                      <button aria-label="Copy stream key" onClick={() => copyToClipboard(revealedKey)} className="btn btn-secondary">
                        <ClipboardIcon className="h-5 w-5" />
                      </button>
                      <button aria-label="Regenerate stream key" onClick={regenerateKey} className="btn btn-warning">
                        <ArrowPathIcon className="h-5 w-5" />
                      </button>
                    </div>
                    <p className="text-yellow-400 text-xs mt-2">
                      Copy this key now. It is shown only once and cannot be retrieved again.
                      <button onClick={() => setRevealedKey(null)} className="underline ml-2">Hide</button>
                    </p>
                  </>
                ) : (
                  <div className="flex gap-2 items-center">
                    <input
                      id="admin-live-streams-stream-key"
                      type="text"
                      value={config.stream_key_set ? `Hidden (fingerprint ${config.stream_key_fingerprint || 'n/a'})` : 'No key set'}
                      readOnly
                      className="input flex-1 bg-surface-raised"
                    />
                    <button aria-label="Regenerate stream key" onClick={regenerateKey} className="btn btn-warning">
                      <ArrowPathIcon className="h-5 w-5" />
                    </button>
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* Destinations */}
          <div className="card p-6">
            <div className="flex justify-between items-center mb-4">
              <h2 className="text-lg font-semibold text-white">Output Destinations</h2>
              {relayNotice?.tone !== 'disabled' ? (
                <button onClick={openAddModal} className="btn btn-primary btn-sm">
                  <PlusIcon className="h-4 w-4 mr-1" />
                  Add Destination
                </button>
              ) : null}
            </div>

            {relayNotice ? (
              <div
                data-testid={relayNotice.tone === 'cap' ? 'relay-cap-notice' : 'relay-disabled-notice'}
                className={`mb-4 rounded-lg border px-4 py-3 text-sm ${
                  relayNotice.tone === 'cap'
                    ? 'border-amber-500/60 bg-amber-500/15 text-amber-200'
                    : 'border-line bg-surface-raised text-fg-secondary'
                }`}
              >
                {relayNotice.message}
              </div>
            ) : null}

            {relayNotice?.tone === 'disabled' ? null : destinations.length === 0 ? (
              <p className="text-fg-muted text-center py-8">No destinations configured</p>
            ) : (
              <div className="space-y-3">
                {destinations.map((dest) => {
                  const resultMeta = dest.last_result_code != null ? RESULT_CODE_META[dest.last_result_code] : null;
                  return (
                    <div key={dest.id} className="p-4 bg-surface-raised rounded-lg space-y-2" data-testid="destination-row">
                      {dest.key_reentry_required ? (
                        <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-amber-500/50 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
                          <span className="flex items-center gap-1.5">
                            <ExclamationTriangleIcon className="h-4 w-4 shrink-0" aria-hidden="true" />
                            Key re-entry required: this destination predates per-tenant encryption.
                          </span>
                          <button type="button" onClick={() => openEditModal(dest)} className="underline font-medium">
                            Re-enter key
                          </button>
                        </div>
                      ) : null}

                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div className="flex items-center gap-3 min-w-0">
                          <span className={`px-2 py-1 rounded text-xs font-medium ${PLATFORM_BADGE[dest.platform] || 'bg-navy-500/20 text-fg-muted'}`}>
                            {dest.platform.toUpperCase()}
                          </span>
                          <div className="min-w-0">
                            <p className="text-white text-sm truncate">{dest.rtmp_url}</p>
                            <div className="flex flex-wrap items-center gap-2 text-xs text-fg-muted">
                              <span>Resolution: {dest.max_resolution}</span>
                              {!dest.enabled ? (
                                <span className="rounded bg-line px-1.5 py-0.5 text-fg-secondary">Disabled</span>
                              ) : null}
                              {resultMeta ? (
                                <span className={`rounded px-1.5 py-0.5 ${resultMeta.className}`}>
                                  {resultMeta.label}
                                  {dest.last_checked_at ? ` · ${new Date(dest.last_checked_at).toLocaleString()}` : ''}
                                </span>
                              ) : null}
                            </div>
                          </div>
                        </div>

                        <div className="flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            onClick={() => void toggleEnabled(dest)}
                            aria-label={`${dest.enabled ? 'Disable' : 'Enable'} ${dest.platform} destination`}
                            className={`btn btn-sm ${dest.enabled ? 'btn-secondary' : 'btn-primary'}`}
                          >
                            <CheckCircleIcon className="h-4 w-4 mr-1" aria-hidden="true" />
                            {dest.enabled ? 'Enabled' : 'Disabled'}
                          </button>
                          <button
                            type="button"
                            disabled={testingId === dest.id}
                            onClick={() => void testDestination(dest)}
                            aria-label={`Test ${dest.platform} connection`}
                            className="btn btn-sm btn-secondary"
                          >
                            <PlayCircleIcon className="h-4 w-4 mr-1" aria-hidden="true" />
                            {testingId === dest.id ? 'Testing…' : 'Test Connection'}
                          </button>
                          <button
                            type="button"
                            onClick={() => openEditModal(dest)}
                            aria-label={`Edit ${dest.platform} destination`}
                            className="btn btn-sm btn-secondary"
                          >
                            <PencilSquareIcon className="h-4 w-4" aria-hidden="true" />
                          </button>
                          <button
                            type="button"
                            onClick={() => toggleForceCut(dest.id)}
                            className={`btn btn-sm ${dest.force_cut ? 'btn-danger' : 'btn-secondary'}`}
                            title="Force Cut"
                            aria-label={`Force cut ${dest.platform} destination`}
                          >
                            <StopIcon className="h-4 w-4" aria-hidden="true" />
                          </button>
                          <button
                            type="button"
                            aria-label={`Delete ${dest.platform} destination`}
                            onClick={() => removeDestination(dest.id)}
                            className="btn btn-sm btn-danger"
                          >
                            <TrashIcon className="h-4 w-4" aria-hidden="true" />
                          </button>
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Stream Status */}
          {status && (
            <div className="card p-6" data-testid="stream-status-card">
              <h2 className="text-lg font-semibold text-white mb-4">Stream Status</h2>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
                <div className="text-center">
                  <p className="text-2xl font-bold text-white">{status.is_streaming ? 'Live' : 'Offline'}</p>
                  <p className="text-fg-muted text-sm">Status</p>
                </div>
                <div className="text-center">
                  <p className="text-lg font-bold text-white">
                    {status.started_at ? new Date(status.started_at).toLocaleString() : '—'}
                  </p>
                  <p className="text-fg-muted text-sm">Started At</p>
                </div>
                <div className="text-center">
                  <p className="text-2xl font-bold text-white">{status.transcode_applied ? 'Active' : 'Passthrough'}</p>
                  <p className="text-fg-muted text-sm">Transcode</p>
                </div>
                <div className="text-center">
                  <p className="text-2xl font-bold text-white">{status.destinations_enabled ?? 0}</p>
                  <p className="text-fg-muted text-sm">Destinations Enabled</p>
                </div>
              </div>
            </div>
          )}
        </>
      )}

      <AddDestinationModal
        isOpen={showModal}
        communityId={communityId}
        presets={presets}
        youtubeImportAvailable={youtubeImportAvailable}
        existingDestination={editingDest}
        onClose={() => {
          setShowModal(false);
          setEditingDest(null);
        }}
        onSuccess={(text) => {
          setMessage({ type: 'success', text });
          void loadStreamConfig();
        }}
      />
    </div>
  );
}

export default AdminLiveStreams;
