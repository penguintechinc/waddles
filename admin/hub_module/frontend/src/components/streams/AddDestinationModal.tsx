import { useEffect, useMemo, useState, type FormEvent } from 'react';
import {
  ArrowTopRightOnSquareIcon,
  ExclamationTriangleIcon,
  EyeIcon,
  EyeSlashIcon,
  MagnifyingGlassIcon,
  XMarkIcon,
} from '@heroicons/react/24/outline';
import { adminApi } from '../../services/api';
import { safeExternalUrl } from '../../services/communityOverviewApi';

export interface IngestServer {
  id: string;
  label: string;
  region: string;
  url: string;
  recommended: boolean;
  protocol: string;
}

export interface StreamPlatformPreset {
  platform: string;
  platform_code: number;
  display_name: string;
  endpoint_mode: string;
  oauth_autofill_supported: boolean;
  oauth_configured: boolean;
  recommended_url: string | null;
  url_placeholder: string;
  help_url: string | null;
  notes: string | null;
  source: string;
  servers: IngestServer[];
}

export interface EditableDestination {
  id: string;
  platform: string;
  rtmp_url: string;
  max_resolution: string;
  enabled: boolean;
  force_cut: boolean;
  key_reentry_required?: boolean;
}

interface YoutubeCandidate {
  id: string;
  title: string;
  server_preview: string;
}

interface AddDestinationModalProps {
  isOpen: boolean;
  communityId: string;
  presets: StreamPlatformPreset[];
  youtubeImportAvailable: boolean;
  existingDestination?: EditableDestination | null;
  onClose: () => void;
  onSuccess: (message: string) => void;
}

const FALLBACK_PLATFORMS: StreamPlatformPreset[] = [
  {
    platform: 'twitch',
    platform_code: 1,
    display_name: 'Twitch',
    endpoint_mode: 'catalog',
    oauth_autofill_supported: true,
    oauth_configured: false,
    recommended_url: 'rtmps://live.twitch.tv:443/app',
    url_placeholder: 'rtmps://live.twitch.tv:443/app',
    help_url: 'https://dashboard.twitch.tv/settings/stream',
    notes: 'Select an ingest server or enter your Twitch stream key.',
    source: 'fallback',
    servers: [
      {
        id: 'twitch-auto',
        label: 'Auto (Global Default)',
        region: 'Global',
        url: 'rtmps://live.twitch.tv:443/app',
        recommended: true,
        protocol: 'rtmps',
      },
    ],
  },
  {
    platform: 'youtube',
    platform_code: 2,
    display_name: 'YouTube',
    endpoint_mode: 'static',
    oauth_autofill_supported: true,
    oauth_configured: false,
    recommended_url: 'rtmps://a.rtmps.youtube.com:443/live2',
    url_placeholder: 'rtmps://a.rtmps.youtube.com:443/live2',
    help_url: 'https://studio.youtube.com/',
    notes: 'Use primary or backup YouTube Live ingest.',
    source: 'static',
    servers: [
      {
        id: 'youtube-primary-rtmps',
        label: 'Primary YouTube Ingest (RTMPS)',
        region: 'Global',
        url: 'rtmps://a.rtmps.youtube.com:443/live2',
        recommended: true,
        protocol: 'rtmps',
      },
    ],
  },
  {
    platform: 'kick',
    platform_code: 4,
    display_name: 'Kick',
    endpoint_mode: 'template_manual',
    oauth_autofill_supported: false,
    oauth_configured: false,
    recommended_url: null,
    url_placeholder: 'rtmps://fa723fc1b171.global-contribute.live-video.net:443/app',
    help_url: 'https://kick.com/dashboard/settings/stream',
    notes: 'Kick assigns a unique RTMPS URL per account in Creator Dashboard.',
    source: 'static',
    servers: [],
  },
  {
    platform: 'facebook',
    platform_code: 3,
    display_name: 'Facebook Live',
    endpoint_mode: 'static',
    oauth_autofill_supported: false,
    oauth_configured: false,
    recommended_url: 'rtmps://live-api-s.facebook.com:443/rtmp/',
    url_placeholder: 'rtmps://live-api-s.facebook.com:443/rtmp/',
    help_url: 'https://www.facebook.com/live/producer/',
    notes: 'Copy your persistent stream key from Facebook Live Producer.',
    source: 'static',
    servers: [
      {
        id: 'facebook-primary-rtmps',
        label: 'Primary Facebook Live (RTMPS)',
        region: 'Global',
        url: 'rtmps://live-api-s.facebook.com:443/rtmp/',
        recommended: true,
        protocol: 'rtmps',
      },
    ],
  },
  {
    platform: 'custom',
    platform_code: 5,
    display_name: 'Custom RTMP/RTMPS',
    endpoint_mode: 'custom',
    oauth_autofill_supported: false,
    oauth_configured: false,
    recommended_url: null,
    url_placeholder: 'rtmps://your-server.example:443/live',
    help_url: null,
    notes: 'Enter any publicly reachable rtmp:// or rtmps:// server URL.',
    source: 'static',
    servers: [],
  },
];

const OAUTH_ERRORS: Record<string, string> = {
  access_denied: 'Authorization was cancelled.',
  missing_code: 'Authorization did not return a code. Please try again.',
  invalid_or_expired_state: 'Authorization session expired. Please try again.',
  state_binding_mismatch: 'Authorization session mismatch. Please start the connection again.',
  oauth_not_configured: 'OAuth autofill is not configured for this tenant yet.',
  exchange_failed: 'Could not complete authorization with the platform.',
  stream_key_fetch_failed: 'Could not fetch your stream key from the platform.',
  no_youtube_streams: 'No reusable YouTube live streams were found on that account.',
  cap_reached: 'Free destination limit reached. Upgrade your community to add more enabled destinations.',
  save_failed: 'Could not save the destination securely. Please try again.',
};

const RESOLUTIONS = [
  { value: '720p', label: '720p' },
  { value: '1080p', label: '1080p' },
  { value: '1440p', label: '1440p (2K)' },
  { value: '2160p', label: '2160p (4K)' },
];

function extractErrorMessage(err: unknown, fallback: string): string {
  const maybe = err as { response?: { status?: number; data?: { error?: { code?: string; message?: string } | string } } };
  const serverErr = maybe.response?.data?.error;
  if (typeof serverErr === 'string' && serverErr.trim()) return serverErr;
  if (serverErr && typeof serverErr === 'object') {
    if (serverErr.code === 'RELAY_DESTINATION_CAP_REACHED') {
      return serverErr.message || 'Enabled destination cap reached. Upgrade to Premium for unlimited destinations.';
    }
    if (serverErr.code === 'FEATURE_DISABLED') {
      return serverErr.message || 'Stream relay destinations are currently disabled.';
    }
    if (serverErr.message) return serverErr.message;
  }
  return fallback;
}

function isValidRtmpUrl(url: string): boolean {
  const trimmed = url.trim().toLowerCase();
  return trimmed.startsWith('rtmps://') || trimmed.startsWith('rtmp://');
}

export function AddDestinationModal({
  isOpen,
  communityId,
  presets,
  youtubeImportAvailable,
  existingDestination = null,
  onClose,
  onSuccess,
}: AddDestinationModalProps) {
  const isEdit = Boolean(existingDestination);
  const catalog = presets.length > 0 ? presets : FALLBACK_PLATFORMS;
  const fallbackPreset = FALLBACK_PLATFORMS[0] as StreamPlatformPreset;

  const [platform, setPlatform] = useState(existingDestination?.platform || (catalog[0] ?? fallbackPreset).platform);
  const [serverSearch, setServerSearch] = useState('');
  const [useCustomUrl, setUseCustomUrl] = useState(false);
  const [rtmpUrl, setRtmpUrl] = useState('');
  const [streamKey, setStreamKey] = useState('');
  const [showKey, setShowKey] = useState(false);
  const [maxResolution, setMaxResolution] = useState('1080p');
  const [enabled, setEnabled] = useState(true);
  const [forceCut, setForceCut] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [oauthPending, setOauthPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selectionToken, setSelectionToken] = useState<string | null>(null);
  const [candidates, setCandidates] = useState<YoutubeCandidate[]>([]);

  const activePreset = useMemo(
    () => catalog.find((p) => p.platform === platform) ?? catalog[0] ?? fallbackPreset,
    [catalog, platform, fallbackPreset],
  );

  const filteredServers = useMemo(() => {
    const query = serverSearch.trim().toLowerCase();
    if (!query) return activePreset.servers;
    return activePreset.servers.filter(
      (s) =>
        s.label.toLowerCase().includes(query) ||
        s.region.toLowerCase().includes(query) ||
        s.url.toLowerCase().includes(query),
    );
  }, [activePreset.servers, serverSearch]);

  const helpHref = safeExternalUrl(activePreset.help_url);

  // Reset form cleanly when opened or switching target destination.
  useEffect(() => {
    if (!isOpen) return;
    setError(null);
    setStreamKey('');
    setShowKey(false);
    setServerSearch('');
    setSelectionToken(null);
    setCandidates([]);
    setOauthPending(false);

    if (existingDestination) {
      setPlatform(existingDestination.platform);
      setRtmpUrl(existingDestination.key_reentry_required ? '' : '');
      setUseCustomUrl(true);
      setMaxResolution(existingDestination.max_resolution || '1080p');
      setEnabled(existingDestination.enabled !== false);
      setForceCut(Boolean(existingDestination.force_cut));
      return;
    }

    const initial = catalog.find((p) => p.platform === 'twitch') ?? catalog[0] ?? fallbackPreset;
    setPlatform(initial.platform);
    setUseCustomUrl(initial.servers.length === 0);
    setRtmpUrl(initial.recommended_url || initial.servers[0]?.url || '');
    setMaxResolution('1080p');
    setEnabled(true);
    setForceCut(false);
  }, [isOpen, existingDestination, catalog, fallbackPreset]);

  // Listen for same-origin OAuth popup callback messages.
  useEffect(() => {
    if (!isOpen) return;
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      const data = event.data as {
        type?: string;
        platform?: string;
        ok?: boolean;
        destinationId?: string;
        selectionToken?: string;
        candidates?: YoutubeCandidate[];
        error?: string;
      } | null;
      if (!data || data.type !== 'STREAM_DEST_OAUTH_CALLBACK') return;

      setOauthPending(false);
      if (!data.ok) {
        const msg = OAUTH_ERRORS[data.error || ''] || 'Platform connection failed.';
        setError(msg);
        return;
      }
      if (data.selectionToken && Array.isArray(data.candidates) && data.candidates.length > 0) {
        setSelectionToken(data.selectionToken);
        setCandidates(data.candidates);
        setError(null);
        return;
      }
      onSuccess(`${data.platform === 'youtube' ? 'YouTube' : 'Twitch'} destination connected`);
      onClose();
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [isOpen, onClose, onSuccess]);

  // Escape closes modal.
  useEffect(() => {
    if (!isOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isOpen, onClose]);

  if (!isOpen) return null;

  const handlePlatformChange = (nextPlatform: string) => {
    setPlatform(nextPlatform);
    setError(null);
    setServerSearch('');
    setSelectionToken(null);
    setCandidates([]);
    const preset = catalog.find((p) => p.platform === nextPlatform);
    if (!preset) return;
    if (preset.servers.length > 0) {
      setUseCustomUrl(false);
      setRtmpUrl(preset.recommended_url || preset.servers[0]?.url || '');
    } else {
      setUseCustomUrl(true);
      setRtmpUrl('');
    }
  };

  const handleStartOAuth = async (targetPlatform: 'twitch' | 'youtube') => {
    setError(null);
    setOauthPending(true);
    try {
      const payload: { maxResolution: string; ingestUrl?: string } = { maxResolution };
      if (rtmpUrl.trim() && isValidRtmpUrl(rtmpUrl)) {
        payload.ingestUrl = rtmpUrl.trim();
      }
      const res = await adminApi.authorizeStreamDestinationOAuth(communityId, targetPlatform, payload);
      const url = res.data?.authorizeUrl;
      if (!url) {
        throw new Error('Missing authorize URL');
      }
      const popup = window.open(url, `waddles-stream-oauth-${targetPlatform}`, 'width=560,height=700');
      if (!popup) {
        setOauthPending(false);
        setError('Popup blocked by browser. Allow popups for this site and try again.');
      }
    } catch (err) {
      setOauthPending(false);
      setError(extractErrorMessage(err, `Failed to start ${targetPlatform} connection.`));
    }
  };

  const handleImportYoutube = async () => {
    setError(null);
    setOauthPending(true);
    try {
      const payload: { maxResolution: string; ingestUrl?: string } = { maxResolution };
      if (rtmpUrl.trim() && isValidRtmpUrl(rtmpUrl)) {
        payload.ingestUrl = rtmpUrl.trim();
      }
      const res = await adminApi.importYoutubeStreamDestination(communityId, payload);
      if (res.data?.destination) {
        onSuccess('YouTube destination imported');
        onClose();
        return;
      }
      if (res.data?.selectionToken && Array.isArray(res.data?.candidates)) {
        setSelectionToken(res.data.selectionToken);
        setCandidates(res.data.candidates);
        return;
      }
      setError('No YouTube stream could be imported.');
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to import from connected YouTube account.'));
    } finally {
      setOauthPending(false);
    }
  };

  const handlePickCandidate = async (candidateId: string) => {
    if (!selectionToken) return;
    setError(null);
    setSubmitting(true);
    try {
      await adminApi.selectYoutubeStreamDestination(communityId, {
        selectionToken,
        candidateId,
        maxResolution,
      });
      onSuccess('YouTube destination connected');
      onClose();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to save selected YouTube stream.'));
    } finally {
      setSubmitting(false);
    }
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);

    if (isEdit && existingDestination) {
      const patch: Record<string, unknown> = {
        max_resolution: maxResolution,
        enabled,
        force_cut: forceCut,
      };
      const trimmedUrl = rtmpUrl.trim();
      const trimmedKey = streamKey.trim();
      if (existingDestination.key_reentry_required && (!trimmedUrl || !trimmedKey)) {
        setError('This legacy destination requires re-entering both the server URL and stream key.');
        return;
      }
      if (trimmedUrl) {
        if (!isValidRtmpUrl(trimmedUrl)) {
          setError('Server URL must start with rtmps:// or rtmp://');
          return;
        }
        patch.rtmp_url = trimmedUrl;
      }
      if (trimmedKey) {
        patch.stream_key = trimmedKey;
      }
      setSubmitting(true);
      try {
        await adminApi.updateStreamDestination(communityId, existingDestination.id, patch);
        onSuccess('Destination updated');
        onClose();
      } catch (err) {
        setError(extractErrorMessage(err, 'Failed to update destination.'));
      } finally {
        setSubmitting(false);
      }
      return;
    }

    const trimmedUrl = rtmpUrl.trim();
    const trimmedKey = streamKey.trim();
    if (!trimmedUrl || !isValidRtmpUrl(trimmedUrl)) {
      setError('Server URL must start with rtmps:// or rtmp://');
      return;
    }
    if (!trimmedKey) {
      setError('Stream key is required.');
      return;
    }
    setSubmitting(true);
    try {
      await adminApi.addStreamDestination(communityId, {
        platform,
        rtmp_url: trimmedUrl,
        stream_key: trimmedKey,
        max_resolution: maxResolution,
        enabled,
        force_cut: forceCut,
      });
      onSuccess('Destination added');
      onClose();
    } catch (err) {
      setError(extractErrorMessage(err, 'Failed to add destination.'));
    } finally {
      setSubmitting(false);
    }
  };

  const kickWarning =
    platform === 'kick' && rtmpUrl.trim().length > 0 && !rtmpUrl.trim().toLowerCase().startsWith('rtmps://');

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="dest-modal-title"
        className="w-full max-w-lg max-h-[90vh] overflow-y-auto rounded-xl border border-line bg-surface p-6 shadow-2xl"
      >
        <div className="mb-4 flex items-center justify-between">
          <h2 id="dest-modal-title" className="text-lg font-semibold text-white">
            {isEdit ? `Edit ${activePreset.display_name} Destination` : 'Add Relay Destination'}
          </h2>
          <button
            type="button"
            aria-label="Close modal"
            onClick={onClose}
            className="rounded-lg p-1 text-fg-muted hover:bg-surface-raised hover:text-white"
          >
            <XMarkIcon className="h-5 w-5" />
          </button>
        </div>

        {error ? (
          <div role="alert" className="mb-4 rounded-lg border border-red-500/60 bg-red-500/15 px-3 py-2 text-sm text-red-200">
            {error}
          </div>
        ) : null}

        {selectionToken && candidates.length > 0 ? (
          <div className="space-y-4" data-testid="youtube-stream-picker">
            <p className="text-sm text-fg-secondary">
              Multiple reusable YouTube live streams were found. Choose which one to connect:
            </p>
            <ul className="space-y-2">
              {candidates.map((cand) => (
                <li key={cand.id}>
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => void handlePickCandidate(cand.id)}
                    className="flex w-full items-center justify-between rounded-lg border border-line bg-surface-raised p-3 text-left hover:border-sky-500"
                  >
                    <div>
                      <p className="font-medium text-white">{cand.title}</p>
                      <p className="text-xs text-fg-muted">{cand.server_preview}</p>
                    </div>
                    <span className="text-xs font-medium text-sky-400">Select</span>
                  </button>
                </li>
              ))}
            </ul>
            <button type="button" onClick={onClose} className="btn btn-secondary w-full">
              Cancel
            </button>
          </div>
        ) : (
          <form onSubmit={(e) => void handleSubmit(e)} className="space-y-4">
            {/* Platform Selector */}
            <div>
              <label htmlFor="dest-platform" className="mb-1 block text-sm text-fg-muted">
                Platform
              </label>
              <select
                id="dest-platform"
                value={platform}
                disabled={isEdit}
                onChange={(e) => handlePlatformChange(e.target.value)}
                className="input w-full"
              >
                {catalog.map((item) => (
                  <option key={item.platform} value={item.platform}>
                    {item.display_name}
                  </option>
                ))}
              </select>
              {activePreset.notes ? (
                <p className="mt-1 text-xs text-fg-muted">
                  {activePreset.notes}{' '}
                  {helpHref ? (
                    <a
                      href={helpHref}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-0.5 text-sky-400 hover:underline"
                    >
                      Open Creator Dashboard
                      <ArrowTopRightOnSquareIcon className="h-3 w-3" aria-hidden="true" />
                    </a>
                  ) : null}
                </p>
              ) : null}
            </div>

            {/* OAuth Autofill (Add mode only) */}
            {!isEdit && (platform === 'twitch' || platform === 'youtube') ? (
              <div className="space-y-2 rounded-lg border border-sky-500/30 bg-sky-500/10 p-3">
                <p className="text-xs font-medium text-sky-200">
                  Quick Connect (OBS-style — stream key stays server-side)
                </p>
                <div className="flex flex-wrap gap-2">
                  {platform === 'twitch' ? (
                    <button
                      type="button"
                      disabled={oauthPending || !activePreset.oauth_configured}
                      onClick={() => void handleStartOAuth('twitch')}
                      className="btn btn-sm bg-purple-600 text-white hover:bg-purple-500 disabled:opacity-50"
                    >
                      {oauthPending ? 'Waiting for Twitch…' : 'Connect with Twitch'}
                    </button>
                  ) : (
                    <>
                      <button
                        type="button"
                        disabled={oauthPending || !activePreset.oauth_configured}
                        onClick={() => void handleStartOAuth('youtube')}
                        className="btn btn-sm bg-red-600 text-white hover:bg-red-500 disabled:opacity-50"
                      >
                        {oauthPending ? 'Waiting for YouTube…' : 'Connect with YouTube'}
                      </button>
                      {youtubeImportAvailable ? (
                        <button
                          type="button"
                          disabled={oauthPending}
                          onClick={() => void handleImportYoutube()}
                          className="btn btn-sm btn-secondary"
                        >
                          Import from connected YouTube
                        </button>
                      ) : null}
                    </>
                  )}
                </div>
                {!activePreset.oauth_configured ? (
                  <p className="text-xs text-fg-muted">
                    OAuth app not configured for this tenant — enter your server URL and stream key manually below.
                  </p>
                ) : null}
              </div>
            ) : null}

            {/* Ingest Server Selector */}
            {activePreset.servers.length > 0 ? (
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <label htmlFor="dest-server-search" className="text-sm text-fg-muted">
                    Ingest Server
                  </label>
                  <button
                    type="button"
                    onClick={() => setUseCustomUrl((prev) => !prev)}
                    className="text-xs text-sky-400 hover:underline"
                  >
                    {useCustomUrl ? 'Choose preset server' : 'Use custom server URL'}
                  </button>
                </div>

                {!useCustomUrl ? (
                  <>
                    <div className="relative">
                      <MagnifyingGlassIcon
                        className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-fg-muted"
                        aria-hidden="true"
                      />
                      <input
                        id="dest-server-search"
                        type="text"
                        value={serverSearch}
                        onChange={(e) => setServerSearch(e.target.value)}
                        placeholder="Filter servers by city or region…"
                        className="input w-full pl-9 text-sm"
                      />
                    </div>
                    <div
                      role="listbox"
                      aria-label="Ingest servers"
                      className="max-h-40 overflow-y-auto rounded-lg border border-line bg-surface-raised"
                    >
                      {filteredServers.length === 0 ? (
                        <p className="p-3 text-xs text-fg-muted">No matching servers.</p>
                      ) : (
                        filteredServers.map((server) => {
                          const selected = rtmpUrl === server.url;
                          return (
                            <button
                              key={server.id}
                              type="button"
                              role="option"
                              aria-selected={selected}
                              onClick={() => setRtmpUrl(server.url)}
                              className={`flex w-full items-center justify-between gap-2 border-b border-line/60 px-3 py-2 text-left text-xs last:border-b-0 ${
                                selected ? 'bg-sky-500/20 text-white' : 'text-fg-secondary hover:bg-surface'
                              }`}
                            >
                              <div className="min-w-0">
                                <p className="truncate font-medium">
                                  {server.label}
                                  {server.recommended ? (
                                    <span className="ml-2 rounded bg-emerald-500/20 px-1.5 py-0.5 text-[10px] text-emerald-300">
                                      Recommended
                                    </span>
                                  ) : null}
                                </p>
                                <p className="truncate text-[11px] text-fg-muted">{server.url}</p>
                              </div>
                              <span className="shrink-0 uppercase text-[10px] text-fg-muted">
                                {server.protocol}
                              </span>
                            </button>
                          );
                        })
                      )}
                    </div>
                  </>
                ) : null}
              </div>
            ) : null}

            {/* Custom / Manual Server URL */}
            {(useCustomUrl || activePreset.servers.length === 0) ? (
              <div>
                <label htmlFor="dest-rtmp-url" className="mb-1 block text-sm text-fg-muted">
                  Server URL (RTMP / RTMPS){isEdit && !existingDestination?.key_reentry_required ? ' — leave blank to keep current' : ''}
                </label>
                <input
                  id="dest-rtmp-url"
                  type="text"
                  value={rtmpUrl}
                  onChange={(e) => setRtmpUrl(e.target.value)}
                  placeholder={activePreset.url_placeholder}
                  className="input w-full text-sm"
                  required={!isEdit || Boolean(existingDestination?.key_reentry_required)}
                />
                {kickWarning ? (
                  <p className="mt-1 flex items-center gap-1 text-xs text-amber-300">
                    <ExclamationTriangleIcon className="h-4 w-4 shrink-0" aria-hidden="true" />
                    Kick requires an encrypted rtmps:// URL from Creator Dashboard.
                  </p>
                ) : null}
              </div>
            ) : null}

            {/* Stream Key */}
            <div>
              <label htmlFor="dest-stream-key" className="mb-1 block text-sm text-fg-muted">
                Stream Key{isEdit && !existingDestination?.key_reentry_required ? ' — leave blank to keep current' : ''}
              </label>
              <div className="flex gap-2">
                <input
                  id="dest-stream-key"
                  type={showKey ? 'text' : 'password'}
                  value={streamKey}
                  onChange={(e) => setStreamKey(e.target.value)}
                  placeholder="Your platform stream key"
                  className="input flex-1 text-sm"
                  autoComplete="off"
                  required={!isEdit || Boolean(existingDestination?.key_reentry_required)}
                />
                <button
                  type="button"
                  aria-label={showKey ? 'Hide destination stream key' : 'Show destination stream key'}
                  onClick={() => setShowKey((prev) => !prev)}
                  className="btn btn-secondary"
                >
                  {showKey ? <EyeSlashIcon className="h-4 w-4" /> : <EyeIcon className="h-4 w-4" />}
                </button>
              </div>
            </div>

            {/* Resolution */}
            <div>
              <label htmlFor="dest-max-resolution" className="mb-1 block text-sm text-fg-muted">
                Max Resolution
              </label>
              <select
                id="dest-max-resolution"
                value={maxResolution}
                onChange={(e) => setMaxResolution(e.target.value)}
                className="input w-full"
              >
                {RESOLUTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="flex flex-wrap gap-6 pt-1 text-sm text-fg-secondary">
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={enabled}
                  onChange={(e) => setEnabled(e.target.checked)}
                />
                Enabled
              </label>
              <label className="inline-flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={forceCut}
                  onChange={(e) => setForceCut(e.target.checked)}
                />
                Force cut
              </label>
            </div>

            <div className="flex justify-end gap-2 border-t border-line pt-4">
              <button type="button" onClick={onClose} className="btn btn-secondary">
                Cancel
              </button>
              <button type="submit" disabled={submitting} className="btn btn-primary">
                {submitting ? 'Saving…' : isEdit ? 'Save Changes' : 'Add Destination'}
              </button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
