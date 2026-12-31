import { Link, useLocation, useParams, useNavigate } from 'react-router-dom';
import { useAuth } from '../contexts/AuthContext';
import VendorRequestFooter from '../components/VendorRequestFooter';
import {
  HomeIcon,
  UserGroupIcon,
  ChatBubbleLeftRightIcon,
  VideoCameraIcon,
  Cog6ToothIcon,
  UserCircleIcon,
  UserIcon,
  ChartBarIcon,
  ChartBarSquareIcon,
  BuildingStorefrontIcon,
  ShieldCheckIcon,
  ShoppingCartIcon,
  LinkIcon,
  TrophyIcon,
  InboxStackIcon,
  MusicalNoteIcon,
  ServerStackIcon,
  TicketIcon,
  CubeIcon,
  CodeBracketIcon,
  BuildingOffice2Icon,
  KeyIcon,
  LockClosedIcon,
  ArrowDownTrayIcon,
  PuzzlePieceIcon,
} from '@heroicons/react/24/outline';
import { useEffect, useMemo, useState } from 'react';
import GlobalBanner from '../components/GlobalBanner';
import { SidebarMenu, SidebarMenuTrigger } from '@penguintechinc/react-libs';
import UserDropdown from '../components/UserDropdown';
import { MAIN_CONTENT_ID, RouteAnnouncer, RouteOutlet, SkipLink } from '../components/ui';
import { WADDLES_SIDEBAR_COLORS } from '../theme/sidebarTheme';
import { useSidebarNav } from './useSidebarNav';
import { useFeatureFlag } from '../lib/useFeatureFlag';
import { bundleAdminApi } from '../services/bundleAdminApi';

function DashboardLayout() {
  const { user, isSuperAdmin, isVendor, isAnalyticsConsumer, isCommunityAdmin, hasScope, tenantSlug } = useAuth();
  // Tenant admin authz is scope-based; the slug comes from the auth context, never user input.
  const isTenantAdmin = Boolean(hasScope?.('tenant:admin') && tenantSlug);
  // KMS (BYOK) is gated by its own scope; it can be held without tenant:admin.
  const canKms = Boolean(hasScope?.('compliance.kms:admin') && tenantSlug);
  const location = useLocation();
  const { id, communityId: paramCommunityId } = useParams();
  const communityId = id || paramCommunityId;
  const navigate = useNavigate();
  const [mobileOpen, setMobileOpen] = useState(false);
  const [memberModules, setMemberModules] = useState([]);
  // Music page is feature-flagged (defaults OFF); only advertise it when the page will render.
  const musicEnabled = useFeatureFlag('waddles.music.queue-page');

  useEffect(() => {
    if (!communityId || location.pathname.startsWith('/admin')) {
      setMemberModules([]);
      return;
    }
    let active = true;
    bundleAdminApi
      .listMemberModules(communityId)
      .then((mods) => {
        if (active && Array.isArray(mods)) setMemberModules(mods);
      })
      .catch(() => {
        if (active) setMemberModules([]);
      });
    return () => {
      active = false;
    };
  }, [communityId, location.pathname]);

  const activeGroupKey = useMemo(() => {
    if (location.pathname.startsWith('/superadmin') || location.pathname.startsWith('/admin/platform')) {
      return 'super-admin';
    }
    if (location.pathname.startsWith('/tenant/')) return 'tenant-admin';
    if (!communityId) return 'main';
    if (location.pathname.startsWith('/admin')) return 'community-admin';
    return 'community';
  }, [communityId, location.pathname]);

  const categories = useMemo(() => {
    const cats = [];

    if (!communityId) {
      const mainItems = [
        { name: 'My Communities', href: '/dashboard', icon: HomeIcon },
        { name: 'My Profile', href: '/dashboard/profile', icon: UserIcon },
        { name: 'Account Settings', href: '/dashboard/settings', icon: UserCircleIcon },
        { name: 'My Channels', href: '/dashboard/my-channels', icon: LinkIcon },
        { name: 'My Analytics', href: '/dashboard/my-analytics', icon: ChartBarIcon },
      ];

      // Platform Analytics — visible to analytics consumers and super admins
      if (isAnalyticsConsumer || isSuperAdmin) {
        mainItems.push({ name: 'Platform Analytics', href: '/platform/analytics', icon: ChartBarIcon });
      }

      cats.push({
        key: 'main',
        header: 'Navigation',
        collapsible: false,
        defaultOpen: true,
        items: mainItems,
      });
    } else {
      // Community nav — Settings moved to community-admin group
      cats.push({
        key: 'community',
        header: 'Community',
        collapsible: true,
        defaultOpen: true,
        items: [
          { name: 'Overview', href: `/dashboard/community/${communityId}`, icon: HomeIcon },
          { name: 'Members', href: `/dashboard/community/${communityId}/members`, icon: UserGroupIcon },
          { name: 'Chat & Forums', href: `/community/${communityId}/interact`, icon: ChatBubbleLeftRightIcon },
          { name: 'Town Hall', href: `/community/${communityId}/town-hall`, icon: VideoCameraIcon },
          { name: 'Leaderboard', href: `/dashboard/community/${communityId}/leaderboard`, icon: TrophyIcon },
          { name: 'Inventory', href: `/community/${communityId}/inventory`, icon: InboxStackIcon },
          ...(musicEnabled
            ? [{ name: 'Music', href: `/community/${communityId}/music`, icon: MusicalNoteIcon }]
            : []),
          { name: 'Game Servers', href: `/community/${communityId}/game-servers`, icon: ServerStackIcon },
          { name: 'Support', href: `/community/${communityId}/support/submit`, icon: TicketIcon },
        ],
      });

      if (memberModules.length > 0) {
        cats.push({
          key: 'modules',
          header: 'Modules',
          collapsible: true,
          defaultOpen: true,
          items: [
            { name: 'All Modules', href: `/community/${communityId}/modules`, icon: PuzzlePieceIcon },
            ...memberModules.map((mod) => ({
              name: mod.title,
              href: `/community/${communityId}/modules/${encodeURIComponent(mod.appId)}`,
              icon: PuzzlePieceIcon,
            })),
          ],
        });
      }

      if (isCommunityAdmin(communityId)) {
        cats.push({
          key: 'community-admin',
          header: 'Community Admin',
          collapsible: true,
          defaultOpen: activeGroupKey === 'community-admin',
          items: [
            { name: 'Community Settings', href: `/dashboard/community/${communityId}/settings`, icon: Cog6ToothIcon },
            { name: 'Moderation', href: `/admin/${communityId}/security`, icon: ShieldCheckIcon },
            { name: 'Admin Panel', href: `/admin/${communityId}`, icon: BuildingStorefrontIcon },
          ],
        });
      }
    }

    if (isVendor) {
      cats.push({
        key: 'vendor',
        header: 'Vendor',
        collapsible: true,
        defaultOpen: activeGroupKey === 'vendor',
        items: [
          { name: 'Dashboard', href: '/vendor/dashboard', icon: ChartBarIcon },
          { name: 'My Submissions', href: '/vendor/submissions', icon: BuildingStorefrontIcon },
          { name: 'Submit New Module', href: '/vendor/submit', icon: ShoppingCartIcon },
          { name: 'My Modules', href: '/vendor/modules', icon: CubeIcon },
          { name: 'Analytics', href: '/vendor/analytics', icon: ChartBarSquareIcon },
          { name: 'Discount Codes', href: '/vendor/discount-codes', icon: TicketIcon },
          { name: 'GitHub Sync', href: '/vendor/github-sync', icon: CodeBracketIcon },
          { name: 'Settings', href: '/vendor/settings', icon: Cog6ToothIcon },
        ],
      });
    }

    if (isSuperAdmin) {
      cats.push({
        key: 'super-admin',
        header: 'Super Admin',
        collapsible: true,
        defaultOpen: activeGroupKey === 'super-admin',
        items: [
          { name: 'Dashboard', href: '/superadmin', icon: ChartBarIcon },
          { name: 'Communities', href: '/superadmin/communities', icon: HomeIcon },
          { name: 'Tenants', href: '/superadmin/tenants', icon: BuildingOffice2Icon },
          { name: 'App Bundles', href: '/superadmin/bundles/apps', icon: InboxStackIcon },
          { name: 'Service Bundles', href: '/superadmin/bundles/services', icon: Cog6ToothIcon },
          { name: 'User Management', href: '/superadmin/users', icon: UserIcon },
          { name: 'Vendor Requests', href: '/superadmin/vendor-requests', icon: ShoppingCartIcon },
          { name: 'Analytics', href: '/superadmin/analytics', icon: ChartBarIcon },
          { name: 'Platform Config', href: '/superadmin/platform-config', icon: Cog6ToothIcon },
        ],
      });
    }

    if (isTenantAdmin || canKms) {
      const base = `/tenant/${encodeURIComponent(tenantSlug)}`;
      const items = [];
      if (isTenantAdmin) {
        items.push(
          { name: 'Overview', href: base, icon: BuildingOffice2Icon },
          { name: 'Settings', href: `${base}/settings`, icon: Cog6ToothIcon },
          { name: 'Admins', href: `${base}/admins`, icon: UserGroupIcon },
          { name: 'Communities', href: `${base}/communities`, icon: HomeIcon },
          { name: 'Community tiers', href: `${base}/community-tiers`, icon: TrophyIcon },
          { name: 'License', href: `${base}/license`, icon: KeyIcon },
          { name: 'Bundles', href: `${base}/bundles`, icon: InboxStackIcon },
          { name: 'Reputation', href: `${base}/reputation`, icon: TrophyIcon },
          { name: 'Discord App', href: `${base}/discord-app`, icon: ChatBubbleLeftRightIcon },
          { name: 'Data Privacy', href: `${base}/privacy`, icon: LockClosedIcon },
        );
      }
      if (canKms) {
        items.push({ name: 'Encryption keys (BYOK)', href: `${base}/kms`, icon: KeyIcon });
      }
      if (isTenantAdmin) {
        items.push({ name: 'Ingest sources', href: `${base}/ingest-sources`, icon: ArrowDownTrayIcon });
      }
      cats.push({
        key: 'tenant-admin',
        header: 'Tenant Admin',
        collapsible: true,
        defaultOpen: activeGroupKey === 'tenant-admin',
        items,
      });
    }

    return cats;
  }, [communityId, activeGroupKey, isTenantAdmin, canKms, tenantSlug, isSuperAdmin, isVendor, isAnalyticsConsumer, isCommunityAdmin, musicEnabled, memberModules]);

  const footer = useMemo(
    () => [
      {
        name: user?.displayName || user?.username || 'Account',
        href: '/dashboard/profile',
        icon: UserCircleIcon,
      },
    ],
    [user?.displayName, user?.username],
  );
  const nav = useSidebarNav(categories, footer, location.pathname, navigate);

  const brand = (
    <Link to="/" className="flex items-center gap-2 rounded-control">
      <img src="/waddlebot-logo.png" alt="" className="h-8 w-8" />
      <span className="text-xl font-bold text-fg-accent">Waddles</span>
    </Link>
  );

  return (
    <div className="min-h-screen bg-app">
      <SkipLink />
      <RouteAnnouncer />
      <SidebarMenu
        logo={brand}
        categories={nav.categories}
        currentPath={nav.currentPath}
        onNavigate={nav.onNavigate}
        footerItems={nav.footerItems}
        autoCollapse={true}
        activeGroupKey={activeGroupKey}
        width="w-64"
        themeMode="dark"
        colors={WADDLES_SIDEBAR_COLORS}
        mobileOpen={mobileOpen}
        onMobileClose={() => setMobileOpen(false)}
      />

      <div data-testid="dashboard-content-shell" className="flex min-h-screen flex-col lg:pl-64">
        <GlobalBanner />
        <header className="sticky top-0 z-30 flex h-16 items-center justify-between border-b border-line bg-surface/95 px-4 backdrop-blur sm:px-6 lg:px-8">
          <div className="flex items-center gap-3">
            <SidebarMenuTrigger
              onClick={() => setMobileOpen((o) => !o)}
              isOpen={mobileOpen}
              themeMode="dark"
              colors={WADDLES_SIDEBAR_COLORS}
            />
            <div className="lg:hidden">{brand}</div>
          </div>
          <UserDropdown />
        </header>

        <main id={MAIN_CONTENT_ID} tabIndex={-1} className="flex-1 px-4 py-8 focus:outline-none sm:px-6 lg:px-8">
          <div className="mx-auto w-full max-w-7xl">
            <RouteOutlet />
          </div>
        </main>
        <VendorRequestFooter />
      </div>
    </div>
  );
}

export default DashboardLayout;
