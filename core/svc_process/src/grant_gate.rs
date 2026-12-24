//! Wires `core/bundle_capability_gate` into this stage: a real, RO-replica
//! [`GrantLoader`] against the grant tables migration
//! `alembic/versions/0032_bundle_permission_grants.py`
//! (`feature/bundle-permission-grants`, PR #432) actually created
//! (`community_permission_grants` JOIN `app_permission_requests` JOIN
//! `app_versions` -- see [`PgGrantLoader::load`]'s doc for why the third
//! join exists), a decorator that always unions in the catalog's
//! zero-config "Always granted" platform permissions (spec SS1's
//! `platform.context`/`platform.clock`/`platform.log` row -- "never shown
//! on a consent screen") regardless of what the real tables return, and the
//! push-invalidation subscriber (plus poll fallback) that keeps
//! `crate::capabilities::StageCapabilities`'s in-memory `GrantSnapshot`
//! current. [`build_production_gate`] is the single call site every
//! production entry point (`crate::lib`/`crate::source_supervisor`) uses to
//! build a [`bundle_capability_gate::CapabilityGate`] and, when a Valkey
//! client is available, spawn its refresh loop -- see that function's doc.
//!
//! **Fail-closed on any query error**, not just a missing table: any
//! backend error (including the now-landed migration's own transient
//! failures) is treated identically to "no grant row" by [`PgGrantLoader`]:
//! deny, never panic, never fall back to a default-allow.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use bundle_capability_gate::{
    CapabilityGate, GrantCache, GrantLoadError, GrantLoader, GrantScopeKey, GrantSet,
    GrantedPermission, InMemoryQuotaLedger,
};
use sea_orm::{ConnectionTrait, DatabaseConnection, Statement};

/// The three catalog permissions spec SS1 marks "Always-granted, zero-config
/// ... never shown on a consent screen" -- present in every [`GrantSet`] this
/// module ever produces, independent of tenant/community/app/version and
/// independent of whether the real grant tables exist yet at all. This is
/// what lets `context`/`clock`/`log` keep working for every bundle even
/// before a single row has ever been written to `community_permission_grants`
/// (spec SS3.5), while every other permission still fails closed.
fn always_granted() -> HashMap<String, GrantedPermission> {
    ["platform.context", "platform.clock", "platform.log"]
        .into_iter()
        .map(|id| {
            (
                id.to_string(),
                GrantedPermission {
                    permission_id: id.to_string(),
                    params: serde_json::json!({}),
                },
            )
        })
        .collect()
}

/// Decorates any [`GrantLoader`] so its answer always includes
/// [`always_granted`]'s three entries, unioned with (and never overridden
/// by, since the catalog ids never collide) whatever the inner loader
/// actually returns. Never returns `Ok(None)` -- a scope with zero real
/// grants still gets a [`GrantSet`] containing just the always-granted
/// three, so `authorize()` never fails closed on `context`/`clock`/`log`
/// specifically, while every other permission still requires a real row.
pub struct AlwaysGrantedLoader<L: GrantLoader> {
    inner: L,
}

impl<L: GrantLoader> AlwaysGrantedLoader<L> {
    pub fn new(inner: L) -> Self {
        Self { inner }
    }
}

impl<L: GrantLoader> GrantLoader for AlwaysGrantedLoader<L> {
    fn load<'a>(
        &'a self,
        key: &'a GrantScopeKey,
    ) -> std::pin::Pin<
        Box<dyn std::future::Future<Output = Result<Option<GrantSet>, GrantLoadError>> + Send + 'a>,
    > {
        Box::pin(async move {
            let mut grants = match self.inner.load(key).await {
                Ok(Some(set)) => set.grants,
                // A loader error (missing table, connection failure) is
                // treated identically to "no real grants yet" here -- the
                // always-granted three still get returned below, but this
                // is never surfaced as a hard error up through the gate
                // (module doc: "deny, never panic").
                Ok(None) | Err(_) => HashMap::new(),
            };
            grants.extend(always_granted());
            Ok(Some(GrantSet {
                permission_snapshot_hash: "always-granted-union".to_string(),
                grants,
            }))
        })
    }

    fn list_active_keys<'a>(
        &'a self,
    ) -> std::pin::Pin<
        Box<
            dyn std::future::Future<Output = Result<Vec<GrantScopeKey>, GrantLoadError>>
                + Send
                + 'a,
        >,
    > {
        self.inner.list_active_keys()
    }
}

/// The RO-replica reader for `community_permission_grants` JOIN
/// `app_permission_requests` (migration `0032_bundle_permission_grants`,
/// PR #432), scoped to one `(tenant, community, app, app_version)` per
/// call. `db` must be a read-only role against the read replica
/// (`waddles_bundle_reader`, the same migration's own grant) -- this type
/// performs only `SELECT`s and never assumes write access.
pub struct PgGrantLoader {
    db: DatabaseConnection,
}

impl PgGrantLoader {
    pub fn new(db: DatabaseConnection) -> Self {
        Self { db }
    }
}

impl GrantLoader for PgGrantLoader {
    /// **Why the `app_versions` join exists:** [`GrantScopeKey::app_version`]
    /// is `app_versions.id` (a `BIGSERIAL`, the same numeric id
    /// `app_active_versions.version_id` stores -- `bundle_active_set::
    /// entities::app_versions`), but `app_permission_requests.version` (PR
    /// #432's migration 0032) is the semver TEXT column every other grant
    /// table keys its version-pinning on. Comparing `r.version = $4`
    /// directly (an earlier draft of this loader) would compare TEXT to
    /// BIGINT and either fail to bind or never match -- this join
    /// translates the numeric id to that same TEXT value first, exactly
    /// once, before the real comparison.
    fn load<'a>(
        &'a self,
        key: &'a GrantScopeKey,
    ) -> std::pin::Pin<
        Box<dyn std::future::Future<Output = Result<Option<GrantSet>, GrantLoadError>> + Send + 'a>,
    > {
        Box::pin(async move {
            // `g.revoked_at IS NULL`: a revoked grant row is never deleted
            // (`bundle_permission_service.deactivate_permission` sets
            // `revoked_by`/`revoked_at` instead, spec Sec3.7) -- omitting
            // this filter would keep authorizing a permission the community
            // admin already revoked. `params_json::text`: cast the JSONB
            // column to TEXT in SQL so `try_get::<String>` below never
            // depends on whether the `sea-orm`/`sqlx` build enables native
            // JSON decoding for this raw-SQL path.
            let stmt = Statement::from_sql_and_values(
                self.db.get_database_backend(),
                r#"
                SELECT g.permission_id, g.params_json::text AS params_json
                FROM community_permission_grants g
                JOIN app_versions v
                  ON v.id = $4 AND v.app_id = $3
                JOIN app_permission_requests r
                  ON r.app_id = g.app_id
                 AND r.permission_id = g.permission_id
                 AND r.version = v.version
                WHERE g.tenant_id = $1
                  AND g.community_id = $2
                  AND g.app_id = $3
                  AND g.revoked_at IS NULL
                "#,
                [
                    key.tenant_id.into(),
                    key.community_id.into(),
                    key.app_id.clone().into(),
                    key.app_version.into(),
                ],
            );

            let rows = match self.db.query_all_raw(stmt).await {
                Ok(rows) => rows,
                Err(err) => {
                    // Missing-table (migration not yet landed) and any
                    // other backend error both fail closed: this loader
                    // never distinguishes "table missing" from "query
                    // failed" to its own caller -- both mean "no grant
                    // evidence available," never a default allow.
                    tracing::warn!(
                        error = %err,
                        tenant_id = key.tenant_id,
                        community_id = key.community_id,
                        app_id = %key.app_id,
                        "grant loader query failed -- denying every non-platform permission for this scope"
                    );
                    return Ok(None);
                }
            };

            let mut grants = HashMap::new();
            for row in rows {
                let permission_id: String = match row.try_get("", "permission_id") {
                    Ok(v) => v,
                    Err(_) => continue,
                };
                let params: serde_json::Value = row
                    .try_get::<String>("", "params_json")
                    .ok()
                    .and_then(|s| serde_json::from_str(&s).ok())
                    .unwrap_or_else(|| serde_json::json!({}));
                grants.insert(
                    permission_id.clone(),
                    GrantedPermission {
                        permission_id,
                        params,
                    },
                );
            }

            Ok(Some(GrantSet {
                permission_snapshot_hash: format!(
                    "{}:{}:{}:{}",
                    key.tenant_id, key.community_id, key.app_id, key.app_version
                ),
                grants,
            }))
        })
    }

    /// Startup-seed source: every `(tenant, community, app, version_id)` in
    /// `app_active_versions`. Best-effort -- a query error is returned to
    /// the seeding task, which logs it; lazy-load still covers cold keys.
    fn list_active_keys<'a>(
        &'a self,
    ) -> std::pin::Pin<
        Box<
            dyn std::future::Future<Output = Result<Vec<GrantScopeKey>, GrantLoadError>>
                + Send
                + 'a,
        >,
    > {
        Box::pin(async move {
            let stmt = Statement::from_string(
                self.db.get_database_backend(),
                "SELECT tenant_id, community_id, app_id, version_id FROM app_active_versions"
                    .to_string(),
            );
            let rows = self
                .db
                .query_all_raw(stmt)
                .await
                .map_err(|e| GrantLoadError::Backend(e.to_string()))?;
            let mut keys = Vec::with_capacity(rows.len());
            for row in rows {
                let parsed = (|| -> Result<GrantScopeKey, sea_orm::DbErr> {
                    Ok(GrantScopeKey {
                        tenant_id: row.try_get("", "tenant_id")?,
                        community_id: row.try_get("", "community_id")?,
                        app_id: row.try_get("", "app_id")?,
                        app_version: row.try_get("", "version_id")?,
                    })
                })();
                match parsed {
                    Ok(k) => keys.push(k),
                    Err(err) => {
                        tracing::warn!(error = %err, "skipping unparseable app_active_versions row in grant seed")
                    }
                }
            }
            Ok(keys)
        })
    }
}

/// One `bundle:grants:invalidate` entry as hub-api's
/// `bundle_permission_service._publish_invalidation`
/// (`hub_api/services/bundle_permission_service.py`) actually `XADD`s it --
/// field names/types matched exactly to that call: `tenant_id`/
/// `community_id`/`app_id` are the scope, `version` is the semver TEXT
/// (`app_permission_requests.version`), never the numeric `app_versions.id`
/// [`GrantScopeKey::app_version`] uses, so this payload alone can't
/// reconstruct one. [`invalidate_matching`] below invalidates every cached
/// key for this `(tenant_id, community_id, app_id)` regardless of
/// `app_version` instead of attempting a version-string-to-id lookup on the
/// hot invalidation path.
#[derive(Debug, PartialEq, Eq)]
struct InvalidatePayload {
    tenant_id: i32,
    community_id: i32,
    app_id: String,
}

/// Parses one `XREAD`/`XRANGE` stream entry's field map into an
/// [`InvalidatePayload`] -- `None` on any missing/unparseable required
/// field, treated by the caller identically to a malformed pub/sub payload
/// (log and ignore, never panic).
fn parse_invalidate_fields(fields: &HashMap<String, String>) -> Option<InvalidatePayload> {
    Some(InvalidatePayload {
        tenant_id: fields.get("tenant_id")?.parse().ok()?,
        community_id: fields.get("community_id")?.parse().ok()?,
        app_id: fields.get("app_id")?.clone(),
    })
}

/// Invalidates (and eagerly re-[`GrantCache::refresh`]es) every cached key
/// matching `payload`'s `(tenant_id, community_id, app_id)`, regardless of
/// `app_version` -- see [`InvalidatePayload`]'s doc for why the event alone
/// can't name one specific key. Over-invalidating a scope this stage never
/// actually holds a cache entry for is a no-op ([`GrantCache::keys`] simply
/// won't contain it); under-invalidating (missing the one entry that
/// changed) is the failure mode this function exists to prevent.
async fn invalidate_matching<L: GrantLoader + 'static>(
    cache: &Arc<GrantCache<L>>,
    payload: &InvalidatePayload,
) {
    // Immediate half (spec SS4/SS5.3): drop any stale resident entry and bump
    // generations for both resident AND non-resident in-flight loads (#872)
    // before re-fetching, so an in-flight cold load cannot overwrite the revoke.
    let matched = cache.invalidate_matching(|key| {
        key.tenant_id == payload.tenant_id
            && key.community_id == payload.community_id
            && key.app_id == payload.app_id
    });
    for key in matched {
        if let Err(err) = cache.refresh(&key).await {
            tracing::warn!(error = %err, "grant refresh after invalidation failed");
        }
    }
}

const GRANT_INVALIDATE_STREAM: &str = "bundle:grants:invalidate";
/// `XREAD BLOCK` duration for the invalidation tail.
const XREAD_BLOCK_MS: usize = 5_000;
/// Client response timeout: comfortably above [`XREAD_BLOCK_MS`].
const XREAD_BLOCK_MS_RESPONSE_TIMEOUT: Duration = Duration::from_secs(15);

/// Runs forever (until the process shuts down): tails `bundle:grants:
/// invalidate` (an `XADD`ed Valkey Stream -- hub-api's actual publish
/// mechanism, `bundle_permission_service.GRANT_INVALIDATION_STREAM`) for
/// push-invalidation (spec SS4: "<1s"), and separately re-[`GrantCache::
/// refresh`]es every key currently resident in the cache every
/// `poll_interval` as a fallback for a missed/dropped stream entry (spec
/// SS4/task instruction: "the existing 300s poll as a fallback"). Never
/// returns -- a read failure is logged and the stream connection retried,
/// since a dead invalidation channel must never take the whole capability
/// gate down with it (module doc: "deny, never panic" extends to this
/// task's own failure modes too).
pub async fn run_grant_gate_refresh_loop<L: GrantLoader + 'static>(
    redis_client: redis::Client,
    cache: Arc<GrantCache<L>>,
    poll_interval: Duration,
) {
    loop {
        tokio::select! {
            () = tail_invalidation_stream(&redis_client, &cache) => {}
            () = poll_refresh_all(&cache, poll_interval) => {}
        }
    }
}

async fn tail_invalidation_stream<L: GrantLoader + 'static>(
    redis_client: &redis::Client,
    cache: &Arc<GrantCache<L>>,
) {
    use redis::streams::{StreamReadOptions, StreamReadReply};
    use redis::AsyncCommands;

    loop {
        // Response timeout must exceed the XREAD BLOCK below or every idle
        // block times out client-side (~2/s "XREAD failed: timed out" flap).
        let conn_cfg = redis::AsyncConnectionConfig::new()
            .set_response_timeout(Some(XREAD_BLOCK_MS_RESPONSE_TIMEOUT));
        let mut conn = match redis_client
            .get_multiplexed_async_connection_with_config(&conn_cfg)
            .await
        {
            Ok(c) => c,
            Err(err) => {
                tracing::warn!(error = %err, "grant invalidation stream connect failed, retrying");
                tokio::time::sleep(Duration::from_secs(5)).await;
                continue;
            }
        };
        // "$" on every fresh connection: only entries appended from here on
        // -- an entry missed during a reconnect gap is covered by
        // `poll_refresh_all`'s fallback, same posture pub/sub `SUBSCRIBE`
        // (which also can't replay history) had.
        let mut last_id = "$".to_string();
        let opts = StreamReadOptions::default().block(XREAD_BLOCK_MS);
        loop {
            let reply: Result<StreamReadReply, redis::RedisError> = conn
                .xread_options(&[GRANT_INVALIDATE_STREAM], &[last_id.as_str()], &opts)
                .await;
            let reply = match reply {
                Ok(r) => r,
                Err(err) => {
                    tracing::warn!(error = %err, "grant invalidation XREAD failed, reconnecting");
                    break;
                }
            };
            for stream_key in reply.keys {
                for entry in stream_key.ids {
                    last_id = entry.id.clone();
                    let fields: HashMap<String, String> = entry
                        .map
                        .iter()
                        .filter_map(|(k, v)| {
                            redis::from_redis_value::<String>(v.clone())
                                .ok()
                                .map(|s| (k.clone(), s))
                        })
                        .collect();
                    let Some(payload) = parse_invalidate_fields(&fields) else {
                        tracing::warn!(
                            entry_id = %last_id,
                            "malformed grant invalidation entry, ignoring"
                        );
                        continue;
                    };
                    invalidate_matching(cache, &payload).await;
                }
            }
        }
    }
}

async fn poll_refresh_all<L: GrantLoader + 'static>(
    cache: &Arc<GrantCache<L>>,
    poll_interval: Duration,
) {
    loop {
        tokio::time::sleep(poll_interval).await;
        for key in cache.keys() {
            if let Err(err) = cache.refresh(&key).await {
                tracing::warn!(error = %err, "grant poll-refresh failed");
            }
        }
    }
}

/// The single production call site for building a [`CapabilityGate`]:
/// wraps `loader` (production: [`PgGrantLoader`]; degraded/unconfigured:
/// `bundle_capability_gate::InMemoryGrantLoader`, which always answers
/// `None` -- fails closed for every non-platform permission) in
/// [`AlwaysGrantedLoader`] so `context`/`clock`/`log` are never gated on a
/// live DB connection, then -- when `redis_client` is `Some` -- spawns
/// [`run_grant_gate_refresh_loop`] against the SAME cache this gate reads,
/// so push-invalidation/poll-fallback actually reach the memo `authorize()`
/// consults. `redis_client: None` (Valkey unconfigured/unreachable) still
/// returns a working gate -- grants simply never refresh until the next
/// full process restart, the same degraded-but-serving posture every other
/// optional dependency in this stage takes (`crate::lib::connect_kv`'s
/// doc).
///
/// `membership` is the gate's `ReputationScoped` membership pre-filter.
/// Production passes one process-wide [`bundle_capability_gate::
/// SnapshotMembership`] (empty -- deny-everything -- until
/// `bundle_host_reputation::run_membership_refresh` populates it, so an
/// unwired reputation capability is fail-closed at the gate too); the SAME
/// `Arc` must be handed to that refresh task.
pub fn build_production_gate<L: GrantLoader + 'static>(
    loader: L,
    redis_client: Option<redis::Client>,
    poll_interval: Duration,
    membership: Arc<dyn bundle_capability_gate::MembershipCheck>,
) -> Arc<CapabilityGate> {
    let cache = Arc::new(GrantCache::new(Arc::new(AlwaysGrantedLoader::new(loader))));
    // Startup seed: prime every currently-active key so the first message
    // is not denied while the lazy load races. Best-effort and off the
    // startup path; `GrantCache::ensure_loaded` (called per host-call) is
    // the correctness mechanism, this only warms it.
    if tokio::runtime::Handle::try_current().is_ok() {
        let seed_cache = Arc::clone(&cache);
        tokio::spawn(async move {
            match seed_cache.seed().await {
                Ok(n) => tracing::info!(keys = n, "grant cache seeded from active versions"),
                Err(err) => {
                    tracing::warn!(error = %err, "grant cache startup seed failed; lazy-load will cover")
                }
            }
        });
    }
    if let Some(client) = redis_client {
        tokio::spawn(run_grant_gate_refresh_loop(
            client,
            Arc::clone(&cache),
            poll_interval,
        ));
    } else {
        tracing::warn!(
            "grant cache refresh loop not started (no Valkey client available); \
             grants will not update until the next process restart"
        );
    }
    Arc::new(CapabilityGate::new(
        cache,
        membership,
        Arc::new(InMemoryQuotaLedger::new()),
        Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use bundle_capability_gate::{GrantLoadError, InMemoryGrantLoader};

    fn key() -> GrantScopeKey {
        GrantScopeKey {
            tenant_id: 7,
            community_id: 3,
            app_id: "penguintechinc.waddles.example-echo".to_string(),
            app_version: 1,
        }
    }

    struct FailingLoader;
    impl GrantLoader for FailingLoader {
        fn load<'a>(
            &'a self,
            _key: &'a GrantScopeKey,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<Output = Result<Option<GrantSet>, GrantLoadError>>
                    + Send
                    + 'a,
            >,
        > {
            Box::pin(async move { Err(GrantLoadError::Backend("simulated".to_string())) })
        }
    }

    #[tokio::test]
    async fn always_granted_loader_grants_platform_permissions_even_with_no_backend_rows() {
        let loader = AlwaysGrantedLoader::new(InMemoryGrantLoader::new());
        let result = loader.load(&key()).await.unwrap().unwrap();
        assert!(result.get("platform.context").is_some());
        assert!(result.get("platform.clock").is_some());
        assert!(result.get("platform.log").is_some());
        // Nothing else was ever granted -- storage.kv must still fail closed.
        assert!(result.get("storage.kv").is_none());
    }

    #[tokio::test]
    async fn always_granted_loader_unions_with_real_grants() {
        let inner = InMemoryGrantLoader::new();
        inner.set(
            key(),
            GrantSet {
                permission_snapshot_hash: "h".to_string(),
                grants: HashMap::from([(
                    "storage.kv".to_string(),
                    GrantedPermission {
                        permission_id: "storage.kv".to_string(),
                        params: serde_json::json!({}),
                    },
                )]),
            },
        );
        let loader = AlwaysGrantedLoader::new(inner);
        let result = loader.load(&key()).await.unwrap().unwrap();
        assert!(result.get("storage.kv").is_some());
        assert!(result.get("platform.context").is_some());
    }

    #[tokio::test]
    async fn always_granted_loader_still_grants_platform_permissions_when_the_inner_loader_errors()
    {
        let loader = AlwaysGrantedLoader::new(FailingLoader);
        let result = loader.load(&key()).await.unwrap().unwrap();
        assert!(result.get("platform.context").is_some());
        assert!(result.get("storage.kv").is_none());
    }

    #[tokio::test]
    async fn pg_grant_loader_denies_fail_closed_when_the_grant_tables_are_missing() {
        use sea_orm::{DatabaseBackend, MockDatabase};
        let db = MockDatabase::new(DatabaseBackend::Postgres)
            .append_query_errors([sea_orm::DbErr::Custom(
                "relation \"community_permission_grants\" does not exist".to_string(),
            )])
            .into_connection();
        let loader = PgGrantLoader::new(db);
        let result = loader.load(&key()).await.unwrap();
        assert!(
            result.is_none(),
            "a missing-tables error must be treated as no grant evidence, never Err/panic"
        );
    }

    /// One seeded row (migration `0032_bundle_permission_grants`'s actual
    /// column shape: `permission_id`, `params_json` cast to text) parses
    /// into a real [`GrantedPermission`] -- proves the row extraction
    /// itself, not just the fail-closed-on-error path the test above
    /// covers.
    #[tokio::test]
    async fn pg_grant_loader_parses_a_seeded_grant_row() {
        use sea_orm::{DatabaseBackend, MockDatabase};
        use std::collections::BTreeMap;

        let row: BTreeMap<String, sea_orm::Value> = BTreeMap::from([
            (
                "permission_id".to_string(),
                sea_orm::Value::from("chat.send:discord".to_string()),
            ),
            (
                "params_json".to_string(),
                sea_orm::Value::from("{}".to_string()),
            ),
        ]);
        let db = MockDatabase::new(DatabaseBackend::Postgres)
            .append_query_results([vec![row]])
            .into_connection();
        let loader = PgGrantLoader::new(db);
        let result = loader
            .load(&key())
            .await
            .unwrap()
            .expect("a row was seeded");
        let granted = result
            .get("chat.send:discord")
            .expect("the seeded permission_id must be present");
        assert_eq!(granted.permission_id, "chat.send:discord");
    }

    /// End-to-end (spec SS4/SS5.3, task instruction): a core bundle
    /// (`penguintechinc.waddles.ping`, `chat.send:discord`) with a grant seeded like
    /// PR #432's seeder gets ALLOWED; the identical scope with no grant row
    /// gets DENIED; and a revoke -- modeled the same way `invalidate_
    /// matching` handles a real `bundle:grants:invalidate` entry, drop the
    /// memo then re-[`GrantCache::refresh`] -- makes the very next call
    /// deny, without needing a live Postgres or Valkey broker.
    #[tokio::test]
    async fn ping_bundle_chat_send_allow_deny_and_post_revoke_deny() {
        use bundle_capability_gate::{
            AppScopedResource, CapabilityGate, HostInvokeScopeBuilder, InMemoryMembership,
            InMemoryQuotaLedger, PermissionId, ResourceRef, TenantTier,
        };
        use sea_orm::{DatabaseBackend, MockDatabase};
        use std::collections::BTreeMap;

        let scope = HostInvokeScopeBuilder::new()
            .tenant_id(7)
            .community_id(3)
            .app_id("penguintechinc.waddles.ping".to_string())
            .app_version(1)
            .tenant_tier(TenantTier::Free)
            .build()
            .expect("every required field is set above");
        let permission = PermissionId::ChatSend("discord".to_string());
        let resource = ResourceRef::AppScoped(AppScopedResource::None);

        fn granted_row() -> BTreeMap<String, sea_orm::Value> {
            BTreeMap::from([
                (
                    "permission_id".to_string(),
                    sea_orm::Value::from("chat.send:discord".to_string()),
                ),
                (
                    "params_json".to_string(),
                    sea_orm::Value::from("{}".to_string()),
                ),
            ])
        }

        // --- ALLOW: a grant is seeded for this scope. ---
        let db = MockDatabase::new(DatabaseBackend::Postgres)
            .append_query_results([vec![granted_row()]])
            .into_connection();
        let cache = Arc::new(GrantCache::new(Arc::new(AlwaysGrantedLoader::new(
            PgGrantLoader::new(db),
        ))));
        let gate = CapabilityGate::new(
            cache.clone(),
            Arc::new(InMemoryMembership::new()),
            Arc::new(InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        );
        let key = GrantScopeKey::from_scope(&scope);
        cache.refresh(&key).await.expect("seeded row loads cleanly");
        gate.authorize(&scope, permission.clone(), resource.clone())
            .expect("a seeded grant must allow the call");

        // --- DENY: identical scope, no grant row at all. ---
        let empty_db = MockDatabase::new(DatabaseBackend::Postgres)
            .append_query_results([Vec::<BTreeMap<String, sea_orm::Value>>::new()])
            .into_connection();
        let deny_cache = Arc::new(GrantCache::new(Arc::new(AlwaysGrantedLoader::new(
            PgGrantLoader::new(empty_db),
        ))));
        let deny_gate = CapabilityGate::new(
            deny_cache.clone(),
            Arc::new(InMemoryMembership::new()),
            Arc::new(InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        );
        deny_cache
            .refresh(&key)
            .await
            .expect("an empty result set still refreshes cleanly (no grant, not an error)");
        let err = deny_gate
            .authorize(&scope, permission.clone(), resource.clone())
            .expect_err("no grant row must deny, never default-allow");
        assert_eq!(err.reason_str(), "not_granted");

        // --- REVOKE: one connection queued with TWO results in order --
        // granted, then (post-revoke) empty -- exactly the sequence
        // `invalidate_matching` drives against a live RO replica: drop the
        // memo, re-[`GrantCache::refresh`], and the second query now omits
        // the row `g.revoked_at IS NULL` filters out.
        let revoke_db = MockDatabase::new(DatabaseBackend::Postgres)
            .append_query_results([vec![granted_row()]])
            .append_query_results([Vec::<BTreeMap<String, sea_orm::Value>>::new()])
            .into_connection();
        let revoke_cache = Arc::new(GrantCache::new(Arc::new(AlwaysGrantedLoader::new(
            PgGrantLoader::new(revoke_db),
        ))));
        let revoke_gate = CapabilityGate::new(
            revoke_cache.clone(),
            Arc::new(InMemoryMembership::new()),
            Arc::new(InMemoryQuotaLedger::new()),
            Arc::new(bundle_capability_gate::InMemoryInstancePolicySnapshot::new()),
        );
        revoke_cache
            .refresh(&key)
            .await
            .expect("first refresh consumes the granted-row result");
        revoke_gate
            .authorize(&scope, permission.clone(), resource.clone())
            .expect("granted before the revoke");

        // The revoke event itself: `invalidate` (immediate half) then
        // `refresh` (re-fetch, now consuming the queued empty result).
        revoke_cache.invalidate(&key);
        revoke_cache
            .refresh(&key)
            .await
            .expect("second refresh consumes the post-revoke empty result (not an error)");
        let err = revoke_gate
            .authorize(&scope, permission, resource)
            .expect_err("post-revoke, the very next call must deny");
        assert_eq!(err.reason_str(), "not_granted");
    }

    /// A malformed row (missing `permission_id` entirely) must be skipped
    /// without panicking or discarding the rest of the batch -- the
    /// `Err(_) => continue` branch in [`PgGrantLoader::load`]'s row loop.
    #[tokio::test]
    async fn pg_grant_loader_skips_a_row_missing_permission_id_and_keeps_the_rest() {
        use sea_orm::{DatabaseBackend, MockDatabase};
        use std::collections::BTreeMap;

        let malformed_row: BTreeMap<String, sea_orm::Value> = BTreeMap::from([(
            "params_json".to_string(),
            sea_orm::Value::from("{}".to_string()),
        )]);
        let good_row: BTreeMap<String, sea_orm::Value> = BTreeMap::from([
            (
                "permission_id".to_string(),
                sea_orm::Value::from("chat.send:discord".to_string()),
            ),
            (
                "params_json".to_string(),
                sea_orm::Value::from("{}".to_string()),
            ),
        ]);
        let db = MockDatabase::new(DatabaseBackend::Postgres)
            .append_query_results([vec![malformed_row, good_row]])
            .into_connection();
        let loader = PgGrantLoader::new(db);
        let result = loader
            .load(&key())
            .await
            .unwrap()
            .expect("one good row was seeded");
        assert_eq!(
            result.grants.len(),
            1,
            "the malformed row must be skipped, not panic or abort the batch"
        );
        assert!(result.get("chat.send:discord").is_some());
    }

    // ---- parse_invalidate_fields ---------------------------------------

    #[test]
    fn parse_invalidate_fields_parses_a_complete_entry() {
        let fields = HashMap::from([
            ("tenant_id".to_string(), "7".to_string()),
            ("community_id".to_string(), "3".to_string()),
            (
                "app_id".to_string(),
                "penguintechinc.waddles.ping".to_string(),
            ),
            ("version".to_string(), "1.0.0".to_string()),
        ]);
        let payload = parse_invalidate_fields(&fields).expect("all required fields present");
        assert_eq!(payload.tenant_id, 7);
        assert_eq!(payload.community_id, 3);
        assert_eq!(payload.app_id, "penguintechinc.waddles.ping");
    }

    #[test]
    fn parse_invalidate_fields_rejects_missing_tenant_id() {
        let fields = HashMap::from([
            ("community_id".to_string(), "3".to_string()),
            (
                "app_id".to_string(),
                "penguintechinc.waddles.ping".to_string(),
            ),
        ]);
        assert!(parse_invalidate_fields(&fields).is_none());
    }

    #[test]
    fn parse_invalidate_fields_rejects_missing_community_id() {
        let fields = HashMap::from([
            ("tenant_id".to_string(), "7".to_string()),
            (
                "app_id".to_string(),
                "penguintechinc.waddles.ping".to_string(),
            ),
        ]);
        assert!(parse_invalidate_fields(&fields).is_none());
    }

    #[test]
    fn parse_invalidate_fields_rejects_missing_app_id() {
        let fields = HashMap::from([
            ("tenant_id".to_string(), "7".to_string()),
            ("community_id".to_string(), "3".to_string()),
        ]);
        assert!(parse_invalidate_fields(&fields).is_none());
    }

    #[test]
    fn parse_invalidate_fields_rejects_an_unparseable_tenant_id() {
        let fields = HashMap::from([
            ("tenant_id".to_string(), "not-a-number".to_string()),
            ("community_id".to_string(), "3".to_string()),
            (
                "app_id".to_string(),
                "penguintechinc.waddles.ping".to_string(),
            ),
        ]);
        assert!(parse_invalidate_fields(&fields).is_none());
    }

    // ---- invalidate_matching / poll_refresh_all / tail_invalidation_stream
    // / run_grant_gate_refresh_loop / build_production_gate ---------------

    fn other_key() -> GrantScopeKey {
        GrantScopeKey {
            tenant_id: 7,
            community_id: 3,
            app_id: "penguintechinc.waddles.other-bundle".to_string(),
            app_version: 1,
        }
    }

    /// Counts every [`GrantLoader::load`] call it forwards -- lets a test
    /// assert a scope's grant WAS (or was not) re-fetched, not just that the
    /// call didn't panic.
    struct CountingLoader<L: GrantLoader> {
        inner: L,
        calls: std::sync::atomic::AtomicUsize,
    }

    impl<L: GrantLoader> CountingLoader<L> {
        fn new(inner: L) -> Self {
            Self {
                inner,
                calls: std::sync::atomic::AtomicUsize::new(0),
            }
        }

        fn call_count(&self) -> usize {
            self.calls.load(std::sync::atomic::Ordering::SeqCst)
        }
    }

    impl<L: GrantLoader> GrantLoader for CountingLoader<L> {
        fn load<'a>(
            &'a self,
            key: &'a GrantScopeKey,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<Output = Result<Option<GrantSet>, GrantLoadError>>
                    + Send
                    + 'a,
            >,
        > {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.inner.load(key)
        }
    }

    /// Succeeds exactly once, then fails every call after -- lets a test
    /// seed a cache entry and then exercise the "refresh after
    /// invalidation/poll failed" log-and-continue branches without a real
    /// backend flapping.
    struct FlakyLoader {
        remaining_successes: std::sync::atomic::AtomicUsize,
    }

    impl FlakyLoader {
        fn succeeds_once_then_fails() -> Self {
            Self {
                remaining_successes: std::sync::atomic::AtomicUsize::new(1),
            }
        }
    }

    impl GrantLoader for FlakyLoader {
        fn load<'a>(
            &'a self,
            _key: &'a GrantScopeKey,
        ) -> std::pin::Pin<
            Box<
                dyn std::future::Future<Output = Result<Option<GrantSet>, GrantLoadError>>
                    + Send
                    + 'a,
            >,
        > {
            let succeeded = self
                .remaining_successes
                .fetch_update(
                    std::sync::atomic::Ordering::SeqCst,
                    std::sync::atomic::Ordering::SeqCst,
                    |n| n.checked_sub(1),
                )
                .is_ok();
            Box::pin(async move {
                if succeeded {
                    Ok(Some(GrantSet {
                        permission_snapshot_hash: "seed".to_string(),
                        grants: HashMap::new(),
                    }))
                } else {
                    Err(GrantLoadError::Backend("simulated".to_string()))
                }
            })
        }
    }

    #[tokio::test]
    async fn invalidate_matching_only_refreshes_keys_matching_the_payload() {
        let inner = InMemoryGrantLoader::new();
        inner.set(
            key(),
            GrantSet {
                permission_snapshot_hash: "h1".to_string(),
                grants: HashMap::new(),
            },
        );
        inner.set(
            other_key(),
            GrantSet {
                permission_snapshot_hash: "h2".to_string(),
                grants: HashMap::new(),
            },
        );
        let loader = Arc::new(CountingLoader::new(inner));
        let cache = Arc::new(GrantCache::new(Arc::clone(&loader)));
        cache.refresh(&key()).await.unwrap();
        cache.refresh(&other_key()).await.unwrap();
        let before = loader.call_count();

        let payload = InvalidatePayload {
            tenant_id: key().tenant_id,
            community_id: key().community_id,
            app_id: key().app_id.clone(),
        };
        invalidate_matching(&cache, &payload).await;

        assert_eq!(
            loader.call_count(),
            before + 1,
            "only the matching key's grant should be reloaded"
        );
        assert!(
            cache.keys().contains(&other_key()),
            "the non-matching key must be left untouched"
        );
    }

    #[tokio::test]
    async fn invalidate_matching_logs_and_continues_when_the_refresh_itself_fails() {
        use bundle_capability_gate::GrantSnapshot;

        let cache = Arc::new(GrantCache::new(Arc::new(
            FlakyLoader::succeeds_once_then_fails(),
        )));
        cache
            .refresh(&key())
            .await
            .expect("first load succeeds, seeding the cache");
        assert!(cache.current(&key()).is_some());

        let payload = InvalidatePayload {
            tenant_id: key().tenant_id,
            community_id: key().community_id,
            app_id: key().app_id.clone(),
        };
        // Must not panic even though the inner refresh now fails.
        invalidate_matching(&cache, &payload).await;

        // `invalidate()` already dropped the stale entry before the failed
        // refresh attempt -- the scope now fails closed, exactly the
        // fail-closed posture the module doc promises.
        assert!(cache.current(&key()).is_none());
    }

    /// Regression (#872): a revocation arriving while a non-resident key's
    /// `ensure_loaded` is in-flight must bump its generation and discard the
    /// stale pre-revocation grant set rather than caching it.
    #[tokio::test]
    async fn invalidate_matching_prevents_stale_non_resident_inflight_load_from_sticking() {
        use bundle_capability_gate::GrantSnapshot;
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

        struct GatedRevokeLoader {
            calls: AtomicUsize,
            first_started: AtomicBool,
            release_first: AtomicBool,
        }
        impl GrantLoader for GatedRevokeLoader {
            fn load<'a>(
                &'a self,
                _key: &'a GrantScopeKey,
            ) -> std::pin::Pin<
                Box<
                    dyn std::future::Future<Output = Result<Option<GrantSet>, GrantLoadError>>
                        + Send
                        + 'a,
                >,
            > {
                let n = self.calls.fetch_add(1, Ordering::SeqCst);
                Box::pin(async move {
                    if n == 0 {
                        self.first_started.store(true, Ordering::SeqCst);
                        while !self.release_first.load(Ordering::SeqCst) {
                            tokio::task::yield_now().await;
                        }
                        return Ok(Some(GrantSet {
                            permission_snapshot_hash: "stale-granted".to_string(),
                            grants: HashMap::from([(
                                "chat.send:discord".to_string(),
                                GrantedPermission {
                                    permission_id: "chat.send:discord".to_string(),
                                    params: serde_json::json!({}),
                                },
                            )]),
                        }));
                    }
                    Ok(Some(GrantSet {
                        permission_snapshot_hash: "revoked".to_string(),
                        grants: HashMap::new(),
                    }))
                })
            }
        }

        let loader = Arc::new(GatedRevokeLoader {
            calls: AtomicUsize::new(0),
            first_started: AtomicBool::new(false),
            release_first: AtomicBool::new(false),
        });
        let cache = Arc::new(GrantCache::new(Arc::clone(&loader)));
        let k = key();
        assert!(cache.current(&k).is_none());

        let payload = InvalidatePayload {
            tenant_id: k.tenant_id,
            community_id: k.community_id,
            app_id: k.app_id.clone(),
        };
        let load_fut = cache.ensure_loaded(&k);
        let inv_fut = async {
            while !loader.first_started.load(Ordering::SeqCst) {
                tokio::task::yield_now().await;
            }
            invalidate_matching(&cache, &payload).await;
            loader.release_first.store(true, Ordering::SeqCst);
        };
        tokio::join!(load_fut, inv_fut);

        let set = cache
            .current(&k)
            .expect("refresh after invalidation loaded the empty post-revoke set");
        assert!(
            set.get("chat.send:discord").is_none(),
            "stale pre-revocation grant must not survive invalidation during non-resident load"
        );
    }

    #[tokio::test]
    async fn poll_refresh_all_refreshes_every_resident_key_every_tick() {
        let inner = InMemoryGrantLoader::new();
        inner.set(
            key(),
            GrantSet {
                permission_snapshot_hash: "h".to_string(),
                grants: HashMap::new(),
            },
        );
        let loader = Arc::new(CountingLoader::new(inner));
        let cache = Arc::new(GrantCache::new(Arc::clone(&loader)));
        cache.refresh(&key()).await.unwrap();
        let before = loader.call_count();

        // One tick is enough to prove the sweep calls refresh on the
        // resident key; bound the (otherwise-infinite) loop with a timeout.
        let _ = tokio::time::timeout(
            Duration::from_millis(50),
            poll_refresh_all(&cache, Duration::from_millis(1)),
        )
        .await;

        assert!(
            loader.call_count() > before,
            "poll_refresh_all must re-fetch every key resident in the cache"
        );
    }

    #[tokio::test]
    async fn poll_refresh_all_logs_and_continues_when_a_refresh_fails() {
        let cache = Arc::new(GrantCache::new(Arc::new(
            FlakyLoader::succeeds_once_then_fails(),
        )));
        cache.refresh(&key()).await.expect("seed succeeds");
        // Reaching the timeout without panicking is the assertion: a
        // failing poll-refresh must log and keep sweeping, never crash the
        // task.
        let _ = tokio::time::timeout(
            Duration::from_millis(50),
            poll_refresh_all(&cache, Duration::from_millis(1)),
        )
        .await;
    }

    #[tokio::test]
    async fn tail_invalidation_stream_retries_on_a_connect_failure_without_panicking() {
        let client =
            redis::Client::open("redis://127.0.0.1:1/").expect("valid URL, just unreachable");
        let cache = Arc::new(GrantCache::new(Arc::new(InMemoryGrantLoader::new())));
        // Bound the otherwise-infinite retry loop: reaching the timeout
        // without panicking proves the connect-failure branch logs and
        // retries instead of crashing the task.
        let _ = tokio::time::timeout(
            Duration::from_millis(100),
            tail_invalidation_stream(&client, &cache),
        )
        .await;
    }

    #[tokio::test]
    async fn run_grant_gate_refresh_loop_runs_both_arms_without_panicking() {
        let client =
            redis::Client::open("redis://127.0.0.1:1/").expect("valid URL, just unreachable");
        let cache = Arc::new(GrantCache::new(Arc::new(InMemoryGrantLoader::new())));
        let _ = tokio::time::timeout(
            Duration::from_millis(100),
            run_grant_gate_refresh_loop(client, cache, Duration::from_millis(1)),
        )
        .await;
    }

    /// `build_production_gate` wires a brand-new, never-refreshed
    /// [`GrantCache`] -- nothing has populated the scope's memo entry yet,
    /// so [`CapabilityGate::authorize`] must fail closed exactly like any
    /// other cache miss (module doc: "deny, never panic, never fall back to
    /// a default-allow"), never crash building the gate itself and never
    /// silently default-allow just because no Valkey client was supplied.
    #[tokio::test]
    async fn build_production_gate_with_no_redis_client_fails_closed_until_refreshed() {
        use bundle_capability_gate::{
            AppScopedResource, HostInvokeScopeBuilder, PermissionId, ResourceRef, TenantTier,
        };

        let gate = build_production_gate(
            InMemoryGrantLoader::new(),
            None,
            Duration::from_secs(300),
            Arc::new(bundle_capability_gate::SnapshotMembership::new()),
        );
        let scope = HostInvokeScopeBuilder::new()
            .tenant_id(7)
            .community_id(3)
            .app_id("penguintechinc.waddles.example-echo".to_string())
            .app_version(1)
            .tenant_tier(TenantTier::Free)
            .build()
            .expect("every required field is set above");
        let err = gate
            .authorize(
                &scope,
                PermissionId::PlatformClock,
                ResourceRef::AppScoped(AppScopedResource::None),
            )
            .expect_err("a never-refreshed scope must deny, not default-allow");
        assert_eq!(err.reason_str(), "not_granted");
    }

    /// Same fail-closed posture as above, but with a (here unreachable)
    /// Valkey client supplied -- proves the `Some(client) =>
    /// tokio::spawn(...)` branch doesn't panic the calling task and the
    /// returned gate is still immediately usable (and still fails closed)
    /// even while its background refresh loop is retrying a dead
    /// connection.
    #[tokio::test]
    async fn build_production_gate_with_a_redis_client_spawns_the_refresh_loop_without_panicking() {
        use bundle_capability_gate::{
            AppScopedResource, HostInvokeScopeBuilder, PermissionId, ResourceRef, TenantTier,
        };

        let client =
            redis::Client::open("redis://127.0.0.1:1/").expect("valid URL, just unreachable");
        let gate = build_production_gate(
            InMemoryGrantLoader::new(),
            Some(client),
            Duration::from_millis(1),
            Arc::new(bundle_capability_gate::SnapshotMembership::new()),
        );
        let scope = HostInvokeScopeBuilder::new()
            .tenant_id(7)
            .community_id(3)
            .app_id("penguintechinc.waddles.example-echo".to_string())
            .app_version(1)
            .tenant_tier(TenantTier::Free)
            .build()
            .expect("every required field is set above");
        // Give the spawned task a moment to run at least once against the
        // unreachable address without this test hanging or panicking.
        tokio::time::sleep(Duration::from_millis(20)).await;
        let err = gate
            .authorize(
                &scope,
                PermissionId::PlatformLog,
                ResourceRef::AppScoped(AppScopedResource::None),
            )
            .expect_err("still never refreshed -- must deny, not default-allow");
        assert_eq!(err.reason_str(), "not_granted");
    }
}
