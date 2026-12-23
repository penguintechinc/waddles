//! Host capability implementations serviced on the stage side of the
//! host-API connection (spec §7.4): the executor issues a `host-call`
//! frame naming a `capability`/`op`, and this module answers it, replying
//! `host-result`.
//!
//! **Per-invoke scoping (the corrected design -- see `crate::host_api`'s
//! module doc for the full rationale).** `core/svc_action`'s landed M3
//! `StageCapabilities` is constructed once per host-API *connection* with
//! a fixed `(tenant, community, app_id)`, which is wrong the moment a
//! single connection ever serves more than one activation (the
//! then-latent bug the security review flagged). This module's
//! [`StageCapabilities`] is instead constructed **fresh for every
//! `invoke`**, scoped to the specific envelope `crate::execute` is
//! currently servicing, and handed to `crate::host_api::Connection::invoke`
//! so only host-calls carrying *that* invoke's `call_id` are ever answered
//! by it (spec §5.11: "No bundle host call accepts a tenant or community
//! argument at all" -- every one is scope-implicit, taken from the
//! invocation in flight, never from a connection-lifetime default).
//!
//! This landing wires `context`/`clock`/`log` fully (the three
//! capabilities every bundle needs regardless of manifest declarations,
//! spec §6.5's capability table: "Always granted"), plus `kv` -- backed by
//! `bundle_host_kv::KvHost` (the crate shared with `core/svc_action` --
//! see that crate's own module doc for the key-derivation/isolation/quota
//! design) over a direct Valkey connection opened once at startup
//! (`crate::lib::connect_kv`) and cloned into every per-invoke
//! [`StageCapabilities`] this loop constructs (`crate::spine::
//! ProcessDeps::kv_conn`'s doc) -- and `http`, backed by
//! [`StageCapabilities::egress`]/[`HttpEgressCatalog`]'s docs for the
//! shared `bundle_host_http::egress::EgressGuard` pipeline (extracted from
//! `core/svc_action`, PR #459 follow-up). `db` is wired too (PR #498) --
//! structured insert/get/update/delete against a bundle's own
//! `app_core`/`app_community` table via [`DbWiring`], gated by
//! `crate::license::BUNDLE_DB_CAPABILITY_FLAG` (unseen/OFF denies
//! `feature_disabled`); `query` remains unimplemented (see
//! `bundle_host_db`'s crate doc). **Every wired capability, `http` and `db`
//! included, is authorized by `core/bundle_capability_gate::authorize`
//! FIRST** (spec SS5, PR #433) -- superseding this stage's own interim
//! catalog-based capability-gate seam, which remains harmlessly redundant
//! defense-in-depth until retired in a follow-on cleanup. For `http`
//! specifically, the extracted host is classified into its
//! `NetHttpFqdn`/`NetHttpPublicIp`/`NetHttpPrivateIp` permission family
//! (see [`classify_net_http_permission`]) and run through the gate
//! *before* the request ever reaches [`StageCapabilities::handle_http`]'s
//! `EgressGuard` -- the gate is the permission boundary, the guard is the
//! SSRF/allowlist boundary; both are mandatory and neither substitutes for
//! the other. Fail-closed, no kill-switch (spec SS5.2). `flags` remains a
//! documented seam -- see [`StageCapabilities::handle`]'s match arms.
//! `relay` is never granted to a process-stage bundle at all (spec §6.5:
//! "Capability: granted only to action-stage bundles") and is denied
//! unconditionally, not merely unimplemented.
//!
//! A bundle never holds a platform credential or a tenant/community
//! argument (spec §4.3, §5.11): every capability here resolves its own
//! scope from `self`, never from the `args`/`op` the guest supplied.

use std::collections::HashMap;
use std::future::Future;
use std::pin::Pin;
use std::sync::{Arc, RwLock};

use bundle_capability_gate::{
    AppScopedResource, CapabilityGate, Denied, EconomyTarget, HostInvokeScopeBuilder,
    PermissionFamily, PermissionId, Quota, ReputationTarget, ResourceRef, ScopeKind, TenantTier,
};
use bundle_host_db::{
    CapabilitySnapshot as DbCapabilitySnapshot, DbError, DbHost, DbScope, DbValue, PostgresBackend,
    SchemaCache,
};
use bundle_host_economy::{
    pot_account, AdminAdjust, EconomyCaps, EconomyError, EconomyScope, EconomyStore,
    ElevatedPermission, ElevatedRequest, IdempotencyKey, DEFAULT_MAX_SUPPLY,
};
use bundle_host_http::egress::{EgressGuard, EgressRuleRow, EgressRuleSource};
use bundle_host_kv::{KvBackend, KvError, KvHost, KvScope};
use bundle_host_platform_table::{
    Change as PlatformTableChange, PlatformTableError, PlatformTableScope, PlatformTableStore,
};
use bundle_host_reputation::{ReputationCaps, ReputationError, ReputationScope, ReputationStore};
use bundle_host_storage::{GrantSet as StorageGrantSet, StorageError, StorageHost, StorageScope};
use penguin_bundle_host::wire::{CapabilityKind, HostCallBody, HostResultError};

use crate::ai::{self, AiWiring, BackendError, GenerateRequest, PromptRefusal};
use crate::identity::{
    self, IdentityError, IdentityScope, IdentityWiring, InvocationIdentity, MAX_MENTION_TOKEN_LEN,
};
use crate::license::FeatureGate;
use crate::media::MediaWiring;
use crate::stage_metrics::{self, StageMetrics};

mod gameserver_net;
pub use gameserver_net::{GameServerNetWiring, BUNDLE_GAMESERVER_NET_CAPABILITY_FLAG};
mod floor_ban;
mod tool;
pub use tool::ToolContext;

/// The community scope the verified caller must hold for `reputation.override`
/// (mirrors the reputation bundle's manifest `required_scope`).
const REPUTATION_OVERRIDE_SCOPE: &str = "community:admin";
/// The first-party reputation SERVICE bundle: when it is the origin of the
/// call chain (chain length 1) its activity writes are core internals and are
/// exempt from the logic-bundle exclusivity check.
const REPUTATION_SERVICE_APP_ID: &str = "penguintechinc.waddles.reputation";
/// Scope a HUMAN-originated moderation-class reputation call must hold (admins
/// hold it too: the role mapping is cumulative).
const REPUTATION_MODERATE_SCOPE: &str = "community:moderate";

/// The durable rolling-24h absolute-delta caps the store enforces for
/// `reputation.community.write` -- the catalog's own `per_user_daily_abs_max`
/// (per community, user) and `per_scope_daily_abs_max` (per app across the
/// community), so the in-memory gate quota and the durable store caps can
/// never disagree about the ceilings.
fn reputation_caps() -> ReputationCaps {
    reputation_caps_for(PermissionFamily::ReputationCommunityWrite)
}

/// The durable caps of one reputation write family (activity
/// `reputation.community.write`, or `reputation.moderation.write`), taken from
/// the catalog so the gate's in-memory quota and the store can never disagree.
fn reputation_caps_for(family: PermissionFamily) -> ReputationCaps {
    match family.catalog_entry().default_quota {
        Quota::ReputationDelta {
            per_user_daily_abs_max,
            per_scope_daily_abs_max,
            ..
        } => ReputationCaps {
            per_user_daily_abs_max,
            per_scope_daily_abs_max,
        },
        // The catalog entry is statically ReputationDelta-shaped (unit-tested
        // in the gate crate); any other shape denies every write by capping
        // both at zero rather than guessing a number.
        _ => ReputationCaps {
            per_user_daily_abs_max: 0,
            per_scope_daily_abs_max: 0,
        },
    }
}

/// Maps a store [`ReputationError`] onto the `{code, message}` wire error the
/// executor decodes back into the WIT `reputation.error` variant
/// (`bundle_executor::host::stage_next_imports`).
fn reputation_error_to_host(err: ReputationError) -> HostResultError {
    if let ReputationError::Backend(detail) = &err {
        // Detail may carry DB internals; log it, never hand it to a guest.
        tracing::error!(error = %detail, "reputation store backend error");
        return denied("backend", "reputation store backend error");
    }
    denied(err.wire_code(), err.to_string())
}

/// The durable rolling-24h aggregate caps the store enforces for a
/// money-moving economy permission -- the catalog's own
/// `per_user_daily_abs_max` / `per_scope_daily_abs_max`, so the gate's
/// in-memory quota and the store's durable caps can never disagree about the
/// ceilings. (For a wager the store applies them to the stake AND, in its own
/// window, to the payout it mints.) Any non-`EconomyAmount` shape (a wiring bug, unit-tested away in
/// the gate crate) caps both at zero, refusing every call rather than guessing.
fn economy_caps(family: PermissionFamily) -> EconomyCaps {
    match family.catalog_entry().default_quota {
        Quota::EconomyAmount {
            per_user_daily_abs_max,
            per_scope_daily_abs_max,
            ..
        } => EconomyCaps {
            per_user_daily_max: per_user_daily_abs_max,
            per_scope_daily_max: per_scope_daily_abs_max,
        },
        _ => EconomyCaps {
            per_user_daily_max: 0,
            per_scope_daily_max: 0,
        },
    }
}

/// Maps a store [`EconomyError`] onto the `{code, message}` wire error the
/// executor decodes back into the WIT `economy.error` variant
/// (`bundle_executor::host::stage_next_economy`). `insufficient_funds` /
/// `over_cap` carry their number as the bare-decimal message.
fn economy_error_to_host(err: EconomyError) -> HostResultError {
    if let EconomyError::Backend(detail) = &err {
        // Detail may carry DB internals; log it, never hand it to a guest.
        tracing::error!(error = %detail, "economy store backend error");
        return denied("backend", "economy store backend error");
    }
    denied(err.wire_code(), err.wire_message())
}

/// Maps an [`IdentityError`] onto the `{code, message}` wire error the
/// executor decodes back into the WIT `identity.error` variant
/// (`bundle_executor::host::stage_next_identity`). Messages are the fixed,
/// PII-free constants of [`IdentityError`]; a backend failure's detail is
/// logged (by `crate::identity`) and never handed to a guest.
fn identity_error_to_host(err: IdentityError) -> HostResultError {
    if let IdentityError::Backend(_) = &err {
        return denied("backend", "identity store backend error");
    }
    denied(err.wire_code(), err.to_string())
}

/// Reads a required positive-or-zero integer argument as an `i64` -- the
/// WIT `u64` amounts arrive as JSON numbers; anything non-integer, negative or
/// above `i64::MAX` (the `BIGINT` balance ceiling) is `invalid_args`.
fn economy_amount_arg(
    args: &serde_json::Value,
    key: &str,
    min: i64,
) -> Result<i64, HostResultError> {
    args.get(key)
        .and_then(|v| v.as_u64())
        .and_then(|v| i64::try_from(v).ok())
        .filter(|v| *v >= min)
        .ok_or_else(|| {
            denied(
                "invalid_args",
                format!("{key} must be an integer >= {min} and <= {}", i64::MAX),
            )
        })
}

/// The community money-supply ceiling a mint is bounded by (spec SS5.1: the
/// total waddlebucks that may exist, default 1,000,000). Host-computed and
/// passed into the store, never read from a guest argument. A per-community
/// admin-settable value plugs in HERE later; until then every community gets
/// the default.
fn economy_max_supply() -> i64 {
    DEFAULT_MAX_SUPPLY
}

/// Parses a `[{user, amount}]` list argument (`batch-credit` / `pay-pot`):
/// every `user` a UUID string, every `amount` an in-range integer >= 1. The
/// list length is bounded here AND by the store.
fn economy_entries_arg(
    args: &serde_json::Value,
    key: &str,
) -> Result<Vec<(uuid::Uuid, i64)>, HostResultError> {
    let list = args
        .get(key)
        .and_then(|v| v.as_array())
        .filter(|a| (1..=bundle_host_economy::MAX_BATCH_ENTRIES).contains(&a.len()))
        .ok_or_else(|| {
            denied(
                "invalid_args",
                format!(
                    "{key} must be a list of 1..={} entries",
                    bundle_host_economy::MAX_BATCH_ENTRIES
                ),
            )
        })?;
    list.iter()
        .map(|e| {
            Ok((
                economy_user_arg(e, "user")?,
                economy_amount_arg(e, "amount", 1)?,
            ))
        })
        .collect()
}

/// The per-call amount bound (grant `max_amount` clamped to the catalog
/// ceiling) and the idempotency key a keyed economy mutation needs, or the
/// loud `backend` refusal when either is missing (a wiring bug, never silently
/// defaulted).
fn economy_cap_and_key<'a>(
    family: PermissionFamily,
    params: &serde_json::Value,
    idempotency: &'a Option<IdempotencyKey>,
) -> Result<(i64, &'a IdempotencyKey), HostResultError> {
    let cap = family
        .economy_amount_bound(params)
        .ok_or_else(|| denied("backend", "economy cap unavailable"))?;
    let key = idempotency
        .as_ref()
        .ok_or_else(|| denied("backend", "economy mutation has no idempotency key"))?;
    Ok((cap, key))
}

/// Reads a required UUID-string argument.
fn economy_user_arg(args: &serde_json::Value, key: &str) -> Result<uuid::Uuid, HostResultError> {
    args.get(key)
        .and_then(|v| v.as_str())
        .ok_or_else(|| denied("invalid_args", format!("{key} must be a UUID string")))
        .and_then(|s| {
            uuid::Uuid::parse_str(s)
                .map_err(|_| denied("invalid_args", format!("{key} must be a UUID string")))
        })
}

/// Maps a gate [`Denied`] onto the `{code, message}` shape every `host-call`
/// error reply carries (spec SS5.4's stable `reason` vocabulary).
fn denied_from_gate(err: Denied) -> HostResultError {
    denied(err.reason_str(), err.to_string())
}

/// Answers one `host-call` for a given `capability`/`op`. Object-safe (a
/// manually-boxed future rather than `async fn` in a trait) so the host-API
/// connection can hold `Arc<dyn CapabilityHandler>` without an `async_trait`
/// dependency. Identical shape to `core/svc_action::capabilities::
/// CapabilityHandler` -- kept as a separate trait per crate rather than a
/// shared one in `penguin-bundle-host`, since the two stages' capability
/// sets differ (spec §6.5's grant table).
pub trait CapabilityHandler: Send + Sync {
    /// Services one host call, returning the capability-specific JSON
    /// result or a `{code, message}` error the executor forwards to the
    /// guest as `error-code::access-denied`/`internal-error` per the WIT
    /// world's `host-error` variant (spec §6.5).
    fn handle<'a>(
        &'a self,
        call: HostCallBody,
    ) -> Pin<Box<dyn Future<Output = Result<serde_json::Value, HostResultError>> + Send + 'a>>;
}

pub(crate) fn denied(code: &str, message: impl Into<String>) -> HostResultError {
    HostResultError {
        code: code.to_string(),
        message: message.into(),
    }
}

/// This crate's own sanity bound on a bundle's `log` host-call message
/// length -- same rationale and value as `core/svc_action::capabilities::
/// MAX_BUNDLE_LOG_MESSAGE_LEN`: the spec (§5.12/§7.4) does not set one, so
/// this caps unbounded memory/log-volume from a single `host-call`.
const MAX_BUNDLE_LOG_MESSAGE_LEN: usize = 4096;

/// Strips CR/LF and every other control character -- the same
/// CRLF-injection defense `core/svc_action::capabilities::
/// sanitize_irc_component` applies, reused here for a bundle-supplied log
/// message (process-stage bundles have no `relay` capability to sanitize
/// for, but a log message is still guest-controlled text reaching this
/// process's own log stream).
fn strip_control_chars(value: &str) -> String {
    value.chars().filter(|c| !c.is_control()).collect()
}

/// Sanitizes a bundle-supplied `log` host-call `message` before it ever
/// reaches `tracing` (spec §7.4: "`fields-json` is sanitized with the
/// `penguin-logging` `SENSITIVE_KEYS` rule before anything is emitted").
/// Byte-for-byte the same three-defense pipeline as
/// `core/svc_action::capabilities::sanitize_bundle_log_message`: PII
/// redaction, control-character stripping, then length truncation.
fn sanitize_bundle_log_message(raw_message: &str) -> String {
    let mut wrapped = serde_json::Map::with_capacity(1);
    wrapped.insert(
        "message".to_string(),
        serde_json::Value::String(raw_message.to_string()),
    );
    let sanitized = penguin_logging::sanitize::sanitize_object(&wrapped);
    let sanitized_message = sanitized
        .get("message")
        .and_then(|v| v.as_str())
        .unwrap_or("<empty>");

    let mut message = strip_control_chars(sanitized_message);
    if message.chars().count() > MAX_BUNDLE_LOG_MESSAGE_LEN {
        message = message.chars().take(MAX_BUNDLE_LOG_MESSAGE_LEN).collect();
    }
    message
}

/// Per-`app_id` egress-allowlist source for this stage's `http` capability
/// (`docs/superpowers/specs/2026-09-28-bundle-permissions-and-capability-
/// gate.md`). This is the SSRF/allowlist boundary [`EgressGuard`]
/// enforces *after* `core/bundle_capability_gate::authorize` (PR #433) has
/// already granted the classified `NetHttpFqdn`/`NetHttpPublicIp`/
/// `NetHttpPrivateIp` permission -- see the module doc for why both checks
/// run, in that order, for every `http` call: **undeclared means denied**.
/// An `app_id` this snapshot has never been told about (every app, today --
/// no writer populates it yet, same honest gap `crate::capabilities`'s own
/// module doc already documents for `db`/`flags`) resolves to `None`,
/// which [`EgressGuard`] treats identically to a declared-but-empty
/// `egress` list: every `http.send` call is refused `host_not_declared`.
/// [`HttpEgressCatalog::update`] is the write side a future DB-driven
/// active-set loader (mirroring `svc_action::bundle_loader`) will call
/// once this stage grows one -- not wired to any real data source in this
/// landing.
#[derive(Default)]
pub struct HttpEgressCatalog(RwLock<HashMap<String, EgressRuleRow>>);

impl HttpEgressCatalog {
    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    /// Replaces `app_id`'s declared `net.http:<host>` egress allowlist
    /// wholesale (never merges) -- see the type doc for the future writer
    /// this is built for.
    pub fn update(&self, app_id: impl Into<String>, row: EgressRuleRow) {
        self.0
            .write()
            .unwrap_or_else(|e| e.into_inner())
            .insert(app_id.into(), row);
    }
}

impl EgressRuleSource for HttpEgressCatalog {
    fn resolve(&self, app_id: &str) -> Option<EgressRuleRow> {
        self.0
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .get(app_id)
            .cloned()
    }
}

/// Everything `handle_db` needs, shared across every invocation this
/// process serves -- constructed once at startup (never per-invoke, unlike
/// [`StageCapabilities`] itself) and cloned cheaply into each one via
/// `Arc` (`crate::spine`'s call site). `schemas`/`capabilities` are
/// refreshed by this service's own `bundle_loader` poll (not wired in this
/// landing -- see `bundle_host_db`'s crate doc "remaining work"); an
/// `app_id` neither has ever heard of fails closed by construction
/// ([`DbHost`]'s own resolve-then-authorize order).
#[derive(Clone)]
pub struct DbWiring {
    pub host: Arc<DbHost<PostgresBackend>>,
    pub schemas: Arc<SchemaCache>,
    pub capabilities: Arc<DbCapabilitySnapshot>,
    /// `crate::license::BUNDLE_DB_CAPABILITY_FLAG` gate -- OFF denies every
    /// `db` call `feature_disabled` before any schema/authorize lookup.
    pub flag: Arc<dyn FeatureGate>,
    /// `db` v2 (multi-table, structured query, transactions, quotas).
    pub v2: DbV2Wiring,
}

/// `db` v2 state shared by every invocation: the engine, the registry of
/// manifest-declared tables (refreshed from `bundle_data.table_registry`), and
/// the crate-seam grant snapshot (the stage's capability gate is the real
/// authority; the snapshot is populated only after the gate passes).
#[derive(Clone)]
pub struct DbV2Wiring {
    pub host: Arc<bundle_host_db::v2::DbV2Host>,
    pub registry: Arc<bundle_host_db::v2::SchemaRegistryV2>,
    pub capabilities: Arc<DbCapabilitySnapshot>,
}

/// Live wiring for the `reputation` bundle host capability (issue #726):
/// the durable store plus the opt-in flag. Built once at startup
/// (`crate::lib::try_build_reputation_wiring`) and cloned (cheap, `Arc`) into
/// every per-invoke [`StageCapabilities`], like [`DbWiring`]. `None` on the
/// handler means every `reputation.*` call denies `not_implemented`.
#[derive(Clone)]
pub struct ReputationWiring {
    pub store: Arc<dyn ReputationStore>,
    /// `crate::license::BUNDLE_REPUTATION_CAPABILITY_FLAG` gate -- OFF denies
    /// every call `feature_disabled` before the store is touched.
    pub flag: Arc<dyn FeatureGate>,
    /// `crate::license::REPUTATION_AUTO_BAN_FLAG` gate (`waddles.reputation-auto-ban`, default
    /// OFF) for the automated floor ban (`floor_ban`). `None` or OFF refuses every floor ban.
    pub auto_ban_flag: Option<Arc<dyn FeatureGate>>,
}

/// Live wiring for the `platform-table` bundle host capability (spec
/// 2026-11-06-bundle-table-access-grants): the durable, scope-bound store plus
/// the opt-in flag. `None` on the handler means every `platform_table.*` call
/// denies `not_implemented`.
#[derive(Clone)]
pub struct PlatformTableWiring {
    pub store: Arc<dyn PlatformTableStore>,
    /// `crate::license::BUNDLE_PLATFORM_TABLE_CAPABILITY_FLAG` gate -- OFF denies
    /// every call `feature_disabled` before the store is touched.
    pub flag: Arc<dyn FeatureGate>,
}

/// Live wiring for the `object-storage` bundle host capability (spec
/// 2026-11-06-bundle-object-storage): the scope-enforcing [`StorageHost`] (S3
/// credentials + durable audit live INSIDE it, never in a bundle) plus the opt-in
/// flag. `None` on the handler means every `object_storage.*` call denies
/// `not_implemented`.
#[derive(Clone)]
pub struct ObjectStorageWiring {
    pub host: Arc<StorageHost>,
    /// `crate::license::BUNDLE_OBJECT_STORAGE_CAPABILITY_FLAG` gate -- OFF denies
    /// every call `feature_disabled` before the host is touched.
    pub flag: Arc<dyn FeatureGate>,
}

/// Maps a host error onto the host-result wire (backend detail is logged, never
/// forwarded to the guest). Codes use `_` (the executor maps them onto the WIT variant).
fn storage_error_to_host(err: StorageError) -> HostResultError {
    match &err {
        StorageError::Backend(detail) => {
            tracing::error!(error = %detail, "object-storage host backend error");
            denied("backend", "object-storage backend error")
        }
        StorageError::TooLarge(n) => denied("too_large", n.to_string()),
        other => denied(&other.wire_code().replace('-', "_"), other.to_string()),
    }
}

/// Maps a store error onto the host-result wire (backend detail is logged, never
/// forwarded to the guest).
fn platform_table_error_to_host(err: PlatformTableError) -> HostResultError {
    if let PlatformTableError::Backend(detail) = &err {
        tracing::error!(error = %detail, "platform-table store backend error");
        return denied("backend", "platform-table store backend error");
    }
    denied(err.wire_code(), err.to_string())
}

/// Live wiring for the `economy` bundle host capability (issue #714): the
/// durable store plus the opt-in flag. Built once at startup
/// (`crate::lib::try_build_economy_wiring`) and cloned (cheap, `Arc`) into
/// every per-invoke [`StageCapabilities`], like [`ReputationWiring`]. `None`
/// on the handler means every `economy.*` call denies `not_implemented`.
#[derive(Clone)]
pub struct EconomyWiring {
    pub store: Arc<dyn EconomyStore>,
    /// `crate::license::BUNDLE_ECONOMY_CAPABILITY_FLAG` gate -- OFF denies
    /// every call `feature_disabled` before the store is touched.
    pub flag: Arc<dyn FeatureGate>,
}

/// The real capability implementation this stage wires today, scoped to
/// exactly one invocation's `(tenant, community, app_id)` -- see the
/// module doc for why this is constructed per-invoke, never per-connection.
/// Generic over [`KvBackend`] (defaulted to the production connection
/// type) for the same reason `core/svc_action::capabilities::
/// StageCapabilities` is: `handle_kv`'s argument-parsing/error-mapping is
/// unit-testable against a fake implementing the public
/// `bundle_host_kv::KvBackend` trait, with no live Valkey server -- see
/// this module's `tests::FakeKvBackend`. [`egress`](Self::new) is the one
/// exception to "everything scope-implicit, nothing shared" -- it is a
/// per-*process* singleton (owns rate-limit token buckets keyed by
/// `app_id` across every invoke, spec §8.2 step 8), built once by this
/// stage's own startup wiring and cloned (cheap, `Arc`) into every
/// per-invoke `StageCapabilities`.
pub struct StageCapabilities<K: KvBackend = redis::aio::ConnectionManager> {
    tenant: String,
    community: Option<String>,
    app_id: String,
    /// Numeric `tenants.id`/`communities.id` (spec
    /// `docs/superpowers/specs/2026-09-28-bundle-permissions-and-capability-gate.md`
    /// SS5.1/SS4 `GrantScopeKey`) -- the caller's already-resolved scope
    /// (`crate::spine::ProcessDeps::tenant_id`'s doc), set via
    /// `bundle_active_set::scope::resolve_scope` at startup when
    /// `BUNDLE_SCOPE_TENANT_ID` and a DB reader account are configured, `0`
    /// otherwise (this stage's env-only dispatch mode) -- fails closed
    /// (denies every non-platform permission) rather than silently matching
    /// the wrong tenant's grants.
    tenant_id: i32,
    community_id: i32,
    /// The resolved `app_versions.id` for the caller's configured bundle
    /// version -- see `crate::spine::ProcessDeps::app_version`'s doc. `0` is
    /// the fail-closed unresolved-digest sentinel (an unresolved digest falls
    /// to `0` in `spine.rs`), which matches no real grant.
    app_version: i64,
    /// See [`Self::with_kv`]'s doc; `None` until it is called (a bundle
    /// sees `not_implemented` rather than this loop failing to start if
    /// the Valkey connection for `kv` was never configured).
    kv: Option<Arc<KvHost<K>>>,
    /// Per-tenant at-rest value sealing for `kv` ([`Self::with_kv_sealing`]).
    kv_sealing: Option<bundle_host_kv::Sealing>,
    /// The shared, per-process [`EgressGuard`] backing the `http`
    /// capability -- see [`Self::handle_http`].
    egress: Arc<EgressGuard>,
    /// The standard enforcement gate (spec SS5) every arm of
    /// [`CapabilityHandler::handle`] calls first, `http` included (see
    /// the module doc for why both the gate and the egress guard run, in
    /// that order). Mandatory, never bypassable (spec SS5.2 "no
    /// kill-switch").
    gate: Arc<CapabilityGate>,
    /// `None` until `crate::lib`'s startup wiring provisions a live
    /// Postgres pool + flag client -- every `db` call denies
    /// `feature_disabled` in that state, never panics (mirrors every other
    /// unimplemented-seam capability's fail-closed default in
    /// [`Self::handle`]).
    db: Option<DbWiring>,
    /// `None` until [`Self::with_reputation`] -- every `reputation.*` call
    /// denies `not_implemented` in that state (never panics, never a silent
    /// default balance).
    reputation: Option<ReputationWiring>,
    /// `None` until [`Self::with_economy`] -- every `economy.*` call denies
    /// `not_implemented` in that state (never panics, never a silent default
    /// balance).
    economy: Option<EconomyWiring>,
    /// `None` until [`Self::with_platform_table`] -- every `platform_table.*`
    /// call denies `not_implemented` in that state (never a silent no-op).
    platform_table: Option<PlatformTableWiring>,
    /// `None` until [`Self::with_object_storage`] -- every `object_storage.*` call
    /// denies `not_implemented` in that state.
    object_storage: Option<ObjectStorageWiring>,
    /// `None` until [`Self::with_gameserver_net`] -- every `gameserver_net.*` call denies
    /// `not_implemented` in that state.
    gameserver_net: Option<GameServerNetWiring>,
    /// This invocation's open game-server sessions (closed when the invocation ends).
    gs_sessions: Arc<gameserver_net::SessionTable>,
    /// `None` until [`Self::with_identity`] -- every `identity.*` call denies
    /// `not_implemented` in that state (never panics, never a default or
    /// guessed identity).
    identity: Option<IdentityWiring>,
    /// `None` until [`Self::with_ai`] -- every `ai.generate` call denies
    /// `not_implemented` in that state (never panics, never a canned answer).
    ai: Option<AiWiring>,
    /// Optional platform-side license tier source used to resolve the real
    /// [`TenantTier`] into `gate_scope` (#858).
    tier_source: Option<Arc<dyn crate::ai::TierSource>>,
    /// Explicit host-side tier override (used by tests or callers that already
    /// resolved the tenant tier ahead of time).
    tenant_tier_override: Option<TenantTier>,
    /// The instant this invocation's executor deadline expires, set with
    /// [`Self::with_ai`]. Every model call is clamped to what remains of it, so a
    /// slow model can never hold the stage past the invocation's own deadline.
    ai_deadline: Option<std::time::Instant>,
    /// `None` until [`Self::with_media`] -- every `media.*` call denies
    /// `not_implemented` in that state (fail-loud, never a canned result).
    media: Option<MediaWiring>,
    /// `None` until [`Self::with_surface`] -- `surface.publish` denies `not_implemented` then.
    surface: Option<crate::surface::SurfaceWiring>,
    /// `None` until [`Self::with_translate`] -- `translate.*` denies `not_implemented` then.
    translate: Option<crate::translate::TranslateWiring>,
    /// The instant this invocation's executor deadline expires, set with
    /// [`Self::with_media`]; bounds the synchronous image call.
    media_deadline: Option<std::time::Instant>,
    /// The instant this invocation's executor deadline expires, set with
    /// [`Self::with_translate`]; bounds translate-backend calls.
    translate_deadline: Option<std::time::Instant>,
    /// The HOST-derived identity facts of THIS invocation (who triggered it,
    /// which mentions its message carried) -- built by `crate::spine` from the
    /// event it delivered, never from guest input. Paired with [`Self::identity`]
    /// by [`Self::with_identity`].
    invocation_identity: Option<Arc<InvocationIdentity>>,
    /// The authoritative numeric `(tenant_id, community_id)` of the
    /// MAC-verified v3 envelope this invoke serves, supplied to a `stage-v2`
    /// guest through `get-context`. `None` for a legacy envelope (the v2
    /// guest then sees no scope and fails closed). Set only via
    /// [`Self::with_verified_scope`] from the verified envelope.
    verified_scope: Option<(i32, i32)>,
    /// Live per-community config cache (`hub_client::bundle_config`); `None` until
    /// [`Self::with_bundle_config`] (hub-api not configured) -- `get-context` then carries no
    /// `config_json` (the guest sees `{}`), exactly as before this feature.
    bundle_config: Option<Arc<hub_client::bundle_config::BundleConfigCache>>,
    /// Test/override seam for the community public-id cache; `None` falls back to the
    /// process-wide cache installed at startup (`bundle_config_db::community_public_id`).
    community_public_ids: Option<Arc<bundle_config_db::community_public_id::CommunityPublicIds>>,
    /// The OTel instruments every `host-call` served by this value is timed
    /// into (`waddles_host_call_latency_seconds`). Always the process-wide
    /// set in production; tests swap it via `with_stage_metrics` so they can
    /// read back exactly what this call emitted.
    stage_metrics: Arc<StageMetrics>,
    /// `None` until [`Self::with_tool`] -- every `tool.*` call denies
    /// `not_implemented` in that state (never a silent no-op).
    tool: Option<ToolContext>,
    /// The bundle that invoked THIS invocation through `tool.invoke` (host-derived
    /// from the call plan, never guest input); `None` for a top-level invocation.
    /// The economy service's elevated primitives are checked against THIS app's
    /// grants, not the service's own.
    tool_caller: Option<ToolCaller>,
}

/// One economy call that needs the CALLING app's elevated grant: which
/// approval, what the audit/caps meter, and who the parties are.
#[derive(Clone, Debug)]
struct ElevatedPlan {
    permission: ElevatedPermission,
    /// Short audit label (`transfer_from`, `credit`, `debit`, ...); also the
    /// audit `reason` code of the non-`transfer_from` ops.
    op: &'static str,
    /// The member whose funds move (`transfer_from`) or who is credited/set;
    /// the community pot account for multi-target ops.
    target: uuid::Uuid,
    /// The member the gate membership-checks (`None` for the pot bucket).
    gate_user: Option<uuid::Uuid>,
    counterparty: Option<uuid::Uuid>,
    /// What the caps meter (>= 0).
    amount: i64,
    reason: String,
}

impl ElevatedPlan {
    /// A single-target elevated op whose audit reason is its own label.
    fn single(
        permission: ElevatedPermission,
        op: &'static str,
        user: uuid::Uuid,
        amount: i64,
    ) -> Self {
        Self {
            permission,
            op,
            target: user,
            gate_user: Some(user),
            counterparty: None,
            amount,
            reason: op.to_string(),
        }
    }

    /// A multi-target mint-class op, bucketed on the community pot account.
    fn multi(op: &'static str, bucket: uuid::Uuid, amount: i64) -> Self {
        Self {
            permission: ElevatedPermission::AppMint,
            op,
            target: bucket,
            gate_user: None,
            counterparty: None,
            amount,
            reason: op.to_string(),
        }
    }
}

/// The direct caller of a nested `tool.invoke` hop: the calling app and the
/// platform-installed version whose grants apply to it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ToolCaller {
    /// The calling bundle's app id (host-derived from the tool call plan).
    pub app_id: String,
    /// The calling bundle's active version id (the grant-set pin).
    pub app_version: i64,
}

impl<K: KvBackend> StageCapabilities<K> {
    /// Builds the capability set for exactly one `invoke` -- `context` and
    /// every other capability are scope-implicit (spec §5.11: "No bundle
    /// host call accepts a tenant or community argument at all"). `kv`
    /// starts unconfigured; see [`Self::with_kv`]. `egress` is the shared,
    /// per-process [`EgressGuard`] -- see the struct doc. `gate` is
    /// mandatory: every arm calls `gate.authorize()` first (spec SS5),
    /// typically backed by `crate::grant_gate::build_production_gate` so
    /// `context`/`clock`/`log` stay granted regardless of what the real
    /// grant tables answer. `tenant_id`/`community_id`/`app_version` are
    /// the caller's already-resolved numeric scope (`crate::spine::
    /// ProcessDeps::tenant_id`'s doc) -- never guessed here, and never
    /// defaulted to `0` internally the way this constructor used to.
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        tenant: String,
        community: Option<String>,
        app_id: String,
        tenant_id: i32,
        community_id: i32,
        app_version: i64,
        egress: Arc<EgressGuard>,
        gate: Arc<CapabilityGate>,
    ) -> Self {
        Self {
            tenant,
            community,
            app_id,
            tenant_id,
            community_id,
            app_version,
            kv: None,
            kv_sealing: None,
            egress,
            gate,
            db: None,
            reputation: None,
            economy: None,
            platform_table: None,
            object_storage: None,
            gameserver_net: None,
            gs_sessions: Arc::new(gameserver_net::SessionTable::default()),
            identity: None,
            ai: None,
            tier_source: None,
            tenant_tier_override: None,
            ai_deadline: None,
            media: None,
            surface: None,
            translate: None,
            media_deadline: None,
            translate_deadline: None,
            invocation_identity: None,
            verified_scope: None,
            bundle_config: None,
            community_public_ids: None,
            stage_metrics: stage_metrics::stage_metrics(),
            tool: None,
            tool_caller: None,
        }
    }

    /// Records the numeric scope of the MAC-verified inbound envelope so
    /// `get-context` can hand it to a `stage-v2` guest. Callers pass ids ONLY
    /// from a hop-verified envelope (never an unverified source).
    #[must_use]
    pub fn with_verified_scope(mut self, scope: Option<(i32, i32)>) -> Self {
        self.verified_scope = scope;
        self
    }

    /// Attaches the live community-config cache so `get-context` carries `config_json`.
    #[must_use]
    pub fn with_bundle_config(
        mut self,
        cache: Option<Arc<hub_client::bundle_config::BundleConfigCache>>,
    ) -> Self {
        self.bundle_config = cache;
        self
    }

    /// Overrides the community public-id cache (tests); production uses the process-wide one.
    #[must_use]
    pub fn with_community_public_ids(
        mut self,
        cache: Option<Arc<bundle_config_db::community_public_id::CommunityPublicIds>>,
    ) -> Self {
        self.community_public_ids = cache;
        self
    }

    /// Adds `community_public_id` (the community's PUBLIC UUID) to the `get-context` reply, so a
    /// bundle can build user-facing links without ever seeing a numeric id in a URL. Served ONLY
    /// for the verified envelope scope (`tenant_id >= 1 && community_id >= 1`); a miss, a database
    /// failure or no installed cache leaves the key absent -- never fabricated, never blocking
    /// (the lookup is bounded and cached; see `bundle_config_db::community_public_id`).
    async fn attach_community_public_id(&self, ctx: &mut serde_json::Value) {
        let Some((tenant_id, community_id)) = self.verified_scope else {
            return;
        };
        if tenant_id < 1 || community_id < 1 {
            return;
        }
        let Some(cache) = self
            .community_public_ids
            .clone()
            .or_else(bundle_config_db::community_public_id::global)
        else {
            return;
        };
        if let Some(id) = cache
            .lookup(i64::from(tenant_id), i64::from(community_id))
            .await
        {
            ctx[bundle_config_db::community_public_id::CONTEXT_KEY] = serde_json::json!(id);
        }
    }

    /// Adds `config_json` (this community's merged live config for this app) to the
    /// `get-context` reply. Served ONLY for the verified envelope scope -- the same
    /// `(tenant_id, community_id)` guard as the ids themselves -- so an unverified/legacy
    /// invoke never receives another scope's config. The key's `app_id` is host-derived.
    async fn attach_config_json(&self, ctx: &mut serde_json::Value) {
        let (Some(cache), Some((tenant_id, community_id))) =
            (&self.bundle_config, self.verified_scope)
        else {
            return;
        };
        if tenant_id < 1 || community_id < 0 {
            return;
        }
        let key = hub_client::bundle_config::ConfigKey::new(
            i64::from(tenant_id),
            i64::from(community_id),
            self.app_id.clone(),
        );
        // Kill switch ON: no lookup, no `config_json` (pre-feature behaviour).
        let Some(config) = cache.lookup_if_enabled(&key).await else {
            return;
        };
        ctx["config_json"] = serde_json::json!(&*config);
    }

    /// Test seam: routes this value's host-call timings into `metrics`
    /// instead of the process-wide set, so an assertion sees only the calls
    /// made through this instance.
    #[must_use]
    pub fn with_stage_metrics(mut self, metrics: Arc<StageMetrics>) -> Self {
        self.stage_metrics = metrics;
        self
    }

    /// Builds the gate's host-only [`bundle_capability_gate::InvokeScope`]
    /// from this already-trusted per-invoke scope (spec SS5.1:
    /// `HostInvokeScopeBuilder` is the sole constructor). `tenant_tier`
    /// defaults to [`TenantTier::Free`] -- no capability wired in this
    /// stage today reads it (documented rather than silently guessed, same
    /// posture `core/svc_action::capabilities::InvokeScope::gate_scope`
    /// takes).
    fn gate_scope(&self) -> bundle_capability_gate::InvokeScope {
        self.gate_scope_for_tier(self.tenant_tier_override.unwrap_or(TenantTier::Free))
    }

    fn gate_scope_for_tier(&self, tier: TenantTier) -> bundle_capability_gate::InvokeScope {
        HostInvokeScopeBuilder::new()
            .tenant_id(self.tenant_id)
            .community_id(self.community_id)
            .app_id(self.app_id.clone())
            .app_version(self.app_version)
            .tenant_tier(tier)
            .build()
            // `app_id` is always non-empty here -- always `deps.app_id`,
            // itself sourced from a live bundle assignment, never guest
            // input, never constructed empty.
            .expect("StageCapabilities::app_id is never empty for a live invocation")
    }

    /// Resolves the tenant's real [`TenantTier`] from `tenant_tier_override` or
    /// `tier_source`, returning `(tier, tier_is_known)` (#858). Fail-closed to
    /// `TenantTier::Free` when unconfigured or unknown.
    async fn resolve_gate_tier(&self) -> (TenantTier, bool) {
        if let Some(t) = self.tenant_tier_override {
            return (t, true);
        }
        if let Some(source) = &self.tier_source {
            return match source.tier().await {
                Some(penguin_licensing::Tier::Enterprise) => (TenantTier::Enterprise, true),
                Some(penguin_licensing::Tier::Professional) => (TenantTier::Professional, true),
                Some(penguin_licensing::Tier::Free) => (TenantTier::Free, true),
                None => (TenantTier::Free, false),
            };
        }
        (TenantTier::Free, true)
    }

    /// Builds an [`InvokeScope`] populated with the real resolved tenant tier (#858).
    async fn resolve_gate_scope(&self) -> bundle_capability_gate::InvokeScope {
        let (tier, _) = self.resolve_gate_tier().await;
        self.gate_scope_for_tier(tier)
    }

    /// Attaches a platform-side license tier resolver used to populate
    /// `InvokeScope::tenant_tier` (#858).
    #[must_use]
    pub fn with_tier_source(mut self, tier_source: Arc<dyn crate::ai::TierSource>) -> Self {
        self.tier_source = Some(tier_source);
        self
    }

    /// Sets an explicit host-side [`TenantTier`] on this capability set (#858).
    #[must_use]
    pub fn with_tenant_tier(mut self, tier: TenantTier) -> Self {
        self.tenant_tier_override = Some(tier);
        self
    }

    /// Enables the `kv` capability over `backend` (production:
    /// `redis::aio::ConnectionManager`, cloned from
    /// `crate::spine::ProcessDeps::kv_conn` on every invoke -- a cheap
    /// handle clone over one shared connection, not a new socket).
    /// Builder-style so a deployment where the Valkey connection failed to
    /// open at startup can still construct every other capability and
    /// simply skip this call.
    ///
    /// `capabilities` is the manifest-declared-capability snapshot
    /// `bundle_host_kv::authorize::authorize_kv` checks -- the same
    /// `Arc<CapabilitySnapshot>` `crate::bundle_loader`'s DB-driven poll
    /// loop updates every tick.
    pub fn with_kv(
        mut self,
        backend: K,
        capabilities: std::sync::Arc<bundle_host_kv::CapabilitySnapshot>,
    ) -> Self {
        let mut host = KvHost::new(backend, capabilities);
        if let Some(sealing) = &self.kv_sealing {
            host = host.with_sealing(sealing.clone());
        }
        self.kv = Some(Arc::new(host));
        self
    }

    /// Attaches per-tenant at-rest sealing to the `kv` capability: values are
    /// sealed with the tenant DEK on write and opened on read. Order-
    /// independent with [`Self::with_kv`]. Every production construction
    /// calls this; a host without it would store plaintext.
    #[must_use]
    pub fn with_kv_sealing(mut self, sealing: bundle_host_kv::Sealing) -> Self {
        if let Some(kv) = self.kv.as_mut() {
            // `with_kv` just built this Arc, so it is uniquely owned; if that
            // ever stops being true, drop the capability (fail closed,
            // `not_implemented`) rather than serve it unsealed.
            match Arc::get_mut(kv) {
                Some(host) => host.attach_sealing(sealing.clone()),
                None => {
                    tracing::error!("kv host is shared; cannot attach sealing, disabling kv");
                    self.kv = None;
                }
            }
        }
        self.kv_sealing = Some(sealing);
        self
    }

    /// Attaches the `db` capability's live wiring -- called once at
    /// startup (`crate::lib`) with the shared, process-wide [`DbWiring`],
    /// never per-invoke. Builder-style so existing `StageCapabilities::new`
    /// call sites (including every current test) are unaffected.
    pub fn with_db(mut self, db: DbWiring) -> Self {
        self.db = Some(db);
        self
    }

    /// Attaches the `reputation` capability's live wiring -- called once per
    /// invoke with a clone of the process-wide [`ReputationWiring`].
    pub fn with_reputation(mut self, reputation: ReputationWiring) -> Self {
        self.reputation = Some(reputation);
        self
    }

    /// Attaches the `platform-table` capability's live wiring -- called once per
    /// invoke with a clone of the process-wide [`PlatformTableWiring`].
    pub fn with_platform_table(mut self, platform_table: PlatformTableWiring) -> Self {
        self.platform_table = Some(platform_table);
        self
    }

    /// Attaches the `object-storage` capability's live wiring -- called once per
    /// invoke with a clone of the process-wide [`ObjectStorageWiring`].
    pub fn with_object_storage(mut self, object_storage: ObjectStorageWiring) -> Self {
        self.object_storage = Some(object_storage);
        self
    }

    /// Attaches the `economy` capability's live wiring -- called once per
    /// invoke with a clone of the process-wide [`EconomyWiring`].
    pub fn with_economy(mut self, economy: EconomyWiring) -> Self {
        self.economy = Some(economy);
        self
    }

    /// Attaches the `identity` capability's live wiring plus THIS invocation's
    /// host-derived identity facts -- called once per invoke with a clone of the
    /// process-wide [`IdentityWiring`] and an [`InvocationIdentity`] built from
    /// the event being delivered. The two are inseparable by construction: the
    /// wiring says HOW to resolve, the invocation says WHO.
    pub fn with_identity(
        mut self,
        identity: IdentityWiring,
        invocation: Arc<InvocationIdentity>,
    ) -> Self {
        self.identity = Some(identity);
        self.invocation_identity = Some(invocation);
        self
    }

    /// Attaches the `ai` capability's live wiring -- called once per invoke with a
    /// clone of the process-wide [`AiWiring`] and the instant this invocation's
    /// executor deadline expires (`now + ProcessDeps::call_timeout_ms`), which
    /// bounds every model call [`Self::handle_ai`] makes.
    pub fn with_ai(mut self, ai: AiWiring, invoke_deadline: std::time::Instant) -> Self {
        if self.tier_source.is_none() {
            self.tier_source = Some(Arc::clone(&ai.tier));
        }
        self.ai = Some(ai);
        self.ai_deadline = Some(invoke_deadline);
        self
    }

    /// Attaches the `media` capability's live wiring (flag + `MediaHost`).
    pub fn with_media(mut self, media: MediaWiring, invoke_deadline: std::time::Instant) -> Self {
        self.media = Some(media);
        self.media_deadline = Some(invoke_deadline);
        self
    }

    /// Attaches the `overlay.publish-surface` wiring (delivery host + default-OFF flag).
    pub fn with_surface(mut self, surface: crate::surface::SurfaceWiring) -> Self {
        self.surface = Some(surface);
        self
    }

    /// Attaches the `translate-backend` wiring (`LIBRETRANSLATE_BASE_URL` /
    /// `TRANSLATEGEMMA_BASE_URL` + default-OFF `waddles.translate-backend` flag).
    pub fn with_translate(
        mut self,
        translate: crate::translate::TranslateWiring,
        deadline: std::time::Instant,
    ) -> Self {
        self.translate = Some(translate);
        self.translate_deadline = Some(deadline);
        self
    }

    /// Validates an operator-supplied or guest-supplied language code (`2..=16`
    /// ASCII alphanumeric/`-`/`_` chars, or `"auto"` when `allow_auto`).
    fn validate_lang_code(
        raw: &str,
        field: &str,
        allow_auto: bool,
    ) -> Result<String, HostResultError> {
        let trimmed = raw.trim();
        let valid_chars = trimmed
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_');
        if !valid_chars || trimmed.len() < 2 || trimmed.len() > 16 {
            return Err(denied(
                "invalid_args",
                format!("{field} must be a 2..=16 char ISO language code"),
            ));
        }
        if !allow_auto && trimmed.eq_ignore_ascii_case("auto") {
            return Err(denied("invalid_args", "target_lang must not be \"auto\""));
        }
        Ok(trimmed.to_string())
    }

    fn translate_map_refusal(
        op: &'static str,
        provider: &'static str,
        started: std::time::Instant,
        refusal: PromptRefusal,
    ) -> HostResultError {
        let elapsed = started.elapsed().as_secs_f64();
        match refusal {
            PromptRefusal::Empty => {
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::INVALID,
                    elapsed,
                );
                denied("invalid_args", "text/prompt must not be empty")
            }
            PromptRefusal::TooManyTokens(bound) => {
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::INVALID,
                    elapsed,
                );
                denied(
                    "invalid_args",
                    format!("prompt exceeds token bound ({bound})"),
                )
            }
            PromptRefusal::ContainsPii(category) => {
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::PII_REJECTED,
                    elapsed,
                );
                denied(
                    Denied::ContainsPii.reason_str(),
                    format!("input contains {category}; mask personal data before calling {op}"),
                )
            }
            PromptRefusal::GuardUnavailable => {
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::BACKEND_ERROR,
                    elapsed,
                );
                denied("backend", "translate prompt guard unavailable")
            }
        }
    }

    fn translate_map_backend_error(
        op: &'static str,
        provider: &'static str,
        started: std::time::Instant,
        err: crate::translate::TranslateBackendError,
    ) -> HostResultError {
        let elapsed = started.elapsed().as_secs_f64();
        match err {
            crate::translate::TranslateBackendError::ToolCall => {
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::CONTENT_FILTERED,
                    elapsed,
                );
                tracing::error!(
                    op,
                    provider,
                    "translate-backend: model emitted a tool call on a text-only surface"
                );
                denied("content_filtered", "the model produced no usable text")
            }
            crate::translate::TranslateBackendError::Unavailable(msg) => {
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::UNAVAILABLE,
                    elapsed,
                );
                tracing::warn!(op, provider, error = %msg, "translate-backend unavailable");
                denied("unavailable", msg)
            }
            crate::translate::TranslateBackendError::Backend(msg) => {
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::BACKEND_ERROR,
                    elapsed,
                );
                tracing::error!(op, provider, error = %msg, "translate-backend error");
                denied("backend", msg)
            }
        }
    }

    async fn prepare_translate_call(
        &self,
        op: &'static str,
        provider: &'static str,
        ceiling: std::time::Duration,
        started: std::time::Instant,
    ) -> Result<(&crate::translate::TranslateWiring, std::time::Duration), HostResultError> {
        if let Err(err) = self.gate.authorize(
            &self.gate_scope(),
            PermissionId::TranslateBackend,
            ResourceRef::AppScoped(AppScopedResource::None),
        ) {
            crate::translate::record_call(
                op,
                provider,
                crate::translate::outcome::DENIED,
                started.elapsed().as_secs_f64(),
            );
            return Err(denied_from_gate(err));
        }

        let Some(wiring) = &self.translate else {
            return Err(denied(
                "not_implemented",
                "translate-backend capability is not provisioned in this deployment",
            ));
        };
        if !wiring.flag.enabled().await {
            crate::translate::record_call(
                op,
                provider,
                crate::translate::outcome::FEATURE_DISABLED,
                started.elapsed().as_secs_f64(),
            );
            return Err(denied(
                "feature_disabled",
                "translate-backend capability is disabled (waddles.translate-backend is OFF)",
            ));
        }

        let remaining = self
            .translate_deadline
            .map(|d| d.saturating_duration_since(std::time::Instant::now()))
            .unwrap_or(ceiling);
        let budget = remaining
            .saturating_sub(crate::translate::DEADLINE_MARGIN)
            .min(ceiling);
        if budget < crate::translate::MIN_CALL_BUDGET {
            crate::translate::record_call(
                op,
                provider,
                crate::translate::outcome::DEADLINE,
                started.elapsed().as_secs_f64(),
            );
            return Err(denied(
                "unavailable",
                "too little of the invocation deadline remains for translate-backend",
            ));
        }
        Ok((wiring, budget))
    }

    /// Runs a backend future inside both the shared concurrency semaphore and one
    /// deadline-clamped timeout.
    async fn run_guarded_translate<F, Fut, T>(
        wiring: &crate::translate::TranslateWiring,
        budget: std::time::Duration,
        op: &'static str,
        provider: &'static str,
        started: std::time::Instant,
        work: F,
    ) -> Result<T, HostResultError>
    where
        F: FnOnce() -> Fut,
        Fut: std::future::Future<Output = Result<T, crate::translate::TranslateBackendError>>,
    {
        let guarded = async {
            let _permit = wiring.concurrency.acquire().await;
            work().await
        };
        match tokio::time::timeout(budget, guarded).await {
            Err(_elapsed) => {
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::TIMEOUT,
                    started.elapsed().as_secs_f64(),
                );
                tracing::warn!(
                    op,
                    provider,
                    budget_ms = budget.as_millis() as u64,
                    "translate-backend call exceeded its deadline-clamped timeout"
                );
                Err(denied("unavailable", "translate-backend call timed out"))
            }
            Ok(Err(err)) => Err(Self::translate_map_backend_error(
                op, provider, started, err,
            )),
            Ok(Ok(val)) => Ok(val),
        }
    }

    /// `translate.libretranslate.translate` / `translate.libretranslate.detect` /
    /// `translate.llm.refine` (`wit/waddle-bundle/translate.wit`).
    async fn handle_translate(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct LtTranslateArgs {
            text: String,
            #[serde(default)]
            source_lang: Option<String>,
            target_lang: String,
        }

        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct LtDetectArgs {
            text: String,
        }

        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct LlmRefineArgs {
            prompt: String,
            #[serde(default)]
            max_tokens: Option<u32>,
            #[serde(default)]
            temperature: Option<f64>,
        }

        let started = std::time::Instant::now();
        match call.op.as_str() {
            "translate.libretranslate.translate" => {
                let op = crate::translate::op_label::LIBRETRANSLATE_TRANSLATE;
                let provider = crate::translate::provider_label::LIBRETRANSLATE;
                let args: LtTranslateArgs =
                    serde_json::from_value(call.args.clone()).map_err(|_| {
                        crate::translate::record_call(
                            op,
                            provider,
                            crate::translate::outcome::INVALID,
                            0.0,
                        );
                        denied(
                            "invalid_args",
                            "malformed translate.libretranslate.translate args",
                        )
                    })?;
                if args.text.len() > crate::translate::MAX_TEXT_BYTES || args.text.trim().is_empty()
                {
                    crate::translate::record_call(
                        op,
                        provider,
                        crate::translate::outcome::INVALID,
                        0.0,
                    );
                    return Err(denied(
                        "invalid_args",
                        "text must be non-empty and within 8192 bytes",
                    ));
                }
                let source = match args.source_lang.as_deref() {
                    Some(raw) => Some(Self::validate_lang_code(raw, "source_lang", true)?),
                    None => None,
                };
                let target = Self::validate_lang_code(&args.target_lang, "target_lang", false)?;

                let lt_timeout = self
                    .translate
                    .as_ref()
                    .map(|w| w.libretranslate_timeout)
                    .unwrap_or_else(|| std::time::Duration::from_secs(5));
                let (wiring, budget) = self
                    .prepare_translate_call(op, provider, lt_timeout, started)
                    .await?;

                crate::ai::check_pii(&args.text)
                    .map_err(|r| Self::translate_map_refusal(op, provider, started, r))?;

                let Some(backend) = wiring.libretranslate.as_ref() else {
                    crate::translate::record_call(
                        op,
                        provider,
                        crate::translate::outcome::UNAVAILABLE,
                        started.elapsed().as_secs_f64(),
                    );
                    return Err(denied(
                        "unavailable",
                        "LibreTranslate endpoint is not configured",
                    ));
                };
                let translated =
                    Self::run_guarded_translate(wiring, budget, op, provider, started, || {
                        backend.translate(&args.text, source.as_deref(), &target)
                    })
                    .await?;
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::OK,
                    started.elapsed().as_secs_f64(),
                );
                tracing::debug!(
                    op,
                    provider,
                    target_lang = %target,
                    input_bytes = args.text.len(),
                    output_bytes = translated.len(),
                    "translate-backend served"
                );
                Ok(serde_json::json!({ "translated_text": translated }))
            }
            "translate.libretranslate.detect" => {
                let op = crate::translate::op_label::LIBRETRANSLATE_DETECT;
                let provider = crate::translate::provider_label::LIBRETRANSLATE;
                let args: LtDetectArgs =
                    serde_json::from_value(call.args.clone()).map_err(|_| {
                        crate::translate::record_call(
                            op,
                            provider,
                            crate::translate::outcome::INVALID,
                            0.0,
                        );
                        denied(
                            "invalid_args",
                            "malformed translate.libretranslate.detect args",
                        )
                    })?;
                if args.text.len() > crate::translate::MAX_TEXT_BYTES || args.text.trim().is_empty()
                {
                    crate::translate::record_call(
                        op,
                        provider,
                        crate::translate::outcome::INVALID,
                        0.0,
                    );
                    return Err(denied(
                        "invalid_args",
                        "text must be non-empty and within 8192 bytes",
                    ));
                }

                let lt_timeout = self
                    .translate
                    .as_ref()
                    .map(|w| w.libretranslate_timeout)
                    .unwrap_or_else(|| std::time::Duration::from_secs(5));
                let (wiring, budget) = self
                    .prepare_translate_call(op, provider, lt_timeout, started)
                    .await?;

                crate::ai::check_pii(&args.text)
                    .map_err(|r| Self::translate_map_refusal(op, provider, started, r))?;

                let Some(backend) = wiring.libretranslate.as_ref() else {
                    crate::translate::record_call(
                        op,
                        provider,
                        crate::translate::outcome::UNAVAILABLE,
                        started.elapsed().as_secs_f64(),
                    );
                    return Err(denied(
                        "unavailable",
                        "LibreTranslate endpoint is not configured",
                    ));
                };
                let detected =
                    Self::run_guarded_translate(wiring, budget, op, provider, started, || {
                        backend.detect(&args.text)
                    })
                    .await?;
                crate::translate::record_call(
                    op,
                    provider,
                    crate::translate::outcome::OK,
                    started.elapsed().as_secs_f64(),
                );
                tracing::debug!(
                    op,
                    provider,
                    detected_lang = %detected.language,
                    "translate-backend detect served"
                );
                Ok(serde_json::json!({
                    "language": detected.language,
                    "confidence": detected.confidence,
                }))
            }
            "translate.llm.refine" => {
                let op = crate::translate::op_label::LLM_REFINE;
                let provider = crate::translate::provider_label::TRANSLATEGEMMA;
                let args: LlmRefineArgs =
                    serde_json::from_value(call.args.clone()).map_err(|_| {
                        crate::translate::record_call(
                            op,
                            provider,
                            crate::translate::outcome::INVALID,
                            0.0,
                        );
                        denied("invalid_args", "malformed translate.llm.refine args")
                    })?;
                let max_tokens = match args.max_tokens {
                    None => crate::translate::DEFAULT_REFINE_TOKENS,
                    Some(0) => {
                        crate::translate::record_call(
                            op,
                            provider,
                            crate::translate::outcome::INVALID,
                            0.0,
                        );
                        return Err(denied("invalid_args", "max_tokens must be >= 1"));
                    }
                    Some(n) if n > crate::translate::MAX_REFINE_TOKENS => {
                        crate::translate::record_call(
                            op,
                            provider,
                            crate::translate::outcome::INVALID,
                            0.0,
                        );
                        return Err(denied(
                            "invalid_args",
                            format!("max_tokens exceeds {}", crate::translate::MAX_REFINE_TOKENS),
                        ));
                    }
                    Some(n) => n,
                };
                let temperature = match args.temperature {
                    None => crate::translate::DEFAULT_REFINE_TEMPERATURE,
                    Some(t)
                        if t.is_finite()
                            && (0.0..=crate::translate::MAX_REFINE_TEMPERATURE).contains(&t) =>
                    {
                        t
                    }
                    Some(_) => {
                        crate::translate::record_call(
                            op,
                            provider,
                            crate::translate::outcome::INVALID,
                            0.0,
                        );
                        return Err(denied(
                            "invalid_args",
                            format!(
                                "temperature must be a finite number in 0.0..={}",
                                crate::translate::MAX_REFINE_TEMPERATURE
                            ),
                        ));
                    }
                };

                let llm_timeout = self
                    .translate
                    .as_ref()
                    .map(|w| w.llm_timeout)
                    .unwrap_or_else(|| std::time::Duration::from_secs(8));
                let (wiring, budget) = self
                    .prepare_translate_call(op, provider, llm_timeout, started)
                    .await?;

                let prepared = crate::ai::prepare_with_system(
                    &args.prompt,
                    crate::translate::TRANSLATE_SYSTEM_PREAMBLE,
                    false,
                )
                .map_err(|r| Self::translate_map_refusal(op, provider, started, r))?;

                let Some(backend) = wiring.llm.as_ref() else {
                    crate::translate::record_call(
                        op,
                        provider,
                        crate::translate::outcome::UNAVAILABLE,
                        started.elapsed().as_secs_f64(),
                    );
                    return Err(denied(
                        "unavailable",
                        "TranslateGemma endpoint is not configured",
                    ));
                };
                let req = crate::translate::RefineRequest {
                    messages: prepared.messages,
                    max_tokens,
                    temperature,
                };
                let raw =
                    Self::run_guarded_translate(wiring, budget, op, provider, started, || {
                        backend.refine(&req)
                    })
                    .await?;
                let text = ai::sanitize_completion(&raw).map_err(|_| {
                    crate::translate::record_call(
                        op,
                        provider,
                        crate::translate::outcome::BACKEND_ERROR,
                        started.elapsed().as_secs_f64(),
                    );
                    denied("backend", "translate completion guard unavailable")
                })?;
                if text.is_empty() {
                    crate::translate::record_call(
                        op,
                        provider,
                        crate::translate::outcome::CONTENT_FILTERED,
                        started.elapsed().as_secs_f64(),
                    );
                    return Err(denied(
                        "content_filtered",
                        "the model produced no usable translation",
                    ));
                }
                let seconds = started.elapsed().as_secs_f64();
                crate::translate::record_call(op, provider, crate::translate::outcome::OK, seconds);
                tracing::debug!(
                    op,
                    provider,
                    model = %backend.model(),
                    latency_ms = (seconds * 1000.0) as u64,
                    "translate-backend llm.refine served"
                );
                Ok(serde_json::json!({ "text": text }))
            }
            _ => Err(denied(
                "unknown_op",
                format!("translate op {:?} not supported", call.op),
            )),
        }
    }

    /// `surface.publish`: community and app id come from the host-verified scope, never args.
    async fn handle_surface(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        if call.op != "surface.publish" {
            return Err(denied(
                "unknown_op",
                format!("surface op {:?} not supported", call.op),
            ));
        }
        let scope = self.gate_scope();
        crate::surface::publish(
            self.surface.as_ref(),
            scope.app_id(),
            i64::from(scope.community_id()),
            &call.args,
        )
        .await
    }

    /// `media.generate_image` / `media.submit_music` / `media.submit_video` /
    /// `media.job_status` / `media.object_url` (`wit/waddle-bundle/stage.wit`
    /// `interface media`), carried as `capability = db`, `op = "media.*"`.
    ///
    /// Fail-loud order: (1) argument SHAPE (unknown keys refused so a guest can
    /// never name a model, key, provider, tenant or URL); (2) **the gate
    /// authorizes FIRST** (`media.generate`: grant, 6/min, instance policy);
    /// (3) wiring and the default-OFF flag `waddles.harness-media-generation`;
    /// (4) a community-scoped activation (BYOK and tier are per community);
    /// (5) PII/secret rejection of the prompt (same guard as `ai.generate`);
    /// (6) `bundle_host_media::MediaHost` -- tier gate (effective tier =
    /// max(tenant, community) >= Professional, fail closed), BYOK, limits,
    /// provider, tagged storage. Scope is always the host-derived invoke scope.
    async fn handle_media(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct PromptArgs {
            prompt: String,
        }
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct JobArgs {
            job_id: String,
        }
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct HandleArgs {
            handle: String,
        }
        enum Op {
            Image(String),
            Submit(bundle_host_media::MediaKind, String),
            Status(String),
            Url(String),
        }
        let bad = |what: &str| {
            denied(
                "invalid_args",
                format!("{} args malformed ({what})", call.op),
            )
        };
        let op = match call.op.as_str() {
            "media.generate_image" => Op::Image(
                serde_json::from_value::<PromptArgs>(call.args.clone())
                    .map_err(|_| bad("expected prompt: string"))?
                    .prompt,
            ),
            "media.submit_music" => Op::Submit(
                bundle_host_media::MediaKind::Music,
                serde_json::from_value::<PromptArgs>(call.args.clone())
                    .map_err(|_| bad("expected prompt: string"))?
                    .prompt,
            ),
            "media.submit_video" => Op::Submit(
                bundle_host_media::MediaKind::Video,
                serde_json::from_value::<PromptArgs>(call.args.clone())
                    .map_err(|_| bad("expected prompt: string"))?
                    .prompt,
            ),
            "media.job_status" => Op::Status(
                serde_json::from_value::<JobArgs>(call.args.clone())
                    .map_err(|_| bad("expected job_id: string"))?
                    .job_id,
            ),
            "media.object_url" => Op::Url(
                serde_json::from_value::<HandleArgs>(call.args.clone())
                    .map_err(|_| bad("expected handle: string"))?
                    .handle,
            ),
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("media op {other:?} not supported"),
                ))
            }
        };

        match &op {
            // Generation spends the key owner's money: full authorize (6/min).
            Op::Image(_) | Op::Submit(..) => self
                .gate
                .authorize(
                    &self.gate_scope(),
                    PermissionId::MediaGenerate,
                    ResourceRef::AppScoped(AppScopedResource::None),
                )
                .map(|_| ())
                .map_err(denied_from_gate)?,
            // Polling a job / resolving an owned handle costs nothing: grant +
            // instance policy only, so polling never spends the generation
            // budget (host-side scoping still binds them to this bundle).
            Op::Status(_) | Op::Url(_) => self
                .gate
                .check_granted(&self.gate_scope(), PermissionId::MediaGenerate)
                .map_err(denied_from_gate)?,
        }

        let Some(wiring) = &self.media else {
            return Err(denied(
                "not_implemented",
                "media capability is not provisioned in this deployment",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "media capability is disabled (waddles.harness-media-generation is OFF)",
            ));
        }
        if self.tenant_id <= 0 || self.community_id <= 0 {
            return Err(denied(
                "invalid_args",
                "media requires a community-scoped activation (tier and BYOK are per community)",
            ));
        }
        let scope = bundle_host_media::Scope {
            tenant_id: i64::from(self.tenant_id),
            community_id: self.community_id,
            app_id: self.app_id.clone(),
        };
        if let Op::Image(prompt) | Op::Submit(_, prompt) = &op {
            // Same content guard as `ai.generate`: PII / secret-shaped prompts are
            // REJECTED, never redacted. The framed messages are discarded -- the
            // provider receives the guest's words as a plain generation prompt.
            ai::prepare(prompt, false).map_err(|refusal| match refusal {
                PromptRefusal::ContainsPii(category) => denied(
                    Denied::ContainsPii.reason_str(),
                    format!(
                        "prompt contains {category}; tokenize or remove personal data before \
                         calling media.generate"
                    ),
                ),
                PromptRefusal::Empty => denied("invalid_args", "prompt must not be empty"),
                PromptRefusal::TooManyTokens(_) => denied("invalid_args", "prompt too long"),
                PromptRefusal::GuardUnavailable => {
                    denied("backend", "media prompt guard unavailable")
                }
            })?;
        }
        let host = &wiring.host;
        let media_err = |e: bundle_host_media::MediaError| denied(e.code(), e.detail());
        match op {
            Op::Image(prompt) => {
                // The synchronous call may not outlive the invocation: clamp to
                // the time left on its deadline (less a margin to answer) and to
                // the configured ceiling; too little left is refused, not
                // attempted. The permit wait shares the same timeout.
                let remaining = self
                    .media_deadline
                    .map(|d| d.saturating_duration_since(std::time::Instant::now()))
                    .unwrap_or(wiring.max_call_timeout);
                let budget = remaining
                    .saturating_sub(ai::DEADLINE_MARGIN)
                    .min(wiring.max_call_timeout);
                if budget < ai::MIN_CALL_BUDGET {
                    return Err(denied(
                        "unavailable",
                        "too little of the invocation deadline remains for media.generate-image",
                    ));
                }
                let guarded = async {
                    let _permit = wiring.concurrency.acquire().await;
                    host.generate_image(&scope, &prompt).await
                };
                match tokio::time::timeout(budget, guarded).await {
                    Err(_elapsed) => Err(denied("timeout", "")),
                    Ok(r) => r
                        .map(|handle| serde_json::json!({ "handle": handle }))
                        .map_err(media_err),
                }
            }
            Op::Submit(kind, prompt) => {
                let job_id = host
                    .submit(&scope, kind, &prompt)
                    .await
                    .map_err(media_err)?;
                Ok(serde_json::json!({ "job_id": job_id }))
            }
            Op::Status(job_id) => {
                use bundle_host_media::JobState;
                Ok(
                    match host.job_status(&scope, &job_id).await.map_err(media_err)? {
                        JobState::Pending => serde_json::json!({ "state": "pending" }),
                        JobState::Done(handle) => {
                            serde_json::json!({ "state": "done", "handle": handle })
                        }
                        JobState::Failed(e) => serde_json::json!({
                            "state": "failed", "code": e.code(), "message": e.detail()
                        }),
                    },
                )
            }
            Op::Url(handle) => {
                let url = host.object_url(&scope, &handle).await.map_err(media_err)?;
                Ok(serde_json::json!({ "url": url }))
            }
        }
    }

    /// `identity.resolve_actor` / `identity.resolve_mention`
    /// (`wit/waddle-bundle/stage.wit` `interface identity`), carried as
    /// `capability = db`, `op = "identity.*"` (`penguin-bundle-host`'s closed
    /// `CapabilityKind` has no identity member; see the WIT doc).
    ///
    /// Same fail-loud order as [`Self::handle_economy`]: (1) argument parsing --
    /// `resolve_mention` needs a bounded, clean `token` string, `resolve_actor`
    /// takes none (and nothing in `args` can name whose identity to resolve:
    /// the actor is host-derived); (2) the activation must be community-scoped
    /// with a resolved numeric tenant AND community; (3) **the gate authorizes
    /// FIRST** (`identity.resolve`: grant, rate limit, instance policy) so an
    /// ungranted call reports `not_granted`, never `not_implemented`/
    /// `feature_disabled`; (4) wiring/flag state; (5) the resolution itself
    /// ([`identity::resolve_actor`] / [`identity::resolve_mention`]). Scope
    /// (tenant/community) is always `self`'s host-derived scope, never an
    /// argument. The success value is `{"user": "<uuid>"}` and nothing else.
    async fn handle_identity(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        enum Op<'a> {
            Actor,
            Mention(&'a str),
        }
        let op = match call.op.as_str() {
            "identity.resolve_actor" => Op::Actor,
            "identity.resolve_mention" => {
                let token = call
                    .args
                    .get("token")
                    .and_then(|v| v.as_str())
                    .filter(|t| !t.is_empty() && t.len() <= MAX_MENTION_TOKEN_LEN)
                    .ok_or_else(|| {
                        denied(
                            "invalid_args",
                            format!("token must be a string of 1..={MAX_MENTION_TOKEN_LEN} bytes"),
                        )
                    })?;
                Op::Mention(token)
            }
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("identity op {other:?} not supported"),
                ))
            }
        };

        if self.tenant_id == 0 || self.community_id == 0 || self.community.is_none() {
            return Err(denied(
                "invalid_args",
                "identity is community-scoped; this activation has no resolved tenant/community",
            ));
        }

        self.gate
            .authorize(
                &self.gate_scope(),
                PermissionId::IdentityResolve,
                ResourceRef::AppScoped(AppScopedResource::None),
            )
            .map_err(denied_from_gate)?;

        let Some(wiring) = &self.identity else {
            return Err(denied(
                "not_implemented",
                "identity capability is not provisioned in this deployment \
                 (no DB reader account configured for the stage)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "identity capability is disabled (waddles.bundle-identity-capability is OFF)",
            ));
        }
        let Some(invocation) = &self.invocation_identity else {
            return Err(denied(
                "not_implemented",
                "this invocation carries no triggering-event identity to resolve",
            ));
        };

        let scope = IdentityScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
        };
        let user = match op {
            Op::Actor => identity::resolve_actor(wiring, invocation, scope).await,
            Op::Mention(token) => identity::resolve_mention(wiring, invocation, scope, token).await,
        }
        .map_err(identity_error_to_host)?;
        Ok(serde_json::json!({ "user": user.to_string() }))
    }

    /// `authz.caller_can` (`wit/waddle-bundle/stage.wit` `interface authz`),
    /// carried as `capability = db`, `op = "authz.caller_can"`, args
    /// `{"scope": s}`, result `{"allowed": bool}`. No gate grant is needed: it
    /// reveals one boolean about the caller to the caller's own bundle.
    ///
    /// Order: (1) op + scope shape (`invalid_args`); (2) wiring/flag state
    /// (`not_implemented` / `feature_disabled` -> the executor's
    /// `unavailable`, fail-loud); (3) the verdict:
    /// [`identity::resolve_actor_scopes`] + `ActorContext::has_scope`. A
    /// non-community activation, no actor, an unlinked/inactive member or an
    /// unknown role all answer `allowed: false`; only a directory that cannot
    /// answer is an error. Nothing in `args` can name whose role is checked.
    async fn handle_authz(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        if call.op != "authz.caller_can" {
            return Err(denied(
                "unknown_op",
                format!("authz op {:?} not supported", call.op),
            ));
        }
        let scope_arg = call
            .args
            .get("scope")
            .and_then(|v| v.as_str())
            .filter(|s| bundle_tool_call::is_valid_authz_scope(s))
            .ok_or_else(|| {
                denied(
                    "invalid_args",
                    "scope must be 1..=64 bytes matching ^[a-z][a-z0-9_.]*:[a-z][a-z0-9_.]*$",
                )
            })?;
        let Some(wiring) = &self.identity else {
            return Err(denied(
                "not_implemented",
                "authz capability is not provisioned in this deployment \
                 (no membership directory configured for the stage)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "authz capability is disabled (waddles.bundle-identity-capability is OFF)",
            ));
        }
        let allowed = self.authz_verdict(wiring, scope_arg).await?;
        Ok(serde_json::json!({ "allowed": allowed }))
    }

    /// The verdict half of [`Self::handle_authz`]: `Ok(false)` for every
    /// "no such authority" state (non-community activation, no actor,
    /// unlinked/inactive member, unknown role/scope); `Err` only when the
    /// directory cannot answer.
    async fn authz_verdict(
        &self,
        wiring: &IdentityWiring,
        scope_arg: &str,
    ) -> Result<bool, HostResultError> {
        if self.tenant_id == 0 || self.community_id == 0 || self.community.is_none() {
            return Ok(false);
        }
        let Some(invocation) = &self.invocation_identity else {
            return Ok(false);
        };
        let scope = IdentityScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
        };
        match identity::resolve_actor_scopes(wiring, invocation, scope).await {
            Ok(actor) => Ok(actor.has_scope(scope_arg)),
            Err(IdentityError::NotLinked | IdentityError::NotAMember) => Ok(false),
            Err(e) => Err(identity_error_to_host(e)),
        }
    }

    /// `ai.generate` (`wit/waddle-bundle/stage.wit` `interface ai`), carried as
    /// `capability = db`, `op = "ai.generate"` (`penguin-bundle-host`'s closed
    /// `CapabilityKind` has no ai member; see the WIT doc).
    ///
    /// Fail-loud order: (1) argument SHAPE only (`prompt` string, optional
    /// `max_tokens`/`temperature`, `json` bool; unknown keys refused so a guest can
    /// never name a model, system prompt or endpoint); (2) **the gate authorizes
    /// FIRST** (`ai.generate`: grant, 10 calls / 60 s, instance policy) so an
    /// ungranted or rate-limited call reports that, never a content verdict and
    /// never reaches a model; (3) wiring and flag state; (4) the bounds and
    /// content guards ([`ai::prepare`]: token bound, PII rejection, untrusted
    /// framing); (5) the model call, wrapped in a timeout clamped to the
    /// invocation's remaining deadline; (6) the completion is sanitized and
    /// length-capped. The success value is `{"text": "<completion>"}`. Neither the
    /// prompt nor the completion is ever logged or used as a metric label.
    ///
    /// Gating: the default-OFF flag, the `ai.generate` 'dangerous' consent-ack,
    /// and a platform-side license-tier check (>= Professional; unknown tier
    /// fails closed) applied here for every bundle. BYOK/Enterprise (#858) and
    /// per-community effective-tier resolution are not yet implemented.
    async fn handle_ai(&self, call: &HostCallBody) -> Result<serde_json::Value, HostResultError> {
        /// The only four fields a bundle may influence.
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Args {
            prompt: String,
            #[serde(default)]
            max_tokens: Option<u64>,
            #[serde(default)]
            temperature: Option<f64>,
            #[serde(default)]
            json: bool,
        }

        if call.op != "ai.generate" {
            return Err(denied(
                "unknown_op",
                format!("ai op {:?} not supported", call.op),
            ));
        }
        let args: Args = serde_json::from_value(call.args.clone()).map_err(|_| {
            ai::record_call("unknown", ai::outcome::INVALID, 0.0);
            denied(
                "invalid_args",
                "ai.generate args malformed (expected prompt: string, max_tokens: u32|null, \
                 temperature: number|null, json: bool)",
            )
        })?;

        let (resolved_tier, tier_is_known) = self.resolve_gate_tier().await;
        let gate_scope = self.gate_scope_for_tier(resolved_tier);
        if !tier_is_known {
            // Check grant/instance policy first so ungranted calls always return
            // `not_granted` cleanly, then fail closed on unknown tier (#858).
            self.gate
                .check_granted(&gate_scope, PermissionId::AiGenerate)
                .map_err(denied_from_gate)?;
            ai::record_call("unknown", ai::outcome::TIER_UNKNOWN, 0.0);
            tracing::warn!(
                tenant_id = self.tenant_id,
                community_id = self.community_id,
                app_id = %self.app_id,
                "ai.generate refused: license tier unknown (fail closed)"
            );
            return Err(denied(
                "tier_unknown",
                "AI features are unavailable: license tier could not be determined",
            ));
        }

        self.gate
            .authorize(
                &gate_scope,
                PermissionId::AiGenerate,
                ResourceRef::AppScoped(AppScopedResource::None),
            )
            .map_err(denied_from_gate)?;

        let Some(wiring) = &self.ai else {
            return Err(denied(
                "not_implemented",
                "ai capability is not provisioned in this deployment",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "ai capability is disabled (waddles.bundle-ai-capability is OFF)",
            ));
        }
        let model = wiring.backend.model_for(args.json).to_string();
        let started = std::time::Instant::now();
        // Defense-in-depth platform-side Enterprise tier check (#858).
        match wiring.tier.tier().await {
            Some(t) if t >= ai::AI_TIER_REQUIRED => {}
            Some(t) => {
                ai::record_call(&model, ai::outcome::TIER_REFUSED, 0.0);
                tracing::warn!(
                    tenant_id = self.tenant_id,
                    community_id = self.community_id,
                    app_id = %self.app_id,
                    tier = ?t,
                    "ai.generate refused: license tier below Enterprise"
                );
                return Err(denied(
                    "tier_required",
                    "AI features require an Enterprise license",
                ));
            }
            None => {
                ai::record_call(&model, ai::outcome::TIER_UNKNOWN, 0.0);
                tracing::warn!(
                    tenant_id = self.tenant_id,
                    community_id = self.community_id,
                    app_id = %self.app_id,
                    "ai.generate refused: license tier unknown (fail closed)"
                );
                return Err(denied(
                    "tier_unknown",
                    "AI features are unavailable: license tier could not be determined",
                ));
            }
        }
        let refuse = |outcome: &'static str, err: HostResultError| {
            ai::record_call(&model, outcome, started.elapsed().as_secs_f64());
            err
        };

        let max_tokens = match args.max_tokens {
            None => ai::DEFAULT_COMPLETION_TOKENS,
            Some(0) => {
                return Err(refuse(
                    ai::outcome::INVALID,
                    denied("invalid_args", "max_tokens must be >= 1"),
                ))
            }
            Some(n) if n > u64::from(ai::MAX_COMPLETION_TOKENS) => {
                return Err(refuse(
                    ai::outcome::TOO_MANY_TOKENS,
                    denied("too_many_tokens", ai::MAX_COMPLETION_TOKENS.to_string()),
                ))
            }
            // In range by the arm above, so the conversion cannot fail.
            Some(n) => u32::try_from(n).unwrap_or(ai::MAX_COMPLETION_TOKENS),
        };
        let temperature = match args.temperature {
            None => ai::DEFAULT_TEMPERATURE,
            Some(t) if t.is_finite() && (0.0..=ai::MAX_TEMPERATURE).contains(&t) => t,
            Some(_) => {
                return Err(refuse(
                    ai::outcome::INVALID,
                    denied(
                        "invalid_args",
                        format!(
                            "temperature must be a number in 0.0..={}",
                            ai::MAX_TEMPERATURE
                        ),
                    ),
                ))
            }
        };

        let prepared = ai::prepare(&args.prompt, args.json).map_err(|refusal| match refusal {
            PromptRefusal::Empty => refuse(
                ai::outcome::INVALID,
                denied("invalid_args", "prompt must not be empty"),
            ),
            PromptRefusal::TooManyTokens(bound) => refuse(
                ai::outcome::TOO_MANY_TOKENS,
                denied("too_many_tokens", bound.to_string()),
            ),
            // The reserved `ai.generate` PII hook (`Denied::ContainsPii`): the
            // stable `contains_pii` code, plus the closed category name -- never
            // any of the matched text.
            PromptRefusal::ContainsPii(category) => refuse(
                ai::outcome::PII_REJECTED,
                denied(
                    Denied::ContainsPii.reason_str(),
                    format!(
                        "prompt contains {category}; tokenize or remove personal data before \
                         calling ai.generate"
                    ),
                ),
            ),
            PromptRefusal::GuardUnavailable => refuse(
                ai::outcome::BACKEND_ERROR,
                denied("backend", "ai prompt guard unavailable"),
            ),
        })?;

        // The model call may not outlive the invocation: clamp to the time left
        // on its deadline (less a margin to sanitize and answer) and to the
        // configured ceiling. Too little left is refused, not attempted.
        let remaining = self
            .ai_deadline
            .map(|d| d.saturating_duration_since(std::time::Instant::now()))
            .unwrap_or(wiring.max_call_timeout);
        let budget = remaining
            .saturating_sub(ai::DEADLINE_MARGIN)
            .min(wiring.max_call_timeout);
        if budget < ai::MIN_CALL_BUDGET {
            return Err(refuse(
                ai::outcome::DEADLINE,
                denied(
                    "unavailable",
                    "too little of the invocation deadline remains for ai.generate",
                ),
            ));
        }

        let request = GenerateRequest {
            messages: prepared.messages,
            json: args.json,
            max_tokens,
            temperature,
        };
        // Acquire the per-tenant fairness sub-semaphore BEFORE the global model
        // concurrency semaphore so one busy tenant cannot saturate all slots and
        // starve other tenants (#858). Wait and model call share the deadline.
        let fair_tenant_id = i64::from(self.verified_scope.map_or(self.tenant_id, |(t, _)| t));
        let tenant_sem = wiring.tenant_semaphore(fair_tenant_id);
        let guarded = async {
            let _tenant_permit = tenant_sem.acquire().await;
            let _permit = wiring.concurrency.acquire().await;
            wiring.backend.generate(&request).await
        };
        let completion = match tokio::time::timeout(budget, guarded).await {
            Err(_elapsed) => {
                tracing::warn!(
                    model = %model,
                    budget_ms = budget.as_millis() as u64,
                    "ai.generate model call exceeded its deadline-clamped timeout"
                );
                return Err(refuse(
                    ai::outcome::TIMEOUT,
                    denied("unavailable", "ai model call timed out"),
                ));
            }
            Ok(Err(BackendError::ToolCall)) => {
                tracing::error!(
                    model = %model,
                    "ai.generate: the model emitted a tool call on a surface that offers \
                     none; refused"
                );
                return Err(refuse(
                    ai::outcome::CONTENT_FILTERED,
                    denied("content_filtered", "the model produced no usable text"),
                ));
            }
            Ok(Err(BackendError::Unavailable(message))) => {
                tracing::warn!(model = %model, error = %message, "ai.generate backend unavailable");
                return Err(refuse(
                    ai::outcome::UNAVAILABLE,
                    denied("unavailable", message),
                ));
            }
            Ok(Err(BackendError::Backend(message))) => {
                tracing::error!(model = %model, error = %message, "ai.generate backend error");
                return Err(refuse(
                    ai::outcome::BACKEND_ERROR,
                    denied("backend", message),
                ));
            }
            Ok(Ok(completion)) => completion,
        };

        let text = ai::sanitize_completion(&completion.text).map_err(|_| {
            refuse(
                ai::outcome::BACKEND_ERROR,
                denied("backend", "ai completion guard unavailable"),
            )
        })?;
        if text.is_empty() {
            return Err(refuse(
                ai::outcome::CONTENT_FILTERED,
                denied("content_filtered", "the model produced no usable text"),
            ));
        }
        let seconds = started.elapsed().as_secs_f64();
        ai::record_call(&model, ai::outcome::OK, seconds);
        let prompt_tokens = completion
            .prompt_tokens
            .unwrap_or(u64::from(prepared.prompt_tokens_estimate));
        // Metrics only: when the model reports no count, the conservative
        // estimate stands in (never a billing or authority input).
        let completion_tokens = match completion.completion_tokens {
            Some(reported) => reported,
            None => u64::from(ai::estimate_tokens(&text)),
        };
        ai::record_tokens(&model, prompt_tokens, completion_tokens);
        tracing::debug!(
            model = %model,
            latency_ms = (seconds * 1000.0) as u64,
            prompt_tokens,
            completion_tokens,
            json = args.json,
            "ai.generate served"
        );
        Ok(serde_json::json!({ "text": text }))
    }

    /// `economy.balance` / `economy.wager` / `economy.transfer` /
    /// `economy.max_bet` / `economy.leaderboard` (`wit/waddle-bundle/stage.wit`
    /// `interface economy`), carried as `capability = db`, `op = "economy.*"`
    /// (`penguin-bundle-host`'s closed `CapabilityKind` has no economy member
    /// yet; see the WIT doc).
    ///
    /// Same fail-loud order as [`Self::handle_reputation`]: (1) argument
    /// parsing -- users must be UUIDs, amounts positive in-range integers (a
    /// transfer to oneself is malformed); (2) the community must be a real one;
    /// (3) **the gate authorizes FIRST** with an `EconomyScoped` resource, so
    /// grant, declared `max_bet`/`max_amount`, the economy's own amount quotas
    /// (a wager's stake AND its payout -- the mint), instance policy and the
    /// membership pre-filter (every named user) all run before anything else
    /// can leak state; (4) wiring/flag state; (5) **actor binding** (money
    /// movers only): the account whose funds move -- a wager's `user`, a
    /// transfer's `from` -- MUST be the invocation's authenticated actor
    /// ([`Self::bind_actor`]: derived host-side from the event, never from an
    /// argument), else `actor_mismatch`; a bundle can spend only the funds of
    /// whoever triggered it; (6) an **idempotency key** derived from the event
    /// id and the mutation's ordinal, so a retried or replayed call credits
    /// once -- the ordinal ([`InvocationIdentity::reserve_mutation`]) is claimed
    /// right after argument parsing, before the gate, so it is the call's
    /// position and no refusal can shift the calls after it; (7) the store, which
    /// re-verifies membership and enforces the per-call cap -- computed HERE
    /// from the grant's declared bound clamped to the catalog ceiling, never
    /// from guest input -- and the durable per-user/per-scope rolling-24h caps
    /// ([`economy_caps`]) inside its own atomic write. Scope (tenant/community/
    /// app) is always `self`'s host-derived scope, never an argument.
    async fn handle_economy(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        // Each op carries exactly the users it names, so an op can never run
        // against a missing/defaulted user: the parse below either yields every
        // user an op needs or refuses the call.
        #[derive(Clone)]
        enum Op {
            Balance(uuid::Uuid),
            MaxBet(uuid::Uuid),
            Wager {
                user: uuid::Uuid,
                stake: i64,
                payout: i64,
            },
            Transfer {
                from: uuid::Uuid,
                to: uuid::Uuid,
                amount: i64,
            },
            Leaderboard(u32),
            // P4 Task 1 compound ops.
            Credit {
                user: uuid::Uuid,
                amount: i64,
            },
            BatchCredit(Vec<(uuid::Uuid, i64)>),
            Debit {
                user: uuid::Uuid,
                amount: i64,
            },
            ConditionalDebit {
                user: uuid::Uuid,
                amount: i64,
                min_balance: i64,
            },
            AdminAdjust {
                user: uuid::Uuid,
                adjust: AdminAdjust,
            },
            PayPot(Vec<(uuid::Uuid, i64)>),
            Exchange {
                user: uuid::Uuid,
                from_amount: i64,
                rate_num: i64,
                rate_den: i64,
            },
            // ELEVATED primitive: moves a NON-actor member's funds. Only an
            // app bundle holding the approved `economy.transfer_from` grant,
            // calling through the economy service, may use it.
            TransferFrom {
                from: uuid::Uuid,
                to: uuid::Uuid,
                amount: i64,
                reason: String,
            },
        }

        /// A mutation's claimed idempotency slot: the mutation kind, the
        /// account whose funds it would move (`None` for the mints, the admin
        /// adjust and the pot payout, which move no member's own funds), and the
        /// `(event_id, ordinal)` position it holds among the invocation's
        /// mutations (`None` when the invocation has no replay-stable event id).
        struct MutationClaim {
            kind: &'static str,
            payer: Option<uuid::Uuid>,
            slot: Option<(String, u32)>,
        }

        let args = &call.args;
        let op = match call.op.as_str() {
            "economy.balance" => Op::Balance(economy_user_arg(args, "user")?),
            "economy.max_bet" => Op::MaxBet(economy_user_arg(args, "user")?),
            "economy.wager" => {
                let user = economy_user_arg(args, "user")?;
                let stake = economy_amount_arg(args, "stake", 1)?;
                let payout = economy_amount_arg(args, "payout", 0)?;
                Op::Wager {
                    user,
                    stake,
                    payout,
                }
            }
            "economy.transfer" => {
                let from = economy_user_arg(args, "from")?;
                let to = economy_user_arg(args, "to")?;
                if from == to {
                    return Err(denied("invalid_args", "cannot transfer to oneself"));
                }
                let amount = economy_amount_arg(args, "amount", 1)?;
                Op::Transfer { from, to, amount }
            }
            "economy.transfer_from" => {
                let from = economy_user_arg(args, "from")?;
                let to = economy_user_arg(args, "to")?;
                if from == to {
                    return Err(denied("invalid_args", "cannot transfer to oneself"));
                }
                let reason = args
                    .get("reason")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| denied("invalid_args", "reason must be a code string"))?;
                bundle_host_economy::validate_reason(reason).map_err(economy_error_to_host)?;
                Op::TransferFrom {
                    from,
                    to,
                    amount: economy_amount_arg(args, "amount", 1)?,
                    reason: reason.to_string(),
                }
            }
            "economy.credit" => Op::Credit {
                user: economy_user_arg(args, "user")?,
                amount: economy_amount_arg(args, "amount", 1)?,
            },
            "economy.batch_credit" => Op::BatchCredit(economy_entries_arg(args, "entries")?),
            "economy.debit" => Op::Debit {
                user: economy_user_arg(args, "user")?,
                amount: economy_amount_arg(args, "amount", 1)?,
            },
            "economy.conditional_debit" => Op::ConditionalDebit {
                user: economy_user_arg(args, "user")?,
                amount: economy_amount_arg(args, "amount", 1)?,
                min_balance: economy_amount_arg(args, "min_balance", 0)?,
            },
            "economy.admin_adjust" => {
                let user = economy_user_arg(args, "user")?;
                let adjust = match args.get("mode").and_then(|v| v.as_str()) {
                    Some("delta") => {
                        let d = args
                            .get("value")
                            .and_then(|v| v.as_i64())
                            .filter(|d| *d != 0)
                            .ok_or_else(|| {
                                denied("invalid_args", "value must be a non-zero integer")
                            })?;
                        AdminAdjust::Delta(d)
                    }
                    Some("set") => AdminAdjust::Set(economy_amount_arg(args, "value", 0)?),
                    _ => return Err(denied("invalid_args", "mode must be \"delta\" or \"set\"")),
                };
                Op::AdminAdjust { user, adjust }
            }
            "economy.pay_pot" => Op::PayPot(economy_entries_arg(args, "winners")?),
            "economy.exchange" => {
                let part = |key: &str| economy_amount_arg(args, key, 1);
                Op::Exchange {
                    user: economy_user_arg(args, "user")?,
                    from_amount: part("from_amount")?,
                    rate_num: part("rate_num")?,
                    rate_den: part("rate_den")?,
                }
            }
            "economy.leaderboard" => {
                let limit = args
                    .get("limit")
                    .and_then(|v| v.as_u64())
                    .and_then(|v| u32::try_from(v).ok())
                    .filter(|v| (1..=bundle_host_economy::MAX_LEADERBOARD_LIMIT).contains(v))
                    .ok_or_else(|| {
                        denied(
                            "invalid_args",
                            format!(
                                "limit must be 1..={}",
                                bundle_host_economy::MAX_LEADERBOARD_LIMIT
                            ),
                        )
                    })?;
                Op::Leaderboard(limit)
            }
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("economy op {other:?} not supported"),
                ))
            }
        };

        if self.community_id == 0 || self.community.is_none() {
            return Err(denied(
                "invalid_args",
                "economy is community-scoped; this activation has no community",
            ));
        }

        // A well-formed money mover claims its ordinal NOW, before the gate (or
        // anything else) can refuse it: the ordinal is the call's POSITION among
        // the invocation's wager/transfer attempts, so a gate denial that is not
        // reproduced on a redelivery (an in-memory quota that reset with the
        // process, a grant or membership that changed) cannot shift the ordinals
        // of the calls after it -- which would hand a later call another call's
        // key and let it apply twice. `None` when the invocation has no event id;
        // that is refused (after the gate) below. The claim also carries the
        // account whose funds the call would move (a wager's player, a
        // transfer's sender) -- the one [`Self::bind_actor`] must tie to the
        // invocation's actor.
        // ELEVATED classification (economy service reached by an APP bundle through
        // `tool.invoke`): every dangerous primitive additionally needs the CALLING
        // app's own explicit, admin-approved grant (see `ElevatedPlan`). A debit
        // of the invocation's own actor stays on the lighter, actor-bound path; a
        // debit of anyone else is `transfer_from`-class.
        let scope = EconomyScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
            app_id: self.app_id.clone(),
        };
        let non_actor_debit = match (&op, &self.tool_caller) {
            (Op::Debit { user, .. } | Op::ConditionalDebit { user, .. }, Some(_)) => {
                !self.actor_is(*user).await?
            }
            _ => false,
        };
        let via_app = self.tool_caller.is_some();
        let elevated: Option<ElevatedPlan> = match &op {
            Op::TransferFrom {
                from,
                to,
                amount,
                reason,
            } => {
                if !via_app {
                    // No calling app means no grant to check: loud refusal.
                    return Err(denied(
                        "elevated_not_granted",
                        "transfer_from is available only to app bundles calling through the economy service",
                    ));
                }
                Some(ElevatedPlan {
                    permission: ElevatedPermission::TransferFrom,
                    op: "transfer_from",
                    target: *from,
                    gate_user: Some(*from),
                    counterparty: Some(*to),
                    amount: *amount,
                    reason: reason.clone(),
                })
            }
            Op::Debit { user, amount } if via_app && non_actor_debit => Some(ElevatedPlan::single(
                ElevatedPermission::TransferFrom,
                "debit",
                *user,
                *amount,
            )),
            Op::ConditionalDebit { user, amount, .. } if via_app && non_actor_debit => {
                Some(ElevatedPlan::single(
                    ElevatedPermission::TransferFrom,
                    "cond_debit",
                    *user,
                    *amount,
                ))
            }
            Op::Credit { user, amount } if via_app => Some(ElevatedPlan::single(
                ElevatedPermission::AppMint,
                "credit",
                *user,
                *amount,
            )),
            Op::Exchange {
                user,
                from_amount,
                rate_num,
                rate_den,
            } if via_app => {
                // The credited amount (floor(from * num / den)), the quantity the
                // caps meter; widened so the product cannot overflow.
                let credited = (i128::from(*from_amount) * i128::from(*rate_num)
                    / i128::from(*rate_den).max(1))
                .clamp(0, i128::from(i64::MAX)) as i64;
                Some(ElevatedPlan::single(
                    ElevatedPermission::AppMint,
                    "exchange",
                    *user,
                    credited,
                ))
            }
            Op::AdminAdjust { user, adjust } if via_app => {
                let magnitude = match adjust {
                    AdminAdjust::Delta(d) => i64::try_from(d.unsigned_abs()).unwrap_or(i64::MAX),
                    AdminAdjust::Set(v) => *v,
                };
                Some(ElevatedPlan::single(
                    ElevatedPermission::AppMint,
                    "admin_adjust",
                    *user,
                    magnitude,
                ))
            }
            // Multi-target ops are metered against the community pot account as
            // the per-target bucket (the per-app daily cap still bounds them).
            Op::BatchCredit(entries) if via_app => Some(ElevatedPlan::multi(
                "batch_credit",
                pot_account(&scope),
                entries.iter().fold(0i64, |t, (_, a)| t.saturating_add(*a)),
            )),
            Op::PayPot(winners) if via_app => Some(ElevatedPlan::multi(
                "pay_pot",
                pot_account(&scope),
                winners.iter().fold(0i64, |t, (_, a)| t.saturating_add(*a)),
            )),
            _ => None,
        };

        let claim: Option<MutationClaim> = match &op {
            Op::Wager { user, .. } => Some(("wager", Some(*user))),
            Op::Transfer { from, .. } => Some(("transfer", Some(*from))),
            // Spends and the exchange move the ACTOR's own funds: bound -- except
            // an elevated debit of a non-actor, authorized by the app's grant.
            Op::Debit { user, .. } => Some(("debit", (!non_actor_debit).then_some(*user))),
            Op::ConditionalDebit { user, .. } => {
                Some(("conditional_debit", (!non_actor_debit).then_some(*user)))
            }
            // Moves a non-actor's funds under the calling app's elevated grant.
            Op::TransferFrom { .. } => Some(("transfer_from", None)),
            Op::Exchange { user, .. } => Some(("exchange", Some(*user))),
            // Mints, the admin adjust and the pot payout pay INTO accounts and
            // never pull a member's funds: keyed, gated by their own grant, not
            // actor-bound.
            Op::Credit { .. } => Some(("credit", None)),
            Op::BatchCredit(_) => Some(("batch_credit", None)),
            Op::AdminAdjust { .. } => Some(("admin_adjust", None)),
            Op::PayPot(_) => Some(("pay_pot", None)),
            Op::Balance(_) | Op::MaxBet(_) | Op::Leaderboard(_) => None,
        }
        .map(|(kind, payer)| {
            let slot = self
                .invocation_identity
                .as_deref()
                .and_then(|inv| inv.reserve_mutation(kind))
                .map(|(event_id, ordinal)| (event_id.to_string(), ordinal));
            MutationClaim { kind, payer, slot }
        });

        // `max_bet` describes the WAGER capability's own limit, so it is
        // authorized under `economy.wager` (carrying no amount: it is rate
        // limited, not metered); balance/leaderboard are `economy.read`.
        let (permission, amount, payout, target_user, counterparty) = match &op {
            Op::Balance(user) => (PermissionId::EconomyRead, None, None, Some(*user), None),
            Op::Leaderboard(_) => (PermissionId::EconomyRead, None, None, None, None),
            Op::MaxBet(user) => (PermissionId::EconomyWager, None, None, Some(*user), None),
            Op::Wager {
                user,
                stake,
                payout,
            } => (
                PermissionId::EconomyWager,
                Some(*stake),
                Some(*payout),
                Some(*user),
                None,
            ),
            Op::Transfer { from, to, amount } => (
                PermissionId::EconomyTransfer,
                Some(*amount),
                None,
                Some(*from),
                Some(*to),
            ),
            Op::Credit { user, amount } => (
                PermissionId::EconomyCredit,
                Some(*amount),
                None,
                Some(*user),
                None,
            ),
            // Multi-user / derived-amount ops carry no gate amount (rate limited
            // at the gate); the store's durable per-call, 24h and supply caps are
            // authoritative for them.
            Op::BatchCredit(_) => (PermissionId::EconomyCredit, None, None, None, None),
            Op::Exchange { user, .. } => {
                (PermissionId::EconomyCredit, None, None, Some(*user), None)
            }
            Op::Debit { user, amount } | Op::ConditionalDebit { user, amount, .. } => (
                PermissionId::EconomyDebit,
                Some(*amount),
                None,
                Some(*user),
                None,
            ),
            Op::AdminAdjust { user, .. } => (
                PermissionId::EconomyAdminAdjust,
                None,
                None,
                Some(*user),
                None,
            ),
            Op::PayPot(_) => (PermissionId::EconomyPotPay, None, None, None, None),
            // The SERVICE's own grant to expose the primitive (amount-less: the
            // durable store meters it under the calling app's caps below).
            Op::TransferFrom { from, to, .. } => (
                PermissionId::EconomyTransferFrom,
                None,
                None,
                Some(*from),
                Some(*to),
            ),
        };
        // The stage's admin guarantee for the store: true ONLY when the gate
        // just authorized the bundle's `economy.admin_adjust` grant for this
        // very call (the `authorize` below returns early otherwise). Never a
        // guest value.
        let admin_gate_passed = matches!(permission, PermissionId::EconomyAdminAdjust);
        let family = permission.family();
        let authorized = self
            .gate
            .authorize(
                &self.gate_scope(),
                permission,
                ResourceRef::EconomyScoped(EconomyTarget {
                    target_user,
                    counterparty,
                    amount,
                    payout,
                }),
            )
            .map_err(denied_from_gate)?;

        // The CALLING app's own elevated grant (fast in-memory pre-filter; the
        // store re-reads the live grant row inside the write transaction). An
        // absent grant is an explicit denial, never a silent fallback to the
        // service's own (broader) grants.
        if let (Some(plan), Some(caller)) = (&elevated, &self.tool_caller) {
            self.authorize_caller_elevated(plan, caller)?;
        }

        let Some(wiring) = &self.economy else {
            return Err(denied(
                "not_implemented",
                "economy capability is not provisioned in this deployment \
                 (BUNDLE_ECONOMY_PASSWORD unset or connection failed)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "economy capability is disabled (waddles.bundle-economy-capability is OFF)",
            ));
        }

        // Actor binding + idempotency key for the money movers. Neither is
        // optional: with no resolvable actor, or no event to anchor a key to,
        // the mutation is refused loudly rather than run unbound/unkeyed.
        let mut reservation: Option<(&InvocationIdentity, &'static str, u32)> = None;
        let mut idempotency: Option<IdempotencyKey> = None;
        if let Some(MutationClaim {
            kind,
            payer,
            slot: claimed,
        }) = claim
        {
            if let Some(payer) = payer {
                self.bind_actor(kind, payer).await?;
            }
            let (Some(invocation), Some((event_id, ordinal))) =
                (self.invocation_identity.as_deref(), claimed)
            else {
                return Err(denied(
                    "not_implemented",
                    "this invocation carries no replay-stable event id; economy mutations cannot be made idempotent",
                ));
            };
            idempotency = Some(
                IdempotencyKey::for_event(&event_id, kind, ordinal)
                    .map_err(economy_error_to_host)?,
            );
            reservation = Some((invocation, kind, ordinal));
        }

        // Elevated primitives other than `transfer_from` (which audits inside its
        // own transaction) are first ADMITTED: the store re-reads the calling
        // app's live grant, enforces the admin-set caps and writes a reserved
        // audit row; it is settled after the primitive ran.
        let is_transfer_from = matches!(op, Op::TransferFrom { .. });
        let mut reserved: Option<i64> = None;
        let result = 'run: {
            if let (Some(plan), Some(caller), false) =
                (&elevated, &self.tool_caller, is_transfer_from)
            {
                let Some(key) = idempotency.as_ref() else {
                    break 'run Err(EconomyError::Backend(
                        "elevated mutation has no idempotency key".to_string(),
                    ));
                };
                let req = ElevatedRequest {
                    caller_app: &caller.app_id,
                    permission: plan.permission,
                    op: plan.op,
                    target: plan.target,
                    counterparty: plan.counterparty,
                    amount: plan.amount,
                    reason: &plan.reason,
                    key,
                };
                match wiring.store.elevated_reserve(&scope, &req).await {
                    Ok(id) => reserved = Some(id),
                    Err(e) => break 'run Err(e),
                }
            }
            match op {
                Op::TransferFrom {
                    from,
                    to,
                    amount,
                    reason,
                } => {
                    let (Some(caller), Some(key)) = (&self.tool_caller, idempotency.as_ref())
                    else {
                        break 'run Err(EconomyError::ElevatedNotGranted);
                    };
                    let req = ElevatedRequest {
                        caller_app: &caller.app_id,
                        permission: ElevatedPermission::TransferFrom,
                        op: "transfer_from",
                        target: from,
                        counterparty: Some(to),
                        amount,
                        reason: &reason,
                        key,
                    };
                    wiring.store.transfer_from(&scope, &req).await.map(|o| {
                        serde_json::json!({
                            "from_balance": o.from_balance,
                            "to_balance": o.to_balance,
                        })
                    })
                }
                Op::Balance(user) => wiring
                    .store
                    .balance(&scope, user)
                    .await
                    .map(|balance| serde_json::json!({ "balance": balance })),
                Op::MaxBet(user) => {
                    // The cap is the grant's declared `max_bet` clamped to the
                    // catalog ceiling: the exact number the gate enforces on a
                    // wager's stake.
                    let cap = family
                        .economy_amount_bound(&authorized.params)
                        .ok_or_else(|| denied("backend", "economy cap unavailable"))?;
                    wiring
                        .store
                        .max_bet(&scope, user, cap)
                        .await
                        .map(|max_bet| serde_json::json!({ "max_bet": max_bet }))
                }
                Op::Wager {
                    user,
                    stake,
                    payout,
                } => {
                    let cap = family
                        .economy_amount_bound(&authorized.params)
                        .ok_or_else(|| denied("backend", "economy cap unavailable"))?;
                    let key = idempotency.as_ref().ok_or_else(|| {
                        denied("backend", "economy mutation has no idempotency key")
                    })?;
                    wiring
                        .store
                        .wager(
                            &scope,
                            user,
                            stake,
                            payout,
                            cap,
                            economy_max_supply(),
                            economy_caps(family),
                            key,
                        )
                        .await
                        .map(|balance| serde_json::json!({ "balance": balance }))
                }
                Op::Transfer { from, to, amount } => {
                    let cap = family
                        .economy_amount_bound(&authorized.params)
                        .ok_or_else(|| denied("backend", "economy cap unavailable"))?;
                    let key = idempotency.as_ref().ok_or_else(|| {
                        denied("backend", "economy mutation has no idempotency key")
                    })?;
                    wiring
                        .store
                        .transfer(&scope, from, to, amount, cap, economy_caps(family), key)
                        .await
                        .map(|()| serde_json::json!({}))
                }
                Op::Credit { user, amount } => {
                    let (cap, key) = economy_cap_and_key(family, &authorized.params, &idempotency)?;
                    wiring
                        .store
                        .credit(
                            &scope,
                            user,
                            amount,
                            cap,
                            economy_max_supply(),
                            economy_caps(family),
                            key,
                        )
                        .await
                        .map(|balance| serde_json::json!({ "balance": balance }))
                }
                Op::BatchCredit(entries) => {
                    let (cap, key) = economy_cap_and_key(family, &authorized.params, &idempotency)?;
                    wiring
                        .store
                        .batch_credit(
                            &scope,
                            &entries,
                            cap,
                            economy_max_supply(),
                            economy_caps(family),
                            key,
                        )
                        .await
                        .map(|()| serde_json::json!({}))
                }
                Op::Debit { user, amount } => {
                    let (cap, key) = economy_cap_and_key(family, &authorized.params, &idempotency)?;
                    wiring
                        .store
                        .debit(&scope, user, amount, cap, economy_caps(family), key)
                        .await
                        .map(|balance| serde_json::json!({ "balance": balance }))
                }
                Op::ConditionalDebit {
                    user,
                    amount,
                    min_balance,
                } => {
                    let (cap, key) = economy_cap_and_key(family, &authorized.params, &idempotency)?;
                    wiring
                        .store
                        .conditional_debit(
                            &scope,
                            user,
                            amount,
                            min_balance,
                            cap,
                            economy_caps(family),
                            key,
                        )
                        .await
                        .map(|balance| serde_json::json!({ "balance": balance }))
                }
                Op::AdminAdjust { user, adjust } => {
                    let key = idempotency.as_ref().ok_or_else(|| {
                        denied("backend", "economy mutation has no idempotency key")
                    })?;
                    wiring
                        .store
                        .admin_adjust(
                            &scope,
                            user,
                            adjust,
                            economy_max_supply(),
                            admin_gate_passed,
                            key,
                        )
                        .await
                        .map(|balance| serde_json::json!({ "balance": balance }))
                }
                Op::PayPot(winners) => {
                    let key = idempotency.as_ref().ok_or_else(|| {
                        denied("backend", "economy mutation has no idempotency key")
                    })?;
                    // The pot is host-derived (the bundle never names it).
                    wiring
                        .store
                        .pay_pot(&scope, pot_account(&scope), &winners, key)
                        .await
                        .map(|()| serde_json::json!({}))
                }
                Op::Exchange {
                    user,
                    from_amount,
                    rate_num,
                    rate_den,
                } => {
                    let (cap, key) = economy_cap_and_key(family, &authorized.params, &idempotency)?;
                    wiring
                        .store
                        .exchange(
                            &scope,
                            user,
                            from_amount,
                            rate_num,
                            rate_den,
                            cap,
                            economy_max_supply(),
                            economy_caps(family),
                            key,
                        )
                        .await
                        .map(|balance| serde_json::json!({ "balance": balance }))
                }
                Op::Leaderboard(limit) => {
                    wiring.store.leaderboard(&scope, limit).await.map(|rows| {
                        serde_json::json!({
                            "entries": rows
                                .into_iter()
                                .map(|r| serde_json::json!({
                                    "user": r.user.to_string(),
                                    "balance": r.balance,
                                }))
                                .collect::<Vec<_>>(),
                        })
                    })
                }
            }
        };
        // Settle an elevated reservation: applied/failed are definitive; an
        // INDETERMINATE backend failure leaves it reserved (still counted
        // against the caps -- the conservative side).
        if let Some(audit_id) = reserved {
            let applied = match &result {
                Ok(_) => Some(true),
                Err(EconomyError::Backend(_)) => None,
                Err(_) => Some(false),
            };
            if let Some(applied) = applied {
                if let Err(e) = wiring
                    .store
                    .elevated_settle(&scope, audit_id, applied)
                    .await
                {
                    tracing::warn!(audit_id, error = %e, "elevated audit settle failed; the reservation stays counted");
                }
            }
        }
        // A backend failure is INDETERMINATE (it may have committed before the
        // connection died): give the ordinal back so the guest's retry of the
        // same call presents the SAME key and is applied at most once. Every
        // definitive outcome (applied or refused) keeps its ordinal.
        if let (Some((invocation, kind, ordinal)), Err(EconomyError::Backend(_))) =
            (reservation, &result)
        {
            invocation.release_mutation(kind, ordinal);
        }
        result.map_err(economy_error_to_host)
    }

    /// `true` iff the invocation's host-resolved actor IS `named`. An actor that
    /// cannot be resolved because nobody is linked (or the actor is no longer a
    /// member) is `false` -- the elevated path then needs the calling app's
    /// grant -- while a resolver outage fails CLOSED (error), never guessing.
    async fn actor_is(&self, named: uuid::Uuid) -> Result<bool, HostResultError> {
        let (Some(wiring), Some(invocation)) = (&self.identity, &self.invocation_identity) else {
            return Ok(false);
        };
        let scope = IdentityScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
        };
        match identity::resolve_actor(wiring, invocation, scope).await {
            Ok(actor) => Ok(actor == named),
            Err(IdentityError::NotLinked | IdentityError::NotAMember) => Ok(false),
            Err(e) => Err(identity_error_to_host(e)),
        }
    }

    /// Authorizes an elevated economy call against the CALLING app's own grant
    /// (its tenant/community/app/version scope, never the service's), through
    /// the standard gate: explicit `not_granted` when the app was never
    /// approved, `user_not_in_scope` for a non-member party, rate limiting.
    fn authorize_caller_elevated(
        &self,
        plan: &ElevatedPlan,
        caller: &ToolCaller,
    ) -> Result<(), HostResultError> {
        let scope = HostInvokeScopeBuilder::new()
            .tenant_id(self.tenant_id)
            .community_id(self.community_id)
            .app_id(caller.app_id.clone())
            .app_version(caller.app_version)
            .tenant_tier(TenantTier::Free)
            .build()
            .map_err(|_| denied("backend", "calling app scope is invalid"))?;
        let permission = match plan.permission {
            ElevatedPermission::TransferFrom => PermissionId::EconomyTransferFrom,
            ElevatedPermission::AppMint => PermissionId::EconomyAppMint,
        };
        self.gate
            .authorize(
                &scope,
                permission,
                ResourceRef::EconomyScoped(EconomyTarget {
                    target_user: plan.gate_user,
                    counterparty: plan.counterparty,
                    amount: None,
                    payout: None,
                }),
            )
            .map(|_| ())
            .map_err(denied_from_gate)
    }

    /// Binds an economy money mover to the invocation's authenticated actor:
    /// resolves the TRIGGERING actor host-side ([`identity::resolve_actor`]
    /// over the event the stage delivered -- no argument can name whose
    /// identity it is) and requires `named`, the account whose funds the call
    /// would move (a wager's player, a transfer's sender), to be that actor.
    ///
    /// Without this a bundle could pass any member's UUID as the payer and move
    /// THEIR funds (theft). It deliberately does not consult the `identity`
    /// capability's flag or the bundle's `identity.resolve` grant: this is a
    /// platform guarantee about whose money a bundle may move, not a
    /// bundle-facing feature. Fail-closed at every step: no identity wiring or
    /// invocation facts (`not_implemented`), an unresolvable actor (the
    /// identity wire code -- `not_linked`, `not_a_member`, ...), a different
    /// account (`actor_mismatch`). Logs carry UUIDs only.
    async fn bind_actor(&self, op: &'static str, named: uuid::Uuid) -> Result<(), HostResultError> {
        let (Some(wiring), Some(invocation)) = (&self.identity, &self.invocation_identity) else {
            identity::record_actor_binding(op, "unwired");
            return Err(denied(
                "not_implemented",
                "economy mutations are bound to the invocation's actor, but this deployment has \
                 no identity wiring (no DB reader account configured for the stage)",
            ));
        };
        let scope = IdentityScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
        };
        let actor = match identity::resolve_actor(wiring, invocation, scope).await {
            Ok(actor) => actor,
            Err(e) => {
                identity::record_actor_binding(op, e.wire_code());
                return Err(identity_error_to_host(e));
            }
        };
        if actor != named {
            identity::record_actor_binding(op, "mismatch");
            tracing::warn!(
                op,
                tenant_id = self.tenant_id,
                community_id = self.community_id,
                app_id = %self.app_id,
                actor = %actor,
                named = %named,
                "economy mutation refused: the named account is not the invocation's actor"
            );
            return Err(denied(
                "actor_mismatch",
                "an economy mutation may only move the funds of the account that triggered this invocation",
            ));
        }
        identity::record_actor_binding(op, "bound");
        Ok(())
    }

    /// `platform_table.read` / `platform_table.write` (`wit/waddle-bundle/stage.wit`
    /// `interface platform-table`), carried as `capability = db`. Fail-loud order:
    /// (1) argument parsing; (2) the activation must have a community; (3) the
    /// gate authorizes EVERY named column as its own `platform.table.<op>:<table>.<column>`
    /// permission (an off-allowlist triple does not even parse -> `not_allowlisted`);
    /// (4) wiring/flag state; (5) the store, which re-checks the allowlist and
    /// scopes every statement by host-derived (tenant, community) -- never guest input.
    async fn handle_platform_table(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        use bundle_capability_gate::platform_table::TableOp;
        let op = match call.op.as_str() {
            "platform_table.read" => TableOp::Read,
            "platform_table.write" => TableOp::Write,
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("platform_table op {other:?} not supported"),
                ))
            }
        };
        let table = call
            .args
            .get("table")
            .and_then(|v| v.as_str())
            .ok_or_else(|| denied("invalid_args", "table must be a string"))?;
        let user = call
            .args
            .get("user")
            .and_then(|v| v.as_str())
            .ok_or_else(|| denied("invalid_args", "user must be a UUID string"))
            .and_then(|s| {
                uuid::Uuid::parse_str(s)
                    .map_err(|_| denied("invalid_args", "user must be a UUID string"))
            })?;

        let (columns, changes): (Vec<String>, Vec<PlatformTableChange>) = match op {
            TableOp::Read => {
                let cols = call
                    .args
                    .get("columns")
                    .and_then(|v| v.as_array())
                    .ok_or_else(|| denied("invalid_args", "columns must be an array"))?
                    .iter()
                    .map(|v| v.as_str().map(str::to_string))
                    .collect::<Option<Vec<_>>>()
                    .ok_or_else(|| denied("invalid_args", "columns must be strings"))?;
                (cols, Vec::new())
            }
            TableOp::Write => {
                let items = call
                    .args
                    .get("changes")
                    .and_then(|v| v.as_array())
                    .ok_or_else(|| denied("invalid_args", "changes must be an array"))?;
                let changes = items
                    .iter()
                    .map(|c| {
                        Some(PlatformTableChange {
                            column: c.get("column")?.as_str()?.to_string(),
                            value: c.get("value")?.as_str()?.to_string(),
                        })
                    })
                    .collect::<Option<Vec<_>>>()
                    .ok_or_else(|| {
                        denied("invalid_args", "changes must be {column, value} strings")
                    })?;
                (changes.iter().map(|c| c.column.clone()).collect(), changes)
            }
        };
        if columns.is_empty() || columns.len() > bundle_host_platform_table::MAX_COLUMNS {
            return Err(denied(
                "invalid_args",
                format!(
                    "columns must be 1..={}",
                    bundle_host_platform_table::MAX_COLUMNS
                ),
            ));
        }

        if self.community_id == 0 || self.community.is_none() {
            return Err(denied(
                "invalid_args",
                "platform-table access is community-scoped; this activation has no community",
            ));
        }

        for column in &columns {
            let id = format!("platform.table.{}:{table}.{column}", op.as_str());
            let permission = PermissionId::parse(&id).map_err(|_| {
                bundle_host_platform_table::record_denied("not_allowlisted");
                denied(
                    "not_allowlisted",
                    format!("{}.{table}.{column} is not allowlisted", op.as_str()),
                )
            })?;
            self.gate
                .authorize(
                    &self.gate_scope(),
                    permission,
                    ResourceRef::AppScoped(AppScopedResource::None),
                )
                .map_err(|e| {
                    bundle_host_platform_table::record_denied("gate");
                    denied_from_gate(e)
                })?;
        }

        let Some(wiring) = &self.platform_table else {
            return Err(denied(
                "not_implemented",
                "platform-table capability is not provisioned in this deployment \
                 (BUNDLE_PLATFORM_TABLE_PASSWORD unset or connection failed)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "platform-table capability is disabled \
                 (waddles.bundle-platform-table-capability is OFF)",
            ));
        }

        let scope = PlatformTableScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
            app_id: self.app_id.clone(),
            app_version: self.app_version,
        };
        match op {
            TableOp::Read => {
                let columns_json = wiring
                    .store
                    .read(&scope, table, user, &columns)
                    .await
                    .map_err(platform_table_error_to_host)?;
                Ok(serde_json::json!({ "columns": columns_json }))
            }
            TableOp::Write => {
                wiring
                    .store
                    .write(&scope, table, user, &changes)
                    .await
                    .map_err(platform_table_error_to_host)?;
                Ok(serde_json::json!({ "ok": true }))
            }
        }
    }

    /// `object_storage.*` (`wit/waddle-bundle/stage.wit` `interface object-storage`),
    /// carried as `capability = db`. Order: (1) op/arg parsing; (2) wiring + flag
    /// (cheap, before any gate quota is spent); (3) for a CROSS-prefix data op the
    /// gate authorizes `storage.<op>:<owner>` (own prefix needs no grant; tag ops
    /// are owner-only and never cross-prefix); (4) the host, which re-checks the
    /// grant, filters by tag + system tags, enforces limits and audits. Tenant and
    /// community come from this invoke's scope -- never from `call.args`.
    async fn handle_object_storage(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        use base64::Engine as _;
        use bundle_capability_gate::storage_access::StorageOp;
        let op = call
            .op
            .strip_prefix("object_storage.")
            .ok_or_else(|| denied("unknown_op", "not an object_storage op"))?;
        // Defence in depth: object prefixes are keyed by (tenant, community); a zero or
        // negative scope (legacy `(0, 0)` fail-closed path) must never reach the backend.
        if self.tenant_id <= 0 || self.community_id <= 0 {
            return Err(denied(
                "invalid_args",
                "object-storage requires a resolved tenant and community scope",
            ));
        }
        let args = &call.args;
        let str_arg = |k: &str| -> Result<String, HostResultError> {
            args.get(k)
                .and_then(|v| v.as_str())
                .map(str::to_string)
                .ok_or_else(|| denied("invalid_args", format!("{k} must be a string")))
        };
        let opt_str = |k: &str| -> Result<Option<String>, HostResultError> {
            match args.get(k) {
                None | Some(serde_json::Value::Null) => Ok(None),
                Some(serde_json::Value::String(s)) => Ok(Some(s.clone())),
                Some(_) => Err(denied(
                    "invalid_args",
                    format!("{k} must be a string or null"),
                )),
            }
        };
        let owner = opt_str("owner")?;
        let grant_op = match op {
            "put" => Some(StorageOp::Write),
            "get" | "head" | "presign_get" => Some(StorageOp::Read),
            "list" => Some(StorageOp::List),
            "delete" => Some(StorageOp::Delete),
            "tag_add" | "tag_remove" => None,
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("object_storage op {other:?} not supported"),
                ))
            }
        };

        let Some(wiring) = &self.object_storage else {
            return Err(denied(
                "not_implemented",
                "object-storage capability is not provisioned in this deployment \
                 (BUNDLE_STORAGE_* unset or the S3/audit connection failed)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "object-storage capability is disabled (waddles.bundle-object-storage is OFF)",
            ));
        }

        // Own-prefix baseline: storage is OFF by default for a bundle -- its manifest must
        // declare the per-action app-scoped permission (`storage.objects.read` for
        // get/head/list/presign_get, `storage.objects.write` for put/delete/tag changes),
        // checked on EVERY op (own prefix, cross-prefix and tag changes alike) before any
        // host work.
        let baseline = match op {
            "get" | "head" | "list" | "presign_get" => PermissionId::StorageObjectsRead,
            _ => PermissionId::StorageObjectsWrite,
        };
        self.gate
            .authorize(
                &self.gate_scope(),
                baseline,
                ResourceRef::AppScoped(AppScopedResource::Objects),
            )
            .map_err(denied_from_gate)?;

        // Cross-prefix data op: the gate must hold `storage.<op>:<owner>`.
        let mut grants: Vec<String> = Vec::new();
        if let (Some(gop), Some(o)) = (grant_op, owner.as_deref()) {
            if o != self.app_id {
                let permission = PermissionId::parse(&format!("storage.{}:{o}", gop.as_str()))
                    .map_err(|_| denied("invalid_args", "bad prefix owner"))?;
                self.gate
                    .authorize(
                        &self.gate_scope(),
                        permission,
                        ResourceRef::AppScoped(AppScopedResource::None),
                    )
                    .map_err(denied_from_gate)?;
                grants.push(format!("storage.{}:{o}", gop.as_str()));
            }
        }
        let scope = StorageScope {
            app_id: self.app_id.clone(),
            tenant: u64::try_from(self.tenant_id)
                .map_err(|_| denied("invalid_args", "tenant id out of range"))?,
            community: u64::try_from(self.community_id)
                .map_err(|_| denied("invalid_args", "community id out of range"))?,
            grants: StorageGrantSet::from_permission_ids(grants.iter().map(String::as_str))
                .map_err(storage_error_to_host)?,
            enabled: true,
            request_id: format!("{}-{}", self.app_id.replace('.', "-"), call.call_id),
        };
        let host = &wiring.host;
        let owner_ref = owner.as_deref();
        let info = |i: &bundle_host_storage::host::ObjectInfo| serde_json::json!({ "key": i.key, "size": i.size, "content_type": i.content_type });
        match op {
            "put" => {
                let body = base64::engine::general_purpose::STANDARD
                    .decode(str_arg("body_b64")?)
                    .map_err(|_| denied("invalid_args", "body_b64 must be base64"))?;
                let tags: Vec<String> = match args.get("tags") {
                    None | Some(serde_json::Value::Null) => Vec::new(),
                    Some(serde_json::Value::Array(a)) => a
                        .iter()
                        .map(|v| v.as_str().map(str::to_string))
                        .collect::<Option<Vec<_>>>()
                        .ok_or_else(|| denied("invalid_args", "tags must be strings"))?,
                    Some(_) => return Err(denied("invalid_args", "tags must be an array")),
                };
                let i = host
                    .put(
                        &scope,
                        owner_ref,
                        &str_arg("key")?,
                        bundle_host_storage::Bytes::from(body),
                        &str_arg("content_type")?,
                        &tags,
                    )
                    .await
                    .map_err(storage_error_to_host)?;
                Ok(info(&i))
            }
            "get" => {
                let (i, body) = host
                    .get(&scope, owner_ref, &str_arg("key")?)
                    .await
                    .map_err(storage_error_to_host)?;
                let mut v = info(&i);
                v["body_b64"] = serde_json::Value::String(
                    base64::engine::general_purpose::STANDARD.encode(&body),
                );
                Ok(v)
            }
            "head" => host
                .head(&scope, owner_ref, &str_arg("key")?)
                .await
                .map(|i| info(&i))
                .map_err(storage_error_to_host),
            "list" => {
                let limit = args
                    .get("limit")
                    .and_then(|v| v.as_u64())
                    .and_then(|v| u32::try_from(v).ok())
                    .ok_or_else(|| denied("invalid_args", "limit must be a u32"))?;
                let page = host
                    .list(
                        &scope,
                        owner_ref,
                        &str_arg("key_prefix")?,
                        opt_str("cursor")?.as_deref(),
                        limit,
                    )
                    .await
                    .map_err(storage_error_to_host)?;
                Ok(serde_json::json!({
                    "objects": page.objects.iter().map(info).collect::<Vec<_>>(),
                    "next_cursor": page.next_cursor,
                }))
            }
            "delete" => host
                .delete(&scope, owner_ref, &str_arg("key")?)
                .await
                .map(|_| serde_json::json!({ "ok": true }))
                .map_err(storage_error_to_host),
            "presign_get" => {
                let ttl = args
                    .get("ttl_seconds")
                    .and_then(|v| v.as_u64())
                    .and_then(|v| u32::try_from(v).ok())
                    .ok_or_else(|| denied("invalid_args", "ttl_seconds must be a u32"))?;
                host.presign_get(&scope, owner_ref, &str_arg("key")?, ttl)
                    .await
                    .map(|url| serde_json::json!({ "url": url }))
                    .map_err(storage_error_to_host)
            }
            "tag_add" => host
                .tag_add(&scope, owner_ref, &str_arg("key")?, &str_arg("consumer")?)
                .await
                .map(|_| serde_json::json!({ "ok": true }))
                .map_err(storage_error_to_host),
            _ => host
                .tag_remove(&scope, owner_ref, &str_arg("key")?, &str_arg("consumer")?)
                .await
                .map(|_| serde_json::json!({ "ok": true }))
                .map_err(storage_error_to_host),
        }
    }

    /// Reputation-logic exclusivity (contract): an ACTIVITY-class write
    /// (`reputation.adjust` / `adjust_many` / `apply`) is allowed only when the
    /// invocation's ORIGIN (first app of the tool-call chain -- the accrual
    /// logic bundle reaches the host through the core reputation service) is
    /// the tenant's ACTIVE reputation-logic app, as reported by the SQL
    /// function `reputation_active_logic_app(tenant)` (which is where the
    /// manifest's `provides: reputation-logic` and the 409 exclusivity are
    /// enforced), or a core reputation-service internal (the service invoked
    /// directly, chain length 1). Everything else -- including a bundle that
    /// does not provide reputation-logic, or a tenant with no active logic app
    /// -- is `forbidden`; a lookup failure fails closed, and so do absent wiring
    /// (`not_implemented`) and the flag OFF (`feature_disabled`).
    async fn enforce_logic_exclusivity(&self) -> Result<(), HostResultError> {
        // Fail CLOSED here, not only downstream: no wiring or the capability flag
        // OFF means no activity write is allowed, whatever the caller is.
        let Some(wiring) = &self.reputation else {
            return Err(denied(
                "not_implemented",
                "reputation capability is not provisioned in this deployment \
                 (BUNDLE_REPUTATION_PASSWORD unset or connection failed)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "reputation capability is disabled (waddles.bundle-reputation-capability is OFF)",
            ));
        }
        let chain: &[String] = match &self.tool {
            Some(t) if !t.chain.is_empty() => &t.chain,
            _ => std::slice::from_ref(&self.app_id),
        };
        let origin = chain[0].as_str();
        if chain.len() == 1 && origin == REPUTATION_SERVICE_APP_ID {
            return Ok(());
        }
        let scope = self.reputation_scope();
        match wiring.store.active_logic_app(&scope).await {
            Ok(Some(active)) if active == origin => Ok(()),
            Ok(_) => {
                tracing::info!(
                    app_id = %self.app_id, community_id = self.community_id,
                    "reputation activity write refused: caller is not the active reputation-logic bundle"
                );
                Err(denied(
                    "forbidden",
                    "activity-class reputation writes are restricted to the tenant's active reputation-logic bundle",
                ))
            }
            Err(e) => Err(reputation_error_to_host(e)),
        }
    }

    /// The host-derived [`ReputationScope`] of this invocation (tenant,
    /// community and app are never guest input).
    fn reputation_scope(&self) -> ReputationScope {
        ReputationScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
            app_id: self.app_id.clone(),
        }
    }

    /// `reputation.get` / `reputation.adjust` (`wit/waddle-bundle/stage.wit`
    /// `interface reputation`), carried as `capability = db`,
    /// `op = "reputation.*"` (`penguin-bundle-host`'s closed `CapabilityKind`
    /// has no reputation member yet; see the WIT doc).
    ///
    /// Order is load-bearing and fail-loud at every step: (1) argument
    /// parsing -- `user` must be a UUID, `delta` a non-zero in-range i32 (a
    /// zero delta consumes no quota yet would append a ledger row per call),
    /// `reason` a machine code; (2) the community must be a real one (a tenant-wide
    /// `community_id == 0` activation has no community to score in); (3)
    /// **the gate authorizes FIRST** with a `ReputationScoped` resource, so
    /// grant, declared delta bounds, per-call/per-user/per-scope quotas,
    /// instance policy and the membership pre-filter all run before anything
    /// else can leak state (an ungranted call reports `not_granted`, never
    /// `not_implemented`/`feature_disabled`); (4) wiring/flag state; (5) the
    /// store, which re-verifies membership and the durable per-user and
    /// per-scope daily caps inside its own transaction. Scope (tenant/community/app) is always
    /// `self`'s host-derived scope, never an argument.
    async fn handle_reputation(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        let is_adjust = match call.op.as_str() {
            "reputation.get" => false,
            "reputation.adjust" => true,
            "reputation.override"
            | "reputation.adjust_many"
            | "reputation.get_many"
            | "reputation.leaderboard" => return self.handle_reputation_ext(call).await,
            "reputation.apply"
            | "reputation.apply_moderation"
            | "reputation.get_tenant"
            | "reputation.get_tenant_policy"
            | "reputation.history"
            | "reputation.below_threshold"
            | "reputation.is_soft_banned"
            | "reputation.soft_ban"
            | "reputation.lift_soft_ban" => return self.handle_reputation_v2(call).await,
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("reputation op {other:?} not supported"),
                ))
            }
        };

        let user = call
            .args
            .get("user")
            .and_then(|v| v.as_str())
            .ok_or_else(|| denied("invalid_args", "user must be a UUID string"))
            .and_then(|s| {
                uuid::Uuid::parse_str(s)
                    .map_err(|_| denied("invalid_args", "user must be a UUID string"))
            })?;
        let (delta, reason) = if is_adjust {
            let delta = call
                .args
                .get("delta")
                .and_then(|v| v.as_i64())
                .and_then(|v| i32::try_from(v).ok())
                .ok_or_else(|| denied("invalid_args", "delta must be an i32"))?;
            bundle_host_reputation::validate_delta(delta).map_err(reputation_error_to_host)?;
            let reason = call
                .args
                .get("reason")
                .and_then(|v| v.as_str())
                .ok_or_else(|| denied("invalid_args", "reason must be a string"))?;
            bundle_host_reputation::validate_reason(reason).map_err(reputation_error_to_host)?;
            (Some(delta), Some(reason))
        } else {
            (None, None)
        };

        if self.community_id == 0 || self.community.is_none() {
            return Err(denied(
                "invalid_args",
                "reputation is community-scoped; this activation has no community",
            ));
        }

        if is_adjust {
            self.enforce_logic_exclusivity().await?;
        }
        let permission = if is_adjust {
            PermissionId::ReputationCommunityWrite
        } else {
            PermissionId::ReputationRead
        };
        self.gate
            .authorize(
                &self.gate_scope(),
                permission,
                ResourceRef::ReputationScoped(ReputationTarget {
                    target_user: Some(user),
                    scope_kind: ScopeKind::Community,
                    delta,
                }),
            )
            .map_err(denied_from_gate)?;

        let Some(wiring) = &self.reputation else {
            return Err(denied(
                "not_implemented",
                "reputation capability is not provisioned in this deployment \
                 (BUNDLE_REPUTATION_PASSWORD unset or connection failed)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "reputation capability is disabled (waddles.bundle-reputation-capability is OFF)",
            ));
        }

        let scope = self.reputation_scope();
        // The idempotency key is REQUIRED for a write (host-derived from the
        // replay-stable event id, never guest input): without one a retried
        // call would double-count, so the call is refused as invalid.
        let mut adjust_key: Option<bundle_host_reputation::IdempotencyKey> = None;
        let mut adjust_reservation: Option<(&InvocationIdentity, u32)> = None;
        if is_adjust {
            let slot = self.invocation_identity.as_deref().and_then(|inv| {
                inv.reserve_mutation("reputation_adjust")
                    .map(|(e, o)| (inv, e.to_string(), o))
            });
            let Some((inv, event_id, ordinal)) = slot else {
                return Err(denied(
                    "invalid_args",
                    "idempotency key required: this invocation carries no replay-stable event id",
                ));
            };
            adjust_key = Some(
                bundle_host_reputation::IdempotencyKey::for_event(
                    &event_id,
                    "reputation_adjust",
                    ordinal,
                )
                .map_err(reputation_error_to_host)?,
            );
            adjust_reservation = Some((inv, ordinal));
        }
        let balance = match (delta, reason) {
            (Some(delta), Some(reason)) => {
                let result = match (&adjust_key, &adjust_reservation) {
                    (Some(k), _) => {
                        wiring
                            .store
                            .adjust(&scope, user, delta, reason, reputation_caps(), k)
                            .await
                    }
                    _ => Err(ReputationError::Backend(
                        "reputation adjust has no idempotency key".to_string(),
                    )),
                };
                if let (Some((inv, ordinal)), Err(ReputationError::Backend(_))) =
                    (adjust_reservation, &result)
                {
                    // A failed attempt hands its ordinal back so a retry reuses the key.
                    inv.release_mutation("reputation_adjust", ordinal);
                }
                result
            }
            _ => wiring.store.get(&scope, user).await,
        }
        .map_err(reputation_error_to_host)?;
        Ok(serde_json::json!({ "balance": balance }))
    }

    /// Authorizes one reputation permission through the gate (the shared
    /// first step of every `reputation.*` extension op). `target_user` is the
    /// user acted on (`None` for a community-wide read), `delta` is `Some`
    /// only for a capped write.
    fn authorize_reputation(
        &self,
        permission: PermissionId,
        target_user: Option<uuid::Uuid>,
        delta: Option<i32>,
    ) -> Result<(), HostResultError> {
        self.gate
            .authorize(
                &self.gate_scope(),
                permission,
                ResourceRef::ReputationScoped(ReputationTarget {
                    target_user,
                    scope_kind: ScopeKind::Community,
                    delta,
                }),
            )
            .map(|_| ())
            .map_err(denied_from_gate)
    }

    /// Hands back the gate quota consumed by `items` (each authorized as a
    /// capped `reputation.community.write` delta) because the batch they
    /// belonged to did not apply.
    fn refund_adjust_many(&self, items: &[(uuid::Uuid, i32)]) {
        for (user, delta) in items {
            self.gate.refund(
                &self.gate_scope(),
                PermissionId::ReputationCommunityWrite,
                &ResourceRef::ReputationScoped(ReputationTarget {
                    target_user: Some(*user),
                    scope_kind: ScopeKind::Community,
                    delta: Some(*delta),
                }),
            );
        }
    }

    /// `reputation.override` / `adjust_many` / `get_many` / `leaderboard`
    /// (bundle-MCP-tools P5 Task 1), the host-cap ops that sit beside
    /// `get`/`adjust`. Same fail-loud order as [`Self::handle_reputation`]:
    /// (1) argument parsing (bounded batches, UUIDs, machine-code reason);
    /// (2) a real community; (3) for the two MUTATING ops, claim the
    /// idempotency ordinal (before the gate, so no refusal shifts later
    /// calls' keys -- the economy's rule); (4) **the gate authorizes FIRST**:
    /// `override` needs the dedicated ADMIN permission
    /// (`reputation.community.admin`, `not_granted` without it), `adjust_many`
    /// authorizes EVERY item as a capped `reputation.community.write` delta,
    /// the reads authorize `reputation.read` (per user for `get_many`);
    /// (5) wiring/flag; (6) the store -- its own transaction re-checks
    /// membership, clamps, and enforces the durable caps. A backend failure is
    /// indeterminate, so the ordinal is handed back and the guest's retry
    /// re-presents the same key. Scope is always the host-derived one.
    async fn handle_reputation_ext(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        enum Op {
            Override {
                user: uuid::Uuid,
                absolute: i64,
                reason: String,
            },
            AdjustMany {
                items: Vec<(uuid::Uuid, i32)>,
                reason: String,
            },
            GetMany(Vec<uuid::Uuid>),
            Leaderboard(u32),
        }

        fn user_of(v: &serde_json::Value, what: &str) -> Result<uuid::Uuid, HostResultError> {
            v.as_str()
                .and_then(|s| uuid::Uuid::parse_str(s).ok())
                .ok_or_else(|| denied("invalid_args", format!("{what} must be a UUID string")))
        }
        fn reason_of(args: &serde_json::Value) -> Result<String, HostResultError> {
            let reason = args
                .get("reason")
                .and_then(|v| v.as_str())
                .ok_or_else(|| denied("invalid_args", "reason must be a string"))?;
            bundle_host_reputation::validate_reason(reason).map_err(reputation_error_to_host)?;
            Ok(reason.to_string())
        }
        fn batch_len_err() -> HostResultError {
            denied(
                "invalid_args",
                format!(
                    "batch must hold 1..={} entries",
                    bundle_host_reputation::MAX_BATCH
                ),
            )
        }

        let args = &call.args;
        let op = match call.op.as_str() {
            "reputation.override" => Op::Override {
                user: user_of(args.get("user").unwrap_or(&serde_json::Value::Null), "user")?,
                absolute: args
                    .get("absolute_score")
                    .and_then(|v| v.as_i64())
                    .ok_or_else(|| denied("invalid_args", "absolute_score must be an integer"))?,
                reason: reason_of(args)?,
            },
            "reputation.adjust_many" => {
                let arr = args
                    .get("adjustments")
                    .and_then(|v| v.as_array())
                    .filter(|a| (1..=bundle_host_reputation::MAX_BATCH).contains(&a.len()))
                    .ok_or_else(batch_len_err)?;
                let mut seen = std::collections::HashSet::new();
                let mut items = Vec::with_capacity(arr.len());
                for entry in arr {
                    let user = user_of(
                        entry.get("user").unwrap_or(&serde_json::Value::Null),
                        "user",
                    )?;
                    let delta = entry
                        .get("delta")
                        .and_then(|v| v.as_i64())
                        .and_then(|v| i32::try_from(v).ok())
                        .ok_or_else(|| denied("invalid_args", "delta must be an i32"))?;
                    bundle_host_reputation::validate_delta(delta)
                        .map_err(reputation_error_to_host)?;
                    if !seen.insert(user) {
                        return Err(denied("invalid_args", "a user may appear once per batch"));
                    }
                    items.push((user, delta));
                }
                Op::AdjustMany {
                    items,
                    reason: reason_of(args)?,
                }
            }
            "reputation.get_many" => {
                let arr = args
                    .get("users")
                    .and_then(|v| v.as_array())
                    .filter(|a| (1..=bundle_host_reputation::MAX_BATCH).contains(&a.len()))
                    .ok_or_else(batch_len_err)?;
                Op::GetMany(
                    arr.iter()
                        .map(|v| user_of(v, "users[]"))
                        .collect::<Result<Vec<_>, _>>()?,
                )
            }
            "reputation.leaderboard" => Op::Leaderboard(
                args.get("limit")
                    .and_then(|v| v.as_u64())
                    .and_then(|v| u32::try_from(v).ok())
                    .filter(|v| (1..=bundle_host_reputation::MAX_LEADERBOARD_LIMIT).contains(v))
                    .ok_or_else(|| {
                        denied(
                            "invalid_args",
                            format!(
                                "limit must be 1..={}",
                                bundle_host_reputation::MAX_LEADERBOARD_LIMIT
                            ),
                        )
                    })?,
            ),
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("reputation op {other:?} not supported"),
                ))
            }
        };

        if self.community_id == 0 || self.community.is_none() {
            return Err(denied(
                "invalid_args",
                "reputation is community-scoped; this activation has no community",
            ));
        }

        // Claim the idempotency slot of a mutating op before the gate.
        let kind: Option<&'static str> = match op {
            Op::Override { .. } => Some("reputation_override"),
            Op::AdjustMany { .. } => Some("reputation_adjust_many"),
            Op::GetMany(_) | Op::Leaderboard(_) => None,
        };
        let claimed = kind.map(|kind| {
            let slot = self
                .invocation_identity
                .as_deref()
                .and_then(|inv| inv.reserve_mutation(kind))
                .map(|(event_id, ordinal)| (event_id.to_string(), ordinal));
            (kind, slot)
        });

        // `override` is ADMIN-only: the bundle's `reputation.community.admin`
        // grant says the APP may override, not that THIS caller may. Require
        // the host-VERIFIED actor (directory-resolved from the MAC-verified
        // envelope, never guest input) to hold `community:admin` -- so no
        // other tool in the component, nor a direct WIT call, can override on
        // behalf of a non-admin. Checked BEFORE the gate so a refused caller
        // never burns the admin quota (10/min) a real admin needs.
        if matches!(op, Op::AdjustMany { .. }) {
            self.enforce_logic_exclusivity().await?;
        }

        if matches!(op, Op::Override { .. }) {
            // Admin override is `admin_override` (class 3): the SQL denies it to the
            // bundle role, so it is hub-api only and never served by the host.
            return Err(denied(
                "forbidden",
                "reputation.override is hub-api only (admin_override is denied to the bundle role)",
            ));
        }

        match &op {
            Op::Override { user, .. } => self.authorize_reputation(
                PermissionId::ReputationCommunityAdmin,
                Some(*user),
                None,
            )?,
            Op::AdjustMany { items, .. } => {
                // Separate CALL-RATE limit, charged on every call and never
                // refunded: the magnitude quota below is handed back when a
                // batch applies nothing, so this is what stops a loop of
                // refused batches flooding the per-community transaction lane.
                self.gate
                    .charge_call_rate(&self.gate_scope(), PermissionId::ReputationCommunityWrite)
                    .map_err(denied_from_gate)?;
                for (i, (user, delta)) in items.iter().enumerate() {
                    if let Err(denial) = self.authorize_reputation(
                        PermissionId::ReputationCommunityWrite,
                        Some(*user),
                        Some(*delta),
                    ) {
                        // All-or-nothing: the batch is refused, so hand back the
                        // quota the earlier, already-authorized items consumed.
                        self.refund_adjust_many(&items[..i]);
                        return Err(denial);
                    }
                }
            }
            Op::GetMany(users) => {
                for user in users {
                    self.authorize_reputation(PermissionId::ReputationRead, Some(*user), None)?;
                }
            }
            Op::Leaderboard(_) => {
                self.authorize_reputation(PermissionId::ReputationRead, None, None)?
            }
        }

        let Some(wiring) = &self.reputation else {
            return Err(denied(
                "not_implemented",
                "reputation capability is not provisioned in this deployment \
                 (BUNDLE_REPUTATION_PASSWORD unset or connection failed)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "reputation capability is disabled (waddles.bundle-reputation-capability is OFF)",
            ));
        }

        let mut key: Option<bundle_host_reputation::IdempotencyKey> = None;
        let mut reservation: Option<(&InvocationIdentity, &'static str, u32)> = None;
        if let Some((kind, slot)) = claimed {
            let (Some(invocation), Some((event_id, ordinal))) =
                (self.invocation_identity.as_deref(), slot)
            else {
                return Err(denied(
                    "invalid_args",
                    "idempotency key required: this invocation carries no replay-stable event id",
                ));
            };
            key = Some(
                bundle_host_reputation::IdempotencyKey::for_event(&event_id, kind, ordinal)
                    .map_err(reputation_error_to_host)?,
            );
            reservation = Some((invocation, kind, ordinal));
        }

        let scope = self.reputation_scope();
        let no_key = || denied("backend", "reputation mutation has no idempotency key");
        let entries_json = |rows: Vec<bundle_host_reputation::ScoreEntry>| {
            serde_json::json!({
                "entries": rows
                    .into_iter()
                    .map(|r| serde_json::json!({ "user": r.user.to_string(), "score": r.score }))
                    .collect::<Vec<_>>(),
            })
        };
        let result = match &op {
            Op::Override {
                user,
                absolute,
                reason,
            } => {
                let key = key.as_ref().ok_or_else(no_key)?;
                wiring
                    .store
                    .override_score(&scope, *user, *absolute, reason, key)
                    .await
                    .map(|balance| serde_json::json!({ "balance": balance }))
            }
            Op::AdjustMany { items, reason } => {
                let key = key.as_ref().ok_or_else(no_key)?;
                wiring
                    .store
                    .adjust_many(&scope, items, reason, reputation_caps(), key)
                    .await
                    .map(|()| serde_json::json!({}))
            }
            Op::GetMany(users) => wiring.store.get_many(&scope, users).await.map(entries_json),
            Op::Leaderboard(limit) => wiring
                .store
                .leaderboard(&scope, *limit)
                .await
                .map(entries_json),
        };
        if let (Some((invocation, kind, ordinal)), Err(ReputationError::Backend(_))) =
            (reservation, &result)
        {
            invocation.release_mutation(kind, ordinal);
        }
        // MAGNITUDE quota (points that may move): the store's batch is
        // all-or-nothing, so a DEFINITIVE refusal (anything but an
        // indeterminate backend failure, which may have committed) applied
        // nothing and hands its points back -- one bad target must not drain
        // the shared scope/per-user budget. The CALL-RATE limit charged above
        // is deliberately never refunded, so refunds cannot turn a loop of
        // refused batches into free access to the serialized transaction lane.
        if let (Op::AdjustMany { items, .. }, Err(e)) = (&op, &result) {
            if !matches!(e, ReputationError::Backend(_)) {
                self.refund_adjust_many(items);
            }
        }
        result.map_err(reputation_error_to_host)
    }

    /// `reputation.apply` / `apply_moderation` / `get_tenant` /
    /// `get_tenant_policy` / `history` / `below_threshold` / `is_soft_banned` /
    /// `soft_ban` / `lift_soft_ban` (reputation unification, v3.0.X).
    ///
    /// Fail-loud order as the other reputation handlers: (1) argument parsing;
    /// (2) a real community; (3) the core-only rule for the ops whose
    /// permission is first-party-only (`history`, the tenant reads, moderation
    /// writes): a non-`penguintechinc.waddles.` app is refused `forbidden` BEFORE the
    /// gate; (4) the idempotency ordinal of a mutating op (before the gate);
    /// (5) the gate; (6) wiring/flag; (7) the store. The reason CLASS is fixed
    /// by the op (`apply` = activity under `reputation.community.write`,
    /// `apply_moderation` = moderation under `reputation.moderation.write`),
    /// never read from the guest. Scope is always host-derived.
    async fn handle_reputation_v2(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        use bundle_host_reputation::ReasonClass;

        enum Op {
            Apply {
                user: uuid::Uuid,
                delta: i32,
                reason: String,
                class: ReasonClass,
            },
            GetTenant(uuid::Uuid),
            TenantPolicy,
            History {
                user: uuid::Uuid,
                limit: u32,
                before: Option<i64>,
            },
            BelowThreshold {
                threshold: i64,
                limit: u32,
            },
            IsSoftBanned(uuid::Uuid),
            SoftBan {
                user: uuid::Uuid,
                reason: String,
            },
            LiftSoftBan {
                user: uuid::Uuid,
                only_reason: String,
            },
        }

        fn user_of(args: &serde_json::Value) -> Result<uuid::Uuid, HostResultError> {
            args.get("user")
                .and_then(|v| v.as_str())
                .and_then(|s| uuid::Uuid::parse_str(s).ok())
                .ok_or_else(|| denied("invalid_args", "user must be a UUID string"))
        }
        fn str_of(args: &serde_json::Value, key: &str) -> Result<String, HostResultError> {
            let v = args
                .get(key)
                .and_then(|v| v.as_str())
                .ok_or_else(|| denied("invalid_args", format!("{key} must be a string")))?;
            bundle_host_reputation::validate_reason(v).map_err(reputation_error_to_host)?;
            Ok(v.to_string())
        }
        fn limit_of(args: &serde_json::Value, max: u32) -> Result<u32, HostResultError> {
            args.get("limit")
                .and_then(|v| v.as_u64())
                .and_then(|v| u32::try_from(v).ok())
                .filter(|v| (1..=max).contains(v))
                .ok_or_else(|| denied("invalid_args", format!("limit must be 1..={max}")))
        }

        let args = &call.args;
        let op = match call.op.as_str() {
            "reputation.apply" | "reputation.apply_moderation" => {
                let class = if call.op == "reputation.apply" {
                    ReasonClass::Activity
                } else {
                    ReasonClass::Moderation
                };
                let delta = args
                    .get("delta")
                    .and_then(|v| v.as_i64())
                    .and_then(|v| i32::try_from(v).ok())
                    .ok_or_else(|| denied("invalid_args", "delta must be an i32"))?;
                bundle_host_reputation::ScoreScale::LEGACY
                    .check_delta(class, delta)
                    .map_err(reputation_error_to_host)?;
                Op::Apply {
                    user: user_of(args)?,
                    delta,
                    reason: str_of(args, "reason")?,
                    class,
                }
            }
            "reputation.get_tenant" => Op::GetTenant(user_of(args)?),
            "reputation.get_tenant_policy" => Op::TenantPolicy,
            "reputation.history" => {
                Op::History {
                    user: user_of(args)?,
                    limit: limit_of(args, bundle_host_reputation::MAX_HISTORY_LIMIT)?,
                    before: match args.get("before") {
                        None | Some(serde_json::Value::Null) => None,
                        Some(v) => Some(v.as_i64().filter(|b| *b > 0).ok_or_else(|| {
                            denied("invalid_args", "before must be a positive id")
                        })?),
                    },
                }
            }
            "reputation.below_threshold" => Op::BelowThreshold {
                threshold: args
                    .get("threshold")
                    .and_then(|v| v.as_i64())
                    .filter(|t| {
                        (bundle_host_reputation::SCALE_MIN..=bundle_host_reputation::SCALE_MAX + 1)
                            .contains(t)
                    })
                    .ok_or_else(|| denied("invalid_args", "threshold must be 300..=851"))?,
                limit: limit_of(args, bundle_host_reputation::MAX_LEADERBOARD_LIMIT)?,
            },
            "reputation.is_soft_banned" => Op::IsSoftBanned(user_of(args)?),
            "reputation.soft_ban" => Op::SoftBan {
                user: user_of(args)?,
                reason: str_of(args, "reason")?,
            },
            "reputation.lift_soft_ban" => Op::LiftSoftBan {
                user: user_of(args)?,
                only_reason: str_of(args, "only_reason")?,
            },
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("reputation op {other:?} not supported"),
                ))
            }
        };

        if self.community_id == 0 || self.community.is_none() {
            return Err(denied(
                "invalid_args",
                "reputation is community-scoped; this activation has no community",
            ));
        }

        // Activity-class apply: only the tenant's ACTIVE reputation-logic bundle
        // (or a core service internal) may write -- see `enforce_logic_exclusivity`.
        if matches!(
            op,
            Op::Apply {
                class: ReasonClass::Activity,
                ..
            }
        ) {
            self.enforce_logic_exclusivity().await?;
        }

        // Manual soft bans are hub-api-only (contract): a bundle may set/clear
        // ONLY the score-floor soft ban, identified by its fixed reason.
        if let Op::SoftBan { reason, .. }
        | Op::LiftSoftBan {
            only_reason: reason,
            ..
        } = &op
        {
            if reason != bundle_host_reputation::FLOOR_SOFT_BAN_REASON {
                return Err(denied(
                    "forbidden",
                    "manual soft bans are managed through hub-api only; a bundle may only set or clear the score-floor soft ban",
                ));
            }
        }

        // Core-only ops: the permission is first-party-only by policy.
        let core_only = matches!(
            op,
            Op::GetTenant(_)
                | Op::TenantPolicy
                | Op::History { .. }
                | Op::SoftBan { .. }
                | Op::LiftSoftBan { .. }
        ) || matches!(
            op,
            Op::Apply {
                class: ReasonClass::Moderation,
                ..
            }
        );
        if core_only && !self.app_id.starts_with("penguintechinc.waddles.") {
            return Err(denied(
                "forbidden",
                "this reputation operation is restricted to first-party core bundles",
            ));
        }

        // Moderation-class writes (`apply_moderation`, `soft_ban`, `lift_soft_ban`):
        // the bundle's grant says the APP may, not that THIS caller may. A
        // human-originated invocation must hold a moderator/admin scope for this
        // community (host-verified actor, never guest input). Only a
        // system-originated invocation (HOST-derived from the verified event
        // type: the automatic floor evaluation, a moderation outcome) is exempt.
        // Checked BEFORE the gate so a refused caller never burns quota.
        let moderation_write = matches!(
            op,
            Op::SoftBan { .. }
                | Op::LiftSoftBan { .. }
                | Op::Apply {
                    class: ReasonClass::Moderation,
                    ..
                }
        );
        // A POSITIVE moderation delta raises a score with the larger cap: that is
        // an `admin_override` (class 3), which the SQL denies the bundle role, so
        // it is hub-api only -- forbidden for everyone here, admin scope or not.
        if matches!(
            op,
            Op::Apply {
                class: ReasonClass::Moderation,
                delta: d,
                ..
            } if d > 0
        ) {
            return Err(denied(
                "forbidden",
                "a positive moderation delta is an admin override (hub-api only)",
            ));
        }
        if moderation_write {
            let system = self
                .invocation_identity
                .as_deref()
                .is_some_and(|i| i.is_system_originated());
            if !system {
                let actor = self.resolve_verified_actor().await;
                if !(actor.has_scope(REPUTATION_MODERATE_SCOPE)
                    || actor.has_scope(REPUTATION_OVERRIDE_SCOPE))
                {
                    tracing::info!(
                        app_id = %self.app_id, community_id = self.community_id,
                        "reputation moderation write refused: caller lacks community:moderate"
                    );
                    return Err(denied(
                        "forbidden",
                        format!(
                            "this reputation operation requires the caller to hold {REPUTATION_MODERATE_SCOPE}"
                        ),
                    ));
                }
            }
        }

        // Idempotency ordinal of the one mutating, replay-sensitive op.
        let claimed = matches!(op, Op::Apply { .. }).then(|| {
            self.invocation_identity
                .as_deref()
                .and_then(|inv| inv.reserve_mutation("reputation_apply"))
                .map(|(event_id, ordinal)| (event_id.to_string(), ordinal))
        });

        // Gate. Soft-ban writes carry no magnitude, so they authorize as a plain
        // (rate-limited) moderation-write call and are bounded by the store's
        // durable count-based toggle quota (typed `rate_limited`), not refunded.
        match &op {
            Op::Apply {
                user, delta, class, ..
            } => {
                let perm = match class {
                    ReasonClass::Activity => PermissionId::ReputationCommunityWrite,
                    ReasonClass::Moderation => PermissionId::ReputationModerationWrite,
                };
                self.authorize_reputation(perm, Some(*user), Some(*delta))?;
            }
            Op::SoftBan { user, .. } | Op::LiftSoftBan { user, .. } => self.authorize_reputation(
                PermissionId::ReputationModerationWrite,
                Some(*user),
                None,
            )?,
            Op::GetTenant(user) => {
                self.authorize_reputation(PermissionId::ReputationTenantRead, Some(*user), None)?
            }
            Op::TenantPolicy => {
                self.authorize_reputation(PermissionId::ReputationTenantRead, None, None)?
            }
            Op::History { user, .. } => {
                self.authorize_reputation(PermissionId::ReputationHistoryRead, Some(*user), None)?
            }
            Op::BelowThreshold { .. } => {
                self.authorize_reputation(PermissionId::ReputationRead, None, None)?
            }
            Op::IsSoftBanned(user) => {
                self.authorize_reputation(PermissionId::ReputationRead, Some(*user), None)?
            }
        }

        let Some(wiring) = &self.reputation else {
            return Err(denied(
                "not_implemented",
                "reputation capability is not provisioned in this deployment \
                 (BUNDLE_REPUTATION_PASSWORD unset or connection failed)",
            ));
        };
        if !wiring.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "reputation capability is disabled (waddles.bundle-reputation-capability is OFF)",
            ));
        }

        let mut key: Option<bundle_host_reputation::IdempotencyKey> = None;
        let mut reservation: Option<(&InvocationIdentity, &'static str, u32)> = None;
        if let Some(slot) = claimed {
            let (Some(invocation), Some((event_id, ordinal))) =
                (self.invocation_identity.as_deref(), slot)
            else {
                return Err(denied(
                    "invalid_args",
                    "idempotency key required: this invocation carries no replay-stable event id",
                ));
            };
            key = Some(
                bundle_host_reputation::IdempotencyKey::for_event(
                    &event_id,
                    "reputation_apply",
                    ordinal,
                )
                .map_err(reputation_error_to_host)?,
            );
            reservation = Some((invocation, "reputation_apply", ordinal));
        }

        let scope = self.reputation_scope();
        let result: Result<serde_json::Value, ReputationError> = match &op {
            Op::Apply {
                user,
                delta,
                reason,
                class,
            } => {
                let family = match class {
                    ReasonClass::Activity => PermissionFamily::ReputationCommunityWrite,
                    ReasonClass::Moderation => PermissionFamily::ReputationModerationWrite,
                };
                let key = key.as_ref().ok_or_else(|| {
                    denied("backend", "reputation mutation has no idempotency key")
                })?;
                wiring
                    .store
                    .apply(
                        &scope,
                        *user,
                        *delta,
                        *class,
                        reason,
                        reputation_caps_for(family),
                        key,
                    )
                    .await
                    .map(|o| serde_json::json!({ "new_score": o.new_score, "applied": o.applied }))
            }
            Op::GetTenant(user) => wiring
                .store
                .get_tenant(&scope, *user)
                .await
                .map(|t| serde_json::json!({ "score": t.score, "communities": t.communities })),
            Op::TenantPolicy => wiring.store.tenant_policy(&scope).await.map(|p| {
                serde_json::json!({ "policy": p.map(|p| serde_json::json!({
                    "auto_ban_enabled": p.auto_ban_enabled,
                    "auto_ban_floor": p.auto_ban_floor,
                    "at_risk_threshold": p.at_risk_threshold,
                })) })
            }),
            Op::History {
                user,
                limit,
                before,
            } => wiring
                .store
                .history(&scope, *user, *limit, *before)
                .await
                .map(|rows| {
                    serde_json::json!({ "entries": rows.into_iter().map(|e| serde_json::json!({
                        "id": e.id, "delta": e.delta, "reason_code": e.reason_code,
                        "kind": e.kind, "balance_after": e.balance_after,
                        "occurred_at": e.occurred_at,
                    })).collect::<Vec<_>>() })
                }),
            Op::BelowThreshold { threshold, limit } => wiring
                .store
                .below_threshold(&scope, *threshold, *limit)
                .await
                .map(|rows| {
                    serde_json::json!({ "entries": rows.into_iter().map(|r| serde_json::json!({
                        "user": r.user.to_string(), "score": r.score,
                    })).collect::<Vec<_>>() })
                }),
            Op::IsSoftBanned(user) => wiring
                .store
                .is_soft_banned(&scope, *user)
                .await
                .map(|b| serde_json::json!({ "flag": b })),
            Op::SoftBan { user, reason } => wiring
                .store
                .soft_ban(&scope, *user, reason)
                .await
                .map(|b| serde_json::json!({ "flag": b })),
            Op::LiftSoftBan { user, only_reason } => wiring
                .store
                .lift_soft_ban(&scope, *user, only_reason)
                .await
                .map(|b| serde_json::json!({ "flag": b })),
        };
        // An idempotent REPLAY applied nothing: hand its magnitude back so a
        // redelivered event never burns the user's daily quota twice.
        if let (
            Op::Apply {
                user, delta, class, ..
            },
            Ok(v),
        ) = (&op, &result)
        {
            if v.get("applied") == Some(&serde_json::Value::Bool(false)) {
                let perm = match class {
                    ReasonClass::Activity => PermissionId::ReputationCommunityWrite,
                    ReasonClass::Moderation => PermissionId::ReputationModerationWrite,
                };
                self.gate.refund(
                    &self.gate_scope(),
                    perm,
                    &ResourceRef::ReputationScoped(ReputationTarget {
                        target_user: Some(*user),
                        scope_kind: ScopeKind::Community,
                        delta: Some(*delta),
                    }),
                );
            }
        }
        if let (Some((invocation, kind, ordinal)), Err(ReputationError::Backend(_))) =
            (reservation, &result)
        {
            invocation.release_mutation(kind, ordinal);
        }
        // Host-tracked fact for the automated floor-ban gate: THIS user's score in THIS community
        // really changed in THIS invocation. Only `applied == true` counts: an idempotent replay
        // changed nothing and must never unlock a ban (never guest input; see `floor_ban`).
        if let (Op::Apply { user, .. }, Ok(v)) = (&op, &result) {
            if v.get("applied") == Some(&serde_json::Value::Bool(true)) {
                if let Some(invocation) = self.invocation_identity.as_deref() {
                    invocation.mark_reputation_applied(*user, scope.community_id);
                }
            }
        }
        result.map_err(reputation_error_to_host)
    }

    /// `http.send` (`wit/waddle-bundle/stage.wit` `interface http`) --
    /// forwards to the shared, per-process [`EgressGuard`] once the caller
    /// (`CapabilityHandler::handle`'s `Http` arm) has already run the
    /// classified permission through `self.gate` (module doc). Identical
    /// wire contract to `core/svc_action::capabilities::StageCapabilities::
    /// handle_http`.
    async fn handle_http(
        &self,
        args: &serde_json::Value,
    ) -> Result<serde_json::Value, HostResultError> {
        // The community whose connection a `connection:` secret grant
        // resolves: the MAC-verified envelope's numeric scope when present
        // (a tenant-wide activation serves many communities), else the
        // stage's bound scope. Never a guest-supplied value.
        let (tenant_id, community_id) = self
            .verified_scope
            .unwrap_or((self.tenant_id, self.community_id));
        let scope = bundle_host_http::credentials::CallScope {
            tenant_id: i64::from(tenant_id),
            community_id: i64::from(community_id),
        };
        self.egress.send_scoped(&self.app_id, &scope, args).await
    }

    fn handle_clock(&self, op: &str) -> Result<serde_json::Value, HostResultError> {
        self.gate
            .authorize(
                &self.gate_scope(),
                PermissionId::PlatformClock,
                ResourceRef::AppScoped(AppScopedResource::None),
            )
            .map_err(denied_from_gate)?;
        match op {
            "now-millis" => {
                let millis = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map(|d| d.as_millis() as u64)
                    .unwrap_or(0);
                Ok(serde_json::json!(millis))
            }
            "now-rfc3339" => Ok(serde_json::json!(crate::timefmt::now_rfc3339_millis())),
            "monotonic-nanos" => {
                // No process-wide monotonic epoch exists to subtract
                // against; a bundle only ever diffs two calls of its own,
                // for which an arbitrary fixed origin is sufficient and
                // matches `std::time::Instant`'s own "opaque, comparable
                // only to itself" contract.
                static ORIGIN: std::sync::OnceLock<std::time::Instant> = std::sync::OnceLock::new();
                let origin = *ORIGIN.get_or_init(std::time::Instant::now);
                Ok(serde_json::json!(origin.elapsed().as_nanos() as u64))
            }
            other => Err(denied(
                "unknown_op",
                format!("clock op {other:?} not supported"),
            )),
        }
    }

    fn handle_context(&self) -> Result<serde_json::Value, HostResultError> {
        self.handle_context_with_base(std::env::var(PUBLIC_WEBUI_URL_ENV).ok().as_deref())
    }

    /// `handle_context` with the public web base URL injected (the env read is the caller's
    /// job so tests never touch process-global state).
    fn handle_context_with_base(
        &self,
        web_base_url: Option<&str>,
    ) -> Result<serde_json::Value, HostResultError> {
        self.gate
            .authorize(
                &self.gate_scope(),
                PermissionId::PlatformContext,
                ResourceRef::AppScoped(AppScopedResource::None),
            )
            .map_err(denied_from_gate)?;
        // Spec §7.4: "Tenant and community come from the key, never from
        // payload." Never includes a credential or secret.
        let mut ctx = serde_json::json!({
            "tenant": self.tenant,
            "community": self.community,
            "app_id": self.app_id,
        });
        // The same signed envelope id survives redelivery. Money-game apps use
        // it for their persisted outcome/service retry keys. No guest argument
        // participates; an unanchored invocation still has no message id.
        if let Some(event_id) = self
            .invocation_identity
            .as_ref()
            .and_then(|identity| identity.event_id())
        {
            ctx["message_id"] = serde_json::json!(event_id);
        }
        // Authoritative numeric scope for `context-v2` guests, from the
        // verified envelope only; v1 guests ignore the extra keys.
        if let Some((tenant_id, community_id)) = self.verified_scope {
            ctx["tenant_id"] = serde_json::json!(i64::from(tenant_id));
            ctx["community_id"] = serde_json::json!(community_id);
        }
        // Platform web base URL (omitted when unset/invalid): lets service bundles build
        // user-facing links such as the community music page. Not a secret.
        if let Some(base) = normalize_web_base_url(web_base_url) {
            ctx["web_base_url"] = serde_json::json!(base);
        }
        Ok(ctx)
    }

    fn handle_log(&self, args: &serde_json::Value) -> Result<serde_json::Value, HostResultError> {
        self.gate
            .authorize(
                &self.gate_scope(),
                PermissionId::PlatformLog,
                ResourceRef::AppScoped(AppScopedResource::None),
            )
            .map_err(denied_from_gate)?;
        let level = args.get("level").and_then(|v| v.as_str()).unwrap_or("info");
        let raw_message = args
            .get("message")
            .and_then(|v| v.as_str())
            .unwrap_or("<empty>");
        let message = sanitize_bundle_log_message(raw_message);
        let message = message.as_str();

        match level {
            "error" => {
                tracing::error!(app_id = %self.app_id, tenant = %self.tenant, bundle_log = %message, "bundle log")
            }
            "warn" => {
                tracing::warn!(app_id = %self.app_id, tenant = %self.tenant, bundle_log = %message, "bundle log")
            }
            "debug" => {
                tracing::debug!(app_id = %self.app_id, tenant = %self.tenant, bundle_log = %message, "bundle log")
            }
            _ => {
                tracing::info!(app_id = %self.app_id, tenant = %self.tenant, bundle_log = %message, "bundle log")
            }
        }
        Ok(serde_json::json!({}))
    }

    /// `kv.get`/`kv.set`/`kv.delete`/`kv.increment` (`wit/waddle-bundle/
    /// stage.wit` `interface kv`). Argument shapes match exactly what
    /// `core/bundle_executor::host::imports`'s `kv::Host` impl sends/
    /// expects -- see `core/svc_action::capabilities::StageCapabilities::
    /// handle_kv`'s identical doc for the wire contract this must not
    /// drift from (byte-for-byte the same parsing/mapping, duplicated
    /// rather than shared only because the two stages' `handle` methods
    /// take `scope` differently -- `self` here vs. a separate parameter
    /// there -- module doc). Tenant/community/app_id come from `self`
    /// (never `call.app_id`).
    async fn handle_kv(&self, call: &HostCallBody) -> Result<serde_json::Value, HostResultError> {
        // Gate call FIRST (spec SS5) -- `storage.kv`, `AppScoped`. This
        // is the real security boundary. NOTE `bundle_host_kv::authorize::authorize_kv`'s
        // interim check inside `KvHost` still runs AFTER this and is NOT a no-op: it denies
        // (`not_granted`) any app whose install summary lacks the `storage.kv` capability
        // -- see `hub_api` `_derive_capabilities` and migration 0106.
        self.gate
            .authorize(
                &self.gate_scope(),
                PermissionId::StorageKv,
                ResourceRef::AppScoped(AppScopedResource::KvState),
            )
            .map_err(denied_from_gate)?;
        let Some(kv) = &self.kv else {
            return Err(denied(
                "not_implemented",
                "kv capability is not configured on this stage (no Valkey connection)",
            ));
        };
        let (kv_tenant_id, kv_community_id) = self
            .verified_scope
            .unwrap_or((self.tenant_id, self.community_id));
        let kv_scope = KvScope::new(
            self.tenant.clone(),
            self.community.clone(),
            self.app_id.clone(),
        )
        .with_ids(kv_tenant_id, kv_community_id);

        // Every failed kv call is reported from here (ERROR/WARN log with the underlying
        // KvError kind + message, `waddles_bundle_kv_errors_total{stage,op,kind}`): the guest
        // only sees the collapsed wire error, so this is the one place an operator can see why.
        let observe = |e: KvError| {
            bundle_host_kv::report_failure("process", &call.op, &kv_scope, &e);
            e
        };

        match call.op.as_str() {
            "get" => {
                let args: KvKeyArgs = parse_kv_args(&call.args)?;
                let value = kv
                    .get(&kv_scope, call.call_id, &args.key)
                    .await
                    .map_err(|e| kv_err_to_host(observe(e)))?;
                Ok(serde_json::json!({ "value": value }))
            }
            "set" => {
                let args: KvSetArgs = parse_kv_args(&call.args)?;
                kv.set(
                    &kv_scope,
                    call.call_id,
                    &args.key,
                    &args.value,
                    args.ttl_seconds,
                )
                .await
                .map_err(|e| kv_err_to_host(observe(e)))?;
                Ok(serde_json::json!({}))
            }
            "delete" => {
                let args: KvKeyArgs = parse_kv_args(&call.args)?;
                kv.delete(&kv_scope, call.call_id, &args.key)
                    .await
                    .map_err(|e| kv_err_to_host(observe(e)))?;
                Ok(serde_json::json!({}))
            }
            "increment" => {
                let args: KvIncrementArgs = parse_kv_args(&call.args)?;
                let value = kv
                    .increment(
                        &kv_scope,
                        call.call_id,
                        &args.key,
                        args.delta,
                        args.ttl_seconds,
                    )
                    .await
                    .map_err(|e| kv_err_to_host(observe(e)))?;
                Ok(serde_json::json!({ "value": value }))
            }
            "get_versioned" => {
                let args: KvKeyArgs = parse_kv_args(&call.args)?;
                let found = kv
                    .get_versioned(&kv_scope, call.call_id, &args.key)
                    .await
                    .map_err(|e| kv_err_to_host_v2(observe(e)))?;
                Ok(match found {
                    Some((value, version)) => {
                        serde_json::json!({ "value": value, "version": version })
                    }
                    None => serde_json::json!({ "value": null }),
                })
            }
            "cas" => {
                let args: KvCasArgs = parse_kv_args(&call.args)?;
                let r = kv
                    .cas(
                        &kv_scope,
                        call.call_id,
                        &args.key,
                        args.expected_version,
                        &args.value,
                        args.ttl_seconds,
                    )
                    .await
                    .map_err(|e| kv_err_to_host_v2(observe(e)))?;
                Ok(match r {
                    bundle_host_kv::KvCasResult::Swapped(v) => {
                        serde_json::json!({ "swapped": true, "version": v })
                    }
                    bundle_host_kv::KvCasResult::Conflict(v) => {
                        serde_json::json!({ "swapped": false, "version": v })
                    }
                })
            }
            "delete_if" => {
                let args: KvDeleteIfArgs = parse_kv_args(&call.args)?;
                let r = kv
                    .delete_if(&kv_scope, call.call_id, &args.key, args.expected_version)
                    .await
                    .map_err(|e| kv_err_to_host_v2(observe(e)))?;
                Ok(match r {
                    bundle_host_kv::KvDeleteIfResult::Deleted => {
                        serde_json::json!({ "deleted": true, "version": 0 })
                    }
                    bundle_host_kv::KvDeleteIfResult::Conflict(v) => {
                        serde_json::json!({ "deleted": false, "version": v })
                    }
                })
            }
            "list" => {
                let args: KvListArgs = parse_kv_args(&call.args)?;
                let page = kv
                    .list(
                        &kv_scope,
                        call.call_id,
                        &args.prefix,
                        args.cursor.as_deref(),
                        args.limit,
                    )
                    .await
                    .map_err(|e| kv_err_to_host_v2(observe(e)))?;
                Ok(serde_json::json!({ "keys": page.keys, "next_cursor": page.next_cursor }))
            }
            other => Err(denied(
                "unknown_op",
                format!("kv op {other:?} not supported"),
            )),
        }
    }

    /// Structured insert/get/update/delete against this app's own
    /// `app_core`/`app_community` table (design doc
    /// `docs/superpowers/specs/2026-09-28-bundle-db-capability-and-schemas.md`).
    /// `query` is not implemented in this landing -- returns `not_implemented`
    /// (see `bundle_host_db`'s crate doc "remaining work").
    ///
    /// Op/args shape (host-API `{capability, op, args}` dispatch, ahead of
    /// a corresponding `stage.wit`/`bundle_executor` change -- see this
    /// PR's description for the proposed WIT shape):
    /// - `insert`: `args.column_values` = `{col: value, ...}` -> `{row_id, version, columns}`
    /// - `get`: `args.row_id` (string) -> `{row_id, version, columns}`
    /// - `update`: `args.row_id`, `args.expected_version` (u64), `args.column_values` -> `{row_id, version, columns}`
    /// - `delete`: `args.row_id`, `args.expected_version` (u64) -> `{}`
    /// - `query`: `args.limit`/`args.offset` (both optional u32, clamped to
    ///   `MAX_QUERY_LIMIT`) -> `{rows: [{row_id, version, columns}, ...]}`
    ///   -- host-side op ready for the proposed WIT shape, not yet
    ///   guest-reachable in this landing (see this PR's description)
    ///
    /// Every value is a JSON scalar (`null`/bool/number/string); `bytes`
    /// values are not supported over this JSON args shape in this landing.
    async fn handle_db(&self, call: &HostCallBody) -> Result<serde_json::Value, HostResultError> {
        // Gate call FIRST (spec SS5, PR #433), same posture as `http` in
        // `CapabilityHandler::handle` -- checked before the feature-flag/
        // wiring state below so an ungranted call always reports
        // `not_granted`, never `not_implemented`/`feature_disabled`.
        self.gate
            .authorize(
                &self.gate_scope(),
                PermissionId::StorageTables,
                ResourceRef::AppScoped(AppScopedResource::Table),
            )
            .map_err(denied_from_gate)?;
        let Some(db) = &self.db else {
            return Err(denied(
                "not_implemented",
                "db capability is not wired in this build -- TODO(M4+)",
            ));
        };

        if !db.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "db capability is disabled (waddles.bundle-db-capability is OFF)",
            ));
        }

        // Numeric ids (not the slugs): the bundle table's scope columns and
        // RLS policy are `integer` -- see `bundle_host_db::DbScope`.
        // `community_id` is `0` for a tenant-wide activation, the same
        // sentinel `bundle_host_db::TENANT_WIDE_COMMUNITY_ID` stores.
        let scope = DbScope::new(self.tenant_id, self.community_id, self.app_id.clone());

        let column_values =
            |args: &serde_json::Value| -> Result<Vec<(String, DbValue)>, HostResultError> {
                let obj = args
                    .get("column_values")
                    .and_then(|v| v.as_object())
                    .ok_or_else(|| denied("invalid_args", "column_values must be a JSON object"))?;
                obj.iter()
                    .map(|(k, v)| Ok((k.clone(), json_to_db_value(v)?)))
                    .collect()
            };

        let row_id = |args: &serde_json::Value| -> Result<String, HostResultError> {
            args.get("row_id")
                .and_then(|v| v.as_str())
                .map(str::to_string)
                .ok_or_else(|| denied("invalid_args", "row_id must be a string"))
        };

        let expected_version = |args: &serde_json::Value| -> Result<u64, HostResultError> {
            args.get("expected_version")
                .and_then(|v| v.as_u64())
                .ok_or_else(|| denied("invalid_args", "expected_version must be a u64"))
        };

        let result = match call.op.as_str() {
            "insert" => {
                let values = column_values(&call.args)?;
                db.host
                    .insert(&scope, &db.schemas, &db.capabilities, values)
                    .await
            }
            "get" => {
                let id = row_id(&call.args)?;
                db.host
                    .get(&scope, &db.schemas, &db.capabilities, &id)
                    .await
            }
            "update" => {
                let id = row_id(&call.args)?;
                let version = expected_version(&call.args)?;
                let values = column_values(&call.args)?;
                db.host
                    .update(&scope, &db.schemas, &db.capabilities, &id, version, values)
                    .await
            }
            "delete" => {
                let id = row_id(&call.args)?;
                let version = expected_version(&call.args)?;
                return db
                    .host
                    .delete(&scope, &db.schemas, &db.capabilities, &id, version)
                    .await
                    .map(|()| serde_json::json!({}))
                    .map_err(db_error_to_host_error);
            }
            "query" => {
                let limit = call
                    .args
                    .get("limit")
                    .and_then(|v| v.as_u64())
                    .and_then(|v| u32::try_from(v).ok())
                    .unwrap_or(bundle_host_db::MAX_QUERY_LIMIT);
                let offset = call
                    .args
                    .get("offset")
                    .and_then(|v| v.as_u64())
                    .and_then(|v| u32::try_from(v).ok())
                    .unwrap_or(0);
                let order_by = match parse_order_by(&call.args) {
                    Ok(o) => o,
                    Err(e) => return Err(e),
                };
                return db
                    .host
                    .query(
                        &scope,
                        &db.schemas,
                        &db.capabilities,
                        limit,
                        offset,
                        order_by,
                    )
                    .await
                    .map(|rows| {
                        serde_json::json!({
                            "rows": rows.into_iter().map(row_to_json).collect::<Vec<_>>(),
                        })
                    })
                    .map_err(db_error_to_host_error);
            }
            other => {
                return Err(denied(
                    "unknown_op",
                    format!("db op {other:?} not supported"),
                ))
            }
        };

        result.map(row_to_json).map_err(db_error_to_host_error)
    }

    /// `db` v2 (`db2.*` ops): multi-table, structured query, transactions,
    /// quotas. Same gate (`storage.tables`) and feature flag as v1; the stage
    /// injects tenant/community/app from `self`, never from `call`. The wire
    /// contract and every limit live in `bundle_host_db::v2`.
    async fn handle_db_v2(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        self.gate
            .authorize(
                &self.gate_scope(),
                PermissionId::StorageTables,
                ResourceRef::AppScoped(AppScopedResource::Table),
            )
            .map_err(denied_from_gate)?;
        let Some(db) = &self.db else {
            return Err(denied(
                "not_implemented",
                "db capability is not wired in this build (BUNDLE_DB_PASSWORD unset)",
            ));
        };
        if !db.flag.enabled().await {
            return Err(denied(
                "feature_disabled",
                "db capability is disabled (waddles.bundle-db-capability is OFF)",
            ));
        }
        // The gate above is the authority; mirror its grant into the crate-seam
        // snapshot (idempotent, only written when absent).
        if !db.v2.capabilities.declares(&self.app_id, "storage.tables") {
            db.v2
                .capabilities
                .update(self.app_id.clone(), ["storage.tables".to_string()]);
        }
        let scope = DbScope::new(self.tenant_id, self.community_id, self.app_id.clone());
        bundle_host_db::v2::wire::handle(
            &db.v2.host,
            &scope,
            &db.v2.registry,
            &db.v2.capabilities,
            &call.op,
            &call.args,
        )
        .await
        .map_err(|e| denied(e.code, e.message))
    }

    /// `enabled` op: `{"key": String, "default_value": bool}` ->
    /// `{"enabled": bool}` -- un-stubs the `flags` WIT capability
    /// (`core/bundle_executor::host::imports::flags::Host::enabled`'s own
    /// `call(...)` host-call) via `crate::license::resolve_flag`'s real
    /// `penguin_licensing::LicenseClient`-backed fallback chain (live ->
    /// cached -> this call's own `default_value`, see that function's
    /// doc). Never returns an error for a well-formed call -- a flag
    /// lookup failure must fail open to `default_value`, not deny the
    /// host-call (spec §7.4/§6.5's "fail-open to the supplied
    /// `default-value` on a flag-server outage, never an exception",
    /// `core/bundle_executor::host::imports::flags::Host::enabled`'s own
    /// doc). `tier` is not wired in this landing.
    async fn handle_flags(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        // Gate call FIRST (spec SS5, PR #433), same posture as `http`/`db`.
        self.gate
            .authorize(
                &self.gate_scope(),
                PermissionId::FlagsRead,
                ResourceRef::AppScoped(AppScopedResource::None),
            )
            .map_err(denied_from_gate)?;
        match call.op.as_str() {
            "enabled" => {
                let args: FlagsEnabledArgs =
                    serde_json::from_value(call.args.clone()).map_err(|e| {
                        denied(
                            "invalid_args",
                            format!("malformed flags.enabled host-call args: {e}"),
                        )
                    })?;
                let value = crate::license::resolve_flag(&args.key, args.default_value).await;
                Ok(serde_json::json!({ "enabled": value }))
            }
            other => Err(denied(
                "not_implemented",
                format!("flags op {other:?} is not wired in this build -- TODO(M4+)"),
            )),
        }
    }
}

/// `{"key": String, "default_value": bool}` -- `flags.enabled`'s args
/// (`core/bundle_executor::host::imports::flags::Host::enabled`'s own
/// `serde_json::json!` shape).
#[derive(serde::Deserialize)]
struct FlagsEnabledArgs {
    key: String,
    default_value: bool,
}

fn json_to_db_value(v: &serde_json::Value) -> Result<DbValue, HostResultError> {
    Ok(match v {
        serde_json::Value::Null => DbValue::Null,
        serde_json::Value::Bool(b) => DbValue::Bool(*b),
        serde_json::Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                DbValue::Int(i)
            } else if let Some(f) = n.as_f64() {
                DbValue::Float(f)
            } else {
                return Err(denied("invalid_args", "unsupported numeric value"));
            }
        }
        serde_json::Value::String(s) => DbValue::Text(s.clone()),
        _ => {
            return Err(denied(
                "invalid_args",
                "unsupported value shape (array/object)",
            ))
        }
    })
}

fn db_value_to_json(v: &DbValue) -> serde_json::Value {
    match v {
        DbValue::Null => serde_json::Value::Null,
        DbValue::Bool(b) => serde_json::json!(b),
        DbValue::Int(i) => serde_json::json!(i),
        DbValue::Float(f) => serde_json::json!(f),
        DbValue::Text(s) => serde_json::json!(s),
        DbValue::Bytes(b) => serde_json::json!(b),
    }
}

/// Parses `query`'s optional `order_by` arg: `{"random": true}` or
/// `{"column": "<name>", "descending": <bool>}` -- `None`/absent means the
/// backend's own default (`row_id ASC`). Column-name validation itself
/// happens host-side in `bundle_host_db::backend::order_by_sql` (never
/// trusted from this JSON alone) -- this function only shapes the
/// wire-level args into [`bundle_host_db::OrderBy`].
fn parse_order_by(
    args: &serde_json::Value,
) -> Result<Option<bundle_host_db::OrderBy>, HostResultError> {
    let Some(order_by) = args.get("order_by") else {
        return Ok(None);
    };
    if order_by.is_null() {
        return Ok(None);
    }
    if order_by.get("random").and_then(|v| v.as_bool()) == Some(true) {
        return Ok(Some(bundle_host_db::OrderBy::Random));
    }
    let name = order_by
        .get("column")
        .and_then(|v| v.as_str())
        .ok_or_else(|| {
            denied(
                "invalid_args",
                "order_by must be {\"random\": true} or {\"column\": string, \"descending\": bool}",
            )
        })?;
    let descending = order_by
        .get("descending")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    Ok(Some(bundle_host_db::OrderBy::Column {
        name: name.to_string(),
        descending,
    }))
}

fn row_to_json(row: bundle_host_db::Row) -> serde_json::Value {
    let columns: serde_json::Map<String, serde_json::Value> = row
        .columns
        .into_iter()
        .map(|(k, v)| (k, db_value_to_json(&v)))
        .collect();
    serde_json::json!({
        "row_id": row.row_id,
        "version": row.version,
        "columns": columns,
    })
}

/// Maps [`DbError`] to the `{code, message}` shape the executor forwards
/// to the guest -- never leaks a raw SQL error string beyond `DbError`'s
/// own already-sanitized `Backend` variant (no row data or PII in any
/// `DbError` variant to begin with, `bundle_host_db`'s own doc).
fn db_error_to_host_error(err: DbError) -> HostResultError {
    denied(err.code(), err.to_string())
}

/// `{"key": String}` -- `kv.get`/`kv.delete`'s args.
#[derive(serde::Deserialize)]
struct KvKeyArgs {
    key: String,
}

/// `{"key": String, "value": Vec<u8>, "ttl_seconds": u32}` -- `kv.set`'s args.
#[derive(serde::Deserialize)]
struct KvSetArgs {
    key: String,
    value: Vec<u8>,
    ttl_seconds: u32,
}

/// `kv-v2.cas` args.
#[derive(serde::Deserialize)]
struct KvCasArgs {
    key: String,
    expected_version: u64,
    value: Vec<u8>,
    ttl_seconds: u32,
}

/// `kv-v2.delete-if` args.
#[derive(serde::Deserialize)]
struct KvDeleteIfArgs {
    key: String,
    expected_version: u64,
}

/// `kv-v2.list-keys` args.
#[derive(serde::Deserialize)]
struct KvListArgs {
    prefix: String,
    #[serde(default)]
    cursor: Option<String>,
    limit: u32,
}

/// `{"key": String, "delta": i64, "ttl_seconds": u32}` -- `kv.increment`'s args.
#[derive(serde::Deserialize)]
struct KvIncrementArgs {
    key: String,
    delta: i64,
    ttl_seconds: u32,
}

fn parse_kv_args<T: serde::de::DeserializeOwned>(
    args: &serde_json::Value,
) -> Result<T, HostResultError> {
    serde_json::from_value(args.clone())
        .map_err(|e| denied("invalid_args", format!("malformed kv host-call args: {e}")))
}

/// Extracts the lowercased host (no scheme, no port, no path) from an
/// `http.send` call's `url` argument -- a deliberately minimal parse (not
/// a full URL parser) since only the host is needed to classify the
/// permission before the request is handed to [`EgressGuard`] (which does
/// the real parse/DNS-resolution/SSRF work). `None` if `url` is missing,
/// not a string, or has no host component -- see `core/svc_action::
/// capabilities::extract_http_host`'s identical helper.
fn extract_http_host(args: &serde_json::Value) -> Option<String> {
    let url = args.get("url").and_then(|v| v.as_str())?;
    let after_scheme = url.split("://").nth(1).unwrap_or(url);
    let host_port = after_scheme.split('/').next().unwrap_or(after_scheme);
    let host = host_port.split(':').next().unwrap_or(host_port);
    if host.is_empty() {
        None
    } else {
        Some(host.to_ascii_lowercase())
    }
}

/// Classifies an extracted `http.send` host into the specific
/// [`PermissionId`] family `bundle_capability_gate`'s catalog actually
/// grants against (`NetHttpFqdn`/`NetHttpPublicIp`/`NetHttpPrivateIp`) --
/// see `core/svc_action::capabilities`'s identical helper for the full
/// rationale (literal IPs classified directly, hostnames as `NetHttpFqdn`;
/// this is a permission-family choice, not the SSRF wall itself).
fn classify_net_http_permission(host: &str) -> PermissionId {
    match host.parse::<std::net::IpAddr>() {
        Ok(std::net::IpAddr::V4(v4)) => {
            if v4.is_private() || v4.is_loopback() || v4.is_link_local() {
                PermissionId::NetHttpPrivateIp(host.to_string())
            } else {
                PermissionId::NetHttpPublicIp(host.to_string())
            }
        }
        Ok(std::net::IpAddr::V6(v6)) => {
            let is_unique_local = (v6.segments()[0] & 0xfe00) == 0xfc00;
            if v6.is_loopback() || v6.is_unicast_link_local() || is_unique_local {
                PermissionId::NetHttpPrivateIp(host.to_string())
            } else {
                PermissionId::NetHttpPublicIp(host.to_string())
            }
        }
        Err(_) => PermissionId::NetHttpFqdn(host.to_string()),
    }
}

/// Maps [`KvError`] onto the `{code, message}` shape every `host-call`
/// error reply carries -- see `core/svc_action::capabilities::
/// kv_err_to_host`'s identical doc.
fn kv_err_to_host(err: KvError) -> HostResultError {
    denied(err.wire_code(), err.wire_message())
}

/// kv v2 keeps the fine-grained code (`quota_exceeded`/`rate_limited`/
/// `invalid_key`/`too_large`) on the wire so the guest can branch on it.
fn kv_err_to_host_v2(err: KvError) -> HostResultError {
    denied(err.code(), err.wire_message())
}

impl<K: KvBackend + 'static> CapabilityHandler for StageCapabilities<K> {
    fn handle<'a>(
        &'a self,
        call: HostCallBody,
    ) -> Pin<Box<dyn Future<Output = Result<serde_json::Value, HostResultError>> + Send + 'a>> {
        Box::pin(async move {
            let (capability, op) = stage_metrics::host_call_labels(call.capability, &call.op);
            let started = std::time::Instant::now();
            let outcome = self.dispatch(call).await;
            let result =
                stage_metrics::host_call_result(outcome.as_ref().err().map(|e| e.code.as_str()));
            self.stage_metrics
                .record_host_call(capability, op, result, started.elapsed());
            outcome
        })
    }
}

impl<K: KvBackend + 'static> StageCapabilities<K> {
    /// Routes one `host-call` to its capability arm. Split out of
    /// [`CapabilityHandler::handle`] so that wrapper can time the whole call
    /// (early `?` returns included) and label its outcome without every arm
    /// touching telemetry; routing and behavior are unchanged.
    async fn dispatch(&self, call: HostCallBody) -> Result<serde_json::Value, HostResultError> {
        // Load this scope's grants on first use (cold-cache fix) before any
        // arm's sync `authorize()` reads the snapshot.
        self.gate
            .ensure_grants_loaded(&self.resolve_gate_scope().await)
            .await;
        match call.capability {
            CapabilityKind::Clock => self.handle_clock(&call.op),
            CapabilityKind::Context => {
                let mut ctx = self.handle_context()?;
                self.attach_config_json(&mut ctx).await;
                self.attach_community_public_id(&mut ctx).await;
                Ok(ctx)
            }
            CapabilityKind::Log => self.handle_log(&call.args),
            CapabilityKind::Kv => self.handle_kv(&call).await,
            // Gate call FIRST (spec SS5, PR #433): the classified
            // `NetHttpFqdn`/`NetHttpPublicIp`/`NetHttpPrivateIp`
            // permission must be authorized before the request ever
            // reaches the shared `EgressGuard` (module doc) -- a
            // granted call still passes through the guard's own
            // allowlist/DNS-pinning/redirect-recheck/SSRF checks
            // (`self.handle_http`), which are enforced regardless of
            // grant status.
            CapabilityKind::Http => {
                let host = extract_http_host(&call.args)
                    .ok_or_else(|| denied("invalid_args", "http.send requires a 'url' string"))?;
                self.gate
                    .authorize(
                        &self.gate_scope(),
                        classify_net_http_permission(&host),
                        ResourceRef::AppScoped(AppScopedResource::None),
                    )
                    .map_err(denied_from_gate)?;
                self.handle_http(&call.args).await
            }
            // `db` is wired to `bundle_host_db::DbHost` (PR #498) --
            // `handle_db` itself gate-checks FIRST (spec SS5) before
            // consulting its own feature-flag/wiring state.
            //
            // `reputation.*` ops (issue #726) ride the same wire kind
            // (`CapabilityKind` is closed in penguin-bundle-host) and are
            // dispatched on the op prefix BEFORE the `storage.tables`
            // path: they carry their own gate permission
            // (`reputation.read`/`reputation.community.write`), never
            // `storage.tables`.
            CapabilityKind::Db if bundle_host_db::v2::wire::is_v2_op(&call.op) => {
                self.handle_db_v2(&call).await
            }
            CapabilityKind::Db if call.op.starts_with("reputation.") => {
                self.handle_reputation(&call).await
            }
            // `economy.*` ops (issue #714) likewise: own gate permissions
            // (`economy.read`/`economy.wager`/`economy.transfer`), own
            // handler, never the `storage.tables` path.
            // `platform_table.*` ops (spec 2026-11-06): own gate permissions
            // (`platform.table.<op>:<table>.<column>`), own handler, never the
            // `storage.tables` path.
            CapabilityKind::Db if call.op.starts_with("gameserver_net.") => {
                self.handle_gameserver_net(&call).await
            }
            CapabilityKind::Db if call.op.starts_with("object_storage.") => {
                self.handle_object_storage(&call).await
            }
            CapabilityKind::Db if call.op.starts_with("platform_table.") => {
                self.handle_platform_table(&call).await
            }
            CapabilityKind::Db if call.op.starts_with("economy.") => {
                self.handle_economy(&call).await
            }
            // `identity.*` ops likewise: own gate permission
            // (`identity.resolve`), own handler, never the
            // `storage.tables` path.
            // `tool.*` ops (bundle-MCP-tools P3b): bundle-to-bundle tool
            // invocation -- own gate permission (`tool.call:<target>:<tool>`),
            // own handler, never the `storage.tables` path.
            CapabilityKind::Db if call.op.starts_with("tool.") => self.handle_tool(&call).await,
            CapabilityKind::Db if call.op.starts_with("identity.") => {
                self.handle_identity(&call).await
            }
            // `authz.caller_can`: always granted (no gate permission), own
            // handler, never the `storage.tables` path.
            CapabilityKind::Db if call.op.starts_with("authz.") => self.handle_authz(&call).await,
            // `ai.*` ops likewise: own gate permission (`ai.generate`), own
            // handler, never the `storage.tables` path.
            CapabilityKind::Db if call.op.starts_with("ai.") => self.handle_ai(&call).await,
            // `media.*` ops likewise: own gate permission (`media.generate`), own
            // handler (`bundle_host_media`), never the `storage.tables` path.
            CapabilityKind::Db if call.op.starts_with("media.") => self.handle_media(&call).await,
            // `surface.publish` (overlay.publish-surface): own handler, never `storage.tables`.
            CapabilityKind::Db if call.op.starts_with("surface.") => {
                self.handle_surface(&call).await
            }
            // `translate.*` (translate-backend): own handler, never `storage.tables`.
            CapabilityKind::Db if call.op.starts_with("translate.") => {
                self.handle_translate(&call).await
            }
            CapabilityKind::Db => self.handle_db(&call).await,
            // `enabled` is wired to a real `penguin_licensing::
            // LicenseClient` (`crate::license::resolve_flag`) -- see
            // that module's doc for the fallback semantics (live ->
            // cached -> caller default, never an error). `tier` is
            // not wired in this landing. `handle_flags` itself
            // gate-checks FIRST (spec SS5).
            CapabilityKind::Flags => self.handle_flags(&call).await,
            // Spec §6.5: "Capability: granted only to action-stage
            // bundles" -- never granted to a process-stage bundle at
            // all. The gate is still consulted first for uniform audit
            // (module doc), but this arm never trusts a `Granted`
            // outcome alone: even if a grant somehow existed (a
            // misconfiguration this stage's own manifest/linker should
            // never produce), the hard denial below still fires --
            // belt-and-suspenders against ever running relay
            // process-side.
            CapabilityKind::Relay => {
                let provider = call
                    .args
                    .get("provider")
                    .and_then(|v| v.as_str())
                    .unwrap_or("unknown")
                    .to_string();
                let _ = self.gate.authorize(
                    &self.gate_scope(),
                    PermissionId::ChatSend(provider),
                    ResourceRef::AppScoped(AppScopedResource::None),
                );
                Err(denied(
                        "not_granted",
                        "relay is an action-stage-only capability, never granted to a process-stage bundle",
                    ))
            }
        }
    }
}

/// A [`CapabilityHandler`] that denies every call -- the fallback answer
/// for a `host-call` whose `call_id` matches no in-flight invoke (see
/// `crate::host_api::Connection`'s per-invoke scope registry), and for
/// tests exercising the host-API connection layer in isolation from
/// capability semantics.
pub struct DenyAllCapabilities;

impl CapabilityHandler for DenyAllCapabilities {
    fn handle<'a>(
        &'a self,
        call: HostCallBody,
    ) -> Pin<Box<dyn Future<Output = Result<serde_json::Value, HostResultError>> + Send + 'a>> {
        Box::pin(async move {
            Err(denied(
                "not_implemented",
                format!(
                    "{:?} capability has no in-flight invoke scope for this call_id",
                    call.capability
                ),
            ))
        })
    }
}

/// Type-erased convenience so callers can hold either implementation
/// behind one `Arc<dyn CapabilityHandler>`.
pub fn boxed(handler: impl CapabilityHandler + 'static) -> Arc<dyn CapabilityHandler> {
    Arc::new(handler)
}

/// Env var carrying the public web UI base URL (for links bundles hand to users).
const PUBLIC_WEBUI_URL_ENV: &str = "PUBLIC_WEBUI_URL";

/// Normalises the configured public web base URL: trimmed, `https://` (or `http://` for dev
/// only), trailing slashes dropped; anything else (unset, empty, other scheme, no host) is
/// `None` so the context simply omits `web_base_url` instead of handing out a bad link base.
fn normalize_web_base_url(raw: Option<&str>) -> Option<String> {
    let t = raw?.trim().trim_end_matches('/');
    let host = t
        .strip_prefix("https://")
        .or_else(|| t.strip_prefix("http://"))?;
    if host.is_empty() || host.starts_with('/') || host.bytes().any(|b| b.is_ascii_whitespace()) {
        return None;
    }
    Some(t.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use bundle_host_http::egress::{ReqwestTransport, StaticFlag};
    use std::time::Duration;

    /// Grants every permission this file's existing (pre-gate) tests already
    /// exercised, at `StageCapabilities::new`'s `(0, 0, 0)` default scope --
    /// so every happy-path test keeps proving its own capability logic, not
    /// this landing's gate wiring (the dedicated `gate_*` tests below
    /// exercise that directly, including the deny-without-grant cases).
    /// Includes every host the `http` capability's own tests below exercise
    /// (module doc: the gate runs *before* the `EgressGuard`, so those tests
    /// need a grant to even reach the guard's allowlist/SSRF checks).
    fn permissive_gate() -> Arc<CapabilityGate> {
        let snapshot = bundle_capability_gate::InMemoryGrantSnapshot::new();
        let mut grants = std::collections::HashMap::new();
        for id in [
            "platform.context",
            "platform.clock",
            "platform.log",
            "storage.kv",
            "storage.tables",
            "flags.read",
            "net.http.fqdn:example.com",
            "net.http.fqdn:api.example.com",
            "net.http.fqdn:evil.example.com",
            "net.http.private-ip:10.0.0.5",
            "net.http.public-ip:93.184.216.34",
            // The `db_flags_capabilities_are_documented_seams` test calls
            // `Http` with no `url` arg at all in some historical variants --
            // `extract_http_host` returning `None` now denies `invalid_args`
            // before the gate is even consulted for that case, but this
            // entry is kept for any host that resolves to an empty string.
            "net.http.fqdn:",
        ] {
            grants.insert(
                id.to_string(),
                bundle_capability_gate::GrantedPermission {
                    permission_id: id.to_string(),
                    params: serde_json::json!({}),
                },
            );
        }
        snapshot.set(
            bundle_capability_gate::GrantScopeKey {
                tenant_id: 0,
                community_id: 0,
                app_id: "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
                app_version: 0,
            },
            bundle_capability_gate::GrantSet {
                permission_snapshot_hash: "test".to_string(),
                grants,
            },
        );
        Arc::new(CapabilityGate::new(
            Arc::new(snapshot),
            Arc::new(bundle_capability_gate::InMemoryMembership::new()),
            Arc::new(bundle_capability_gate::InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        ))
    }

    /// A gate with an empty snapshot -- every permission fails closed
    /// `not_granted`, for tests proving the gate is actually consulted.
    fn deny_all_gate() -> Arc<CapabilityGate> {
        Arc::new(CapabilityGate::new(
            Arc::new(bundle_capability_gate::InMemoryGrantSnapshot::new()),
            Arc::new(bundle_capability_gate::InMemoryMembership::new()),
            Arc::new(bundle_capability_gate::InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        ))
    }

    fn test_egress_metrics() -> prometheus::IntCounterVec {
        prometheus::IntCounterVec::new(
            prometheus::Opts::new("test_svc_process_egress_denied_total", "test"),
            &["app_id", "reason"],
        )
        .unwrap()
    }

    fn test_egress_limits() -> bundle_host_http::egress::EgressLimits {
        bundle_host_http::egress::EgressLimits {
            allow_private_hosts: false,
            rate_limit_rps: 10,
            rate_limit_burst: 20,
            timeout: Duration::from_secs(5),
            max_redirects: 3,
            max_response_bytes: 1_048_576,
            allowed_ports: vec![443],
            proxy_url: None,
        }
    }

    /// A bare [`EgressGuard`] over an empty catalog -- for fixtures that
    /// don't exercise `http` at all and just need a valid value to satisfy
    /// [`StageCapabilities::new`]'s required `egress` parameter. Every
    /// `app_id` is undeclared, so `http` denies every call
    /// `host_not_declared` (this stage's deny-by-default posture, see
    /// [`HttpEgressCatalog`]'s doc). Tests exercising a granted call build
    /// their own guard via [`caps_with_egress_rule`] instead.
    pub(super) fn test_egress() -> Arc<EgressGuard> {
        Arc::new(EgressGuard::new(
            Arc::new(ReqwestTransport::new()),
            test_egress_limits(),
            HttpEgressCatalog::new(),
            test_egress_metrics(),
            bundle_host_http::egress::boxed(StaticFlag(true)),
        ))
    }

    /// The default fixture: [`test_egress`] (an empty catalog, so every
    /// `http` call denies `host_not_declared` once the gate has already
    /// granted the classified permission) plus a [`permissive_gate`].
    /// Kill switch `waddles.disable-bundle-community-config`: OFF/unset serves config, ON adds none.
    #[tokio::test]
    async fn get_context_config_kill_switch_both_states() {
        use hub_client::bundle_config::{
            BundleConfigCache, CacheConfig, ConfigKey, StaticConfigSource, StaticLiveGate,
        };
        let src = Arc::new(StaticConfigSource::new());
        src.set(
            ConfigKey::new(10, 7, "penguintechinc.waddles.fixture-bot-commands-default"),
            3,
            r#"{"x":1}"#,
        );
        for (live, expect) in [(true, true), (false, false)] {
            let cache = Arc::new(BundleConfigCache::new(
                Arc::clone(&src) as Arc<dyn hub_client::bundle_config::ConfigSource>,
                None,
                CacheConfig::default(),
            ));
            cache.set_gate(Arc::new(StaticLiveGate(live)));
            let h = caps()
                .with_verified_scope(Some((10, 7)))
                .with_bundle_config(Some(Arc::clone(&cache)));
            let mut ctx = h.handle_context().expect("context");
            h.attach_config_json(&mut ctx).await;
            assert_eq!(ctx.get("config_json").is_some(), expect);
            assert_eq!(cache.len() == 1, expect, "disabled switch must not load");
        }
    }

    /// Live community config rides `get-context` only for the verified envelope scope.
    #[tokio::test]
    async fn get_context_carries_live_community_config_only_for_the_verified_scope() {
        use hub_client::bundle_config::{
            BundleConfigCache, CacheConfig, ConfigKey, StaticConfigSource,
        };
        let src = Arc::new(StaticConfigSource::new());
        src.set(
            ConfigKey::new(10, 7, "penguintechinc.waddles.fixture-bot-commands-default"),
            3,
            r#"{"default_duration_minutes":45}"#,
        );
        let cache = Arc::new(BundleConfigCache::new(src, None, CacheConfig::default()));
        let with = caps()
            .with_verified_scope(Some((10, 7)))
            .with_bundle_config(Some(Arc::clone(&cache)));
        let mut ctx = with.handle_context().expect("context");
        with.attach_config_json(&mut ctx).await;
        assert_eq!(ctx["config_json"], r#"{"default_duration_minutes":45}"#);

        // No verified scope (legacy envelope): no config, never another scope's.
        let unverified = caps().with_bundle_config(Some(Arc::clone(&cache)));
        let mut ctx = unverified.handle_context().expect("context");
        unverified.attach_config_json(&mut ctx).await;
        assert!(ctx.get("config_json").is_none());

        // Another community of the same tenant has no entry: hub-api refuses -> loud empty `{}`.
        let other = caps()
            .with_verified_scope(Some((10, 8)))
            .with_bundle_config(Some(cache));
        let mut ctx = other.handle_context().expect("context");
        other.attach_config_json(&mut ctx).await;
        assert_eq!(ctx["config_json"], "{}");
    }

    /// Without a cache (hub-api not configured) `get-context` is unchanged.
    #[tokio::test]
    async fn get_context_has_no_config_json_without_a_cache() {
        let c = caps().with_verified_scope(Some((10, 7)));
        let mut ctx = c.handle_context().expect("context");
        c.attach_config_json(&mut ctx).await;
        assert!(ctx.get("config_json").is_none());
    }

    /// Fake replica source: answers `community 7 of tenant 10`, errors for community 9.
    struct PubIds;

    #[async_trait::async_trait]
    impl bundle_config_db::community_public_id::PublicIdSource for PubIds {
        async fn fetch(&self, tenant_id: i64, community_id: i64) -> Result<Option<String>, String> {
            match (tenant_id, community_id) {
                (10, 7) => Ok(Some("0B6B0A52-5F0E-4F6A-9A39-1B6A3D6D9F01".into())),
                (_, 9) => Err("connection".into()),
                _ => Ok(None),
            }
        }
    }

    fn pub_ids() -> Arc<bundle_config_db::community_public_id::CommunityPublicIds> {
        Arc::new(
            bundle_config_db::community_public_id::CommunityPublicIds::new(
                Arc::new(PubIds),
                bundle_config_db::community_public_id::CacheConfig::default(),
            ),
        )
    }

    /// `get-context` carries the community's PUBLIC UUID only for the verified scope, and the
    /// key stays absent (never the numeric id) on a miss, an error, or without a verified scope.
    #[tokio::test]
    async fn get_context_carries_community_public_id_only_when_resolved() {
        let key = bundle_config_db::community_public_id::CONTEXT_KEY;
        let ok = caps()
            .with_verified_scope(Some((10, 7)))
            .with_community_public_ids(Some(pub_ids()));
        let mut ctx = ok.handle_context().expect("context");
        ok.attach_community_public_id(&mut ctx).await;
        assert_eq!(ctx[key], "0b6b0a52-5f0e-4f6a-9a39-1b6a3d6d9f01");
        assert_ne!(ctx[key], serde_json::json!(7));

        for scope in [
            Some((10, 8)),
            Some((10, 9)),
            Some((10, 0)),
            Some((0, 7)),
            None,
        ] {
            let c = caps()
                .with_verified_scope(scope)
                .with_community_public_ids(Some(pub_ids()));
            let mut ctx = c.handle_context().expect("context");
            c.attach_community_public_id(&mut ctx).await;
            assert!(ctx.get(key).is_none(), "{scope:?}");
        }
        // No cache installed anywhere: absent, no panic.
        let none = caps().with_verified_scope(Some((10, 7)));
        let mut ctx = none.handle_context().expect("context");
        none.attach_community_public_id(&mut ctx).await;
        assert!(ctx.get(key).is_none());
    }

    /// A v3 envelope's verified ids reach `get-context`; without them the
    /// numeric keys are absent (a v2 guest fails closed).
    #[test]
    fn get_context_carries_verified_scope_only_when_supplied() {
        let with = caps().with_verified_scope(Some((10, 7)));
        let ctx = with.handle_context().expect("context");
        assert_eq!(ctx["tenant_id"], 10);
        assert_eq!(ctx["community_id"], 7);
        let without = caps().handle_context().expect("context");
        assert!(without.get("tenant_id").is_none() && without.get("community_id").is_none());
    }

    #[tokio::test]
    async fn context_exposes_only_the_verified_retry_identity() {
        let event = penguin_spine::PlatformEvent {
            platform: "twitch".into(),
            event_type: "chat.message".into(),
            actor: Some("platform-actor".into()),
            payload: serde_json::json!({"text":"!roll", "message_id":"untrusted"})
                .as_object()
                .cloned()
                .unwrap(),
            occurred_at: "2026-11-07T00:00:00Z".into(),
            source: None,
        };
        let id = "6f1c0a52-9d3e-4b7a-8c10-2e5d7f9a1b34";
        for _ in 0..2 {
            let mut handler = caps();
            handler.invocation_identity = Some(Arc::new(
                InvocationIdentity::for_untokenized_event(&event).with_event_id(id),
            ));
            let ctx = handler
                .handle(call(
                    CapabilityKind::Context,
                    "get",
                    serde_json::json!({"message_id":"guest-spoof"}),
                ))
                .await
                .unwrap();
            assert_eq!(ctx["message_id"], id);
        }
        assert!(caps().handle_context().unwrap().get("message_id").is_none());
    }

    /// `web_base_url` normalisation: https (or dev http), trimmed, no trailing slash; else None.
    #[test]
    fn web_base_url_is_normalised_or_omitted() {
        for (raw, want) in [
            (
                Some("https://app.example.org"),
                Some("https://app.example.org"),
            ),
            (
                Some("  https://app.example.org/// "),
                Some("https://app.example.org"),
            ),
            (
                Some("http://localhost:8080/"),
                Some("http://localhost:8080"),
            ),
            (
                Some("https://app.example.org/sub"),
                Some("https://app.example.org/sub"),
            ),
        ] {
            assert_eq!(normalize_web_base_url(raw).as_deref(), want, "{raw:?}");
        }
        for bad in [
            None,
            Some(""),
            Some("   "),
            Some("ftp://x.example"),
            Some("javascript:1"),
            Some("https://"),
            Some("https:///x"),
            Some("app.example.org"),
            Some("https://a b.example"),
        ] {
            assert_eq!(normalize_web_base_url(bad), None, "{bad:?}");
        }
    }

    /// The bundle context carries `web_base_url` only when the platform configured one.
    #[test]
    fn get_context_carries_web_base_url_only_when_set() {
        let h = caps();
        let with = h
            .handle_context_with_base(Some("https://app.example.org/"))
            .expect("context");
        assert_eq!(with["web_base_url"], "https://app.example.org");
        for unset in [None, Some(""), Some("ftp://nope")] {
            let ctx = h.handle_context_with_base(unset).expect("context");
            assert!(ctx.get("web_base_url").is_none(), "{unset:?}");
        }
    }

    fn caps() -> StageCapabilities {
        StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            test_egress(),
            permissive_gate(),
        )
    }

    /// A [`StageCapabilities`] whose `egress` catalog declares exactly one
    /// `(host, methods)` entry for `penguintechinc.waddles.fixture-bot-commands-default`, gated by
    /// `gate`.
    fn caps_with_egress_rule_and_gate(
        host: &str,
        methods: &[&str],
        gate: Arc<CapabilityGate>,
    ) -> StageCapabilities {
        let catalog = HttpEgressCatalog::new();
        catalog.update(
            "penguintechinc.waddles.fixture-bot-commands-default",
            EgressRuleRow::from_legacy_patterns(
                vec![(
                    host.to_string(),
                    methods.iter().map(|m| m.to_string()).collect(),
                )],
                None,
                HashMap::new(),
            ),
        );
        let egress = Arc::new(EgressGuard::new(
            Arc::new(ReqwestTransport::new()),
            test_egress_limits(),
            catalog,
            test_egress_metrics(),
            bundle_host_http::egress::boxed(StaticFlag(true)),
        ));
        StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            egress,
            gate,
        )
    }

    /// A [`StageCapabilities`] whose `egress` catalog declares exactly one
    /// `(host, methods)` entry for `penguintechinc.waddles.fixture-bot-commands-default`, gated by
    /// [`permissive_gate`] (same rationale as [`caps`]).
    fn caps_with_egress_rule(host: &str, methods: &[&str]) -> StageCapabilities {
        caps_with_egress_rule_and_gate(host, methods, permissive_gate())
    }

    /// [`permissive_gate`] plus an explicit instance-policy override
    /// allowing `net.http.private-ip` (deny-by-default instance-wide, see
    /// `bundle_capability_gate::instance_policy`'s module doc) -- isolates
    /// the `http_denies_a_declared_host_that_is_actually_a_private_ip` test
    /// to proving [`EgressGuard`]'s own SSRF address check, not the gate's
    /// separate (and separately tested, `bundle_capability_gate::gate`'s
    /// own suite) instance-policy denial.
    fn permissive_gate_with_private_ip_allowed() -> Arc<CapabilityGate> {
        let snapshot = bundle_capability_gate::InMemoryGrantSnapshot::new();
        snapshot.set(
            bundle_capability_gate::GrantScopeKey {
                tenant_id: 0,
                community_id: 0,
                app_id: "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
                app_version: 0,
            },
            bundle_capability_gate::GrantSet {
                permission_snapshot_hash: "test".to_string(),
                grants: std::collections::HashMap::from([(
                    "net.http.private-ip:10.0.0.5".to_string(),
                    bundle_capability_gate::GrantedPermission {
                        permission_id: "net.http.private-ip:10.0.0.5".to_string(),
                        params: serde_json::json!({}),
                    },
                )]),
            },
        );
        let instance_policy = bundle_capability_gate::InMemoryInstancePolicySnapshot::new();
        instance_policy.set(
            bundle_capability_gate::PermissionFamily::NetHttpPrivateIp,
            bundle_capability_gate::InstanceAction::Allow,
        );
        Arc::new(CapabilityGate::new(
            Arc::new(snapshot),
            Arc::new(bundle_capability_gate::InMemoryMembership::new()),
            Arc::new(bundle_capability_gate::InMemoryQuotaLedger::new()),
            Arc::new(instance_policy),
        ))
    }

    fn caps_denied() -> StageCapabilities {
        StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            test_egress(),
            deny_all_gate(),
        )
    }

    fn caps_denied_with_kv() -> StageCapabilities<FakeKvBackend> {
        StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            test_egress(),
            deny_all_gate(),
        )
        .with_kv(
            FakeKvBackend::default(),
            Arc::new(bundle_host_kv::CapabilitySnapshot::new()),
        )
    }

    /// Grants `storage.kv` to `"penguintechinc.waddles.fixture-bot-commands-default"` -- the
    /// `app_id` every `caps()`/`call()` helper in this module uses -- so
    /// every existing `kv_*` test below (testing `handle_kv`'s argument
    /// parsing/error mapping, not the gate itself) is unaffected by the
    /// "undeclared means denied" default.
    /// `kv_call_is_denied_when_storage_kv_is_undeclared` below is the one
    /// test exercising an ungranted app.
    fn caps_with_kv() -> StageCapabilities<FakeKvBackend> {
        caps_with_kv_and_capabilities(&["penguintechinc.waddles.fixture-bot-commands-default"])
    }

    fn caps_with_kv_and_capabilities(granted_app_ids: &[&str]) -> StageCapabilities<FakeKvBackend> {
        let snapshot = bundle_host_kv::CapabilitySnapshot::new();
        for app_id in granted_app_ids {
            snapshot.update(
                *app_id,
                [bundle_host_kv::authorize::KV_PERMISSION_ID.to_string()],
            );
        }
        StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            test_egress(),
            permissive_gate(),
        )
        .with_kv(FakeKvBackend::default(), std::sync::Arc::new(snapshot))
    }

    /// A gate with a grant seeded under a specific, non-zero `app_version`
    /// -- models `source_supervisor::resolve_binding_app_version`'s real
    /// resolved value (never the `0` interim placeholder
    /// `run_binding_consumer` used to hardcode).
    fn gate_seeded_at_version(app_version: i64) -> Arc<CapabilityGate> {
        let snapshot = bundle_capability_gate::InMemoryGrantSnapshot::new();
        snapshot.set(
            bundle_capability_gate::GrantScopeKey {
                tenant_id: 7,
                community_id: 3,
                app_id: "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
                app_version,
            },
            bundle_capability_gate::GrantSet {
                permission_snapshot_hash: "test".to_string(),
                grants: std::collections::HashMap::from([(
                    "storage.kv".to_string(),
                    bundle_capability_gate::GrantedPermission {
                        permission_id: "storage.kv".to_string(),
                        params: serde_json::json!({}),
                    },
                )]),
            },
        );
        Arc::new(CapabilityGate::new(
            Arc::new(snapshot),
            Arc::new(bundle_capability_gate::InMemoryMembership::new()),
            Arc::new(bundle_capability_gate::InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        ))
    }

    /// Regression (gh-433): a source-binding invocation carrying the
    /// resolved `app_version` (`source_supervisor::
    /// resolve_binding_app_version`'s real value) is ALLOWED by a grant
    /// seeded under that same version.
    #[tokio::test]
    async fn source_binding_invocation_with_the_resolved_app_version_is_allowed_by_a_seeded_grant()
    {
        let kv_capabilities = bundle_host_kv::CapabilitySnapshot::new();
        kv_capabilities.update(
            "penguintechinc.waddles.fixture-bot-commands-default",
            [bundle_host_kv::authorize::KV_PERMISSION_ID.to_string()],
        );
        let caps = StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            7,
            3,
            42,
            test_egress(),
            gate_seeded_at_version(42),
        )
        .with_kv(FakeKvBackend::default(), Arc::new(kv_capabilities));
        caps.handle(call(
            CapabilityKind::Kv,
            "get",
            serde_json::json!({"key": "k"}),
        ))
        .await
        .expect("a grant seeded under the resolved app_version allows the call");
    }

    /// Regression (gh-433): an unresolvable/mismatched `app_version` --
    /// modeled as a scope carrying a different version than any seeded
    /// grant -- is DENIED, never silently authorized under the wrong
    /// version's permissions.
    #[tokio::test]
    async fn source_binding_invocation_with_an_unresolved_app_version_is_denied() {
        let caps = StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            7,
            3,
            999,
            test_egress(),
            gate_seeded_at_version(42),
        )
        .with_kv(
            FakeKvBackend::default(),
            Arc::new(bundle_host_kv::CapabilitySnapshot::new()),
        );
        let err = caps
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "not_granted");
    }

    /// Builds a `tool.call` authorize outcome through `caps.gate_scope()`
    /// against a gate holding a tool grant seeded under `grant_version`.
    fn authorize_tool_call_at(
        caps_version: i64,
        grant_version: i64,
    ) -> Result<(), bundle_capability_gate::Denied> {
        use bundle_capability_gate::resource::{ToolAccess, ToolCallTarget};
        use bundle_capability_gate::{
            GrantScopeKey, GrantSet, GrantedPermission, PermissionId, ResourceRef,
        };
        let id = PermissionId::ToolCall {
            target: "svc.target".to_string(),
            tool: "do_thing".to_string(),
        };
        let snapshot = bundle_capability_gate::InMemoryGrantSnapshot::new();
        snapshot.set(
            GrantScopeKey {
                tenant_id: 7,
                community_id: 3,
                app_id: "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
                app_version: grant_version,
            },
            GrantSet {
                permission_snapshot_hash: "test".to_string(),
                grants: std::collections::HashMap::from([(
                    id.canonical_id(),
                    GrantedPermission {
                        permission_id: id.canonical_id(),
                        params: serde_json::json!({}),
                    },
                )]),
            },
        );
        let gate = CapabilityGate::new(
            Arc::new(snapshot),
            Arc::new(bundle_capability_gate::InMemoryMembership::new()),
            Arc::new(bundle_capability_gate::InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        );
        let caps: StageCapabilities<FakeKvBackend> = StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            7,
            3,
            caps_version,
            test_egress(),
            permissive_gate(),
        );
        gate.authorize(
            &caps.gate_scope(),
            id,
            ResourceRef::ToolScoped(ToolCallTarget {
                target_app_id: "svc.target".to_string(),
                tool: "do_thing".to_string(),
                access: ToolAccess::Write,
            }),
        )
        .map(|_| ())
    }

    /// Bundle-MCP-tools P2 T5: a tool.call grant issued for the REAL
    /// `app_versions.id` N authorizes under N.
    #[test]
    fn tool_call_grant_for_version_n_authorizes_under_n() {
        authorize_tool_call_at(42, 42).expect("grant pinned to 42 allows scope 42");
    }

    /// The fail-closed `0` sentinel (unresolved version) and a stale
    /// version never authorize a tool.call grant pinned to the real id.
    #[test]
    fn tool_call_grant_fails_closed_on_zero_or_stale_version() {
        for v in [0, 41] {
            assert_eq!(
                authorize_tool_call_at(v, 42).unwrap_err(),
                bundle_capability_gate::Denied::NotGranted,
                "version {v} must not match a grant pinned to 42"
            );
        }
    }

    /// A minimal in-memory [`KvBackend`] fake, mirroring
    /// `bundle_host_kv::backend::fake::FakeBackend`'s semantics (that one
    /// is crate-private to `bundle_host_kv`, so `handle_kv`'s own
    /// argument-parsing/error-mapping is exercised here against a fresh,
    /// independent implementation of the public `KvBackend` trait -- no
    /// live Valkey server needed for this module's own tests). Identical
    /// to `core/svc_action::capabilities::tests::FakeKvBackend`.
    #[derive(Default)]
    struct FakeKvBackend {
        data: std::sync::Mutex<std::collections::HashMap<String, Vec<u8>>>,
        counts: std::sync::Mutex<std::collections::HashMap<String, u64>>,
    }

    impl KvBackend for FakeKvBackend {
        fn get<'a>(
            &'a self,
            data_key: &'a str,
        ) -> bundle_host_kv::BoxFuture<'a, Result<Option<Vec<u8>>, String>> {
            let value = self.data.lock().unwrap().get(data_key).cloned();
            Box::pin(async move { Ok(value) })
        }

        fn set_with_quota<'a>(
            &'a self,
            data_key: &'a str,
            count_key: &'a str,
            _legacy_count_key: &'a str,
            value: &'a [u8],
            _ttl_seconds: u32,
            max_keys: u64,
        ) -> bundle_host_kv::BoxFuture<'a, Result<bundle_host_kv::QuotaOutcome<()>, String>>
        {
            let mut data = self.data.lock().unwrap();
            let existed = data.contains_key(data_key);
            if !existed {
                let mut counts = self.counts.lock().unwrap();
                let count = *counts.get(count_key).unwrap_or(&0);
                if count >= max_keys {
                    return Box::pin(
                        async move { Ok(bundle_host_kv::QuotaOutcome::QuotaExceeded) },
                    );
                }
                counts.insert(count_key.to_string(), count + 1);
            }
            data.insert(data_key.to_string(), value.to_vec());
            Box::pin(async move { Ok(bundle_host_kv::QuotaOutcome::Admitted(())) })
        }

        fn delete<'a>(
            &'a self,
            data_key: &'a str,
            count_key: &'a str,
            _legacy_count_key: &'a str,
        ) -> bundle_host_kv::BoxFuture<'a, Result<bool, String>> {
            let existed = self.data.lock().unwrap().remove(data_key).is_some();
            if existed {
                let mut counts = self.counts.lock().unwrap();
                let count = *counts.get(count_key).unwrap_or(&0);
                counts.insert(count_key.to_string(), count.saturating_sub(1));
            }
            Box::pin(async move { Ok(existed) })
        }

        fn increment_with_quota<'a>(
            &'a self,
            data_key: &'a str,
            count_key: &'a str,
            _legacy_count_key: &'a str,
            delta: i64,
            _ttl_seconds: u32,
            max_keys: u64,
        ) -> bundle_host_kv::BoxFuture<'a, Result<bundle_host_kv::QuotaOutcome<i64>, String>>
        {
            let mut data = self.data.lock().unwrap();
            let existed = data.contains_key(data_key);
            if !existed {
                let mut counts = self.counts.lock().unwrap();
                let count = *counts.get(count_key).unwrap_or(&0);
                if count >= max_keys {
                    return Box::pin(
                        async move { Ok(bundle_host_kv::QuotaOutcome::QuotaExceeded) },
                    );
                }
                counts.insert(count_key.to_string(), count + 1);
            }
            let current = data
                .get(data_key)
                .and_then(|v| std::str::from_utf8(v).ok())
                .and_then(|s| s.parse::<i64>().ok())
                .unwrap_or(0);
            let new_value = current + delta;
            data.insert(data_key.to_string(), new_value.to_string().into_bytes());
            Box::pin(async move { Ok(bundle_host_kv::QuotaOutcome::Admitted(new_value)) })
        }

        fn increment_rate<'a>(
            &'a self,
            _rate_key: &'a str,
            _window_seconds: u64,
        ) -> bundle_host_kv::BoxFuture<'a, Result<u64, String>> {
            // Unbounded in this fake -- `handle_kv`'s own rate limit is
            // `bundle_host_kv::KvHost`'s responsibility, already covered by
            // that crate's own tests; this module only needs to prove its
            // argument parsing/error mapping, not re-prove the limiter.
            Box::pin(async move { Ok(1) })
        }

        fn reconcile_count_if_missing<'a>(
            &'a self,
            _count_key: &'a str,
            _data_scan_pattern: &'a str,
            _lock_key: &'a str,
            _lock_ttl_ms: u64,
            _scan_limit: u64,
        ) -> bundle_host_kv::BoxFuture<'a, Result<bundle_host_kv::ReconcileOutcome, String>>
        {
            // Always "already present" -- the eviction self-heal path is
            // `bundle_host_kv`'s own responsibility, covered by that
            // crate's tests; this module only needs argument parsing/error
            // mapping.
            Box::pin(async move { Ok(bundle_host_kv::ReconcileOutcome::AlreadyPresent) })
        }
    }

    fn call(capability: CapabilityKind, op: &str, args: serde_json::Value) -> HostCallBody {
        HostCallBody {
            app_id: "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            capability,
            op: op.to_string(),
            args,
            call_id: 1,
        }
    }

    fn mock_db_wiring(flag_on: bool) -> DbWiring {
        let conn = sea_orm::MockDatabase::new(sea_orm::DatabaseBackend::Postgres).into_connection();
        DbWiring {
            v2: DbV2Wiring {
                host: Arc::new(bundle_host_db::v2::DbV2Host::new(
                    bundle_host_db::v2::PostgresV2Backend::new(conn.clone()),
                )),
                registry: Arc::new(bundle_host_db::v2::SchemaRegistryV2::new()),
                capabilities: Arc::new(DbCapabilitySnapshot::new()),
            },
            host: Arc::new(DbHost::new(bundle_host_db::PostgresBackend::new(conn))),
            schemas: Arc::new(SchemaCache::new()),
            capabilities: Arc::new(DbCapabilitySnapshot::new()),
            flag: Arc::new(crate::license::test_support::FixedGate(flag_on)),
        }
    }

    #[tokio::test]
    async fn db_v2_ops_are_not_implemented_when_unwired_and_disabled_when_flag_off() {
        let capabilities = caps();
        let err = capabilities
            .handle_db_v2(&call(
                CapabilityKind::Db,
                "db2.query",
                serde_json::json!({"table": "events", "limit": 5}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "not_implemented");

        let off = caps().with_db(mock_db_wiring(false));
        let err = off
            .handle_db_v2(&call(
                CapabilityKind::Db,
                "db2.query",
                serde_json::json!({}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "feature_disabled");
    }

    #[tokio::test]
    async fn db_v2_dispatch_routes_db2_ops_and_fails_loud_on_bad_ones() {
        let on = caps().with_db(mock_db_wiring(true));
        // routed through `dispatch` (not the v1 handler): no v2 tables are
        // provisioned for this app, so it is an explicit invalid_table -- and it
        // never touches the (mock) database.
        let err = on
            .dispatch(call(
                CapabilityKind::Db,
                "db2.get",
                serde_json::json!({"table": "events", "row_id": "00000000-0000-0000-0000-000000000000"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "invalid_table");
        let err = on
            .dispatch(call(CapabilityKind::Db, "db2.drop", serde_json::json!({})))
            .await
            .unwrap_err();
        assert_eq!(err.code, "unknown_op");
        let err = on
            .dispatch(call(
                CapabilityKind::Db,
                "db2.get",
                serde_json::json!({"table": 5}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "invalid_args");
    }

    #[tokio::test]
    async fn kv_v2_ops_fail_loud_on_a_backend_without_v2_support() {
        let c = caps_with_kv();
        for (op, args) in [
            ("get_versioned", serde_json::json!({"key": "k"})),
            (
                "cas",
                serde_json::json!({"key": "k", "expected_version": 0, "value": [1], "ttl_seconds": 0}),
            ),
            (
                "delete_if",
                serde_json::json!({"key": "k", "expected_version": 1}),
            ),
            ("list", serde_json::json!({"prefix": "", "limit": 5})),
        ] {
            let err = c
                .handle_kv(&call(CapabilityKind::Kv, op, args))
                .await
                .unwrap_err();
            assert_eq!(err.code, "backend", "{op}");
            assert!(
                err.message.contains("not supported"),
                "{op}: {}",
                err.message
            );
        }
        let err = c
            .handle_kv(&call(
                CapabilityKind::Kv,
                "cas",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "invalid_args");
    }

    #[tokio::test]
    async fn db_capability_denies_not_implemented_when_never_wired() {
        let capabilities = caps();
        let err = capabilities
            .handle_db(&call(
                CapabilityKind::Db,
                "get",
                serde_json::json!({"row_id": "x"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "not_implemented");
    }

    #[tokio::test]
    async fn db_capability_denies_feature_disabled_when_flag_is_off() {
        let capabilities = caps().with_db(mock_db_wiring(false));
        let err = capabilities
            .handle_db(&call(
                CapabilityKind::Db,
                "get",
                serde_json::json!({"row_id": "x"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "feature_disabled");
    }

    #[tokio::test]
    async fn db_capability_denies_no_table_when_flag_on_but_unprovisioned() {
        let capabilities = caps().with_db(mock_db_wiring(true));
        capabilities.db.as_ref().unwrap().capabilities.update(
            "penguintechinc.waddles.fixture-bot-commands-default",
            ["storage.tables".to_string()],
        );
        let err = capabilities
            .handle_db(&call(
                CapabilityKind::Db,
                "get",
                serde_json::json!({"row_id": "00000000-0000-0000-0000-000000000000"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "no_table");
    }

    #[tokio::test]
    async fn db_capability_rejects_an_unknown_op() {
        let capabilities = caps().with_db(mock_db_wiring(true));
        let err = capabilities
            .handle_db(&call(CapabilityKind::Db, "truncate", serde_json::json!({})))
            .await
            .unwrap_err();
        assert_eq!(err.code, "unknown_op");
    }

    #[tokio::test]
    async fn db_capability_rejects_missing_row_id_for_get() {
        let capabilities = caps().with_db(mock_db_wiring(true));
        let err = capabilities
            .handle_db(&call(CapabilityKind::Db, "get", serde_json::json!({})))
            .await
            .unwrap_err();
        assert_eq!(err.code, "invalid_args");
    }

    #[tokio::test]
    async fn db_capability_query_op_denies_no_table_when_unprovisioned() {
        // `query` is dispatched the same as insert/get/update/delete at
        // this untyped op layer -- proves the new arm actually reaches
        // `DbHost::query` (resolve-then-authorize denies `no_table` here,
        // same as every other op against an unprovisioned schema) rather
        // than falling through to `unknown_op`.
        let capabilities = caps().with_db(mock_db_wiring(true));
        capabilities.db.as_ref().unwrap().capabilities.update(
            "penguintechinc.waddles.fixture-bot-commands-default",
            ["storage.tables".to_string()],
        );
        let err = capabilities
            .handle_db(&call(
                CapabilityKind::Db,
                "query",
                serde_json::json!({"limit": 10, "offset": 0}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "no_table");
    }

    #[tokio::test]
    async fn db_capability_query_op_defaults_limit_and_offset_when_omitted() {
        // No `limit`/`offset` in args must not be `invalid_args` -- both
        // are optional, defaulting to MAX_QUERY_LIMIT/0 respectively.
        let capabilities = caps().with_db(mock_db_wiring(true));
        let err = capabilities
            .handle_db(&call(CapabilityKind::Db, "query", serde_json::json!({})))
            .await
            .unwrap_err();
        // Not `invalid_args` -- both args are optional and were accepted;
        // this app simply never declared `storage.tables`
        // (`DbHost::resolve_and_authorize` maps a denied authorize() to
        // `DbError::InvalidColumn`, whose `code()` is `"invalid_column"`).
        assert_eq!(err.code, "invalid_column");
    }

    #[test]
    fn parse_order_by_is_none_when_absent_or_null() {
        assert!(parse_order_by(&serde_json::json!({})).unwrap().is_none());
        assert!(parse_order_by(&serde_json::json!({"order_by": null}))
            .unwrap()
            .is_none());
    }

    #[test]
    fn parse_order_by_parses_random() {
        let order_by = parse_order_by(&serde_json::json!({"order_by": {"random": true}}))
            .unwrap()
            .unwrap();
        assert_eq!(order_by, bundle_host_db::OrderBy::Random);
    }

    #[test]
    fn parse_order_by_parses_column_and_direction() {
        let order_by = parse_order_by(
            &serde_json::json!({"order_by": {"column": "score", "descending": true}}),
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            order_by,
            bundle_host_db::OrderBy::Column {
                name: "score".to_string(),
                descending: true,
            }
        );
    }

    #[test]
    fn parse_order_by_column_defaults_descending_to_false() {
        let order_by = parse_order_by(&serde_json::json!({"order_by": {"column": "score"}}))
            .unwrap()
            .unwrap();
        assert_eq!(
            order_by,
            bundle_host_db::OrderBy::Column {
                name: "score".to_string(),
                descending: false,
            }
        );
    }

    #[test]
    fn parse_order_by_rejects_a_malformed_order_by() {
        let err = parse_order_by(&serde_json::json!({"order_by": "not-an-object"})).unwrap_err();
        assert_eq!(err.code, "invalid_args");
    }

    #[tokio::test]
    async fn db_capability_query_op_accepts_order_by_random() {
        // Proves `order_by` actually reaches `DbHost::query` through the
        // untyped op layer (denied `no_table`, same as every other query
        // test above, rather than `invalid_args`).
        let capabilities = caps().with_db(mock_db_wiring(true));
        capabilities.db.as_ref().unwrap().capabilities.update(
            "penguintechinc.waddles.fixture-bot-commands-default",
            ["storage.tables".to_string()],
        );
        let err = capabilities
            .handle_db(&call(
                CapabilityKind::Db,
                "query",
                serde_json::json!({"limit": 1, "order_by": {"random": true}}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "no_table");
    }

    #[test]
    fn sanitize_bundle_log_message_strips_crlf_and_control_characters() {
        assert_eq!(
            sanitize_bundle_log_message("line1\r\nline2\tafter-tab"),
            "line1line2after-tab"
        );
    }

    #[test]
    fn sanitize_bundle_log_message_redacts_an_email_shaped_value() {
        let sanitized = sanitize_bundle_log_message("user@example.com logged in");
        assert!(!sanitized.contains("user@example.com"));
        assert!(sanitized.starts_with("[email]@example.com"));
    }

    #[test]
    fn sanitize_bundle_log_message_truncates_to_the_length_cap() {
        let huge = "a".repeat(MAX_BUNDLE_LOG_MESSAGE_LEN + 500);
        let sanitized = sanitize_bundle_log_message(&huge);
        assert_eq!(sanitized.chars().count(), MAX_BUNDLE_LOG_MESSAGE_LEN);
    }

    #[tokio::test]
    async fn clock_now_millis_returns_a_positive_integer() {
        let result = caps()
            .handle(call(
                CapabilityKind::Clock,
                "now-millis",
                serde_json::json!({}),
            ))
            .await
            .expect("clock succeeds");
        assert!(result.as_u64().unwrap() > 0);
    }

    #[tokio::test]
    async fn clock_now_rfc3339_returns_a_z_suffixed_string() {
        let result = caps()
            .handle(call(
                CapabilityKind::Clock,
                "now-rfc3339",
                serde_json::json!({}),
            ))
            .await
            .expect("clock succeeds");
        assert!(result.as_str().unwrap().ends_with('Z'));
    }

    #[tokio::test]
    async fn clock_monotonic_nanos_is_non_decreasing_across_two_calls() {
        let c = caps();
        let first = c
            .handle(call(
                CapabilityKind::Clock,
                "monotonic-nanos",
                serde_json::json!({}),
            ))
            .await
            .expect("clock succeeds")
            .as_u64()
            .unwrap();
        let second = c
            .handle(call(
                CapabilityKind::Clock,
                "monotonic-nanos",
                serde_json::json!({}),
            ))
            .await
            .expect("clock succeeds")
            .as_u64()
            .unwrap();
        assert!(second >= first);
    }

    #[tokio::test]
    async fn clock_unknown_op_is_denied() {
        let err = caps()
            .handle(call(CapabilityKind::Clock, "bogus", serde_json::json!({})))
            .await
            .unwrap_err();
        assert_eq!(err.code, "unknown_op");
    }

    /// Builds an isolated OTel harness plus a `StageMetrics` on it, so a
    /// test reads back exactly the host calls made through the capability
    /// set it injects the metrics into.
    fn isolated_metrics() -> (
        crate::stage_metrics::test_support::Harness,
        Arc<StageMetrics>,
    ) {
        let harness = crate::stage_metrics::test_support::Harness::new();
        let metrics = Arc::new(StageMetrics::new(&harness.meter()));
        (harness, metrics)
    }

    #[tokio::test]
    async fn host_calls_are_timed_per_capability_op_and_result() {
        let (h, metrics) = isolated_metrics();
        let c = caps().with_stage_metrics(metrics);

        c.handle(call(
            CapabilityKind::Clock,
            "now-rfc3339",
            serde_json::json!({}),
        ))
        .await
        .expect("clock succeeds");
        c.handle(call(
            CapabilityKind::Clock,
            "now-rfc3339",
            serde_json::json!({}),
        ))
        .await
        .expect("clock succeeds");
        c.handle(call(CapabilityKind::Context, "get", serde_json::json!({})))
            .await
            .expect("context succeeds");
        // An unknown clock op is an operational error, not a policy denial.
        c.handle(call(CapabilityKind::Clock, "bogus", serde_json::json!({})))
            .await
            .unwrap_err();
        // `relay` is hard-denied on the process stage -> a policy denial.
        c.handle(call(CapabilityKind::Relay, "send", serde_json::json!({})))
            .await
            .unwrap_err();

        let name = "waddles_host_call_latency_seconds";
        let count = |capability: &str, op: &str, result: &str| {
            h.count(
                name,
                &[
                    ("stage", "process"),
                    ("capability", capability),
                    ("op", op),
                    ("result", result),
                ],
            )
        };
        assert_eq!(count("clock", "now-rfc3339", "ok"), 2.0);
        assert_eq!(count("context", "get", "ok"), 1.0);
        assert_eq!(count("clock", "other", "error"), 1.0);
        assert_eq!(count("relay", "send", "denied"), 1.0);
        let timed = h.last(name, &[("capability", "clock"), ("op", "now-rfc3339")]);
        assert!(timed.expect("series exported").sum >= 0.0);
    }

    #[tokio::test]
    async fn a_gate_denial_is_labeled_denied_not_error() {
        let (h, metrics) = isolated_metrics();
        let c = caps_denied().with_stage_metrics(metrics);
        c.handle(call(
            CapabilityKind::Clock,
            "now-rfc3339",
            serde_json::json!({}),
        ))
        .await
        .unwrap_err();
        assert_eq!(
            h.count(
                "waddles_host_call_latency_seconds",
                &[("capability", "clock"), ("result", "denied")]
            ),
            1.0
        );
    }

    #[tokio::test]
    async fn a_hostile_op_string_never_becomes_a_label_value() {
        let (h, metrics) = isolated_metrics();
        let c = caps().with_stage_metrics(metrics);
        for i in 0..20 {
            let hostile = format!("evil-op-{i}; drop table users");
            c.handle(call(CapabilityKind::Kv, &hostile, serde_json::json!({})))
                .await
                .unwrap_err();
        }
        let points: Vec<_> = h
            .points()
            .into_iter()
            .filter(|p| p.name == "waddles_host_call_latency")
            .collect();
        assert_eq!(points.len(), 1, "20 hostile ops must fold into one series");
        assert_eq!(points[0].attrs.get("op").map(String::as_str), Some("other"));
        assert_eq!(points[0].value, 20.0);
    }

    #[tokio::test]
    async fn context_reports_scope_without_secrets() {
        let result = caps()
            .handle(call(CapabilityKind::Context, "get", serde_json::json!({})))
            .await
            .expect("context succeeds");
        assert_eq!(result["tenant"], "acme");
        assert_eq!(result["community"], "main");
        assert_eq!(
            result["app_id"],
            "penguintechinc.waddles.fixture-bot-commands-default"
        );
    }

    #[tokio::test]
    async fn log_write_at_every_level_succeeds() {
        let c = caps();
        for level in ["error", "warn", "debug", "info", "unrecognized"] {
            let result = c
                .handle(call(
                    CapabilityKind::Log,
                    "write",
                    serde_json::json!({"level": level, "message": "hello"}),
                ))
                .await
                .expect("log write succeeds");
            assert_eq!(result, serde_json::json!({}));
        }
    }

    #[tokio::test]
    async fn db_flags_capabilities_are_documented_seams() {
        // `kv` and `http` are no longer unconditional seams -- see
        // `kv_is_not_implemented_when_no_backend_was_configured` for `kv`'s
        // own (backend-unconfigured) not_implemented case, the `kv_*` tests
        // below for its fully-wired behavior, and the `http_*` tests below
        // for `http`'s gate-then-egress-guard behavior. `caps()`'s
        // `permissive_gate()` grants both `storage.tables`/`flags.read`, so
        // this proves the gate-THEN-not_implemented ordering, not a denial.
        let c = caps();
        for capability in [CapabilityKind::Db, CapabilityKind::Flags] {
            let err = c
                .handle(call(capability, "anything", serde_json::json!({})))
                .await
                .unwrap_err();
            assert_eq!(err.code, "not_implemented");
        }
    }

    // -- `http` capability (interim capability-gate: undeclared means
    // denied, `HttpEgressCatalog`'s doc) --

    /// The default fixture's catalog is empty -- every `app_id` is
    /// undeclared, so `http` denies exactly like an explicit
    /// manifest-egress miss in `svc_action`.
    #[tokio::test]
    async fn http_denies_an_undeclared_app_as_host_not_declared() {
        let err = caps()
            .handle(call(
                CapabilityKind::Http,
                "send",
                serde_json::json!({"method": "GET", "url": "https://api.example.com/"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "host_not_declared");
    }

    /// A host the app's manifest never declared is denied even when the
    /// same app *does* have other declared hosts -- declaring one host
    /// buys access to nothing else.
    #[tokio::test]
    async fn http_denies_a_non_allowlisted_host_for_a_declared_app() {
        let err = caps_with_egress_rule("api.example.com", &["GET"])
            .handle(call(
                CapabilityKind::Http,
                "send",
                serde_json::json!({"method": "GET", "url": "https://evil.example.com/"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "host_not_declared");
    }

    /// A declared host resolving to a private IP is still blocked by the
    /// guard's always-enforced SSRF address check -- declaring a host
    /// never bypasses step 6 (`bundle_host_http::egress::
    /// is_forbidden_address`'s doc).
    #[tokio::test]
    async fn http_denies_a_declared_host_that_is_actually_a_private_ip() {
        let err = caps_with_egress_rule_and_gate(
            "10.0.0.5",
            &["GET"],
            permissive_gate_with_private_ip_allowed(),
        )
        .handle(call(
            CapabilityKind::Http,
            "send",
            serde_json::json!({"method": "GET", "url": "https://10.0.0.5/"}),
        ))
        .await
        .unwrap_err();
        assert_eq!(err.code, "ssrf_blocked_address");
    }

    /// The allow path: a declared public host, reached through the real
    /// `EgressGuard` pipeline via a live local server standing in for
    /// `api.example.com` (the guard's own DNS-pinning connects to whatever
    /// `Resolver` returns -- `ReqwestTransport` here resolves the
    /// loopback listener through the OS resolver override below).
    #[tokio::test]
    async fn http_send_reaches_the_transport_for_a_declared_allowlisted_host() {
        // `EgressGuard`'s production `Resolver` is `tokio::net::
        // lookup_host`, not swappable outside this crate -- so the
        // end-to-end allow path is proven the same way
        // `bundle_host_http::egress`'s own moved test suite proves it
        // (`FakeTransport`/`TestCatalog`-equivalent), via a fresh
        // `EgressGuard` built directly rather than through `caps_with_
        // egress_rule` (which pins `ReqwestTransport`, a *real* TLS
        // client this test must not depend on network access).
        struct FakeTransport(
            Arc<std::sync::Mutex<Vec<bundle_host_http::egress::TransportRequest>>>,
        );
        impl bundle_host_http::egress::HttpTransport for FakeTransport {
            fn send<'a>(
                &'a self,
                req: bundle_host_http::egress::TransportRequest,
                _timeout: Duration,
                _max_response_bytes: usize,
            ) -> Pin<
                Box<
                    dyn Future<
                            Output = Result<
                                bundle_host_http::egress::TransportResponse,
                                HostResultError,
                            >,
                        > + Send
                        + 'a,
                >,
            > {
                self.0.lock().unwrap().push(req);
                Box::pin(async move {
                    Ok(bundle_host_http::egress::TransportResponse {
                        status: 200,
                        headers: vec![],
                        body: b"{}".to_vec(),
                        truncated: false,
                    })
                })
            }
        }

        let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
        let catalog = HttpEgressCatalog::new();
        catalog.update(
            "penguintechinc.waddles.fixture-bot-commands-default",
            EgressRuleRow::from_legacy_patterns(
                vec![("93.184.216.34".to_string(), vec!["GET".to_string()])],
                None,
                HashMap::new(),
            ),
        );
        let egress = Arc::new(EgressGuard::new(
            Arc::new(FakeTransport(Arc::clone(&seen))),
            test_egress_limits(),
            catalog,
            test_egress_metrics(),
            bundle_host_http::egress::boxed(StaticFlag(true)),
        ));
        let caps: StageCapabilities = StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            egress,
            permissive_gate(),
        );

        let result = caps
            .handle(call(
                CapabilityKind::Http,
                "send",
                serde_json::json!({"method": "GET", "url": "https://93.184.216.34/"}),
            ))
            .await
            .expect("declared public IP is permitted");
        assert_eq!(result["status"], 200);
        assert_eq!(seen.lock().unwrap().len(), 1);
    }

    /// Secret-handle substitution (connector spec condition 8) works
    /// identically through this stage's `http` capability -- the guest's
    /// own `secret_refs` name is resolved against this bundle's granted
    /// map, never handed a raw env-var name.
    #[tokio::test]
    async fn http_send_substitutes_a_granted_secret_ref_as_a_header() {
        struct FakeTransport(
            Arc<std::sync::Mutex<Vec<bundle_host_http::egress::TransportRequest>>>,
        );
        impl bundle_host_http::egress::HttpTransport for FakeTransport {
            fn send<'a>(
                &'a self,
                req: bundle_host_http::egress::TransportRequest,
                _timeout: Duration,
                _max_response_bytes: usize,
            ) -> Pin<
                Box<
                    dyn Future<
                            Output = Result<
                                bundle_host_http::egress::TransportResponse,
                                HostResultError,
                            >,
                        > + Send
                        + 'a,
                >,
            > {
                self.0.lock().unwrap().push(req);
                Box::pin(async move {
                    Ok(bundle_host_http::egress::TransportResponse {
                        status: 200,
                        headers: vec![],
                        body: b"{}".to_vec(),
                        truncated: false,
                    })
                })
            }
        }

        // SAFETY: test-process-local env var, unique name avoids
        // cross-test collisions under parallel `cargo test` execution.
        unsafe { std::env::set_var("SVC_PROCESS_EGRESS_TEST_TOKEN", "s3cr3t") };
        let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
        let catalog = HttpEgressCatalog::new();
        catalog.update(
            "penguintechinc.waddles.fixture-bot-commands-default",
            EgressRuleRow::from_legacy_patterns(
                vec![("93.184.216.34".to_string(), vec!["POST".to_string()])],
                None,
                HashMap::from([(
                    "TOKEN_REF".to_string(),
                    "SVC_PROCESS_EGRESS_TEST_TOKEN".to_string(),
                )]),
            ),
        );
        let egress = Arc::new(EgressGuard::new(
            Arc::new(FakeTransport(Arc::clone(&seen))),
            test_egress_limits(),
            catalog,
            test_egress_metrics(),
            bundle_host_http::egress::boxed(StaticFlag(true)),
        ));
        let caps: StageCapabilities = StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            egress,
            permissive_gate(),
        );

        caps.handle(call(
            CapabilityKind::Http,
            "send",
            serde_json::json!({
                "method": "POST",
                "url": "https://93.184.216.34/",
                "secret_refs": {"Authorization": "TOKEN_REF"}
            }),
        ))
        .await
        .expect("send succeeds");
        unsafe { std::env::remove_var("SVC_PROCESS_EGRESS_TEST_TOKEN") };

        let requests = seen.lock().unwrap();
        assert!(requests[0]
            .headers
            .iter()
            .any(|(k, v)| k == "Authorization" && v == "s3cr3t"));
    }

    #[tokio::test]
    async fn kv_is_not_implemented_when_no_backend_was_configured() {
        let err = caps()
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "not_implemented");
    }

    #[tokio::test]
    async fn kv_call_is_denied_when_storage_kv_is_undeclared() {
        // A configured `kv` backend, but the app's `CapabilitySnapshot`
        // grants nothing -- "undeclared means denied", distinct from
        // `kv_is_not_implemented_when_no_backend_was_configured`'s
        // "backend never configured at all" case.
        let c = caps_with_kv_and_capabilities(&[]);
        let err = c
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "backend"); // KvError::wire_code() collapse
    }

    /// Records `(level, "field=value ...")` for every tracing event while it is the default
    /// subscriber (tracing core API only -- no new dev-dependency).
    #[derive(Default, Clone)]
    struct CapturedEvents(Arc<std::sync::Mutex<Vec<(tracing::Level, String)>>>);

    struct FieldText(String);

    impl tracing::field::Visit for FieldText {
        fn record_debug(&mut self, f: &tracing::field::Field, v: &dyn std::fmt::Debug) {
            use std::fmt::Write as _;
            let _ = write!(self.0, "{}={:?} ", f.name(), v);
        }
    }

    impl tracing::Subscriber for CapturedEvents {
        fn enabled(&self, _: &tracing::Metadata<'_>) -> bool {
            true
        }
        fn new_span(&self, _: &tracing::span::Attributes<'_>) -> tracing::span::Id {
            tracing::span::Id::from_u64(1)
        }
        fn record(&self, _: &tracing::span::Id, _: &tracing::span::Record<'_>) {}
        fn record_follows_from(&self, _: &tracing::span::Id, _: &tracing::span::Id) {}
        fn event(&self, e: &tracing::Event<'_>) {
            let mut f = FieldText(String::new());
            e.record(&mut f);
            self.0.lock().unwrap().push((*e.metadata().level(), f.0));
        }
        fn enter(&self, _: &tracing::span::Id) {}
        fn exit(&self, _: &tracing::span::Id) {}
    }

    /// Regression (alpha kv outage): the guest only sees the collapsed `backend` wire error, so
    /// the host MUST log the underlying kv error kind + message at ERROR. Before this, the only
    /// trace was a bare INFO line and the real reason (`not_granted`) was invisible.
    #[tokio::test]
    async fn a_failed_kv_call_logs_the_underlying_error_kind_and_message_at_error() {
        let captured = CapturedEvents::default();
        let _guard = tracing::subscriber::set_default(captured.clone());
        let c = caps_with_kv_and_capabilities(&[]);
        let err = c
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(
            err.code, "backend",
            "the guest-visible wire error is unchanged"
        );

        let events = captured.0.lock().unwrap().clone();
        let line = events
            .iter()
            .find(|(level, line)| {
                *level == tracing::Level::ERROR && line.contains("bundle kv call failed")
            })
            .map(|(_, line)| line.clone())
            .unwrap_or_else(|| panic!("no ERROR 'bundle kv call failed' event in {events:?}"));
        assert!(line.contains("error_kind=\"not_granted\""), "{line}");
        assert!(
            line.contains("storage.kv is not declared"),
            "underlying message missing: {line}"
        );
        assert!(line.contains("stage=\"process\""), "{line}");
        assert!(line.contains("op=\"get\""), "{line}");
        assert!(
            !line.contains("\"k\""),
            "the guest key must never be logged: {line}"
        );
    }

    #[tokio::test]
    async fn kv_call_succeeds_when_storage_kv_is_declared() {
        let c =
            caps_with_kv_and_capabilities(&["penguintechinc.waddles.fixture-bot-commands-default"]);
        c.handle(call(
            CapabilityKind::Kv,
            "set",
            serde_json::json!({"key": "k", "value": [1], "ttl_seconds": 0}),
        ))
        .await
        .expect("set succeeds when storage.kv is declared");
    }

    #[tokio::test]
    async fn kv_set_then_get_round_trips_through_the_handler() {
        let c = caps_with_kv();
        c.handle(call(
            CapabilityKind::Kv,
            "set",
            serde_json::json!({"key": "counter", "value": [1, 2, 3], "ttl_seconds": 0}),
        ))
        .await
        .expect("set succeeds");

        let result = c
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "counter"}),
            ))
            .await
            .expect("get succeeds");
        assert_eq!(result["value"], serde_json::json!([1, 2, 3]));
    }

    #[tokio::test]
    async fn kv_get_of_an_absent_key_returns_a_null_value_not_an_error() {
        let c = caps_with_kv();
        let result = c
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "absent"}),
            ))
            .await
            .expect("get succeeds");
        assert_eq!(result["value"], serde_json::Value::Null);
    }

    #[tokio::test]
    async fn kv_delete_then_get_returns_null() {
        let c = caps_with_kv();
        c.handle(call(
            CapabilityKind::Kv,
            "set",
            serde_json::json!({"key": "k", "value": [9], "ttl_seconds": 0}),
        ))
        .await
        .unwrap();
        c.handle(call(
            CapabilityKind::Kv,
            "delete",
            serde_json::json!({"key": "k"}),
        ))
        .await
        .expect("delete succeeds");
        let result = c
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .expect("get succeeds");
        assert_eq!(result["value"], serde_json::Value::Null);
    }

    #[tokio::test]
    async fn kv_increment_accumulates_across_calls() {
        let c = caps_with_kv();
        let first = c
            .handle(call(
                CapabilityKind::Kv,
                "increment",
                serde_json::json!({"key": "hits", "delta": 5, "ttl_seconds": 0}),
            ))
            .await
            .expect("increment succeeds");
        assert_eq!(first["value"], serde_json::json!(5));

        let second = c
            .handle(call(
                CapabilityKind::Kv,
                "increment",
                serde_json::json!({"key": "hits", "delta": 3, "ttl_seconds": 0}),
            ))
            .await
            .expect("increment succeeds");
        assert_eq!(second["value"], serde_json::json!(8));
    }

    #[tokio::test]
    async fn kv_set_with_malformed_args_is_rejected_as_invalid_args() {
        let c = caps_with_kv();
        let err = c
            .handle(call(
                CapabilityKind::Kv,
                "set",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "invalid_args");
    }

    #[tokio::test]
    async fn kv_unknown_op_is_rejected() {
        let c = caps_with_kv();
        let err = c
            .handle(call(CapabilityKind::Kv, "bogus", serde_json::json!({})))
            .await
            .unwrap_err();
        assert_eq!(err.code, "unknown_op");
    }

    #[tokio::test]
    async fn kv_rejects_a_guest_key_that_attempts_a_namespace_escape() {
        let c = caps_with_kv();
        let err = c
            .handle(call(
                CapabilityKind::Kv,
                "set",
                serde_json::json!({"key": "other:app:data:secret", "value": [1], "ttl_seconds": 0}),
            ))
            .await
            .unwrap_err();
        // `KvError::wire_code` collapses every non-`too_large` reason to
        // `"backend"` at the host-call boundary (module doc) -- the
        // finer-grained `invalid_key` reason is what `bundle_host_kv`'s own
        // tests assert against `KvError::code()` directly.
        assert_eq!(err.code, "backend");
    }

    #[tokio::test]
    async fn relay_is_permanently_denied_never_granted_to_process() {
        let err = caps()
            .handle(call(CapabilityKind::Relay, "push", serde_json::json!({})))
            .await
            .unwrap_err();
        assert_eq!(err.code, "not_granted");
    }

    #[tokio::test]
    async fn gate_denies_kv_without_a_grant() {
        let err = caps_denied_with_kv()
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "not_granted");
    }

    #[tokio::test]
    async fn gate_denies_context_clock_log_without_a_grant() {
        for capability in [
            CapabilityKind::Context,
            CapabilityKind::Clock,
            CapabilityKind::Log,
        ] {
            let err = caps_denied()
                .handle(call(capability, "now-millis", serde_json::json!({})))
                .await
                .unwrap_err();
            assert_eq!(err.code, "not_granted");
        }
    }

    #[tokio::test]
    async fn gate_denies_http_db_flags_without_a_grant() {
        // `Http` needs a well-formed `url` arg to even reach the gate
        // (`extract_http_host` denies `invalid_args` first otherwise, module
        // doc) -- `Db`/`Flags` don't parse their args before the gate call.
        for (capability, args) in [
            (
                CapabilityKind::Http,
                serde_json::json!({"method": "GET", "url": "https://api.example.com/"}),
            ),
            (CapabilityKind::Db, serde_json::json!({})),
            (CapabilityKind::Flags, serde_json::json!({})),
        ] {
            let err = caps_denied()
                .handle(call(capability, "anything", args))
                .await
                .unwrap_err();
            assert_eq!(err.code, "not_granted");
        }
    }

    /// An undeclared permission (granted set has entries, but not the one
    /// this call needs) denies exactly like an empty grant set.
    #[tokio::test]
    async fn gate_denies_a_permission_the_app_was_never_granted() {
        let snapshot = bundle_capability_gate::InMemoryGrantSnapshot::new();
        snapshot.set(
            bundle_capability_gate::GrantScopeKey {
                tenant_id: 0,
                community_id: 0,
                app_id: "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
                app_version: 0,
            },
            bundle_capability_gate::GrantSet {
                permission_snapshot_hash: "test".to_string(),
                grants: std::collections::HashMap::from([(
                    "flags.read".to_string(),
                    bundle_capability_gate::GrantedPermission {
                        permission_id: "flags.read".to_string(),
                        params: serde_json::json!({}),
                    },
                )]),
            },
        );
        let gate = Arc::new(CapabilityGate::new(
            Arc::new(snapshot),
            Arc::new(bundle_capability_gate::InMemoryMembership::new()),
            Arc::new(bundle_capability_gate::InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        ));
        let caps = StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            test_egress(),
            gate,
        )
        .with_kv(
            FakeKvBackend::default(),
            Arc::new(bundle_host_kv::CapabilitySnapshot::new()),
        );

        let err = caps
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "not_granted");
    }

    /// Revocation mid-stream (spec SS4/SS5.3): a grant present at
    /// construction, then invalidated, denies the very next call.
    #[tokio::test]
    async fn gate_revocation_mid_stream_denies_the_next_call() {
        let key = bundle_capability_gate::GrantScopeKey {
            tenant_id: 0,
            community_id: 0,
            app_id: "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            app_version: 0,
        };
        let loader = Arc::new(bundle_capability_gate::InMemoryGrantLoader::new());
        loader.set(
            key.clone(),
            bundle_capability_gate::GrantSet {
                permission_snapshot_hash: "v1".to_string(),
                grants: std::collections::HashMap::from([(
                    "storage.kv".to_string(),
                    bundle_capability_gate::GrantedPermission {
                        permission_id: "storage.kv".to_string(),
                        params: serde_json::json!({}),
                    },
                )]),
            },
        );
        let cache = Arc::new(bundle_capability_gate::GrantCache::new(loader));
        cache.refresh(&key).await.unwrap();
        let gate = Arc::new(CapabilityGate::new(
            cache.clone(),
            Arc::new(bundle_capability_gate::InMemoryMembership::new()),
            Arc::new(bundle_capability_gate::InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        ));
        let kv_capabilities = bundle_host_kv::CapabilitySnapshot::new();
        kv_capabilities.update(
            "penguintechinc.waddles.fixture-bot-commands-default",
            [bundle_host_kv::authorize::KV_PERMISSION_ID.to_string()],
        );
        let caps = StageCapabilities::new(
            "acme".to_string(),
            Some("main".to_string()),
            "penguintechinc.waddles.fixture-bot-commands-default".to_string(),
            0,
            0,
            0,
            test_egress(),
            gate,
        )
        .with_kv(FakeKvBackend::default(), Arc::new(kv_capabilities));

        caps.handle(call(
            CapabilityKind::Kv,
            "get",
            serde_json::json!({"key": "k"}),
        ))
        .await
        .expect("granted before revocation");

        cache.invalidate(&key);

        let err = caps
            .handle(call(
                CapabilityKind::Kv,
                "get",
                serde_json::json!({"key": "k"}),
            ))
            .await
            .unwrap_err();
        assert_eq!(err.code, "not_granted");
    }

    #[tokio::test]
    async fn deny_all_denies_every_capability() {
        let handler = DenyAllCapabilities;
        let result = handler
            .handle(call(
                CapabilityKind::Clock,
                "now-millis",
                serde_json::json!({}),
            ))
            .await;
        assert!(result.is_err());
    }

    #[tokio::test]
    async fn boxed_wraps_a_handler_as_an_arc_dyn() {
        let handler: Arc<dyn CapabilityHandler> = boxed(DenyAllCapabilities);
        let result = handler
            .handle(call(CapabilityKind::Log, "write", serde_json::json!({})))
            .await;
        assert!(result.is_err());
    }
}

#[cfg(test)]
#[path = "capabilities_reputation_tests.rs"]
mod reputation_tests;

#[cfg(test)]
#[path = "capabilities_economy_tests.rs"]
mod economy_tests;

#[cfg(test)]
#[path = "capabilities_identity_tests.rs"]
mod identity_tests;

#[cfg(test)]
#[path = "capabilities_authz_tests.rs"]
mod authz_tests;

#[cfg(test)]
#[path = "capabilities_ai_tests.rs"]
mod ai_tests;

#[cfg(test)]
#[path = "capabilities_platform_table_tests.rs"]
mod platform_table_tests;

#[cfg(test)]
#[path = "capabilities_object_storage_tests.rs"]
mod object_storage_tests;

#[cfg(test)]
#[path = "capabilities_translate_tests.rs"]
mod translate_tests;
