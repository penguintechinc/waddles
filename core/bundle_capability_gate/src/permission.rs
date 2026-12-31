//! The `PermissionId` catalog (spec SS1): every permission this platform's
//! Android-style consent flow can grant, with its risk level, the
//! `CapabilityKind` label it maps to, and its default quota shape.
//!
//! The catalog is **closed** (spec SS2.3: "Reject an unknown permission id
//! outright -- the catalog is closed, not extensible per-bundle") -- adding
//! a permission means adding a variant here, never accepting an arbitrary
//! string from a manifest at parse time.

use std::fmt;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};
use std::time::Duration;

use crate::platform_table::TableOp;
use crate::storage_access::StorageOp;

/// No `net.http.private-ip` grant may be coarser than this -- mirrors
/// hub-api's own `_MAX_PRIVATE_PREFIX_V4/6` (`bundle_permission_catalog.py`).
/// A /8 would hand a bundle the whole RFC1918 `10.0.0.0/8` block; /16 (v4) /
/// /64 (v6) is the widest an operator should ever hand a single bundle.
const MAX_PRIVATE_PREFIX_V4: u8 = 16;
const MAX_PRIVATE_PREFIX_V6: u8 = 64;

/// AWS IMDSv2's IPv6 metadata address -- outside `fe80::/10`, so it needs
/// its own explicit check (mirrors `bundle_permission_catalog.py`).
const METADATA_V6: Ipv6Addr = Ipv6Addr::new(0xfd00, 0x0ec2, 0, 0, 0, 0, 0, 0x0254);

fn ipv6_is_link_local(v6: &Ipv6Addr) -> bool {
    (v6.segments()[0] & 0xffc0) == 0xfe80
}

fn ipv6_is_unique_local(v6: &Ipv6Addr) -> bool {
    (v6.segments()[0] & 0xfe00) == 0xfc00
}

/// Loopback, link-local, or cloud-metadata -- always denied regardless of
/// family or instance policy (spec: "Loopback, link-local and metadata...
/// are ALWAYS denied, even with private-ip"). This crate does not (yet) know
/// this cluster's own pod/service/node CIDRs -- that check lives at
/// hub-api's manifest/grant-time validation (`bundle_permission_catalog.
/// py::_cluster_deny_networks`), which runs before any grant this crate's
/// `GrantSnapshot` would ever serve; a defense-in-depth cluster-CIDR check
/// here is a follow-up once this crate gains a config-injection point for
/// per-deployment CIDRs.
fn is_always_denied_ip(ip: &IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            v4.is_loopback() || v4.is_link_local() || *v4 == Ipv4Addr::new(169, 254, 169, 254)
        }
        IpAddr::V6(v6) => v6.is_loopback() || ipv6_is_link_local(v6) || *v6 == METADATA_V6,
    }
}

fn is_globally_routable(ip: &IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            !v4.is_private()
                && !v4.is_loopback()
                && !v4.is_link_local()
                && !v4.is_broadcast()
                && !v4.is_documentation()
                && !v4.is_unspecified()
        }
        IpAddr::V6(v6) => {
            !v6.is_loopback()
                && !ipv6_is_link_local(v6)
                && !ipv6_is_unique_local(v6)
                && !v6.is_unspecified()
        }
    }
}

fn is_rfc1918_or_ula(ip: &IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => v4.is_private(),
        IpAddr::V6(v6) => ipv6_is_unique_local(v6),
    }
}

/// Parses `<ip>` or `<ip>/<prefix>` -- a bare IP is treated as `/32` (v4) or
/// `/128` (v6), the full width, so the prefix-bound check below is trivially
/// satisfied for a single address.
fn parse_ip_and_prefix(value: &str) -> Option<(IpAddr, u8)> {
    match value.split_once('/') {
        Some((addr_str, prefix_str)) => {
            let addr: IpAddr = addr_str.parse().ok()?;
            let max_prefix = if addr.is_ipv4() { 32 } else { 128 };
            let prefix: u8 = prefix_str.parse().ok()?;
            if prefix > max_prefix {
                return None;
            }
            Some((addr, prefix))
        }
        None => {
            let addr: IpAddr = value.parse().ok()?;
            let full = if addr.is_ipv4() { 32 } else { 128 };
            Some((addr, full))
        }
    }
}

fn mask_ipv4(addr: Ipv4Addr, prefix: u8) -> Ipv4Addr {
    let bits = u32::from(addr);
    let mask: u32 = if prefix == 0 {
        0
    } else {
        !0u32 << (32 - prefix)
    };
    Ipv4Addr::from(bits & mask)
}

fn mask_ipv6(addr: Ipv6Addr, prefix: u8) -> Ipv6Addr {
    let bits = u128::from(addr);
    let mask: u128 = if prefix == 0 {
        0
    } else {
        !0u128 << (128 - prefix)
    };
    Ipv6Addr::from(bits & mask)
}

/// Android-style risk tier (spec SS1). `Normal` permissions are shown on
/// every consent screen but never block approval on a per-id ack; `Dangerous`
/// permissions require an explicit reviewer/admin ack at every tier that
/// sees them for the first time (spec SS3).
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub enum Risk {
    Normal,
    Dangerous,
}

/// Mirrors (but is deliberately independent of) `wit/waddle-bundle/
/// stage.wit`'s `CapabilityKind` variants plus this spec's new ones
/// (`Objects`, `Overlay`, `Ai`, `Users`, `Telemetry`, `Reputation`) --
/// audit/documentation metadata only. Reconciling this with the real WIT
/// binding type (`penguin_bundle_host::wire::CapabilityKind`) is the linker-
/// wiring integration task (spec SS12 Phase 4's `CapabilityHandler::handle`
/// item), not this crate, which has no dependency on `penguin-bundle-host`.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub enum CapabilityKind {
    Kv,
    Db,
    Objects,
    Http,
    Relay,
    Moderation,
    Overlay,
    Ai,
    Media,
    Users,
    Telemetry,
    Reputation,
    /// `economy.read`/`economy.wager`/`economy.transfer` -- the shared
    /// community currency (issue #714).
    Economy,
    /// `identity.resolve` -- resolves the triggering actor / a mention target
    /// to the community `user_uuid` the economy and reputation capabilities
    /// require (UUID-only, never PII).
    Identity,
    Flags,
    Context,
    Clock,
    Log,
    /// `streaming.lifecycle.subscribe` -- read-only subscription to
    /// svc-streaming-rust's stream-lifecycle hooks (`wit/waddle-bundle/
    /// stage.wit`'s `streaming-lifecycle` export, issue #456). No
    /// enforcement mechanics live in this crate yet; host wiring is a
    /// separate implementation task.
    Streaming,
    /// `interaction.pii.receive` -- raw PII delivery in form/modal/
    /// interaction inputs. No enforcement mechanics live in this crate;
    /// the host's default-filter behavior when this is NOT granted is a
    /// separate implementation task.
    Interaction,
}

/// A permission's default quota shape (spec SS1's "Default quota" column).
/// Only the shapes this gate itself enforces on the hot path are numeric
/// ([`Quota::CallsPerWindow`], [`Quota::ReputationDelta`]) --
/// byte/row/object-count ceilings are [`Quota::Descriptive`]: real, but
/// enforced by the capability-specific implementation downstream of
/// `authorize()` (spec SS5.3's "post-authorize" layer), never by this gate.
#[derive(Clone, Debug, PartialEq)]
pub enum Quota {
    Unlimited,
    /// A simple rate limit: at most `max_calls` per `window` (e.g. `net.http`'s
    /// 10 rps, `overlay.media`'s 1/10s, `ai.generate`'s 10/min). A breach is
    /// [`crate::denied::Denied::RateLimited`].
    CallsPerWindow {
        max_calls: u32,
        window: Duration,
    },
    /// `reputation.*.write`'s three-part cap (spec SS1, SS7.3): a per-call
    /// magnitude bound, a per-target-user daily aggregate, and a per-
    /// community-or-tenant daily aggregate. A per-call breach is
    /// [`crate::denied::Denied::DeltaOutOfBounds`]; either aggregate breach
    /// is [`crate::denied::Denied::QuotaExceeded`].
    ReputationDelta {
        per_call_abs_max: i32,
        per_user_daily_abs_max: i64,
        per_scope_daily_abs_max: i64,
    },
    /// `economy.wager`/`economy.transfer`'s three-part CURRENCY cap (issue
    /// #714). Deliberately a separate family from [`Quota::ReputationDelta`]:
    /// reputation's ceilings (5 per call / 5 per user per day) are a
    /// points-nudge scale and would make a currency unusable, while the
    /// currency amounts here are `i64` (a `BIGINT` balance), unsigned in the
    /// WIT, and metered as the call's absolute amount (a wager meters its
    /// STAKE and, separately against the same ceilings, the PAYOUT it credits
    /// -- the mint cap; a transfer its amount). A per-call breach is
    /// [`crate::denied::Denied::AmountOutOfBounds`]; either aggregate breach
    /// is [`crate::denied::Denied::QuotaExceeded`].
    EconomyAmount {
        per_call_abs_max: i64,
        per_user_daily_abs_max: i64,
        per_scope_daily_abs_max: i64,
    },
    /// Real, but not numerically enforced by this gate -- see the type doc.
    Descriptive(&'static str),
}

/// The permission-id family -- the part of the catalog id before any `:`
/// parameter (spec SS1's id column, e.g. `net.http` for `net.http:<host>`).
/// Used as the catalog lookup key and for the AppScoped/ReputationScoped
/// split (spec SS5.2).
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
pub enum PermissionFamily {
    StorageKv,
    StorageTables,
    /// `storage.objects.read` -- get/head/list/presign-get on own prefix.
    StorageObjectsRead,
    /// `storage.objects.write` -- put/delete/tag/presign-put on own prefix.
    StorageObjectsWrite,
    /// `net.http.fqdn:<host>` -- the preferred, `Normal`-risk outbound-HTTP
    /// family (2026-09-28 decision). A bundle should reach for this family
    /// first; `NetHttpPublicIp`/`NetHttpPrivateIp` exist for the exceptional
    /// case where no stable hostname is available.
    NetHttpFqdn,
    /// `net.http.public-ip:<ip>` -- a bare, globally-routable IP with no
    /// FQDN. `Dangerous` (2026-09-28 refinement: an IP-literal target is
    /// opaque, rebinding/cache-poisoning-prone, and harder to audit than a
    /// hostname, regardless of whether the address itself is publicly
    /// routable).
    NetHttpPublicIp,
    /// `net.http.private-ip:<ip|cidr>` -- `Dangerous`, and additionally
    /// deny-by-default at the instance-policy layer (opt-in only) since this
    /// is the one family capable of naming the platform's own internal
    /// network. See [`crate::instance_policy`].
    NetHttpPrivateIp,
    ChatSend,
    /// `chat.delete:<platform>` -- delete a chat message on a platform
    /// (provider-framework Step 0, issue #719). `Dangerous`: a
    /// destructive moderation-class action on third-party content.
    ChatDelete,
    /// `dm.send:<platform>` -- send a direct message to a platform user
    /// (provider-framework Step 0, issue #719). `Dangerous` and the
    /// highest-risk outbound family: reaches a user outside any public
    /// channel (spam/phishing/harassment vector) and is PII-adjacent
    /// (addresses a specific platform identity).
    DmSend,
    Moderation,
    /// `message.edit:<platform>` -- Edit a bot-authored message in the triggering event's own channel; op `message.edit`.
    MessageEdit,
    /// `chat.clear:<platform>` -- Clear the whole chat of the triggering event's own channel; op `chat.clear` (host-executed tool path only, never `relay.push`).
    ChatClear,
    /// `webhook.manage:<platform>` -- Create channel webhooks (the reply carries a secret token that stays host-side); op `webhook.create` (host-executed tool path only, never `relay.push`).
    WebhookManage,
    /// `message.reaction:<platform>` -- Add a reaction to a message in the triggering event's own channel; op `reaction.add`.
    MessageReaction,
    /// `commands.register:<platform>` -- App-scoped slash-command registration (bulk overwrite) for the community's own application; op `commands.register`.
    CommandsRegister,
    /// `eventsub.manage:<platform>` -- Create/delete/list platform event subscriptions with the APP credential; ops `eventsub.create|delete|list`.
    EventsubManage,
    /// `interaction.respond:<platform>` -- Answer a platform interaction with the host-held interaction token; ops `interaction.callback|followup`.
    InteractionRespond,
    OverlayMedia,
    AiGenerate,
    MediaGenerate,
    UsersProfileRead,
    TelemetryLogs,
    TelemetryMetrics,
    ReputationRead,
    ReputationCommunityWrite,
    ReputationTenantWrite,
    /// `reputation.community.admin` -- the ADMIN-only absolute score override
    /// (bundle-MCP-tools P5): sets a member's score outright, outside the
    /// capped-delta quota. `Dangerous`: an admin must explicitly approve the
    /// grant, and a bundle holding it is expected to expose it only to admin
    /// callers.
    ReputationCommunityAdmin,
    /// `reputation.history.read` -- a user's reputation ledger page (core
    /// bundles only: the host refuses any non-`penguintechinc.waddles.` app).
    ReputationHistoryRead,
    /// `reputation.tenant.read` -- the user's aggregate across the tenant's
    /// communities and the tenant auto-ban policy (core bundles only).
    ReputationTenantRead,
    /// `reputation.moderation.write` -- moderation-class deltas (larger cap,
    /// e.g. -200 for a ban) and soft-ban writes (core/approved bundles only).
    ReputationModerationWrite,
    /// `reputation.floor_ban.lift` -- lets a bundle's CONFIRMED platform `mod.unban` lift the
    /// matching Waddles floor ban + soft ban in its own community (per-action scope; core
    /// moderation bundles on the explicit allowlist hold it implicitly).
    ReputationFloorBanLift,
    /// `economy.read` -- balance / max-bet / leaderboard reads (issue #714).
    EconomyRead,
    /// `economy.wager` -- atomic debit-stake/credit-payout (issue #714).
    EconomyWager,
    /// `economy.transfer` -- member-to-member currency transfer (issue #714).
    EconomyTransfer,
    /// `economy.credit` -- MINT (`credit` / `batch-credit` / `exchange`): the
    /// host-cap ops that CREATE currency (P4 Task 1). Mint-capped per call, per
    /// day and by the community supply ceiling.
    EconomyCredit,
    /// `economy.debit` -- SPEND/BURN (`debit` / `conditional-debit`) of the
    /// invocation's actor's own balance (P4 Task 1).
    EconomyDebit,
    /// `economy.admin_adjust` -- privileged absolute-set/delta of any member's
    /// balance (P4 Task 1). Admin-approved grant only; supply-capped.
    EconomyAdminAdjust,
    /// `economy.pot.pay` -- atomic multi-winner payout from the community pot
    /// (P4 Task 1). Moves existing currency; never mints.
    EconomyPotPay,
    /// `economy.transfer_from` -- ELEVATED, per-app admin-approved: lets an APP
    /// bundle (via the economy service bundle's tools) move or burn the funds
    /// of a member who is NOT the invocation's actor (the SuperPenguin
    /// `!steal` primitive). Recorded with the approving admin; host-side caps
    /// (`max_per_op` / `max_per_day` / `max_per_target_per_day` in the grant
    /// params) bound it per community and per app. Caller-checked: the grant
    /// that matters is the CALLING app's, not the service bundle's.
    EconomyTransferFrom,
    /// `economy.app_mint` -- ELEVATED, per-app admin-approved: lets an APP
    /// bundle create or set currency through the economy service bundle
    /// (`adjust_balance`, `credit`, `exchange`, `points_*`, `pay_pot`). Same
    /// approval/caps/audit model as `economy.transfer_from`.
    EconomyAppMint,
    /// `identity.resolve` -- resolve the invocation's triggering actor (and a
    /// mention target the triggering message carried) to the community
    /// `user_uuid` that `economy.*`/`reputation.*` name their targets by.
    /// UUID-only: the bundle never receives a platform id, handle or name.
    IdentityResolve,
    /// `connector.pii.read` -- gates the connector world's `identity.lookup`
    /// import, the ONE capability that returns raw PII (handle, display name)
    /// to a guest. `Dangerous`; global-approved, first-party-core-only (the
    /// executor additionally refuses to link it for a non-`penguintechinc.waddles.`
    /// app_id, `VerifiedManifest::may_link_identity`).
    ConnectorPiiRead,
    FlagsRead,
    PlatformScheduled,
    PlatformContext,
    PlatformClock,
    PlatformLog,
    /// `interaction.pii.receive` -- raw PII (not just a tenant-tokenized
    /// UUID) embedded in a form/modal/interaction input the bundle
    /// receives. `Dangerous`, DEFAULT NO: without this granted, the host
    /// filters PII out of interaction inputs before delivery (best-effort;
    /// the host-side filter is separate implementation work, not this
    /// catalog entry). Subject to the instance-policy layer like any other
    /// family (spec SS1.3).
    InteractionPiiReceive,
    /// `streaming.lifecycle.subscribe` -- gates linking a component's
    /// `streaming-lifecycle` WIT export (issue #456). Catalog/permission
    /// definition only; host-side enforcement (actually registering the
    /// export per grant) is a later task.
    StreamingLifecycleSubscribe,
    /// `tool.call:<target_app_id>:<tool>` -- invoke a named tool exported by
    /// another bundle (bundle-MCP-tools P2).  `Dangerous`.
    ToolCall,
    /// `platform.table.read:<table>.<column>` -- read one allowlisted platform
    /// table column, row-scoped to the invocation's community+tenant.
    /// `Dangerous`, NEVER auto-granted (not even to `penguintechinc.waddles.*`).
    PlatformTableRead,
    /// `platform.table.write:<table>.<column>` -- as above, write.
    PlatformTableWrite,
    /// `storage.<read|list|write|delete>:<prefix_owner>` -- access another
    /// bundle's object-storage prefix (spec 2026-11-06-bundle-object-storage).
    /// `Dangerous`, never auto-granted; tag-filtered host-side even once granted.
    StorageRead,
    StorageList,
    StorageWrite,
    StorageDelete,
    /// `gameserver.net` -- host-mediated TCP/UDP to admin-registered game-server
    /// connections (RCON, query). `Dangerous`, global-admin approved, first-party
    /// core only. The guest names a connection by UUID; address and RCON password
    /// stay host-side.
    GameserverNet,
    /// `translate.backend` -- host-mediated in-cluster LibreTranslate and
    /// opt-in TranslateGemma LLM refinement (`translate-backend` WIT interface).
    /// `Dangerous`, global-admin approved, first-party core only.
    TranslateBackend,
}

/// One row of the catalog table (spec SS1).
#[derive(Clone, Debug, PartialEq)]
pub struct CatalogEntry {
    pub family: PermissionFamily,
    pub risk: Risk,
    pub capability_kind: CapabilityKind,
    pub default_quota: Quota,
    /// Free-text from spec SS1's "Notes" column -- documentation only.
    pub notes: &'static str,
}

impl PermissionFamily {
    pub const ALL: &'static [PermissionFamily] = &[
        Self::StorageKv,
        Self::StorageTables,
        Self::StorageObjectsRead,
        Self::StorageObjectsWrite,
        Self::NetHttpFqdn,
        Self::NetHttpPublicIp,
        Self::NetHttpPrivateIp,
        Self::ChatSend,
        Self::ChatDelete,
        Self::DmSend,
        Self::Moderation,
        Self::MessageEdit,
        Self::ChatClear,
        Self::WebhookManage,
        Self::MessageReaction,
        Self::CommandsRegister,
        Self::EventsubManage,
        Self::InteractionRespond,
        Self::OverlayMedia,
        Self::AiGenerate,
        Self::MediaGenerate,
        Self::UsersProfileRead,
        Self::TelemetryLogs,
        Self::TelemetryMetrics,
        Self::ReputationRead,
        Self::ReputationCommunityWrite,
        Self::ReputationTenantWrite,
        Self::ReputationCommunityAdmin,
        Self::ReputationHistoryRead,
        Self::ReputationTenantRead,
        Self::ReputationModerationWrite,
        Self::ReputationFloorBanLift,
        Self::EconomyRead,
        Self::EconomyWager,
        Self::EconomyTransfer,
        Self::EconomyCredit,
        Self::EconomyDebit,
        Self::EconomyAdminAdjust,
        Self::EconomyPotPay,
        Self::EconomyTransferFrom,
        Self::EconomyAppMint,
        Self::IdentityResolve,
        Self::ConnectorPiiRead,
        Self::FlagsRead,
        Self::PlatformScheduled,
        Self::PlatformContext,
        Self::PlatformClock,
        Self::PlatformLog,
        Self::InteractionPiiReceive,
        Self::StreamingLifecycleSubscribe,
        Self::ToolCall,
        Self::PlatformTableRead,
        Self::PlatformTableWrite,
        Self::StorageRead,
        Self::StorageList,
        Self::StorageWrite,
        Self::StorageDelete,
        Self::GameserverNet,
        Self::TranslateBackend,
    ];

    /// The static catalog id prefix -- for a parameterized family
    /// (`net.http`, `chat.send`, `moderation`) this is the part before `:`.
    pub fn id_prefix(&self) -> &'static str {
        match self {
            Self::StorageKv => "storage.kv",
            Self::StorageTables => "storage.tables",
            Self::StorageObjectsRead => "storage.objects.read",
            Self::StorageObjectsWrite => "storage.objects.write",
            Self::NetHttpFqdn => "net.http.fqdn",
            Self::NetHttpPublicIp => "net.http.public-ip",
            Self::NetHttpPrivateIp => "net.http.private-ip",
            Self::ChatSend => "chat.send",
            Self::ChatDelete => "chat.delete",
            Self::DmSend => "dm.send",
            Self::Moderation => "moderation",
            Self::MessageEdit => "message.edit",
            Self::ChatClear => "chat.clear",
            Self::WebhookManage => "webhook.manage",
            Self::MessageReaction => "message.reaction",
            Self::CommandsRegister => "commands.register",
            Self::EventsubManage => "eventsub.manage",
            Self::InteractionRespond => "interaction.respond",
            Self::OverlayMedia => "overlay.media",
            Self::AiGenerate => "ai.generate",
            Self::MediaGenerate => "media.generate",
            Self::UsersProfileRead => "users.profile.read",
            Self::TelemetryLogs => "telemetry.logs",
            Self::TelemetryMetrics => "telemetry.metrics",
            Self::ReputationRead => "reputation.read",
            Self::ReputationCommunityWrite => "reputation.community.write",
            Self::ReputationTenantWrite => "reputation.tenant.write",
            Self::ReputationCommunityAdmin => "reputation.community.admin",
            Self::ReputationHistoryRead => "reputation.history.read",
            Self::ReputationTenantRead => "reputation.tenant.read",
            Self::ReputationModerationWrite => "reputation.moderation.write",
            Self::ReputationFloorBanLift => "reputation.floor_ban.lift",
            Self::EconomyRead => "economy.read",
            Self::EconomyWager => "economy.wager",
            Self::EconomyTransfer => "economy.transfer",
            Self::EconomyCredit => "economy.credit",
            Self::EconomyDebit => "economy.debit",
            Self::EconomyAdminAdjust => "economy.admin_adjust",
            Self::EconomyPotPay => "economy.pot.pay",
            Self::EconomyTransferFrom => "economy.transfer_from",
            Self::EconomyAppMint => "economy.app_mint",
            Self::IdentityResolve => "identity.resolve",
            Self::ConnectorPiiRead => "connector.pii.read",
            Self::FlagsRead => "flags.read",
            Self::PlatformScheduled => "platform.scheduled",
            Self::PlatformContext => "platform.context",
            Self::PlatformClock => "platform.clock",
            Self::PlatformLog => "platform.log",
            Self::InteractionPiiReceive => "interaction.pii.receive",
            Self::StreamingLifecycleSubscribe => "streaming.lifecycle.subscribe",
            Self::ToolCall => "tool.call",
            Self::PlatformTableRead => "platform.table.read",
            Self::PlatformTableWrite => "platform.table.write",
            Self::StorageRead => "storage.read",
            Self::StorageList => "storage.list",
            Self::StorageWrite => "storage.write",
            Self::StorageDelete => "storage.delete",
            Self::GameserverNet => "gameserver.net",
            Self::TranslateBackend => "translate.backend",
        }
    }

    /// `true` for families restricted strictly to first-party core bundles
    /// (`penguintechinc.waddles.*`).
    pub fn is_core_only(&self) -> bool {
        matches!(self, Self::TranslateBackend)
    }

    /// `true` for the families whose ids carry a `:<param>` suffix
    /// (spec SS1: `net.http:<host>`, `chat.send:<platform>`,
    /// `moderation.<platform>` -- the last is dot-joined in the spec table
    /// but parsed identically to the colon-joined pair here for a single
    /// consistent grammar; see [`PermissionId::parse`]).
    pub fn is_parameterized(&self) -> bool {
        matches!(
            self,
            Self::NetHttpFqdn
                | Self::NetHttpPublicIp
                | Self::NetHttpPrivateIp
                | Self::ChatSend
                | Self::ChatDelete
                | Self::DmSend
                | Self::Moderation
                | Self::MessageEdit
                | Self::ChatClear
                | Self::WebhookManage
                | Self::MessageReaction
                | Self::CommandsRegister
                | Self::EventsubManage
                | Self::InteractionRespond
                | Self::ToolCall
                | Self::PlatformTableRead
                | Self::PlatformTableWrite
                | Self::StorageRead
                | Self::StorageList
                | Self::StorageWrite
                | Self::StorageDelete
        )
    }

    /// spec SS5.2: `AppScoped` permissions have their resource derived
    /// server-side from `(tenant, community, app_id)` alone.
    pub fn is_app_scoped(&self) -> bool {
        !self.is_reputation_scoped() && !self.is_economy_scoped() && !self.is_tool_scoped()
    }

    /// bundle-MCP-tools P2: `tool.call` carries its own resource shape
    /// ([`crate::resource::ToolCallTarget`]).
    pub fn is_tool_scoped(&self) -> bool {
        matches!(self, Self::ToolCall)
    }

    /// issue #714: `economy.*` carries its own resource shape
    /// ([`crate::resource::EconomyTarget`]: zero, one or two target users
    /// plus a metered amount) and its own quota family, but reuses the
    /// reputation mechanism's call-time membership check for every user it
    /// names.
    pub fn is_economy_scoped(&self) -> bool {
        matches!(
            self,
            Self::EconomyRead
                | Self::EconomyWager
                | Self::EconomyTransfer
                | Self::EconomyCredit
                | Self::EconomyDebit
                | Self::EconomyAdminAdjust
                | Self::EconomyPotPay
                | Self::EconomyTransferFrom
                | Self::EconomyAppMint
        )
    }

    /// spec SS5.2 + SS10.2: `reputation.*` and `users.profile.read` share the
    /// identical target-user membership-check mechanism.
    pub fn is_reputation_scoped(&self) -> bool {
        matches!(
            self,
            Self::ReputationRead
                | Self::ReputationCommunityWrite
                | Self::ReputationTenantWrite
                | Self::ReputationCommunityAdmin
                | Self::ReputationHistoryRead
                | Self::ReputationTenantRead
                | Self::ReputationModerationWrite
                | Self::UsersProfileRead
        )
    }

    /// Which [`crate::resource::AppScopedResource`] variant a capability
    /// implementation must pass for this (necessarily `AppScoped`) family --
    /// a mismatch (e.g. `storage.kv`'s call site accidentally passing
    /// `Table`) is a host-wiring bug `authorize()` rejects as
    /// `resource_scope_mismatch` rather than silently deriving the wrong
    /// resource. Meaningless for a `ReputationScoped` family; callers only
    /// consult this after `is_app_scoped()` is confirmed true.
    pub fn expected_app_scoped_resource(&self) -> crate::resource::AppScopedResource {
        use crate::resource::AppScopedResource;
        match self {
            Self::StorageKv => AppScopedResource::KvState,
            Self::StorageTables => AppScopedResource::Table,
            Self::StorageObjectsRead | Self::StorageObjectsWrite => AppScopedResource::Objects,
            Self::OverlayMedia => AppScopedResource::Overlay,
            _ => AppScopedResource::None,
        }
    }

    /// The effective per-call amount bound of an `economy.wager`
    /// (`params.max_bet`) or `economy.transfer` (`params.max_amount`) grant:
    /// the community's declared value clamped to the catalog's
    /// `per_call_abs_max` ceiling; an absent, non-integer or `< 1` declaration
    /// means the ceiling itself. `None` for any other family. One definition
    /// shared by the gate and by the stage's durable store call so the two can
    /// never disagree about the bound (defense in depth against a declared
    /// value above the ceiling hub-api already rejects at approval time).
    pub fn economy_amount_bound(&self, params: &serde_json::Value) -> Option<i64> {
        let key = match self {
            Self::EconomyWager => "max_bet",
            Self::EconomyTransfer | Self::EconomyCredit | Self::EconomyDebit => "max_amount",
            _ => return None,
        };
        let Quota::EconomyAmount {
            per_call_abs_max, ..
        } = self.catalog_entry().default_quota
        else {
            return None;
        };
        Some(
            params
                .get(key)
                .and_then(serde_json::Value::as_i64)
                .filter(|v| *v >= 1)
                .map_or(per_call_abs_max, |v| v.min(per_call_abs_max)),
        )
    }

    pub fn catalog_entry(&self) -> CatalogEntry {
        match self {
            Self::StorageKv => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Kv,
                default_quota: Quota::Descriptive("64 KiB/value, 10k keys/app, KV_MAX_TTL_S"),
                notes: "Bundle's own ...:state hash -- grant is explicit, not implicit",
            },
            Self::StorageTables => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Db,
                default_quota: Quota::Descriptive("100k rows / 50 MB per (tenant, app)"),
                notes: "Exactly one table, in a server-derived schema (spec SS1.1)",
            },
            Self::StorageObjectsRead => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Objects,
                default_quota: Quota::Descriptive("1k objects / 500 MB per (tenant, app)"),
                notes: "Read (get/head/list/presign-get) on the bundle's own object prefix, spec SS6",
            },
            Self::StorageObjectsWrite => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Objects,
                default_quota: Quota::Descriptive("1k objects / 500 MB per (tenant, app)"),
                notes: "Write (put/delete/tag) on the bundle's own object prefix, spec SS6",
            },
            Self::NetHttpFqdn => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Http,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "10 rps, 1 MB response -- the preferred net.http form",
            },
            Self::NetHttpPublicIp => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Http,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "10 rps, 1 MB response; bare IP, no FQDN -- prefer net.http.fqdn",
            },
            Self::NetHttpPrivateIp => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Http,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "10 rps, 1 MB response; deny-by-default at the instance-policy layer, \
                        loopback/link-local/metadata/cluster CIDRs always denied",
            },
            Self::ChatSend => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive("existing relay rate limits (UsageBatcher)"),
                notes: "Action-stage only; outbound text is placeholder-only (spec SS10.4)",
            },
            Self::ChatDelete => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Moderation,
                default_quota: Quota::Descriptive(
                    "confirmed per-op (host waits for the platform); targets only the \
                     triggering event's own channel; UsageBatcher is metering only",
                ),
                notes: "Destructive moderation-class action; op `chat.delete` of the \
                        provider-framework outbound schema (issue #719)",
            },
            Self::DmSend => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive(
                    "enforced in svc_action: 10/min per (tenant, community, app) + 3/min per \
                     recipient; target must be a member of the triggering event's guild \
                     (UsageBatcher is metering only)",
                ),
                notes: "Highest-risk outbound family: reaches a user outside any public \
                        channel, PII-adjacent; op `dm.send` (issue #719)",
            },
            Self::Moderation => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Moderation,
                default_quota: Quota::Descriptive(
                    "existing relay-authz + UsageBatcher (wit-v1.1 SS2)",
                ),
                notes: "Subsumes wit-v1.1's bare `moderation` capability flag",
            },
            Self::MessageEdit => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive(
                    "host-enforced exact-template policy in svc_ingest sender_exec; \
                     destination ids come from host bindings only; UsageBatcher is metering only",
                ),
                notes: "Edit a bot-authored message in the triggering event's own channel; op `message.edit`",
            },
            Self::ChatClear => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive(
                    "host-enforced exact-template policy in svc_ingest sender_exec; \
                     destination ids come from host bindings only; UsageBatcher is metering only",
                ),
                notes: "Clear the whole chat of the triggering event's own channel; op `chat.clear` (host tool path only)",
            },
            Self::WebhookManage => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive(
                    "host-enforced exact-template policy in svc_ingest sender_exec; \
                     the created webhook's token never reaches a guest; UsageBatcher is metering only",
                ),
                notes: "Create channel webhooks; op `webhook.create` (host tool path only)",
            },
            Self::MessageReaction => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive(
                    "host-enforced exact-template policy in svc_ingest sender_exec; \
                     destination ids come from host bindings only; UsageBatcher is metering only",
                ),
                notes: "Add a reaction to a message in the triggering event's own channel; op `reaction.add`",
            },
            Self::CommandsRegister => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive(
                    "host-enforced exact-template policy in svc_ingest sender_exec; \
                     destination ids come from host bindings only; UsageBatcher is metering only",
                ),
                notes: "App-scoped slash-command registration (bulk overwrite) for the community's own application; op `commands.register`",
            },
            Self::EventsubManage => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive(
                    "host-enforced exact-template policy in svc_ingest sender_exec; \
                     destination ids come from host bindings only; UsageBatcher is metering only",
                ),
                notes: "Create/delete/list platform event subscriptions with the APP credential; ops `eventsub.create|delete|list`",
            },
            Self::InteractionRespond => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Relay,
                default_quota: Quota::Descriptive(
                    "host-enforced exact-template policy in svc_ingest sender_exec; \
                     destination ids come from host bindings only; UsageBatcher is metering only",
                ),
                notes: "Answer a platform interaction with the host-held interaction token; ops `interaction.callback|followup`",
            },
            Self::OverlayMedia => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Overlay,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 1,
                    window: Duration::from_secs(10),
                },
                notes: "<=30s duration; answers the !vso shoutout requirement",
            },
            Self::AiGenerate => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Ai,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(60),
                },
                notes: "2k prompt / 512 completion tokens; Enterprise enforcement NOT YET implemented (issue #858)",
            },
            Self::MediaGenerate => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Media,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 6,
                    window: Duration::from_secs(60),
                },
                notes: "image/music/video generation; Professional+ and BYOK required, enforced host-side in bundle_host_media (spec 2026-11-06)",
            },
            Self::UsersProfileRead => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Users,
                default_quota: Quota::Unlimited,
                notes: "Non-identifying attributes only (spec SS10.2)",
            },
            Self::TelemetryLogs => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Telemetry,
                default_quota: Quota::Descriptive("declared instruments only, per-instrument rate limit"),
                notes: "Mechanics owned by docs/bundle-telemetry-capability",
            },
            Self::TelemetryMetrics => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Telemetry,
                default_quota: Quota::Descriptive("declared instruments only, per-instrument rate limit"),
                notes: "Mechanics owned by docs/bundle-telemetry-capability",
            },
            Self::ReputationRead => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Reputation,
                default_quota: Quota::Unlimited,
                notes: "Own-scope + community/tenant leaderboard reads only -- never cross-tenant",
            },
            Self::ReputationCommunityWrite => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Reputation,
                default_quota: Quota::ReputationDelta {
                    per_call_abs_max: 5,
                    per_user_daily_abs_max: 5,
                    per_scope_daily_abs_max: 50,
                },
                notes: "spec SS7",
            },
            Self::ReputationTenantWrite => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Reputation,
                default_quota: Quota::ReputationDelta {
                    per_call_abs_max: 5,
                    per_user_daily_abs_max: 5,
                    per_scope_daily_abs_max: 200,
                },
                notes: "spec SS7; strictly a superset grant of community.write's bound",
            },
            Self::ReputationCommunityAdmin => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Reputation,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(60),
                },
                notes: "ADMIN-only absolute score override (bundle-MCP-tools P5); rate-limited, ledgered as admin_override, clamped",
            },
            Self::ReputationHistoryRead => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Reputation,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 20,
                    window: Duration::from_secs(1),
                },
                notes: "ledger history page; core bundles only (host refuses non-penguintechinc.waddles. apps)",
            },
            Self::ReputationTenantRead => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Reputation,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 20,
                    window: Duration::from_secs(1),
                },
                notes: "own tenant aggregate + tenant auto-ban policy; core bundles only; never cross-tenant",
            },
            Self::ReputationModerationWrite => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Reputation,
                default_quota: Quota::ReputationDelta {
                    per_call_abs_max: 200,
                    per_user_daily_abs_max: 400,
                    per_scope_daily_abs_max: 4_000,
                },
                notes: "moderation-class deltas + soft-ban writes; core/approved bundles only; separate from the activity cap",
            },
            Self::ReputationFloorBanLift => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Reputation,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 20,
                    window: Duration::from_secs(1),
                },
                notes: "lift the matching Waddles floor/soft ban after a confirmed platform unban; own community only",
            },
            Self::EconomyRead => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 20,
                    window: Duration::from_secs(1),
                },
                notes: "balance / max-bet / community leaderboard reads; never cross-tenant",
            },
            Self::EconomyWager => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::EconomyAmount {
                    per_call_abs_max: 1_000,
                    per_user_daily_abs_max: 10_000,
                    per_scope_daily_abs_max: 250_000,
                },
                notes: "issue #714; stake AND payout (the mint) metered; declared params.max_bet clamped to the per-call ceiling",
            },
            Self::EconomyTransfer => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::EconomyAmount {
                    per_call_abs_max: 1_000,
                    per_user_daily_abs_max: 5_000,
                    per_scope_daily_abs_max: 100_000,
                },
                notes: "issue #714; amount metered against the SENDER; declared params.max_amount clamped to the per-call ceiling",
            },
            Self::EconomyCredit => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::EconomyAmount {
                    per_call_abs_max: 1_000,
                    per_user_daily_abs_max: 10_000,
                    per_scope_daily_abs_max: 250_000,
                },
                notes: "P4 Task 1; MINT (credit/batch-credit/exchange); mint-capped per call, per day (durable store window) and by the community supply ceiling; declared params.max_amount clamped to the per-call ceiling",
            },
            Self::EconomyDebit => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::EconomyAmount {
                    per_call_abs_max: 1_000,
                    per_user_daily_abs_max: 10_000,
                    per_scope_daily_abs_max: 250_000,
                },
                notes: "P4 Task 1; SPEND/BURN of the invocation's actor's own balance (debit/conditional-debit); declared params.max_amount clamped to the per-call ceiling",
            },
            Self::EconomyAdminAdjust => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "P4 Task 1; privileged absolute-set/delta of a member's balance; ledger kind admin_adjust; bypasses the daily earn windows but is bounded by the community supply ceiling; needs an explicit reviewer ack",
            },
            Self::EconomyPotPay => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "P4 Task 1; atomic multi-winner payout from the reserved community pot account (explicit amounts, remainder stays in the pot); moves existing currency, never mints",
            },
            Self::EconomyTransferFrom => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "ELEVATED; an app moving/burning a NON-actor member's funds via the economy service; needs explicit per-app community-admin approval (recorded); durable host caps from the grant params (max_per_op/max_per_day/max_per_target_per_day) + audit row per call",
            },
            Self::EconomyAppMint => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Economy,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "ELEVATED; an app creating/setting currency via the economy service (adjust_balance+, credit, exchange, points_set/adjust, pay_pot); explicit per-app approval (recorded); durable host caps + audit row per call",
            },
            Self::PlatformTableRead | Self::PlatformTableWrite => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Db,
                default_quota: Quota::CallsPerWindow {
                    max_calls: if matches!(self, Self::PlatformTableWrite) {
                        5
                    } else {
                        20
                    },
                    window: Duration::from_secs(1),
                },
                notes: "platform-table access (2026-11-06 spec); table+column encoded in \
                        the id and allowlisted; row scope is host-injected community+tenant; \
                        never auto-granted, every grant needs an explicit global-admin approval",
            },
            Self::StorageRead | Self::StorageList | Self::StorageWrite | Self::StorageDelete => {
                CatalogEntry {
                    family: *self,
                    risk: Risk::Dangerous,
                    capability_kind: CapabilityKind::Db,
                    default_quota: Quota::CallsPerWindow {
                        max_calls: if matches!(self, Self::StorageRead | Self::StorageList) {
                            20
                        } else {
                            5
                        },
                        window: Duration::from_secs(1),
                    },
                    notes: "cross-prefix object-storage access (2026-11-06 spec); owner app_id encoded in the id; never auto-granted; host additionally tag-filters every op",
                }
            }
            Self::GameserverNet => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Db,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "host-mediated game-server network access (rcon/tcp/udp-exchange); \
                        connection id resolved host-side to an admin-registered, \
                        tenant+community-scoped connection; SSRF-guarded on the resolved IP; \
                        RCON password never enters the guest; never auto-granted, first-party \
                        core only",
            },
            Self::TranslateBackend => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Db,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 60,
                    window: Duration::from_secs(60),
                },
                notes: "host-mediated in-cluster LibreTranslate and opt-in TranslateGemma LLM \
                        refinement (translate-backend WIT interface); endpoints and keys stay \
                        host-side; never auto-granted, first-party core only",
            },
            Self::ToolCall => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Db,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 10,
                    window: Duration::from_secs(1),
                },
                notes: "bundle-MCP-tools P2; target+tool encoded in the id, op `tool.call`; \
                        a service tool call is security-sensitive so every grant needs an \
                        explicit reviewer ack",
            },
            Self::IdentityResolve => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Identity,
                default_quota: Quota::CallsPerWindow {
                    max_calls: 20,
                    window: Duration::from_secs(1),
                },
                notes: "actor + @mention target -> community user_uuid, UUID-only (no PII); \
                        fail-closed on unlinked/non-member/ambiguous; mention lookups are \
                        limited to references present in the triggering message",
            },
            Self::ConnectorPiiRead => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Identity,
                default_quota: Quota::Descriptive(
                    "enforced in the identity.lookup host import: per-connector-digest rate \
                     limit + 5 min TTL cache, tenant-scoped reads via the security-barrier \
                     views, counts-only audit",
                ),
                notes: "connector world only; returns raw PII (handle, display name) to a \
                        first-party core connector -- never grantable to a vendor \
                        bundle (spec connector-bundles SS3.1/3.3); op `identity.lookup`",
            },
            Self::FlagsRead => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Flags,
                default_quota: Quota::Unlimited,
                notes: "Was \"always granted\" -- now explicit, still auto-approved",
            },
            Self::PlatformScheduled => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Context,
                default_quota: Quota::Descriptive("60s floor interval, existing tenant quota (wit-v1.1 SS1)"),
                notes: "hub-api CRUD only -- no CapabilityKind of its own",
            },
            Self::PlatformContext => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Context,
                default_quota: Quota::Unlimited,
                notes: "Always-granted, zero-config",
            },
            Self::PlatformClock => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Clock,
                default_quota: Quota::Unlimited,
                notes: "Always-granted, zero-config",
            },
            Self::PlatformLog => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Log,
                default_quota: Quota::Unlimited,
                notes: "Always-granted, zero-config",
            },
            Self::InteractionPiiReceive => CatalogEntry {
                family: *self,
                risk: Risk::Dangerous,
                capability_kind: CapabilityKind::Interaction,
                default_quota: Quota::Descriptive(
                    "no gate-enforced quota -- this permission gates raw-PII delivery, not a \
                     call rate; the host's default-filter behavior when NOT granted is \
                     enforced at delivery time, separate implementation work",
                ),
                notes: "DEFAULT NO; without this grant the host filters PII out of \
                        form/modal/interaction inputs (best-effort)",
            },
            Self::StreamingLifecycleSubscribe => CatalogEntry {
                family: *self,
                risk: Risk::Normal,
                capability_kind: CapabilityKind::Streaming,
                default_quota: Quota::Descriptive(
                    "no call-rate quota -- host-pushed callbacks only, not a bundle-initiated call",
                ),
                notes: "Gates linking the streaming-lifecycle WIT export (wit-stage-v1-1 C1, issue #456)",
            },
        }
    }
}

impl fmt::Display for PermissionFamily {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.id_prefix())
    }
}

/// A single validated permission id -- either a bare catalog id
/// (`storage.kv`) or a parameterized one (`net.http:api.example.com`).
/// Constructed only via [`PermissionId::parse`]/the family-specific
/// constructors, never by deserializing an arbitrary string straight from a
/// manifest without validation (that validation is `bundle_manifest_v2.py`'s
/// job at manifest-parse time, spec SS2.3 -- this type is the Rust-side
/// mirror of an already-validated id).
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum PermissionId {
    StorageKv,
    StorageTables,
    /// `storage.objects.read` -- get/head/list/presign-get on own prefix.
    StorageObjectsRead,
    /// `storage.objects.write` -- put/delete/tag/presign-put on own prefix.
    StorageObjectsWrite,
    NetHttpFqdn(String),
    NetHttpPublicIp(String),
    NetHttpPrivateIp(String),
    ChatSend(String),
    ChatDelete(String),
    DmSend(String),
    Moderation(String),
    MessageEdit(String),
    ChatClear(String),
    WebhookManage(String),
    MessageReaction(String),
    CommandsRegister(String),
    EventsubManage(String),
    InteractionRespond(String),
    OverlayMedia,
    AiGenerate,
    MediaGenerate,
    UsersProfileRead,
    TelemetryLogs,
    TelemetryMetrics,
    ReputationRead,
    ReputationCommunityWrite,
    ReputationTenantWrite,
    ReputationCommunityAdmin,
    ReputationHistoryRead,
    ReputationTenantRead,
    ReputationModerationWrite,
    ReputationFloorBanLift,
    EconomyRead,
    EconomyWager,
    EconomyTransfer,
    EconomyCredit,
    EconomyDebit,
    EconomyAdminAdjust,
    EconomyPotPay,
    EconomyTransferFrom,
    EconomyAppMint,
    IdentityResolve,
    ConnectorPiiRead,
    FlagsRead,
    PlatformScheduled,
    PlatformContext,
    PlatformClock,
    PlatformLog,
    InteractionPiiReceive,
    StreamingLifecycleSubscribe,
    /// `tool.call:<target_app_id>:<tool>` -- invoke one named MCP-style tool
    /// exported by another bundle/service (bundle-MCP-tools framework P2).
    ToolCall {
        target: String,
        tool: String,
    },
    /// `platform.table.<read|write>:<table>.<column>` -- allowlisted only
    /// (see [`crate::platform_table::ALLOWLIST`]).
    PlatformTable {
        op: TableOp,
        table: String,
        column: String,
    },
    /// `storage.<op>:<prefix_owner>`.
    StorageAccess {
        op: StorageOp,
        owner: String,
    },
    /// `gameserver.net` (unparameterized).
    GameserverNet,
    /// `translate.backend` (unparameterized, first-party core only).
    TranslateBackend,
}

/// Platforms compiled into this build's relay/moderation providers (spec
/// SS1: "`<platform>` in compiled-in providers (`twitch`, `discord`, ...)").
/// Mirrors the provider sets already live in `hub_api` (`SUPPORTED_PLATFORMS`/
/// `RELAY_PROVIDERS`); kept as a plain allowlist here rather than an enum so
/// a new platform lands as a one-line addition, not a breaking Rust API
/// change in every crate that matches on [`PermissionId`].
pub const COMPILED_IN_PLATFORMS: &[&str] = &["twitch", "kick", "youtube", "discord", "slack"];

#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum ParsePermissionIdError {
    #[error("unknown_permission: {0:?} matches no entry in the closed catalog")]
    UnknownPermission(String),
    #[error("unknown_permission: {family} requires a non-empty :<param> suffix")]
    MissingParam { family: &'static str },
    #[error("unsupported_platform: {0:?} is not a compiled-in provider")]
    UnsupportedPlatform(String),
    #[error(
        "net.http.fqdn host {0:?} is not a valid, non-wildcard hostname (or is an IP literal)"
    )]
    InvalidHost(String),
    #[error("net.http.public-ip {0:?} is not a single, globally-routable IP address")]
    InvalidPublicIp(String),
    #[error(
        "net.http.private-ip {0:?} is not a private IP/CIDR within the allowed prefix bound, \
         or overlaps an always-denied range (loopback/link-local/metadata/cluster CIDR)"
    )]
    InvalidPrivateIp(String),
}

impl PermissionId {
    pub fn family(&self) -> PermissionFamily {
        match self {
            Self::StorageKv => PermissionFamily::StorageKv,
            Self::StorageTables => PermissionFamily::StorageTables,
            Self::StorageObjectsRead => PermissionFamily::StorageObjectsRead,
            Self::StorageObjectsWrite => PermissionFamily::StorageObjectsWrite,
            Self::NetHttpFqdn(_) => PermissionFamily::NetHttpFqdn,
            Self::NetHttpPublicIp(_) => PermissionFamily::NetHttpPublicIp,
            Self::NetHttpPrivateIp(_) => PermissionFamily::NetHttpPrivateIp,
            Self::ChatSend(_) => PermissionFamily::ChatSend,
            Self::ChatDelete(_) => PermissionFamily::ChatDelete,
            Self::DmSend(_) => PermissionFamily::DmSend,
            Self::Moderation(_) => PermissionFamily::Moderation,
            Self::MessageEdit(_) => PermissionFamily::MessageEdit,
            Self::ChatClear(_) => PermissionFamily::ChatClear,
            Self::WebhookManage(_) => PermissionFamily::WebhookManage,
            Self::MessageReaction(_) => PermissionFamily::MessageReaction,
            Self::CommandsRegister(_) => PermissionFamily::CommandsRegister,
            Self::EventsubManage(_) => PermissionFamily::EventsubManage,
            Self::InteractionRespond(_) => PermissionFamily::InteractionRespond,
            Self::OverlayMedia => PermissionFamily::OverlayMedia,
            Self::AiGenerate => PermissionFamily::AiGenerate,
            Self::MediaGenerate => PermissionFamily::MediaGenerate,
            Self::GameserverNet => PermissionFamily::GameserverNet,
            Self::TranslateBackend => PermissionFamily::TranslateBackend,
            Self::UsersProfileRead => PermissionFamily::UsersProfileRead,
            Self::TelemetryLogs => PermissionFamily::TelemetryLogs,
            Self::TelemetryMetrics => PermissionFamily::TelemetryMetrics,
            Self::ReputationRead => PermissionFamily::ReputationRead,
            Self::ReputationCommunityWrite => PermissionFamily::ReputationCommunityWrite,
            Self::ReputationTenantWrite => PermissionFamily::ReputationTenantWrite,
            Self::ReputationCommunityAdmin => PermissionFamily::ReputationCommunityAdmin,
            Self::ReputationHistoryRead => PermissionFamily::ReputationHistoryRead,
            Self::ReputationTenantRead => PermissionFamily::ReputationTenantRead,
            Self::ReputationModerationWrite => PermissionFamily::ReputationModerationWrite,
            Self::ReputationFloorBanLift => PermissionFamily::ReputationFloorBanLift,
            Self::EconomyRead => PermissionFamily::EconomyRead,
            Self::EconomyWager => PermissionFamily::EconomyWager,
            Self::EconomyTransfer => PermissionFamily::EconomyTransfer,
            Self::EconomyCredit => PermissionFamily::EconomyCredit,
            Self::EconomyDebit => PermissionFamily::EconomyDebit,
            Self::EconomyAdminAdjust => PermissionFamily::EconomyAdminAdjust,
            Self::EconomyPotPay => PermissionFamily::EconomyPotPay,
            Self::EconomyTransferFrom => PermissionFamily::EconomyTransferFrom,
            Self::EconomyAppMint => PermissionFamily::EconomyAppMint,
            Self::IdentityResolve => PermissionFamily::IdentityResolve,
            Self::ConnectorPiiRead => PermissionFamily::ConnectorPiiRead,
            Self::FlagsRead => PermissionFamily::FlagsRead,
            Self::PlatformScheduled => PermissionFamily::PlatformScheduled,
            Self::PlatformContext => PermissionFamily::PlatformContext,
            Self::PlatformClock => PermissionFamily::PlatformClock,
            Self::PlatformLog => PermissionFamily::PlatformLog,
            Self::InteractionPiiReceive => PermissionFamily::InteractionPiiReceive,
            Self::StreamingLifecycleSubscribe => PermissionFamily::StreamingLifecycleSubscribe,
            Self::ToolCall { .. } => PermissionFamily::ToolCall,
            Self::PlatformTable {
                op: TableOp::Read, ..
            } => PermissionFamily::PlatformTableRead,
            Self::PlatformTable {
                op: TableOp::Write, ..
            } => PermissionFamily::PlatformTableWrite,
            Self::StorageAccess { op, .. } => match op {
                StorageOp::Read => PermissionFamily::StorageRead,
                StorageOp::List => PermissionFamily::StorageList,
                StorageOp::Write => PermissionFamily::StorageWrite,
                StorageOp::Delete => PermissionFamily::StorageDelete,
            },
        }
    }

    pub fn risk(&self) -> Risk {
        self.family().catalog_entry().risk
    }

    pub fn default_quota(&self) -> Quota {
        self.family().catalog_entry().default_quota
    }

    /// The exact string stored in `community_permission_grants.permission_id`
    /// / `app_permission_requests.permission_id` (spec SS4) -- the
    /// `GrantSnapshot`/`GrantCache` lookup key.
    pub fn canonical_id(&self) -> String {
        match self {
            Self::NetHttpFqdn(host) => format!("net.http.fqdn:{host}"),
            Self::NetHttpPublicIp(ip) => format!("net.http.public-ip:{ip}"),
            Self::NetHttpPrivateIp(value) => format!("net.http.private-ip:{value}"),
            Self::ChatSend(platform) => format!("chat.send:{platform}"),
            Self::ChatDelete(platform) => format!("chat.delete:{platform}"),
            Self::DmSend(platform) => format!("dm.send:{platform}"),
            Self::Moderation(platform) => format!("moderation.{platform}"),
            Self::MessageEdit(platform) => format!("message.edit:{platform}"),
            Self::ChatClear(platform) => format!("chat.clear:{platform}"),
            Self::WebhookManage(platform) => format!("webhook.manage:{platform}"),
            Self::MessageReaction(platform) => format!("message.reaction:{platform}"),
            Self::CommandsRegister(platform) => format!("commands.register:{platform}"),
            Self::EventsubManage(platform) => format!("eventsub.manage:{platform}"),
            Self::InteractionRespond(platform) => format!("interaction.respond:{platform}"),
            Self::ToolCall { target, tool } => format!("tool.call:{target}:{tool}"),
            Self::StorageAccess { op, owner } => format!("storage.{}:{owner}", op.as_str()),
            Self::PlatformTable { op, table, column } => {
                format!("platform.table.{}:{table}.{column}", op.as_str())
            }
            other => other.family().id_prefix().to_string(),
        }
    }

    fn validate_platform(platform: &str) -> Result<(), ParsePermissionIdError> {
        if COMPILED_IN_PLATFORMS.contains(&platform) {
            Ok(())
        } else {
            Err(ParsePermissionIdError::UnsupportedPlatform(
                platform.to_string(),
            ))
        }
    }

    /// `net.http.fqdn` only -- rejects a wildcard (already excluded by the
    /// charset below), an IP literal (must use `net.http.public-ip`/
    /// `net.http.private-ip` instead), and anything else not shaped like a
    /// DNS hostname.
    fn validate_host(host: &str) -> Result<(), ParsePermissionIdError> {
        let shape_valid = !host.is_empty()
            && host.len() <= 253
            && host
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-')
            && !host.starts_with('.')
            && !host.starts_with('-')
            && !host.ends_with('.')
            && !host.ends_with('-');
        if !shape_valid || host.parse::<IpAddr>().is_ok() {
            return Err(ParsePermissionIdError::InvalidHost(host.to_string()));
        }
        Ok(())
    }

    /// `tool.call` target: a valid 3-segment `<org>.<repo>.<name>` app id (the one
    /// shared grammar, [`crate::resource::is_valid_app_id`]: segments
    /// `[a-z0-9][a-z0-9-]*`, no `_`). Every char is RFC-3986 unreserved, so Python's
    /// `quote(app_id, safe='')` is the identity on a valid id and no percent-encoding
    /// exists on the wire; a `%`/`:` therefore can never be valid and is rejected.
    fn validate_tool_target(target: &str) -> Result<(), ParsePermissionIdError> {
        if crate::resource::is_valid_app_id(target) {
            Ok(())
        } else {
            Err(ParsePermissionIdError::UnknownPermission(format!(
                "tool.call:{target}"
            )))
        }
    }

    /// `tool.call` tool name: `^[a-z][a-z0-9_.]{0,63}$` (`hub_api` `_TOOL_NAME_RE`).
    fn validate_tool_name(tool: &str) -> Result<(), ParsePermissionIdError> {
        let mut chars = tool.chars();
        let ok = tool.len() <= 64
            && matches!(chars.next(), Some(c) if c.is_ascii_lowercase())
            && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '.');
        if ok {
            Ok(())
        } else {
            Err(ParsePermissionIdError::UnknownPermission(format!(
                "tool.call:<target>:{tool}"
            )))
        }
    }

    fn validate_public_ip(value: &str) -> Result<(), ParsePermissionIdError> {
        let err = || ParsePermissionIdError::InvalidPublicIp(value.to_string());
        if value.contains('/') {
            return Err(err()); // never a CIDR
        }
        let addr: IpAddr = value.parse().map_err(|_| err())?;
        if is_always_denied_ip(&addr) || !is_globally_routable(&addr) {
            return Err(err());
        }
        Ok(())
    }

    fn validate_private_ip_or_cidr(value: &str) -> Result<(), ParsePermissionIdError> {
        let err = || ParsePermissionIdError::InvalidPrivateIp(value.to_string());
        let (addr, prefix) = parse_ip_and_prefix(value).ok_or_else(err)?;
        let network = match addr {
            IpAddr::V4(v4) => {
                if prefix < MAX_PRIVATE_PREFIX_V4 {
                    return Err(err());
                }
                IpAddr::V4(mask_ipv4(v4, prefix))
            }
            IpAddr::V6(v6) => {
                if prefix < MAX_PRIVATE_PREFIX_V6 {
                    return Err(err());
                }
                IpAddr::V6(mask_ipv6(v6, prefix))
            }
        };
        if is_always_denied_ip(&network) || !is_rfc1918_or_ula(&network) {
            return Err(err());
        }
        Ok(())
    }

    /// Parses a catalog id string (`storage.kv`, `net.http.fqdn:
    /// api.example.com`, `chat.send:discord`, `moderation.twitch`) against
    /// the closed catalog (spec SS2.3) -- an id matching no entry is
    /// `unknown_permission`, and a parameterized family with an unrecognized
    /// platform is `unsupported_platform`, exactly the two denial-reason
    /// strings spec SS5.4 defines for these cases.
    pub fn parse(raw: &str) -> Result<Self, ParsePermissionIdError> {
        if let Some(host) = raw.strip_prefix("net.http.fqdn:") {
            Self::validate_host(host)?;
            return Ok(Self::NetHttpFqdn(host.to_string()));
        }
        if let Some(ip) = raw.strip_prefix("net.http.public-ip:") {
            Self::validate_public_ip(ip)?;
            return Ok(Self::NetHttpPublicIp(ip.to_string()));
        }
        if let Some(value) = raw.strip_prefix("net.http.private-ip:") {
            Self::validate_private_ip_or_cidr(value)?;
            return Ok(Self::NetHttpPrivateIp(value.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("chat.send:") {
            Self::validate_platform(platform)?;
            return Ok(Self::ChatSend(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("chat.delete:") {
            Self::validate_platform(platform)?;
            return Ok(Self::ChatDelete(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("dm.send:") {
            Self::validate_platform(platform)?;
            return Ok(Self::DmSend(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("message.edit:") {
            Self::validate_platform(platform)?;
            return Ok(Self::MessageEdit(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("chat.clear:") {
            Self::validate_platform(platform)?;
            return Ok(Self::ChatClear(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("webhook.manage:") {
            Self::validate_platform(platform)?;
            return Ok(Self::WebhookManage(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("message.reaction:") {
            Self::validate_platform(platform)?;
            return Ok(Self::MessageReaction(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("commands.register:") {
            Self::validate_platform(platform)?;
            return Ok(Self::CommandsRegister(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("eventsub.manage:") {
            Self::validate_platform(platform)?;
            return Ok(Self::EventsubManage(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("interaction.respond:") {
            Self::validate_platform(platform)?;
            return Ok(Self::InteractionRespond(platform.to_string()));
        }
        if let Some(platform) = raw.strip_prefix("moderation.") {
            Self::validate_platform(platform)?;
            return Ok(Self::Moderation(platform.to_string()));
        }
        for (prefix, op) in [
            ("platform.table.read:", TableOp::Read),
            ("platform.table.write:", TableOp::Write),
        ] {
            if let Some(rest) = raw.strip_prefix(prefix) {
                let (table, column) = rest
                    .split_once('.')
                    .ok_or_else(|| ParsePermissionIdError::UnknownPermission(raw.to_string()))?;
                if !crate::platform_table::is_allowed(op, table, column) {
                    return Err(ParsePermissionIdError::UnknownPermission(raw.to_string()));
                }
                return Ok(Self::PlatformTable {
                    op,
                    table: table.to_string(),
                    column: column.to_string(),
                });
            }
        }
        for (prefix, op) in [
            ("storage.read:", StorageOp::Read),
            ("storage.list:", StorageOp::List),
            ("storage.write:", StorageOp::Write),
            ("storage.delete:", StorageOp::Delete),
        ] {
            if let Some(owner) = raw.strip_prefix(prefix) {
                if !crate::storage_access::is_valid_owner(owner) {
                    return Err(ParsePermissionIdError::UnknownPermission(raw.to_string()));
                }
                return Ok(Self::StorageAccess {
                    op,
                    owner: owner.to_string(),
                });
            }
        }
        if let Some(rest) = raw.strip_prefix("tool.call:") {
            let (target, tool) =
                rest.rsplit_once(':')
                    .ok_or(ParsePermissionIdError::MissingParam {
                        family: "tool.call",
                    })?;
            Self::validate_tool_target(target)?;
            Self::validate_tool_name(tool)?;
            return Ok(Self::ToolCall {
                target: target.to_string(),
                tool: tool.to_string(),
            });
        }
        if raw == "tool.call" {
            return Err(ParsePermissionIdError::MissingParam {
                family: "tool.call",
            });
        }
        if raw == "net.http.fqdn" || raw == "net.http.public-ip" || raw == "net.http.private-ip" {
            return Err(ParsePermissionIdError::MissingParam {
                family: match raw {
                    "net.http.fqdn" => "net.http.fqdn",
                    "net.http.public-ip" => "net.http.public-ip",
                    _ => "net.http.private-ip",
                },
            });
        }
        if let Some(family) = [
            "message.edit",
            "chat.clear",
            "webhook.manage",
            "message.reaction",
            "commands.register",
            "eventsub.manage",
            "interaction.respond",
        ]
        .into_iter()
        .find(|f| *f == raw)
        {
            return Err(ParsePermissionIdError::MissingParam { family });
        }
        if raw == "chat.send" || raw == "chat.delete" || raw == "dm.send" {
            return Err(ParsePermissionIdError::MissingParam {
                family: match raw {
                    "chat.send" => "chat.send",
                    "chat.delete" => "chat.delete",
                    _ => "dm.send",
                },
            });
        }

        match raw {
            "storage.kv" => Ok(Self::StorageKv),
            "storage.tables" => Ok(Self::StorageTables),
            "storage.objects.read" => Ok(Self::StorageObjectsRead),
            "storage.objects.write" => Ok(Self::StorageObjectsWrite),
            "overlay.media" => Ok(Self::OverlayMedia),
            "ai.generate" => Ok(Self::AiGenerate),
            "media.generate" => Ok(Self::MediaGenerate),
            "gameserver.net" => Ok(Self::GameserverNet),
            "translate.backend" => Ok(Self::TranslateBackend),
            "users.profile.read" => Ok(Self::UsersProfileRead),
            "telemetry.logs" => Ok(Self::TelemetryLogs),
            "telemetry.metrics" => Ok(Self::TelemetryMetrics),
            "reputation.read" => Ok(Self::ReputationRead),
            "reputation.community.write" => Ok(Self::ReputationCommunityWrite),
            "reputation.tenant.write" => Ok(Self::ReputationTenantWrite),
            "reputation.community.admin" => Ok(Self::ReputationCommunityAdmin),
            "reputation.history.read" => Ok(Self::ReputationHistoryRead),
            "reputation.tenant.read" => Ok(Self::ReputationTenantRead),
            "reputation.moderation.write" => Ok(Self::ReputationModerationWrite),
            "reputation.floor_ban.lift" => Ok(Self::ReputationFloorBanLift),
            "economy.read" => Ok(Self::EconomyRead),
            "economy.wager" => Ok(Self::EconomyWager),
            "economy.transfer" => Ok(Self::EconomyTransfer),
            "economy.credit" => Ok(Self::EconomyCredit),
            "economy.debit" => Ok(Self::EconomyDebit),
            "economy.admin_adjust" => Ok(Self::EconomyAdminAdjust),
            "economy.pot.pay" => Ok(Self::EconomyPotPay),
            "economy.transfer_from" => Ok(Self::EconomyTransferFrom),
            "economy.app_mint" => Ok(Self::EconomyAppMint),
            "identity.resolve" => Ok(Self::IdentityResolve),
            "connector.pii.read" => Ok(Self::ConnectorPiiRead),
            "flags.read" => Ok(Self::FlagsRead),
            "platform.scheduled" => Ok(Self::PlatformScheduled),
            "platform.context" => Ok(Self::PlatformContext),
            "platform.clock" => Ok(Self::PlatformClock),
            "platform.log" => Ok(Self::PlatformLog),
            "interaction.pii.receive" => Ok(Self::InteractionPiiReceive),
            "streaming.lifecycle.subscribe" => Ok(Self::StreamingLifecycleSubscribe),
            other => Err(ParsePermissionIdError::UnknownPermission(other.to_string())),
        }
    }
}

impl fmt::Display for PermissionId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.canonical_id())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn storage_access_ids_are_dangerous_validated_and_round_trip() {
        let id = PermissionId::parse("storage.read:penguintechinc.waddles.harness-media").unwrap();
        assert_eq!(id.family(), PermissionFamily::StorageRead);
        assert_eq!(id.risk(), Risk::Dangerous);
        assert_eq!(
            id.canonical_id(),
            "storage.read:penguintechinc.waddles.harness-media"
        );
        for op in ["list", "write", "delete"] {
            let raw = format!("storage.{op}:a.b.c");
            assert_eq!(PermissionId::parse(&raw).unwrap().canonical_id(), raw);
        }
        for bad in [
            "storage.read:",
            "storage.read:../x",
            "storage.read:A",
            "storage.read:a/b",
            "storage.read:a b",
            "storage.read:a.b",
            "storage.read:a.b_c.d",
            "storage.rm:a",
            "storage.read",
        ] {
            assert!(PermissionId::parse(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn platform_table_ids_are_dangerous_allowlist_only_and_round_trip() {
        let id = PermissionId::parse("platform.table.write:community_members.role").unwrap();
        assert_eq!(id.family(), PermissionFamily::PlatformTableWrite);
        assert_eq!(id.risk(), Risk::Dangerous);
        assert_eq!(
            id.canonical_id(),
            "platform.table.write:community_members.role"
        );
        assert!(PermissionFamily::PlatformTableRead.is_parameterized());
        for bad in [
            "platform.table.write:community_members.is_active",
            "platform.table.read:community_members.display_name",
            "platform.table.read:hub_users.email",
            "platform.table.read:community_members",
            "platform.table.read:",
            "platform.table.delete:community_members.role",
            "platform.table.write",
        ] {
            assert!(PermissionId::parse(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn every_family_has_a_catalog_entry_with_a_matching_family_field() {
        for family in PermissionFamily::ALL {
            let entry = family.catalog_entry();
            assert_eq!(entry.family, *family);
        }
    }

    #[test]
    fn parse_round_trips_every_bare_catalog_id() {
        for family in PermissionFamily::ALL {
            if family.is_parameterized() {
                continue;
            }
            let id = family.id_prefix();
            let parsed = PermissionId::parse(id).unwrap_or_else(|e| panic!("{id}: {e}"));
            assert_eq!(parsed.canonical_id(), id);
        }
    }

    #[test]
    fn interaction_pii_receive_is_dangerous_and_round_trips() {
        let id = PermissionId::parse("interaction.pii.receive").unwrap();
        assert_eq!(id.canonical_id(), "interaction.pii.receive");
        assert_eq!(id.family(), PermissionFamily::InteractionPiiReceive);
        assert_eq!(id.risk(), Risk::Dangerous);
        assert_eq!(
            id.family().catalog_entry().capability_kind,
            CapabilityKind::Interaction
        );
    }

    /// regression: p6b -- the Twitch connector's read tools call `identity.lookup`
    /// but the catalog had no id for its gate.
    #[test]
    fn connector_pii_read_is_dangerous_and_round_trips() {
        let id = PermissionId::parse("connector.pii.read").unwrap();
        assert_eq!(id.canonical_id(), "connector.pii.read");
        assert_eq!(id, PermissionId::ConnectorPiiRead);
        assert_eq!(id.family(), PermissionFamily::ConnectorPiiRead);
        assert_eq!(id.risk(), Risk::Dangerous);
        assert_eq!(
            id.family().catalog_entry().capability_kind,
            CapabilityKind::Identity
        );
        assert!(!id.family().is_parameterized());
        // the executor's gate constant and the catalog id must never drift
        assert_eq!(
            PermissionFamily::ConnectorPiiRead.id_prefix(),
            "connector.pii.read"
        );
        assert!(PermissionId::parse("connector.pii.read:x").is_err());
    }

    #[test]
    fn identity_resolve_is_normal_risk_app_scoped_and_round_trips() {
        let id = PermissionId::parse("identity.resolve").unwrap();
        assert_eq!(id.canonical_id(), "identity.resolve");
        assert_eq!(id, PermissionId::IdentityResolve);
        assert_eq!(id.family(), PermissionFamily::IdentityResolve);
        assert_eq!(id.risk(), Risk::Normal);
        assert_eq!(
            id.family().catalog_entry().capability_kind,
            CapabilityKind::Identity
        );
        // Plain AppScoped/None: no target-user shape (the bundle names no
        // user to this capability -- the host derives the actor and only
        // looks up mention tokens it already minted for this invocation).
        assert!(id.family().is_app_scoped());
        assert!(!id.family().is_reputation_scoped());
        assert!(!id.family().is_economy_scoped());
        assert_eq!(
            id.family().expected_app_scoped_resource(),
            crate::resource::AppScopedResource::None
        );
        // Rate limited, never unlimited: a resolve loop must not be free.
        assert!(matches!(
            id.default_quota(),
            Quota::CallsPerWindow { max_calls: 20, .. }
        ));
    }

    #[test]
    fn streaming_lifecycle_subscribe_is_normal_risk_and_round_trips() {
        let id = PermissionId::parse("streaming.lifecycle.subscribe").unwrap();
        assert_eq!(id.canonical_id(), "streaming.lifecycle.subscribe");
        assert_eq!(id.family(), PermissionFamily::StreamingLifecycleSubscribe);
        assert_eq!(id.risk(), Risk::Normal);
        assert_eq!(
            id.family().catalog_entry().capability_kind,
            CapabilityKind::Streaming
        );
        assert_eq!(
            PermissionFamily::StreamingLifecycleSubscribe.expected_app_scoped_resource(),
            crate::resource::AppScopedResource::None
        );
    }

    #[test]
    fn parse_accepts_a_compiled_in_net_http_fqdn_host() {
        let id = PermissionId::parse("net.http.fqdn:api.weatherapi.example.com").unwrap();
        assert_eq!(
            id.canonical_id(),
            "net.http.fqdn:api.weatherapi.example.com"
        );
        assert_eq!(id.family(), PermissionFamily::NetHttpFqdn);
        assert_eq!(id.risk(), Risk::Normal);
    }

    #[test]
    fn parse_rejects_an_invalid_net_http_fqdn_host() {
        let err = PermissionId::parse("net.http.fqdn:not a host!").unwrap_err();
        assert!(matches!(err, ParsePermissionIdError::InvalidHost(_)));
    }

    #[test]
    fn parse_rejects_a_wildcard_net_http_fqdn_host() {
        let err = PermissionId::parse("net.http.fqdn:*.example.com").unwrap_err();
        assert!(matches!(err, ParsePermissionIdError::InvalidHost(_)));
    }

    #[test]
    fn parse_rejects_an_ip_literal_as_net_http_fqdn() {
        let err = PermissionId::parse("net.http.fqdn:93.184.216.34").unwrap_err();
        assert!(matches!(err, ParsePermissionIdError::InvalidHost(_)));
    }

    #[test]
    fn parse_accepts_a_globally_routable_net_http_public_ip() {
        let id = PermissionId::parse("net.http.public-ip:93.184.216.34").unwrap();
        assert_eq!(id.canonical_id(), "net.http.public-ip:93.184.216.34");
        assert_eq!(id.family(), PermissionFamily::NetHttpPublicIp);
        assert_eq!(id.risk(), Risk::Dangerous);
    }

    #[test]
    fn parse_rejects_a_cidr_as_net_http_public_ip() {
        let err = PermissionId::parse("net.http.public-ip:93.184.216.0/24").unwrap_err();
        assert!(matches!(err, ParsePermissionIdError::InvalidPublicIp(_)));
    }

    #[test]
    fn parse_rejects_a_private_address_as_net_http_public_ip() {
        let err = PermissionId::parse("net.http.public-ip:10.0.0.5").unwrap_err();
        assert!(matches!(err, ParsePermissionIdError::InvalidPublicIp(_)));
    }

    #[test]
    fn parse_rejects_loopback_and_metadata_as_net_http_public_ip() {
        assert!(PermissionId::parse("net.http.public-ip:127.0.0.1").is_err());
        assert!(PermissionId::parse("net.http.public-ip:169.254.169.254").is_err());
    }

    #[test]
    fn parse_accepts_a_private_ip_within_the_prefix_bound() {
        let id = PermissionId::parse("net.http.private-ip:10.20.0.0/16").unwrap();
        assert_eq!(id.canonical_id(), "net.http.private-ip:10.20.0.0/16");
        assert_eq!(id.family(), PermissionFamily::NetHttpPrivateIp);
        assert_eq!(id.risk(), Risk::Dangerous);
    }

    #[test]
    fn parse_rejects_a_private_ip_coarser_than_the_prefix_bound() {
        let err = PermissionId::parse("net.http.private-ip:10.0.0.0/8").unwrap_err();
        assert!(matches!(err, ParsePermissionIdError::InvalidPrivateIp(_)));
    }

    #[test]
    fn parse_rejects_a_public_address_as_net_http_private_ip() {
        let err = PermissionId::parse("net.http.private-ip:93.184.216.34").unwrap_err();
        assert!(matches!(err, ParsePermissionIdError::InvalidPrivateIp(_)));
    }

    #[test]
    fn parse_rejects_loopback_link_local_and_metadata_as_net_http_private_ip() {
        assert!(PermissionId::parse("net.http.private-ip:127.0.0.1").is_err());
        assert!(PermissionId::parse("net.http.private-ip:127.0.0.0/24").is_err());
        assert!(PermissionId::parse("net.http.private-ip:169.254.169.254").is_err());
    }

    #[test]
    fn parse_accepts_a_private_ipv6_ula_within_the_prefix_bound() {
        assert!(PermissionId::parse("net.http.private-ip:fd12:3456:789a::/64").is_ok());
        assert!(PermissionId::parse("net.http.private-ip:fd12:3456:789a::/48").is_err());
    }

    #[test]
    fn chat_delete_and_dm_send_are_dangerous_parameterized_and_round_trip() {
        for (raw, family) in [
            ("chat.delete:discord", PermissionFamily::ChatDelete),
            ("dm.send:twitch", PermissionFamily::DmSend),
        ] {
            let id = PermissionId::parse(raw).unwrap();
            assert_eq!(id.canonical_id(), raw);
            assert_eq!(id.family(), family);
            assert_eq!(id.risk(), Risk::Dangerous);
            assert!(family.is_parameterized());
            assert!(PermissionFamily::ALL.contains(&family));
        }
    }

    #[test]
    fn platform_op_families_round_trip_and_reject_bare_and_unknown_platform() {
        for (raw, family) in [
            ("message.edit:discord", PermissionFamily::MessageEdit),
            ("chat.clear:twitch", PermissionFamily::ChatClear),
            ("webhook.manage:discord", PermissionFamily::WebhookManage),
            (
                "message.reaction:discord",
                PermissionFamily::MessageReaction,
            ),
            (
                "commands.register:discord",
                PermissionFamily::CommandsRegister,
            ),
            ("eventsub.manage:twitch", PermissionFamily::EventsubManage),
            (
                "interaction.respond:discord",
                PermissionFamily::InteractionRespond,
            ),
            ("moderation.kick", PermissionFamily::Moderation),
            ("chat.delete:youtube", PermissionFamily::ChatDelete),
        ] {
            let id = PermissionId::parse(raw).unwrap();
            assert_eq!(id.canonical_id(), raw);
            assert_eq!(id.family(), family);
            assert!(family.is_parameterized());
            assert!(PermissionFamily::ALL.contains(&family));
            let bare = raw
                .split([':', '.'])
                .take(if raw.starts_with("moderation") { 1 } else { 2 })
                .collect::<Vec<_>>()
                .join(".");
            assert!(PermissionId::parse(&bare).is_err(), "{bare}");
            let bad = format!(
                "{}myspace",
                &raw[..raw.len() - raw.rsplit([':', '.']).next().map_or(0, str::len)]
            );
            assert!(
                matches!(
                    PermissionId::parse(&bad),
                    Err(ParsePermissionIdError::UnsupportedPlatform(_))
                ),
                "{bad}"
            );
        }
    }

    #[test]
    fn platform_op_family_risk_classes_are_pinned() {
        for (raw, risk) in [
            ("message.edit:discord", Risk::Dangerous),
            ("chat.clear:twitch", Risk::Dangerous),
            ("webhook.manage:discord", Risk::Dangerous),
            ("commands.register:discord", Risk::Dangerous),
            ("eventsub.manage:twitch", Risk::Dangerous),
            ("message.reaction:discord", Risk::Normal),
            ("interaction.respond:discord", Risk::Normal),
        ] {
            assert_eq!(PermissionId::parse(raw).unwrap().risk(), risk, "{raw}");
        }
    }

    #[test]
    fn chat_delete_and_dm_send_reject_bare_and_unknown_platform() {
        for raw in ["chat.delete", "dm.send"] {
            assert!(matches!(
                PermissionId::parse(raw),
                Err(ParsePermissionIdError::MissingParam { .. })
            ));
        }
        for raw in ["chat.delete:myspace", "dm.send:myspace"] {
            assert!(matches!(
                PermissionId::parse(raw),
                Err(ParsePermissionIdError::UnsupportedPlatform(_))
            ));
        }
    }

    #[test]
    fn parse_accepts_a_compiled_in_chat_send_platform() {
        let id = PermissionId::parse("chat.send:discord").unwrap();
        assert_eq!(id.canonical_id(), "chat.send:discord");
    }

    #[test]
    fn parse_rejects_an_uncompiled_chat_send_platform() {
        let err = PermissionId::parse("chat.send:myspace").unwrap_err();
        assert_eq!(
            err,
            ParsePermissionIdError::UnsupportedPlatform("myspace".to_string())
        );
    }

    #[test]
    fn parse_accepts_a_compiled_in_moderation_platform() {
        let id = PermissionId::parse("moderation.twitch").unwrap();
        assert_eq!(id.canonical_id(), "moderation.twitch");
    }

    /// The catalog is closed (spec SS2.3) -- an id resembling the grammar
    /// but naming nothing in the catalog must be `unknown_permission`, never
    /// silently accepted.
    #[test]
    fn parse_rejects_an_unknown_permission_id() {
        let err = PermissionId::parse("storage.unlimited_everything").unwrap_err();
        assert_eq!(
            err,
            ParsePermissionIdError::UnknownPermission("storage.unlimited_everything".to_string())
        );
    }

    #[test]
    fn parse_rejects_a_bare_parameterized_family_with_no_param() {
        let err = PermissionId::parse("net.http.fqdn").unwrap_err();
        assert_eq!(
            err,
            ParsePermissionIdError::MissingParam {
                family: "net.http.fqdn"
            }
        );
    }

    #[test]
    fn reputation_tenant_write_is_a_superset_of_community_write_per_scope_cap() {
        let community = PermissionFamily::ReputationCommunityWrite.catalog_entry();
        let tenant = PermissionFamily::ReputationTenantWrite.catalog_entry();
        let (
            Quota::ReputationDelta {
                per_scope_daily_abs_max: c,
                ..
            },
            Quota::ReputationDelta {
                per_scope_daily_abs_max: t,
                ..
            },
        ) = (community.default_quota, tenant.default_quota)
        else {
            panic!("expected ReputationDelta quotas");
        };
        assert!(
            t >= c,
            "tenant.write's aggregate ceiling must never be looser (spec SS1)"
        );
    }

    #[test]
    fn expected_app_scoped_resource_maps_storage_and_overlay_families_distinctly() {
        use crate::resource::AppScopedResource;
        assert_eq!(
            PermissionFamily::StorageKv.expected_app_scoped_resource(),
            AppScopedResource::KvState
        );
        assert_eq!(
            PermissionFamily::StorageTables.expected_app_scoped_resource(),
            AppScopedResource::Table
        );
        assert_eq!(
            PermissionFamily::StorageObjectsRead.expected_app_scoped_resource(),
            AppScopedResource::Objects
        );
        assert_eq!(
            PermissionFamily::StorageObjectsWrite.expected_app_scoped_resource(),
            AppScopedResource::Objects
        );
        assert_eq!(
            PermissionFamily::OverlayMedia.expected_app_scoped_resource(),
            AppScopedResource::Overlay
        );
        assert_eq!(
            PermissionFamily::NetHttpFqdn.expected_app_scoped_resource(),
            AppScopedResource::None
        );
        assert_eq!(
            PermissionFamily::FlagsRead.expected_app_scoped_resource(),
            AppScopedResource::None
        );
    }

    #[test]
    fn reputation_community_admin_is_dangerous_rate_limited_and_round_trips() {
        let entry = PermissionFamily::ReputationCommunityAdmin.catalog_entry();
        assert_eq!(entry.risk, Risk::Dangerous);
        assert!(matches!(entry.default_quota, Quota::CallsPerWindow { .. }));
        assert!(PermissionFamily::ReputationCommunityAdmin.is_reputation_scoped());
        let id = PermissionId::parse("reputation.community.admin").unwrap();
        assert_eq!(id, PermissionId::ReputationCommunityAdmin);
        assert_eq!(id.canonical_id(), "reputation.community.admin");
        assert_eq!(id.family(), PermissionFamily::ReputationCommunityAdmin);
    }

    #[test]
    fn app_reputation_and_economy_scoped_partition_every_family() {
        for family in PermissionFamily::ALL {
            let classes = [
                family.is_app_scoped(),
                family.is_reputation_scoped(),
                family.is_economy_scoped(),
                family.is_tool_scoped(),
            ];
            assert_eq!(classes.iter().filter(|c| **c).count(), 1, "{family:?}");
        }
    }

    #[test]
    fn tool_call_round_trips_a_real_p1_encoded_id() {
        // P1's quote(app_id, safe='') is the identity on a valid app id.
        for raw in [
            "tool.call:penguintechinc.waddles.economy:get_balance",
            "tool.call:penguintechinc.waddles.discord-invite:a.b_c",
            "tool.call:psychoboy.penguintwitchbot.wix-event-sync:t",
            "tool.call:some-vendor.x1.echo-pipeline-2:t",
        ] {
            let id = PermissionId::parse(raw).unwrap();
            assert_eq!(id.canonical_id(), raw);
            assert_eq!(id.family(), PermissionFamily::ToolCall);
            assert_eq!(id.risk(), Risk::Dangerous);
        }
        assert_eq!(
            PermissionId::parse("tool.call:penguintechinc.waddles.economy:get_balance").unwrap(),
            PermissionId::ToolCall {
                target: "penguintechinc.waddles.economy".into(),
                tool: "get_balance".into()
            }
        );
    }

    #[test]
    fn tool_call_rejects_malformed_ids() {
        for raw in [
            "tool.call",
            "tool.call:",
            "tool.call:x",
            "tool.call::get",
            "tool.call:penguintechinc.waddles.economy:",
            "tool.call:penguintechinc.waddles.economy:Get",
            "tool.call:penguintechinc.waddles.economy:1get",
            "tool.call:penguintechinc.waddles:get",
            "tool.call:penguintechinc%2Ewaddles.economy:get",
            "tool.call:a:penguintechinc.waddles.economy:get",
            "tool.call:penguintechinc.waddles.economy.default:get",
            "tool.call:penguintechinc.waddles.-bad:get",
            "tool.call:penguintechinc.waddles.a_b:get",
        ] {
            assert!(PermissionId::parse(raw).is_err(), "{raw} must be rejected");
        }
        let long = format!(
            "tool.call:penguintechinc.waddles.economy:a{}",
            "b".repeat(64)
        );
        assert!(PermissionId::parse(&long).is_err());
    }

    #[test]
    fn storage_objects_is_split_per_action_and_the_old_id_is_gone() {
        assert_eq!(
            PermissionId::parse("storage.objects.read").unwrap(),
            PermissionId::StorageObjectsRead
        );
        assert_eq!(
            PermissionId::parse("storage.objects.write").unwrap(),
            PermissionId::StorageObjectsWrite
        );
        assert_ne!(
            PermissionId::StorageObjectsRead.family(),
            PermissionId::StorageObjectsWrite.family()
        );
        // The blanket id must not silently keep working.
        assert!(PermissionId::parse("storage.objects").is_err());
        for f in [
            PermissionFamily::StorageObjectsRead,
            PermissionFamily::StorageObjectsWrite,
        ] {
            assert!(PermissionFamily::ALL.contains(&f));
            assert_eq!(f.catalog_entry().capability_kind, CapabilityKind::Objects);
        }
    }

    #[test]
    fn tool_call_catalog_entry_shape() {
        let e = PermissionFamily::ToolCall.catalog_entry();
        assert_eq!(e.family, PermissionFamily::ToolCall);
        assert_eq!(e.risk, Risk::Dangerous);
        assert_eq!(e.capability_kind, CapabilityKind::Db);
        assert!(PermissionFamily::ToolCall.is_parameterized());
        assert!(PermissionFamily::ALL.contains(&PermissionFamily::ToolCall));
        assert_eq!(PermissionFamily::ToolCall.id_prefix(), "tool.call");
    }

    #[test]
    fn reputation_history_tenant_and_moderation_perms_are_dangerous_scoped_and_round_trip() {
        for (name, fam) in [
            (
                "reputation.history.read",
                PermissionFamily::ReputationHistoryRead,
            ),
            (
                "reputation.tenant.read",
                PermissionFamily::ReputationTenantRead,
            ),
            (
                "reputation.moderation.write",
                PermissionFamily::ReputationModerationWrite,
            ),
        ] {
            let id = PermissionId::parse(name).unwrap();
            assert_eq!(id.canonical_id(), name);
            assert_eq!(id.family(), fam);
            assert!(fam.is_reputation_scoped(), "{name}");
            assert_eq!(fam.catalog_entry().risk, Risk::Dangerous, "{name}");
        }
        match PermissionFamily::ReputationModerationWrite
            .catalog_entry()
            .default_quota
        {
            Quota::ReputationDelta {
                per_call_abs_max, ..
            } => assert_eq!(per_call_abs_max, 200),
            other => panic!("unexpected quota {other:?}"),
        }
    }

    #[test]
    fn translate_backend_is_dangerous_core_only_and_round_trips() {
        let id = PermissionId::parse("translate.backend").unwrap();
        assert_eq!(id.canonical_id(), "translate.backend");
        assert_eq!(id.family(), PermissionFamily::TranslateBackend);
        assert_eq!(id.risk(), Risk::Dangerous);
        assert!(id.family().is_core_only());
        assert!(id.family().is_app_scoped());
        assert_eq!(
            id.family().catalog_entry().capability_kind,
            CapabilityKind::Db
        );
    }
}
