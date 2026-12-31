import { Link } from 'react-router-dom';
import {
  ChatBubbleLeftRightIcon,
  GlobeAltIcon,
  SignalIcon,
  UsersIcon,
  VideoCameraIcon,
} from '@heroicons/react/24/outline';
import {
  safeExternalUrl,
  type CommunityProfile,
} from '../../services/communityOverviewApi';
import type { MyCommunity, PublicCommunity } from '../../services/myCommunitiesApi';
import { roleLabel } from './communityRoles';

export interface CommunityHeaderProps {
  membership: MyCommunity;
  /** Public details (logo, banner, name) when available; the header renders from `membership` alone. */
  details: PublicCommunity | undefined;
  /** Extended profile (aboutExtended, social links, website, Discord invite). */
  profile?: CommunityProfile | undefined;
  /** Number of currently live streams for the live indicator pill. */
  liveCount?: number;
  canAdminister: boolean;
}

/**
 * BuddyGroup-style full-bleed cover hero with overlapping logo, identity pills,
 * live indicator, safe social links, and primary action bar.
 */
export function CommunityHeader({
  membership,
  details,
  profile,
  liveCount = 0,
  canAdminister,
}: CommunityHeaderProps) {
  const communityId = membership.id;
  const name = profile?.displayName ?? details?.displayName ?? membership.displayName;
  const description = profile?.description ?? details?.description ?? null;
  const bannerUrl = safeExternalUrl(profile?.bannerUrl ?? details?.bannerUrl) ?? (profile?.bannerUrl?.startsWith('/') ? profile.bannerUrl : details?.bannerUrl?.startsWith('/') ? details.bannerUrl : null);
  const logoUrl = profile?.logoUrl ?? details?.logoUrl ?? null;
  const memberCount = profile?.memberCount ?? details?.memberCount ?? null;
  const websiteUrl = safeExternalUrl(profile?.websiteUrl);
  const discordInviteUrl = safeExternalUrl(profile?.discordInviteUrl);
  const socialEntries = Object.entries(profile?.socialLinks ?? {}).slice(0, 3);

  return (
    <header className="card mb-6 overflow-hidden p-0">
      <div className="relative h-40 w-full bg-gradient-to-br from-navy-800 via-sky-900/60 to-accent/25 sm:h-52">
        {bannerUrl ? (
          <img
            src={bannerUrl}
            alt=""
            className="h-full w-full object-cover"
          />
        ) : null}
        <div className="absolute inset-0 bg-gradient-to-t from-surface via-surface/35 to-transparent" />
        {liveCount > 0 ? (
          <span
            data-testid="header-live-pill"
            className="absolute right-4 top-4 inline-flex items-center gap-1.5 rounded-full bg-danger px-3 py-1 text-xs font-semibold text-white shadow"
          >
            <SignalIcon className="h-3.5 w-3.5 animate-pulse" aria-hidden="true" />
            {liveCount} Live
          </span>
        ) : null}
      </div>

      <div className="px-5 pb-5 sm:px-6">
        <div className="-mt-12 flex flex-wrap items-end justify-between gap-4 sm:-mt-14">
          <div className="flex min-w-0 items-end gap-4">
            <div className="relative flex h-24 w-24 shrink-0 items-center justify-center overflow-hidden rounded-2xl border-4 border-surface bg-surface-raised shadow-md sm:h-28 sm:w-28">
              {logoUrl ? (
                <img src={logoUrl} alt="" className="h-full w-full object-cover" />
              ) : (
                <img src="/waddlebot-logo.png" alt="" className="h-16 w-16" />
              )}
            </div>
            <div className="min-w-0 pb-1">
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="truncate text-2xl font-bold text-fg sm:text-3xl">{name}</h1>
                <span className="rounded-full bg-surface-raised px-2.5 py-0.5 text-xs font-medium text-fg-secondary">
                  {roleLabel(membership.role)}
                </span>
              </div>
              {description ? (
                <p className="mt-1 line-clamp-2 max-w-2xl text-sm text-fg-secondary">{description}</p>
              ) : null}
            </div>
          </div>
        </div>

        <div className="mt-4 flex flex-wrap items-center justify-between gap-4 border-t border-line pt-4">
          <div className="flex flex-wrap items-center gap-2 text-xs text-fg-secondary">
            <span className="inline-flex items-center gap-1.5 rounded-full bg-surface-raised px-3 py-1 font-medium text-fg">
              <UsersIcon className="h-3.5 w-3.5 text-interactive" aria-hidden="true" />
              <span>{memberCount !== null ? `${memberCount.toLocaleString()} members` : 'Members'}</span>
            </span>
            {profile?.platform ? (
              <span className="rounded-full bg-surface-raised px-3 py-1 capitalize">
                {profile.platform}
              </span>
            ) : null}
            {websiteUrl ? (
              <a
                href={websiteUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 rounded-full bg-surface-raised px-3 py-1 text-interactive hover:text-interactive-hover"
              >
                <GlobeAltIcon className="h-3.5 w-3.5" aria-hidden="true" />
                Website
              </a>
            ) : null}
            {discordInviteUrl ? (
              <a
                href={discordInviteUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 rounded-full bg-indigo-500/15 px-3 py-1 font-medium text-indigo-300 hover:bg-indigo-500/25"
              >
                Discord
              </a>
            ) : null}
            {socialEntries.map(([label, href]) => (
              <a
                key={label}
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                className="rounded-full bg-surface-raised px-3 py-1 capitalize text-fg-secondary hover:text-fg"
              >
                {label}
              </a>
            ))}
          </div>

          <nav aria-label="Community actions" className="flex flex-wrap items-center gap-2">
            <Link
              to={`/community/${communityId}/interact`}
              className="btn btn-secondary inline-flex items-center gap-1.5 text-sm"
            >
              <ChatBubbleLeftRightIcon className="h-4 w-4" aria-hidden="true" />
              Chat &amp; Forums
            </Link>
            <Link
              to={`/community/${communityId}/town-hall`}
              className="btn btn-secondary inline-flex items-center gap-1.5 text-sm"
            >
              <VideoCameraIcon className="h-4 w-4" aria-hidden="true" />
              Town Hall
            </Link>
            {canAdminister ? (
              <Link to={`/admin/${communityId}`} className="btn btn-primary text-sm">
                Admin Panel
              </Link>
            ) : null}
          </nav>
        </div>
      </div>
    </header>
  );
}
