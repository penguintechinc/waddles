import { useCallback, useEffect, useState } from 'react';
import { useParams, Link } from 'react-router-dom';
import {
  PlayIcon,
  PauseIcon,
  ForwardIcon,
  StopIcon,
  MusicalNoteIcon,
  Cog6ToothIcon,
  SparklesIcon,
  RadioIcon,
  ExclamationTriangleIcon,
  XMarkIcon,
} from '@heroicons/react/24/outline';
import { adminApi } from '../../services/api';

const PROVIDER_COLORS = {
  spotify: 'bg-green-500/20 text-green-300 border-green-500/30',
  youtube: 'bg-red-500/20 text-red-300 border-red-500/30',
  soundcloud: 'bg-orange-500/20 text-orange-300 border-orange-500/30',
};

const EMPTY_DASHBOARD = {
  currentTrack: null,
  mode: 'queue',
  isPlaying: false,
  volume: 50,
  shuffle: false,
  repeatMode: 'off',
  queue: [],
  recentRequests: [],
  providers: [],
};

function AdminMusicDashboard() {
  const { communityId } = useParams();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [data, setData] = useState(EMPTY_DASHBOARD);

  const fetchMusicData = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      const response = await adminApi.getMusicDashboard(communityId);
      const payload = response?.data || {};
      setData({
        currentTrack: payload.currentTrack || null,
        mode: payload.mode || 'queue',
        isPlaying: Boolean(payload.isPlaying),
        volume: typeof payload.volume === 'number' ? payload.volume : 50,
        shuffle: Boolean(payload.shuffle),
        repeatMode: payload.repeatMode || 'off',
        queue: payload.queue || [],
        recentRequests: payload.recentRequests || [],
        providers: payload.providers || [],
      });
    } catch (err) {
      console.error('Failed to fetch music data:', err);
      setData(EMPTY_DASHBOARD);
      setError(err.response?.data?.error?.message || 'Failed to load music dashboard');
    } finally {
      setLoading(false);
    }
  }, [communityId]);

  useEffect(() => {
    fetchMusicData();
  }, [fetchMusicData]);

  const sendControl = async (payload, label) => {
    try {
      setError(null);
      const res = await adminApi.controlPlayback(communityId, payload);
      const next = res?.data;
      if (next) {
        setData((prev) => ({
          ...prev,
          isPlaying: Boolean(next.isPlaying),
          volume: typeof next.volume === 'number' ? next.volume : prev.volume,
          shuffle: typeof next.shuffle === 'boolean' ? next.shuffle : prev.shuffle,
          repeatMode: next.repeatMode || prev.repeatMode,
          currentTrack: next.currentTrack !== undefined ? next.currentTrack : prev.currentTrack,
        }));
      }
      if (payload.action === 'skip' || payload.action === 'stop') {
        await fetchMusicData();
      }
    } catch (err) {
      console.error(`Failed to ${label}:`, err);
      setError(err.response?.data?.error?.message || `Failed to ${label}`);
    }
  };

  const handlePlayPause = () =>
    sendControl({ action: data.isPlaying ? 'pause' : 'play' }, 'toggle playback');

  const handleSkip = () => sendControl({ action: 'skip' }, 'skip track');

  const handleStop = () => sendControl({ action: 'stop' }, 'stop playback');

  const handleShuffle = () => sendControl({ action: 'shuffle' }, 'toggle shuffle');

  const handleRepeat = () => sendControl({ action: 'repeat' }, 'cycle repeat mode');

  const handleVolumeChange = (e) => {
    const nextVolume = Number(e.target.value);
    setData((prev) => ({ ...prev, volume: nextVolume }));
  };

  const handleVolumeCommit = (e) => {
    sendControl({ action: 'volume', volume: Number(e.target.value) }, 'update volume');
  };

  const formatDuration = (seconds) => {
    if (!seconds || seconds <= 0) return '0:00';
    const mins = Math.floor(seconds / 60);
    const secs = Math.floor(seconds % 60);
    return `${mins}:${secs.toString().padStart(2, '0')}`;
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-gold-400"></div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div>
        <h1 className="text-2xl font-bold text-sky-100">Music Dashboard</h1>
        <p className="text-navy-400 mt-1">
          Manage music playback, queue, and provider settings
        </p>
      </div>

      {/* Error Message */}
      {error && (
        <div className="bg-red-500/10 border border-red-500/30 rounded-lg p-4 flex items-center justify-between">
          <div className="flex items-center space-x-3">
            <ExclamationTriangleIcon className="w-5 h-5 text-red-400" />
            <span className="text-red-400">{error}</span>
          </div>
          <button aria-label="Close" onClick={() => setError(null)} className="text-red-400 hover:text-red-300">
            <XMarkIcon className="w-5 h-5" />
          </button>
        </div>
      )}

      {/* Current Playback Status Card */}
      <div className="bg-navy-800 border border-navy-700 rounded-lg p-8">
        <div className="flex items-center justify-between mb-6">
          <div>
            <h2 className="text-lg font-semibold text-sky-100 mb-2">Now Playing</h2>
            <p className="text-sm text-navy-400">Mode: <span className="text-gold-400 font-medium capitalize">{data.mode}</span></p>
          </div>
          <div className="w-16 h-16 bg-navy-700 rounded-lg flex items-center justify-center">
            <MusicalNoteIcon className="w-8 h-8 text-gold-400" />
          </div>
        </div>

        {/* Track Info */}
        <div className="bg-navy-900 rounded-lg p-6 mb-6">
          {data.currentTrack ? (
            <>
              <h3 className="text-xl font-bold text-sky-100 truncate">{data.currentTrack.title}</h3>
              <p className="text-navy-400 mt-1 truncate">{data.currentTrack.artist}</p>

              {/* Progress Bar */}
              <div className="mt-4">
                <div className="bg-navy-700 rounded-full h-2 overflow-hidden">
                  <div
                    className="bg-gold-400 h-full rounded-full transition-all duration-300"
                    style={{
                      width: `${data.currentTrack.duration > 0
                        ? (data.currentTrack.progress / data.currentTrack.duration) * 100
                        : 0
                      }%`,
                    }}
                  />
                </div>
                <div className="flex justify-between text-xs text-navy-400 mt-2">
                  <span>{formatDuration(data.currentTrack.progress)}</span>
                  <span>{formatDuration(data.currentTrack.duration)}</span>
                </div>
              </div>
            </>
          ) : (
            <div className="text-center py-4">
              <MusicalNoteIcon className="w-12 h-12 text-navy-600 mx-auto mb-2" />
              <p className="text-navy-400">No track currently playing</p>
            </div>
          )}
        </div>

        {/* Quick Controls */}
        <div className="flex flex-wrap items-center justify-center gap-4">
          <button
            onClick={handleShuffle}
            className={`px-3 py-2 rounded-lg text-xs font-medium border transition-colors ${
              data.shuffle
                ? 'bg-gold-500/20 text-gold-300 border-gold-500/40'
                : 'bg-navy-700 text-navy-300 border-navy-600 hover:bg-navy-600'
            }`}
            title="Toggle Shuffle"
          >
            Shuffle: {data.shuffle ? 'On' : 'Off'}
          </button>
          <button
            onClick={handlePlayPause}
            className="flex items-center justify-center w-12 h-12 rounded-full bg-gold-500 hover:bg-gold-600 text-navy-900 font-bold transition-colors"
            title={data.isPlaying ? 'Pause' : 'Play'}
            aria-label={data.isPlaying ? 'Pause' : 'Play'}
          >
            {data.isPlaying ? (
              <PauseIcon className="w-6 h-6" />
            ) : (
              <PlayIcon className="w-6 h-6" />
            )}
          </button>
          <button
            onClick={handleSkip}
            disabled={data.queue.length === 0 && !data.currentTrack}
            className="flex items-center justify-center w-12 h-12 rounded-full bg-navy-700 hover:bg-navy-600 disabled:opacity-50 disabled:cursor-not-allowed text-sky-100 transition-colors"
            title="Skip to Next"
            aria-label="Skip to Next"
          >
            <ForwardIcon className="w-6 h-6" />
          </button>
          <button
            onClick={handleStop}
            className="flex items-center justify-center w-10 h-10 rounded-full bg-navy-700 hover:bg-navy-600 text-sky-100 transition-colors"
            title="Stop Playback"
            aria-label="Stop Playback"
          >
            <StopIcon className="w-5 h-5" />
          </button>
          <button
            onClick={handleRepeat}
            className={`px-3 py-2 rounded-lg text-xs font-medium border transition-colors capitalize ${
              data.repeatMode !== 'off'
                ? 'bg-sky-500/20 text-sky-300 border-sky-500/40'
                : 'bg-navy-700 text-navy-300 border-navy-600 hover:bg-navy-600'
            }`}
            title="Cycle Repeat Mode"
          >
            Repeat: {data.repeatMode}
          </button>
          <label className="flex items-center gap-2 text-xs text-navy-300">
            <span>Volume</span>
            <input
              aria-label="Volume"
              type="range"
              min="0"
              max="100"
              value={data.volume}
              onChange={handleVolumeChange}
              onMouseUp={handleVolumeCommit}
              onTouchEnd={handleVolumeCommit}
              className="w-24 accent-gold-400"
            />
            <span className="w-8 text-right font-mono">{data.volume}%</span>
          </label>
        </div>
      </div>

      {/* Queue Preview */}
      <div className="bg-navy-800 border border-navy-700 rounded-lg p-6">
        <h2 className="text-lg font-semibold text-sky-100 mb-4 flex items-center">
          <MusicalNoteIcon className="w-5 h-5 mr-2" />
          Queue Preview
        </h2>

        {data.queue.length > 0 ? (
          <div className="space-y-3">
            {data.queue.slice(0, 5).map((track, index) => (
              <div key={track.id ?? index} className="flex items-center justify-between p-3 bg-navy-900 rounded-lg hover:bg-navy-700/50 transition-colors">
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-sky-100 truncate">{track.title}</p>
                  <p className="text-xs text-navy-400 truncate">{track.artist}</p>
                </div>
                <span className="text-xs text-navy-500 ml-2 flex-shrink-0">
                  {formatDuration(track.duration)}
                </span>
              </div>
            ))}
            {data.queue.length > 5 && (
              <p className="text-xs text-navy-400 text-center pt-2">
                +{data.queue.length - 5} more songs in queue
              </p>
            )}
          </div>
        ) : (
          <div className="text-center py-8">
            <MusicalNoteIcon className="w-12 h-12 text-navy-600 mx-auto mb-2" />
            <p className="text-navy-400">Queue is empty</p>
          </div>
        )}
      </div>

      {/* Recent Song Requests */}
      <div className="bg-navy-800 border border-navy-700 rounded-lg p-6">
        <h2 className="text-lg font-semibold text-sky-100 mb-4 flex items-center">
          <SparklesIcon className="w-5 h-5 mr-2" />
          Recent Requests
        </h2>

        {data.recentRequests.length > 0 ? (
          <div className="space-y-3">
            {data.recentRequests.slice(0, 5).map((reqItem, index) => (
              <div key={index} className="flex items-center justify-between p-3 bg-navy-900 rounded-lg">
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium text-sky-100 truncate">{reqItem.title}</p>
                  <p className="text-xs text-navy-400">Requested by <span className="text-gold-400">{reqItem.requester}</span></p>
                </div>
                {reqItem.requestedAt && (
                  <span className="text-xs text-navy-500 ml-2 flex-shrink-0">
                    {new Date(reqItem.requestedAt).toLocaleDateString(undefined, {
                      month: 'short',
                      day: 'numeric',
                      hour: '2-digit',
                      minute: '2-digit',
                    })}
                  </span>
                )}
              </div>
            ))}
          </div>
        ) : (
          <div className="text-center py-8">
            <SparklesIcon className="w-12 h-12 text-navy-600 mx-auto mb-2" />
            <p className="text-navy-400">No recent requests</p>
          </div>
        )}
      </div>

      {/* Provider Status Cards */}
      <div>
        <h2 className="text-lg font-semibold text-sky-100 mb-4 flex items-center">
          <RadioIcon className="w-5 h-5 mr-2" />
          Provider Status
        </h2>
        {data.providers.length === 0 ? (
          <div className="bg-navy-800 border border-navy-700 rounded-lg p-6 text-center text-navy-400 text-sm">
            No providers configured yet.
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            {data.providers.map((provider, index) => {
              const key = String(provider.providerName || provider.name || '').toLowerCase();
              const colorClass = PROVIDER_COLORS[key] || 'bg-navy-700 text-navy-200 border-navy-600';
              return (
                <div
                  key={provider.providerName || index}
                  className={`rounded-lg border p-4 ${colorClass}`}
                >
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="font-medium text-sm">{provider.name}</p>
                      <p className="text-xs opacity-75 capitalize mt-1">{provider.status}</p>
                    </div>
                    <div
                      className="w-3 h-3 rounded-full"
                      style={{
                        backgroundColor: provider.status === 'connected' ? '#10b981' : '#6b7280',
                      }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Quick Links Section */}
      <div>
        <h2 className="text-lg font-semibold text-sky-100 mb-4">Quick Navigation</h2>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <Link
            to={`/community/${communityId}/music`}
            target="_blank"
            rel="noopener noreferrer"
            className="bg-navy-800 border border-navy-700 hover:border-gold-500/50 rounded-lg p-6 transition-colors group"
          >
            <div className="flex items-center justify-between">
              <div>
                <h3 className="font-semibold text-sky-100 mb-1">Public Queue Page</h3>
                <p className="text-sm text-navy-400">Share with viewers via !sq in chat</p>
              </div>
              <MusicalNoteIcon className="w-5 h-5 text-navy-500 group-hover:text-gold-400 transition-colors" />
            </div>
          </Link>

          <Link
            to={`/admin/${communityId}/music/settings`}
            className="bg-navy-800 border border-navy-700 hover:border-gold-500/50 rounded-lg p-6 transition-colors group"
          >
            <div className="flex items-center justify-between">
              <div>
                <h3 className="font-semibold text-sky-100 mb-1">Music Settings</h3>
                <p className="text-sm text-navy-400">Configure playback and defaults</p>
              </div>
              <Cog6ToothIcon className="w-5 h-5 text-navy-500 group-hover:text-gold-400 transition-colors" />
            </div>
          </Link>

          <Link
            to={`/admin/${communityId}/music/providers`}
            className="bg-navy-800 border border-navy-700 hover:border-gold-500/50 rounded-lg p-6 transition-colors group"
          >
            <div className="flex items-center justify-between">
              <div>
                <h3 className="font-semibold text-sky-100 mb-1">Providers</h3>
                <p className="text-sm text-navy-400">Connect and manage services</p>
              </div>
              <RadioIcon className="w-5 h-5 text-navy-500 group-hover:text-gold-400 transition-colors" />
            </div>
          </Link>

          <Link
            to={`/admin/${communityId}/music/radio`}
            className="bg-navy-800 border border-navy-700 hover:border-gold-500/50 rounded-lg p-6 transition-colors group"
          >
            <div className="flex items-center justify-between">
              <div>
                <h3 className="font-semibold text-sky-100 mb-1">Radio Stations</h3>
                <p className="text-sm text-navy-400">Manage radio playlists</p>
              </div>
              <SparklesIcon className="w-5 h-5 text-navy-500 group-hover:text-gold-400 transition-colors" />
            </div>
          </Link>
        </div>
      </div>

      {/* Detailed Queue Section */}
      <div className="bg-navy-800 border border-navy-700 rounded-lg overflow-hidden">
        <div className="p-6 border-b border-navy-700">
          <h2 className="text-lg font-semibold text-sky-100 flex items-center">
            <MusicalNoteIcon className="w-5 h-5 mr-2" />
            Full Queue ({data.queue.length} songs)
          </h2>
        </div>

        {data.queue.length > 0 ? (
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead className="bg-navy-900">
                <tr>
                  <th className="text-left py-3 px-4 text-navy-400 font-medium text-sm">#</th>
                  <th className="text-left py-3 px-4 text-navy-400 font-medium text-sm">Title</th>
                  <th className="text-left py-3 px-4 text-navy-400 font-medium text-sm">Artist</th>
                  <th className="text-left py-3 px-4 text-navy-400 font-medium text-sm">Duration</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-navy-700">
                {data.queue.map((track, index) => (
                  <tr key={track.id ?? index} className="hover:bg-navy-700/50">
                    <td className="py-3 px-4 text-navy-400 text-sm">{index + 1}</td>
                    <td className="py-3 px-4">
                      <p className="font-medium text-sky-100 truncate">{track.title}</p>
                    </td>
                    <td className="py-3 px-4 text-navy-400 text-sm truncate">{track.artist}</td>
                    <td className="py-3 px-4 text-navy-400 text-sm">{formatDuration(track.duration)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="p-8 text-center">
            <MusicalNoteIcon className="w-12 h-12 text-navy-600 mx-auto mb-2" />
            <p className="text-navy-400">Queue is empty. Add songs to get started!</p>
          </div>
        )}
      </div>

      {/* Refresh Button */}
      <div className="flex justify-end">
        <button
          onClick={fetchMusicData}
          className="px-4 py-2 bg-gold-500 hover:bg-gold-600 text-navy-900 font-medium rounded-lg transition-colors"
        >
          Refresh Data
        </button>
      </div>
    </div>
  );
}

export default AdminMusicDashboard;
