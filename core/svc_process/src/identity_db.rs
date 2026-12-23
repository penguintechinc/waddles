//! Replica-first pseudonym lookup for inbound PII tokenization (issue #1307).
//!
//! `hub-api` is the authoritative writer/minter of `ephemeral_pseudonyms`; `svc-process` reads
//! already-minted mappings directly from the read-only PostgreSQL replica under the least-privilege
//! `waddles_svc_process` role (`alembic/versions/0149_svc_process_identity_reads.py`,
//! `config/postgres/service-roles.yaml`).
//!
//! **PII boundary & column scoping:** queries touch ONLY non-PII mapping keys (`tenant_id`,
//! `platform`, `platform_user_id`, `pseudonym` / linked `hub_users.uuid`). `waddles_svc_process`
//! has ZERO `SELECT` grants on `handle`, `display_name`, `username`, `platform_username`, `email`,
//! or any write privilege.
//!
//! **Replica-first, hub-api fallback on miss only, fail-closed:**
//! - When every item in a batch hits on the replica, [`ReplicaFirstMinter`] returns the pseudonyms
//!   with ZERO `hub-api` gRPC calls.
//! - When one or more items miss (truly new / unminted user), ONLY the missing items are delegated
//!   to `hub-api`'s `MintEphemeralPseudonyms` RPC for authoritative minting.
//! - Any replica failure or `hub-api` mint failure returns [`TokenizeError::ResolutionUnavailable`]
//!   (fail-closed: `crate::spine::handle_delivered` dead-letters the event; never forwards raw
//!   PII, never synthesizes a local UUIDv5, and never falls back to `hub-api` on a replica error
//!   so a replica outage cannot stampede `hub-api`).
//!
//! **Tenant isolation:** every lookup resolves a positive numeric `tenant_id`, executes inside a
//! `READ ONLY` transaction with `SELECT set_config('waddles.tenant_id', $1::text, true)`, and
//! filters explicitly by `tenant_id = $1` on both `communities` and `ephemeral_pseudonyms`.

use std::collections::{HashMap, HashSet};
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::time::{Duration, Instant};

use sea_orm::{
    AccessMode, ConnectOptions, ConnectionTrait, Database, DatabaseConnection, DbBackend,
    IsolationLevel, Statement, TransactionTrait,
};
use tracing::Instrument;

use crate::pii_tokenize::{IdentityMinter, MintItem, MintResult, TokenizeError};
use crate::stage_metrics::{stage_metrics, StageMetrics};

/// Env var holding the read-only replica DSN (preferred).
pub const REPLICA_URL_ENV: &str = "DATABASE_REPLICA_URL";
/// Env var holding the primary DSN (fallback only when replica env is unset, logged at WARN).
pub const PRIMARY_URL_ENV: &str = "DATABASE_URL";
/// Per-statement and connect deadline for replica identity lookups.
pub const DB_TIMEOUT: Duration = Duration::from_secs(5);
/// Fast-fail window after a failed database read so a DB outage does not block every event for a
/// full timeout.
pub const DB_FAILURE_BACKOFF: Duration = Duration::from_secs(2);

/// Resolves a tenant slug to its numeric `tenants.id` (used only when the caller passed a slug
/// rather than a numeric id, e.g. legacy v2 envelopes).
pub const TENANT_BY_SLUG_SQL: &str = "SELECT id::bigint FROM tenants WHERE slug = $1 LIMIT 1";

/// Single batched read-only pseudonym lookup mirroring `resolve_identity_uuid()` (alembic 0105):
/// a linked hub user who is a member of a community in `$1` takes precedence over
/// `ephemeral_pseudonyms`, matching `hub-api`'s authoritative resolution order while touching
/// zero PII columns (`handle`/`display_name`/`platform_username` are never referenced).
pub const LOOKUP_SQL: &str = "\
WITH req AS (
    SELECT k.platform, k.platform_user_id
      FROM unnest($2::text[], $3::text[]) AS k(platform, platform_user_id)
),
linked AS (
    SELECT DISTINCT ON (r.platform, r.platform_user_id)
           r.platform,
           r.platform_user_id,
           hu.uuid::text AS pseudonym
      FROM req r
      JOIN hub_user_identities hui
        ON hui.platform = r.platform
       AND hui.platform_user_id = r.platform_user_id
      JOIN hub_users hu
        ON hu.id = hui.hub_user_id
     WHERE EXISTS (
           SELECT 1
             FROM community_members cm
             JOIN communities c ON c.id = cm.community_id
            WHERE c.tenant_id = $1::bigint
              AND (cm.user_id = hu.id::text
                   OR (cm.platform = hui.platform
                       AND cm.platform_user_id = hui.platform_user_id))
           )
     ORDER BY r.platform, r.platform_user_id, hu.id ASC
),
ephem AS (
    SELECT r.platform,
           r.platform_user_id,
           ep.pseudonym::text AS pseudonym
      FROM req r
      JOIN ephemeral_pseudonyms ep
        ON ep.tenant_id = $1::bigint
       AND ep.platform = r.platform
       AND ep.platform_user_id = r.platform_user_id
)
SELECT r.platform,
       r.platform_user_id,
       COALESCE(l.pseudonym, e.pseudonym) AS pseudonym
  FROM req r
  LEFT JOIN linked l
    ON l.platform = r.platform
   AND l.platform_user_id = r.platform_user_id
  LEFT JOIN ephem e
    ON e.platform = r.platform
   AND e.platform_user_id = r.platform_user_id
 WHERE COALESCE(l.pseudonym, e.pseudonym) IS NOT NULL";

/// Where the identity database DSN came from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DsnSource {
    /// `DATABASE_REPLICA_URL` (the read-only replica).
    Replica,
    /// `DATABASE_URL` fallback (the primary) -- WARN-logged when replica is unset.
    Primary,
}

/// Resolved database settings for the identity replica reader. `url` carries the role credential
/// and is never logged.
#[derive(Clone)]
pub struct DbIdentityConfig {
    /// The DSN to read from; `None` when neither env var is set.
    pub url: Option<String>,
    /// Which env var supplied it (`None` iff `url` is `None`).
    pub source: Option<DsnSource>,
}

impl DbIdentityConfig {
    /// Resolves the DSN: a non-blank replica DSN wins; otherwise the primary DSN is used and a
    /// WARN is logged; with neither set the replica reader is unconfigured.
    #[must_use]
    pub fn from_values(replica: Option<String>, primary: Option<String>) -> Self {
        let clean = |v: Option<String>| v.filter(|u| !u.trim().is_empty());
        if let Some(url) = clean(replica) {
            return Self {
                url: Some(url),
                source: Some(DsnSource::Replica),
            };
        }
        if let Some(url) = clean(primary) {
            tracing::warn!(
                replica_env = REPLICA_URL_ENV,
                primary_env = PRIMARY_URL_ENV,
                "identity_db: {REPLICA_URL_ENV} unset; reading identity mappings from the PRIMARY \
                 database via {PRIMARY_URL_ENV} (set the read-only replica DSN)"
            );
            return Self {
                url: Some(url),
                source: Some(DsnSource::Primary),
            };
        }
        Self {
            url: None,
            source: None,
        }
    }

    /// [`Self::from_values`] over the process environment.
    #[must_use]
    pub fn from_env() -> Self {
        Self::from_values(
            std::env::var(REPLICA_URL_ENV).ok(),
            std::env::var(PRIMARY_URL_ENV).ok(),
        )
    }
}

/// Boxed future returned by [`IdentityLookup::lookup_many`].
pub type LookupFuture<'a> =
    Pin<Box<dyn Future<Output = Result<HashMap<String, String>, TokenizeError>> + Send + 'a>>;

/// Narrow async lookup seam so [`ReplicaFirstMinter`] is unit-testable without a live DB and
/// exercises [`PgIdentityReader`] against real Postgres in integration tests.
pub trait IdentityLookup: Send + Sync {
    /// Looks up already-minted pseudonyms for `(tenant_id, items)`. Returns only hits
    /// (`platform_user_id -> pseudonym`); missing items are omitted (not an error). Any
    /// DB/tenant error fails closed as [`TokenizeError::ResolutionUnavailable`].
    fn lookup_many<'a>(&'a self, tenant_id: &'a str, items: &'a [MintItem]) -> LookupFuture<'a>;
}

/// Error variant name only (no DSN or bound PII values).
fn error_kind(e: &sea_orm::DbErr) -> &'static str {
    match e {
        sea_orm::DbErr::Conn(_) => "connection",
        sea_orm::DbErr::ConnectionAcquire(_) => "connection_acquire",
        sea_orm::DbErr::Query(_) => "query",
        sea_orm::DbErr::Exec(_) => "exec",
        sea_orm::DbErr::Type(_) | sea_orm::DbErr::TryIntoErr { .. } => "type",
        _ => "other",
    }
}

/// Removes the DSN and embedded password from an error message before it can reach logs.
fn redact(message: &str, url: &str) -> String {
    let mut out = message.replace(url, "<dsn>");
    if let Some(rest) = url.split("://").nth(1) {
        if let Some((creds, _)) = rest.split_once('@') {
            if let Some((_, password)) = creds.split_once(':') {
                if !password.is_empty() {
                    out = out.replace(password, "<redacted>");
                }
            }
        }
    }
    out
}

fn validate_tenant_ref(tenant_ref: &str) -> Result<(), TokenizeError> {
    if tenant_ref.is_empty() || tenant_ref.len() > 255 || tenant_ref.chars().any(char::is_control) {
        return Err(TokenizeError::ResolutionUnavailable(
            "invalid tenant_id for identity lookup".to_string(),
        ));
    }
    Ok(())
}

/// Read-only PostgreSQL identity reader over a lazy `sea-orm` connection pool.
pub struct PgIdentityReader {
    url: String,
    timeout: Duration,
    conn: tokio::sync::Mutex<Option<DatabaseConnection>>,
    backoff: Duration,
    retry_after: std::sync::Mutex<Option<Instant>>,
}

enum LookupFailure {
    Infra(TokenizeError),
    Domain(TokenizeError),
}

impl LookupFailure {
    fn trips_backoff(&self) -> bool {
        matches!(self, Self::Infra(_))
    }

    fn into_tokenize_error(self) -> TokenizeError {
        match self {
            Self::Infra(e) | Self::Domain(e) => e,
        }
    }
}

impl PgIdentityReader {
    /// Creates a lazy reader. `url` carries the role credential and is never logged.
    #[must_use]
    pub fn new(url: String, timeout: Duration) -> Self {
        Self {
            url,
            timeout,
            conn: tokio::sync::Mutex::new(None),
            backoff: DB_FAILURE_BACKOFF,
            retry_after: std::sync::Mutex::new(None),
        }
    }

    /// Overrides the fast-fail backoff window after a DB failure (tests).
    #[must_use]
    pub fn with_failure_backoff(mut self, backoff: Duration) -> Self {
        self.backoff = backoff;
        self
    }

    fn backing_off(&self) -> bool {
        self.retry_after
            .lock()
            .ok()
            .and_then(|g| *g)
            .is_some_and(|until| Instant::now() < until)
    }

    fn note_outcome(&self, failed: bool) {
        if let Ok(mut g) = self.retry_after.lock() {
            *g = failed.then(|| Instant::now() + self.backoff);
        }
    }

    async fn connection(&self) -> Result<DatabaseConnection, String> {
        let mut slot = self.conn.lock().await;
        if let Some(c) = slot.as_ref() {
            return Ok(c.clone());
        }
        let mut opts = ConnectOptions::new(self.url.clone());
        opts.max_connections(4)
            .min_connections(0)
            .connect_timeout(self.timeout)
            .acquire_timeout(self.timeout)
            .sqlx_logging(false);
        let conn = Database::connect(opts)
            .await
            .map_err(|e| format!("connect: {}", error_kind(&e)))?;
        *slot = Some(conn.clone());
        Ok(conn)
    }

    async fn resolve_tenant_pk(
        &self,
        conn: &DatabaseConnection,
        tenant_ref: &str,
    ) -> Result<i64, LookupFailure> {
        validate_tenant_ref(tenant_ref).map_err(LookupFailure::Domain)?;
        if let Ok(id) = tenant_ref.parse::<i64>() {
            if id <= 0 {
                return Err(LookupFailure::Domain(TokenizeError::ResolutionUnavailable(
                    "tenant_id must be positive".to_string(),
                )));
            }
            return Ok(id);
        }
        let row = tokio::time::timeout(
            self.timeout,
            conn.query_one_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                TENANT_BY_SLUG_SQL,
                [tenant_ref.into()],
            )),
        )
        .await
        .map_err(|_| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(
                "tenant lookup timed out".to_string(),
            ))
        })?
        .map_err(|e| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(format!(
                "tenant lookup failed: {}: {}",
                error_kind(&e),
                redact(&e.to_string(), &self.url)
            )))
        })?;
        let Some(row) = row else {
            return Err(LookupFailure::Domain(TokenizeError::ResolutionUnavailable(
                "unknown tenant".to_string(),
            )));
        };
        let id: i64 = row.try_get_by_index(0).map_err(|e| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(format!(
                "decode tenant_id: {}",
                error_kind(&e)
            )))
        })?;
        if id <= 0 {
            return Err(LookupFailure::Domain(TokenizeError::ResolutionUnavailable(
                "tenant_id must be positive".to_string(),
            )));
        }
        Ok(id)
    }

    async fn query_hits(
        &self,
        tenant_ref: &str,
        items: &[MintItem],
    ) -> Result<HashMap<String, String>, TokenizeError> {
        validate_tenant_ref(tenant_ref)?;
        if items.is_empty() {
            return Ok(HashMap::new());
        }
        if self.backing_off() {
            return Err(TokenizeError::ResolutionUnavailable(
                "identity replica read failed recently; failing fast".to_string(),
            ));
        }

        let conn = match self.connection().await {
            Ok(c) => c,
            Err(reason) => {
                self.note_outcome(true);
                return Err(TokenizeError::ResolutionUnavailable(reason));
            }
        };

        match self.run_lookup(&conn, tenant_ref, items).await {
            Ok(hits) => {
                self.note_outcome(false);
                Ok(hits)
            }
            Err(err) => {
                self.note_outcome(err.trips_backoff());
                Err(err.into_tokenize_error())
            }
        }
    }

    async fn run_lookup(
        &self,
        conn: &DatabaseConnection,
        tenant_ref: &str,
        items: &[MintItem],
    ) -> Result<HashMap<String, String>, LookupFailure> {
        let tenant_id = self.resolve_tenant_pk(conn, tenant_ref).await?;

        let mut seen: HashSet<(&str, &str)> = HashSet::with_capacity(items.len());
        let mut platforms: Vec<String> = Vec::with_capacity(items.len());
        let mut platform_user_ids: Vec<String> = Vec::with_capacity(items.len());
        for item in items {
            if seen.insert((item.platform.as_str(), item.platform_user_id.as_str())) {
                platforms.push(item.platform.clone());
                platform_user_ids.push(item.platform_user_id.clone());
            }
        }

        let url = self.url.clone();
        let timeout = self.timeout;
        let txn = tokio::time::timeout(
            timeout,
            conn.begin_with_config(
                Some(IsolationLevel::ReadCommitted),
                Some(AccessMode::ReadOnly),
            ),
        )
        .await
        .map_err(|_| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(
                "identity replica begin timed out".to_string(),
            ))
        })?
        .map_err(|e| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(format!(
                "identity replica begin failed: {}: {}",
                error_kind(&e),
                redact(&e.to_string(), &url)
            )))
        })?;

        // Defense in depth: bind the verified numeric tenant into the transaction-local GUC
        // inside a READ ONLY transaction before executing the tenant-filtered query.
        tokio::time::timeout(
            timeout,
            txn.execute_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                "SELECT set_config('waddles.tenant_id', $1::text, true)",
                [tenant_id.to_string().into()],
            )),
        )
        .await
        .map_err(|_| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(
                "identity tenant scope timed out".to_string(),
            ))
        })?
        .map_err(|e| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(format!(
                "identity tenant scope failed: {}: {}",
                error_kind(&e),
                redact(&e.to_string(), &url)
            )))
        })?;

        let rows = tokio::time::timeout(
            timeout,
            txn.query_all_raw(Statement::from_sql_and_values(
                DbBackend::Postgres,
                LOOKUP_SQL,
                [tenant_id.into(), platforms.into(), platform_user_ids.into()],
            )),
        )
        .await
        .map_err(|_| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(
                "identity replica query timed out".to_string(),
            ))
        })?
        .map_err(|e| {
            LookupFailure::Infra(TokenizeError::ResolutionUnavailable(format!(
                "identity replica query failed: {}: {}",
                error_kind(&e),
                redact(&e.to_string(), &url)
            )))
        })?;

        let _ = txn.commit().await;

        let mut out = HashMap::with_capacity(rows.len());
        for row in rows {
            let platform_user_id: String = row.try_get_by_index(1).map_err(|e| {
                LookupFailure::Infra(TokenizeError::ResolutionUnavailable(format!(
                    "decode platform_user_id: {}",
                    error_kind(&e)
                )))
            })?;
            let pseudonym: String = row.try_get_by_index(2).map_err(|e| {
                LookupFailure::Infra(TokenizeError::ResolutionUnavailable(format!(
                    "decode pseudonym: {}",
                    error_kind(&e)
                )))
            })?;
            if pseudonym.trim().is_empty() {
                return Err(LookupFailure::Domain(TokenizeError::ResolutionUnavailable(
                    "replica returned an empty pseudonym".to_string(),
                )));
            }
            out.insert(platform_user_id, pseudonym);
        }
        Ok(out)
    }
}

impl IdentityLookup for PgIdentityReader {
    fn lookup_many<'a>(&'a self, tenant_id: &'a str, items: &'a [MintItem]) -> LookupFuture<'a> {
        Box::pin(async move { self.query_hits(tenant_id, items).await })
    }
}

/// Replica-first [`IdentityMinter`]: checks the read-only replica first, returns immediately with
/// ZERO `hub-api` gRPC calls when all items hit, delegates ONLY missing items to `fallback`
/// (`hub-api` `MintEphemeralPseudonyms`), and fails closed on any replica or fallback error.
pub struct ReplicaFirstMinter {
    reader: Arc<dyn IdentityLookup>,
    fallback: Option<Arc<dyn IdentityMinter>>,
    metrics: Arc<StageMetrics>,
}

impl ReplicaFirstMinter {
    /// Builds a [`ReplicaFirstMinter`] wired to `reader`, optional `fallback` (`HubClientMinter`),
    /// and `metrics`.
    #[must_use]
    pub fn new(
        reader: Arc<dyn IdentityLookup>,
        fallback: Option<Arc<dyn IdentityMinter>>,
        metrics: Arc<StageMetrics>,
    ) -> Self {
        Self {
            reader,
            fallback,
            metrics,
        }
    }

    /// Production constructor using [`stage_metrics()`].
    #[must_use]
    pub fn with_global_metrics(
        reader: Arc<dyn IdentityLookup>,
        fallback: Option<Arc<dyn IdentityMinter>>,
    ) -> Self {
        Self::new(reader, fallback, stage_metrics())
    }
}

impl IdentityMinter for ReplicaFirstMinter {
    fn mint_many<'a>(&'a self, tenant_id: &'a str, items: Vec<MintItem>) -> MintResult<'a> {
        Box::pin(async move {
            if items.is_empty() {
                return Ok(HashMap::new());
            }

            let span = tracing::info_span!(
                "identity_db.replica_lookup",
                db.system = "postgresql",
                batch_size = items.len(),
                hit_count = tracing::field::Empty,
                miss_count = tracing::field::Empty,
                outcome = tracing::field::Empty,
            );
            let recorder = span.clone();
            let replica_res = self
                .reader
                .lookup_many(tenant_id, &items)
                .instrument(span)
                .await;

            let mut resolved = match replica_res {
                Ok(hits) => hits,
                Err(err) => {
                    recorder.record("outcome", "error");
                    self.metrics.identity_replica_lookup("error");
                    tracing::error!(
                        error = %err,
                        batch_size = items.len(),
                        "identity replica lookup failed; failing closed (no hub-api stampede, no raw PII forwarded)"
                    );
                    return Err(err);
                }
            };

            let missing: Vec<MintItem> = items
                .iter()
                .filter(|item| {
                    resolved
                        .get(&item.platform_user_id)
                        .is_none_or(|p| p.trim().is_empty())
                })
                .cloned()
                .collect();

            let hit_count = items.len().saturating_sub(missing.len());
            recorder.record("hit_count", hit_count);
            recorder.record("miss_count", missing.len());

            if missing.is_empty() {
                recorder.record("outcome", "hit");
                self.metrics.identity_replica_lookup("hit");
                return Ok(resolved);
            }

            recorder.record("outcome", "miss");
            self.metrics.identity_replica_lookup("miss");

            let Some(fallback) = &self.fallback else {
                self.metrics.identity_hub_mint_fallback("error");
                return Err(TokenizeError::ResolutionUnavailable(
                    "replica miss and no hub-api fallback minter configured".to_string(),
                ));
            };

            let fb_span = tracing::info_span!(
                "identity_db.hub_mint_fallback",
                missing_count = missing.len(),
                outcome = tracing::field::Empty,
            );
            let fb_recorder = fb_span.clone();
            let fb_res = fallback
                .mint_many(tenant_id, missing)
                .instrument(fb_span)
                .await;

            match fb_res {
                Ok(minted) => {
                    for (k, v) in minted {
                        if !v.trim().is_empty() {
                            resolved.insert(k, v);
                        }
                    }
                    // Fail closed if any item is still missing after authoritative mint.
                    if let Some(still_missing) = items.iter().find(|item| {
                        resolved
                            .get(&item.platform_user_id)
                            .is_none_or(|p| p.trim().is_empty())
                    }) {
                        fb_recorder.record("outcome", "error");
                        self.metrics.identity_hub_mint_fallback("error");
                        return Err(TokenizeError::ResolutionUnavailable(format!(
                            "hub-api fallback mint returned no pseudonym for {}",
                            if still_missing.platform_user_id.starts_with("handle:") {
                                "handle:<redacted>"
                            } else {
                                &still_missing.platform_user_id
                            }
                        )));
                    }
                    fb_recorder.record("outcome", "ok");
                    self.metrics.identity_hub_mint_fallback("ok");
                    Ok(resolved)
                }
                Err(err) => {
                    fb_recorder.record("outcome", "error");
                    self.metrics.identity_hub_mint_fallback("error");
                    Err(err)
                }
            }
        })
    }
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used, clippy::expect_used)]

    use super::*;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::Mutex;

    use penguin_spine::PlatformEvent;

    use crate::pii_tokenize::tokenize_event_with_mentions;
    use crate::stage_metrics::test_support::Harness;
    use crate::tokenize_memo::{MemoKey, TokenizeMemo};

    struct FakeLookup {
        calls: AtomicUsize,
        seen_tenants: Mutex<Vec<String>>,
        /// (tenant, platform_user_id) -> pseudonym
        rows: Mutex<HashMap<(String, String), String>>,
        fail: AtomicBool,
    }

    impl FakeLookup {
        fn new(entries: &[(&str, &str, &str)]) -> Arc<Self> {
            let mut map = HashMap::new();
            for (t, puid, pseud) in entries {
                map.insert(
                    ((*t).to_string(), (*puid).to_string()),
                    (*pseud).to_string(),
                );
            }
            Arc::new(Self {
                calls: AtomicUsize::new(0),
                seen_tenants: Mutex::new(Vec::new()),
                rows: Mutex::new(map),
                fail: AtomicBool::new(false),
            })
        }

        fn calls(&self) -> usize {
            self.calls.load(Ordering::SeqCst)
        }
    }

    impl IdentityLookup for FakeLookup {
        fn lookup_many<'a>(
            &'a self,
            tenant_id: &'a str,
            items: &'a [MintItem],
        ) -> LookupFuture<'a> {
            Box::pin(async move {
                self.calls.fetch_add(1, Ordering::SeqCst);
                self.seen_tenants
                    .lock()
                    .unwrap()
                    .push(tenant_id.to_string());
                if self.fail.load(Ordering::SeqCst) {
                    return Err(TokenizeError::ResolutionUnavailable(
                        "simulated replica outage".to_string(),
                    ));
                }
                if tenant_id.is_empty() || tenant_id == "0" || tenant_id.starts_with('-') {
                    return Err(TokenizeError::ResolutionUnavailable(
                        "invalid tenant_id".to_string(),
                    ));
                }
                let rows = self.rows.lock().unwrap();
                let mut out = HashMap::new();
                for item in items {
                    if let Some(pseud) =
                        rows.get(&(tenant_id.to_string(), item.platform_user_id.clone()))
                    {
                        out.insert(item.platform_user_id.clone(), pseud.clone());
                    }
                }
                Ok(out)
            })
        }
    }

    struct RecordingFallback {
        calls: AtomicUsize,
        seen_items: Mutex<Vec<(String, Vec<String>)>>,
        fail: AtomicBool,
    }

    impl RecordingFallback {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                calls: AtomicUsize::new(0),
                seen_items: Mutex::new(Vec::new()),
                fail: AtomicBool::new(false),
            })
        }

        fn calls(&self) -> usize {
            self.calls.load(Ordering::SeqCst)
        }
    }

    impl IdentityMinter for RecordingFallback {
        fn mint_many<'a>(&'a self, tenant_id: &'a str, items: Vec<MintItem>) -> MintResult<'a> {
            Box::pin(async move {
                self.calls.fetch_add(1, Ordering::SeqCst);
                if self.fail.load(Ordering::SeqCst) {
                    return Err(TokenizeError::ResolutionUnavailable(
                        "hub-api mint failed (simulated)".to_string(),
                    ));
                }
                let ids: Vec<String> = items.iter().map(|i| i.platform_user_id.clone()).collect();
                self.seen_items
                    .lock()
                    .unwrap()
                    .push((tenant_id.to_string(), ids));
                Ok(items
                    .into_iter()
                    .map(|i| {
                        let puid = i.platform_user_id;
                        (puid.clone(), format!("hub-{tenant_id}-{puid}"))
                    })
                    .collect())
            })
        }
    }

    fn metrics_pair() -> (Harness, Arc<StageMetrics>) {
        let h = Harness::new();
        let m = Arc::new(StageMetrics::new(&h.meter()));
        (h, m)
    }

    #[test]
    fn replica_dsn_wins_and_primary_is_warn_fallback() {
        let both = DbIdentityConfig::from_values(
            Some("postgresql://ro:pw@postgres-ro:5432/waddlebot".into()),
            Some("postgresql://rw:pw@postgres:5432/waddlebot".into()),
        );
        assert_eq!(both.source, Some(DsnSource::Replica));
        assert!(both.url.as_deref().unwrap().contains("postgres-ro"));

        let primary = DbIdentityConfig::from_values(
            Some("   ".into()),
            Some("postgresql://rw:pw@postgres:5432/waddlebot".into()),
        );
        assert_eq!(primary.source, Some(DsnSource::Primary));
        assert!(primary.url.as_deref().unwrap().contains("@postgres:"));

        let none = DbIdentityConfig::from_values(None, Some(String::new()));
        assert!(none.url.is_none() && none.source.is_none());
    }

    #[test]
    fn redact_scrubs_dsn_and_password() {
        let url = "postgresql://waddles_svc_process:s3cretPW@db-ro:5432/waddlebot";
        let out = redact(&format!("connect {url} password s3cretPW bad"), url);
        assert!(
            !out.contains("s3cretPW") && !out.contains("waddles_svc_process"),
            "{out}"
        );
    }

    #[tokio::test]
    async fn full_replica_hit_makes_zero_hub_api_calls_and_records_hit_metric() {
        let (h, m) = metrics_pair();
        let lookup = FakeLookup::new(&[("7", "111", "uuid-alice-7"), ("7", "222", "uuid-bob-7")]);
        let fallback = RecordingFallback::new();
        let minter = ReplicaFirstMinter::new(lookup.clone(), Some(fallback.clone()), m);

        let ev = PlatformEvent {
            platform: "discord".to_string(),
            event_type: "chat.message".to_string(),
            actor: Some("alice".to_string()),
            payload: serde_json::json!({"user_id": "111", "text": "hi <@222>"})
                .as_object()
                .unwrap()
                .clone(),
            occurred_at: "2026-12-22T00:00:00Z".to_string(),
            source: None,
        };
        let out = tokenize_event_with_mentions(&ev, "7", &minter)
            .await
            .expect("replica hit succeeds");

        assert_eq!(lookup.calls(), 1);
        assert_eq!(fallback.calls(), 0, "zero hub-api calls on replica hit");
        assert_eq!(out.event.actor.as_deref(), Some("{user:uuid-alice-7}"));
        assert_eq!(
            out.event
                .payload
                .get("text")
                .and_then(serde_json::Value::as_str),
            Some("hi {user:uuid-bob-7}")
        );
        assert_eq!(
            h.count(
                "waddles_process_identity_replica_lookup_total",
                &[("outcome", "hit")]
            ),
            1.0
        );
        assert_eq!(
            h.count(
                "waddles_process_identity_hub_mint_fallback_total",
                &[("outcome", "ok")]
            ),
            0.0
        );
    }

    #[tokio::test]
    async fn replica_miss_delegates_only_missing_items_to_hub_api() {
        let (h, m) = metrics_pair();
        let lookup = FakeLookup::new(&[("7", "111", "uuid-alice-7")]);
        let fallback = RecordingFallback::new();
        let minter = ReplicaFirstMinter::new(lookup.clone(), Some(fallback.clone()), m);

        let out = minter
            .mint_many(
                "7",
                vec![
                    MintItem {
                        platform: "discord".to_string(),
                        platform_user_id: "111".to_string(),
                        handle: "alice".to_string(),
                    },
                    MintItem {
                        platform: "discord".to_string(),
                        platform_user_id: "999".to_string(),
                        handle: "newuser".to_string(),
                    },
                ],
            )
            .await
            .expect("partial hit + fallback succeeds");

        assert_eq!(out.get("111").map(String::as_str), Some("uuid-alice-7"));
        assert_eq!(out.get("999").map(String::as_str), Some("hub-7-999"));
        assert_eq!(fallback.calls(), 1);
        let seen = fallback.seen_items.lock().unwrap();
        assert_eq!(
            seen.as_slice(),
            &[("7".to_string(), vec!["999".to_string()])]
        );
        assert_eq!(
            h.count(
                "waddles_process_identity_replica_lookup_total",
                &[("outcome", "miss")]
            ),
            1.0
        );
        assert_eq!(
            h.count(
                "waddles_process_identity_hub_mint_fallback_total",
                &[("outcome", "ok")]
            ),
            1.0
        );
    }

    #[tokio::test]
    async fn replica_error_fails_closed_without_calling_hub_api() {
        let (h, m) = metrics_pair();
        let lookup = FakeLookup::new(&[("7", "111", "uuid-alice-7")]);
        lookup.fail.store(true, Ordering::SeqCst);
        let fallback = RecordingFallback::new();
        let minter = ReplicaFirstMinter::new(lookup, Some(fallback.clone()), m);

        let err = minter
            .mint_many(
                "7",
                vec![MintItem {
                    platform: "discord".to_string(),
                    platform_user_id: "111".to_string(),
                    handle: "alice".to_string(),
                }],
            )
            .await
            .expect_err("replica error must fail closed");

        assert!(matches!(err, TokenizeError::ResolutionUnavailable(_)));
        assert_eq!(
            fallback.calls(),
            0,
            "replica error must not stampede hub-api"
        );
        assert_eq!(
            h.count(
                "waddles_process_identity_replica_lookup_total",
                &[("outcome", "error")]
            ),
            1.0
        );
    }

    #[tokio::test]
    async fn hub_fallback_error_fails_closed_on_replica_miss() {
        let (h, m) = metrics_pair();
        let lookup = FakeLookup::new(&[]);
        let fallback = RecordingFallback::new();
        fallback.fail.store(true, Ordering::SeqCst);
        let minter = ReplicaFirstMinter::new(lookup, Some(fallback), m);

        let err = minter
            .mint_many(
                "7",
                vec![MintItem {
                    platform: "discord".to_string(),
                    platform_user_id: "999".to_string(),
                    handle: "newuser".to_string(),
                }],
            )
            .await
            .expect_err("fallback failure must fail closed");
        assert!(matches!(err, TokenizeError::ResolutionUnavailable(_)));
        assert_eq!(
            h.count(
                "waddles_process_identity_hub_mint_fallback_total",
                &[("outcome", "error")]
            ),
            1.0
        );
    }

    #[tokio::test]
    async fn cross_tenant_lookup_does_not_return_another_tenants_uuid() {
        let (_h, m) = metrics_pair();
        let lookup = FakeLookup::new(&[("7", "111", "uuid-tenant-7")]);
        let fallback = RecordingFallback::new();
        fallback.fail.store(true, Ordering::SeqCst);
        let minter = ReplicaFirstMinter::new(lookup.clone(), Some(fallback), m);

        // Tenant 8 must NOT see tenant 7's pseudonym for platform_user_id "111".
        let hits_for_8 = lookup
            .lookup_many(
                "8",
                &[MintItem {
                    platform: "discord".to_string(),
                    platform_user_id: "111".to_string(),
                    handle: "alice".to_string(),
                }],
            )
            .await
            .unwrap();
        assert!(hits_for_8.is_empty(), "tenant 8 must not see tenant 7 row");

        // Invalid/zero tenant is rejected fail-closed before touching fallback.
        let err = minter
            .mint_many(
                "0",
                vec![MintItem {
                    platform: "discord".to_string(),
                    platform_user_id: "111".to_string(),
                    handle: "alice".to_string(),
                }],
            )
            .await
            .expect_err("zero tenant must be refused");
        assert!(matches!(err, TokenizeError::ResolutionUnavailable(_)));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn load_160_consumers_known_users_zero_hub_calls_and_one_replica_lookup() {
        let (h, m) = metrics_pair();
        let lookup = FakeLookup::new(&[("7", "111", "uuid-alice-7"), ("7", "222", "uuid-bob-7")]);
        let fallback = RecordingFallback::new();
        let minter = Arc::new(ReplicaFirstMinter::new(
            lookup.clone(),
            Some(fallback.clone()),
            Arc::clone(&m),
        ));
        let memo = Arc::new(TokenizeMemo::new(Duration::from_secs(60), 1024, m));
        let ev = PlatformEvent {
            platform: "discord".to_string(),
            event_type: "chat.message".to_string(),
            actor: Some("AliceRealName".to_string()),
            payload: serde_json::json!({"user_id": "111", "text": "!ping <@222>"})
                .as_object()
                .unwrap()
                .clone(),
            occurred_at: "2026-12-22T00:00:00Z".to_string(),
            source: None,
        };
        let key = MemoKey::new(
            "acme",
            Some(7),
            Some(3),
            "waddles:t:acme:c:main:src:discord:g1:events",
            "1700000000000-0",
            "evt-160",
            &ev,
        )
        .unwrap();

        let mut tasks = Vec::with_capacity(160);
        for _ in 0..160 {
            let (memo, minter, ev, key) = (
                Arc::clone(&memo),
                Arc::clone(&minter),
                ev.clone(),
                key.clone(),
            );
            tasks.push(tokio::spawn(async move {
                memo.tokenize(key, &ev, "7", minter.as_ref()).await
            }));
        }
        let mut results = Vec::with_capacity(160);
        for t in tasks {
            results.push(t.await.unwrap().expect("tokenization succeeds"));
        }

        assert_eq!(results.len(), 160);
        assert_eq!(
            lookup.calls(),
            1,
            "single-flight memo: 1 replica lookup across 160 consumers"
        );
        assert_eq!(fallback.calls(), 0, "known users: 0 hub-api gRPC calls");
        let first = &results[0];
        assert!(results
            .iter()
            .all(|r| r.event == first.event && r.mentions == first.mentions));
        let rendered = serde_json::to_string(&first.event).unwrap();
        assert!(!rendered.contains("AliceRealName") && !rendered.contains("<@222>"));
        assert_eq!(
            h.count(
                "waddles_process_identity_replica_lookup_total",
                &[("outcome", "hit")]
            ),
            1.0
        );
    }

    #[tokio::test]
    async fn unreachable_database_fails_closed_and_backs_off() {
        let reader = PgIdentityReader::new(
            "postgresql://waddles_svc_process:pw@127.0.0.1:1/waddlebot".to_string(),
            Duration::from_millis(200),
        )
        .with_failure_backoff(Duration::from_secs(60));
        let items = vec![MintItem {
            platform: "discord".to_string(),
            platform_user_id: "111".to_string(),
            handle: "alice".to_string(),
        }];
        let first = reader.lookup_many("7", &items).await.unwrap_err();
        assert!(matches!(first, TokenizeError::ResolutionUnavailable(_)));
        let second = reader.lookup_many("7", &items).await.unwrap_err();
        assert!(
            second.to_string().contains("failing fast"),
            "second call should hit backoff: {second}"
        );
    }
}
