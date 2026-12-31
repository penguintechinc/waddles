import { useState, useEffect } from 'react';
import { useParams, Link } from 'react-router-dom';
import api from '../../services/api';
import { adminApi } from '../../services/api';
import { isLicensedFeatureError } from '../../components/ui';
import {
  UserGroupIcon,
  PuzzlePieceIcon,
  ComputerDesktopIcon,
  GlobeAltIcon,
  InboxIcon,
  TicketIcon,
  BoltIcon,
} from '@heroicons/react/24/outline';

function safeNull(promise) {
  return promise.catch((err) => {
    const status = err?.response?.status;
    if (isLicensedFeatureError(err) || status === 402 || status === 403 || status === 404 || status === 503) {
      return null;
    }
    throw err;
  });
}

function AdminHome() {
  const { communityId } = useParams();
  const [stats, setStats] = useState(null);
  const [liveEvents, setLiveEvents] = useState([]);
  const [liveError, setLiveError] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let active = true;
    async function fetchStats() {
      try {
        const [members, sources, bundles, domains, joinReqs, supportStats, live] = await Promise.all([
          safeNull(adminApi.getMembers(communityId, { limit: 1 })),
          safeNull(adminApi.getBrowserSources(communityId)),
          safeNull(api.get(`/api/v1/apps/community/${communityId}/activation`)),
          safeNull(adminApi.getDomains(communityId)),
          safeNull(api.get(`/api/v1/admin/${communityId}/join-requests`, { params: { status: 'pending', limit: 1 } })),
          safeNull(adminApi.getSupportStats(communityId)),
          api.get(`/api/v1/community/${communityId}/live-activity`, { params: { limit: 8 } }).catch((err) => {
            if (active) setLiveError(err?.response?.data?.error?.message || 'Unable to load recent live activity.');
            return null;
          }),
        ]);
        if (!active) return;
        setStats({
          memberCount: members?.data?.pagination?.total ?? null,
          sourceCount: sources?.data?.sources?.length ?? null,
          bundleCount: Array.isArray(bundles?.data?.bundles) ? bundles.data.bundles.length : null,
          domainCount: Array.isArray(domains?.data?.domains) ? domains.data.domains.length : null,
          pendingJoins: joinReqs?.data?.pagination?.total ?? null,
          openTickets: supportStats?.data?.stats?.open ?? null,
        });
        setLiveEvents(Array.isArray(live?.data?.events) ? live.data.events : []);
      } catch (err) {
        console.error('Failed to fetch stats:', err);
      } finally {
        if (active) setLoading(false);
      }
    }
    fetchStats();
    return () => {
      active = false;
    };
  }, [communityId]);

  const cards = [
    { to: `/admin/${communityId}/members`, icon: UserGroupIcon, label: 'Members', value: stats?.memberCount, color: 'bg-blue-500' },
    { to: `/admin/${communityId}/bundles`, icon: PuzzlePieceIcon, label: 'Active Bundles', value: stats?.bundleCount, color: 'bg-purple-500' },
    { to: `/admin/${communityId}/stream-overlays`, icon: ComputerDesktopIcon, label: 'Browser Sources', value: stats?.sourceCount, color: 'bg-green-500' },
    { to: `/admin/${communityId}/domains`, icon: GlobeAltIcon, label: 'Custom Domains', value: stats?.domainCount, color: 'bg-orange-500' },
    { to: `/admin/${communityId}/join-requests`, icon: InboxIcon, label: 'Pending Join Requests', value: stats?.pendingJoins, color: 'bg-amber-500' },
    { to: `/admin/${communityId}/support`, icon: TicketIcon, label: 'Open Support Tickets', value: stats?.openTickets, color: 'bg-rose-500' },
  ];

  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-bold">Community Admin</h1>

      {loading ? (
        <div className="flex justify-center py-12">
          <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-waddle-orange"></div>
        </div>
      ) : (
        <>
          <div className="grid sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6 gap-4">
            {cards.map((card) => (
              <Link key={card.to} to={card.to} className="card hover:shadow-md transition-shadow">
                <div className="p-5">
                  <div className={`w-11 h-11 rounded-lg ${card.color} flex items-center justify-center mb-3`}>
                    <card.icon className="w-6 h-6 text-white" />
                  </div>
                  <div className="text-3xl font-bold">{card.value ?? '—'}</div>
                  <div className="text-sm text-fg-muted">{card.label}</div>
                </div>
              </Link>
            ))}
          </div>

          <section className="card" aria-label="Recent Live Activity" data-testid="admin-recent-live-activity">
            <div className="card-header flex items-center justify-between">
              <h2 className="font-semibold flex items-center gap-2">
                <BoltIcon className="w-5 h-5 text-sky-400" aria-hidden="true" />
                Recent Live Activity
              </h2>
              <Link to={`/admin/${communityId}/live-activity`} className="text-sm text-interactive hover:text-interactive-hover">
                View all
              </Link>
            </div>
            <div className="p-4">
              {liveError ? (
                <p className="text-sm text-fg-muted">{liveError}</p>
              ) : liveEvents.length === 0 ? (
                <p className="text-sm text-fg-muted">No recent bot or platform interactions recorded yet.</p>
              ) : (
                <ul className="divide-y divide-line">
                  {liveEvents.map((ev) => (
                    <li key={ev.id} className="py-2.5 text-sm flex items-start justify-between gap-4">
                      <div className="min-w-0">
                        <span className="inline-block mr-2 rounded bg-surface-raised px-1.5 py-0.5 text-xs uppercase text-fg-secondary">
                          {ev.platform}
                        </span>
                        <span className="font-medium text-fg">{ev.actor || 'Unknown'}</span>
                        {ev.message_in ? (
                          <span className="text-fg-secondary"> — {ev.message_in}</span>
                        ) : null}
                      </div>
                      <span className="shrink-0 text-xs text-fg-muted">
                        {ev.occurred_at ? new Date(ev.occurred_at).toLocaleString() : ''}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </section>
        </>
      )}
    </div>
  );
}

export default AdminHome;
