//! `RelayService.TestDestination` server (relay.proto, WP2 contract): hub-api asks svc-streaming
//! to test one owner-entered destination. svc-streaming opens the sealed destination itself
//! (`crate::relay_keys`), re-validates it at dial time and performs a short RTMP(S) connect +
//! handshake + publish request with NO media (`forwarder::probe_destination`), then writes
//! `last_result_code` / `last_checked_at`. No URL or key ever crosses the wire; `message` is a
//! closed, key-free label.
//!
//! Served on the rooms gRPC listener (same mTLS + ES256 machine JWT). Scope
//! `streaming.relay:test`; `api_version` must be `v1`. The community is bound by UUID and the
//! destination must belong to one of that community's streaming configs (else `NOT_FOUND`
//! result, never another community's row).

use std::sync::{Arc, OnceLock};
use std::time::Duration;

use async_trait::async_trait;
use sea_orm::{ConnectionTrait, DatabaseConnection, DbBackend, EntityTrait, Statement};
use tonic::{Request, Response, Status};

use super::grpc::pb::relay_service_server::RelayService;
use super::grpc::pb::{TestDestinationRequest, TestDestinationResponse};
use super::grpc::{bearer_claims, API_VERSION};
use super::grpc_auth::{ServiceJwtVerifier, SCOPE_RELAY_TEST};
use crate::db::entities::{streaming_config, streaming_destination};
use crate::egress::relay::dial::DialGuard;
use crate::egress::relay::forwarder::probe_destination;
use crate::relay_keys::{
    community_relay_ctx, open_row, persist_result, relay_flag_enabled, OpenedDestination,
    RelayKeySource, RelayResultCode,
};

/// Whole-test bound (key fetch + dial + handshake); comfortably under hub-api's call deadline
/// is hub-api's concern -- this only guarantees the server never hangs.
const TEST_TIMEOUT: Duration = Duration::from_secs(25);

/// Runs one destination test; production is [`DbDestinationTester`].
#[async_trait]
pub trait DestinationTester: Send + Sync {
    /// Tests `destination_uuid` of `community_uuid`; returns the outcome and a closed label.
    async fn test(
        &self,
        community_uuid: &str,
        destination_uuid: &str,
    ) -> (RelayResultCode, &'static str);
}

static TESTER: OnceLock<Arc<dyn DestinationTester>> = OnceLock::new();

/// Installs the process-wide tester (startup wiring). A second install is ignored.
pub fn install_tester(tester: Arc<dyn DestinationTester>) {
    let _ = TESTER.set(tester);
}

/// The `RelayService` implementation.
pub struct RelayGrpc {
    auth: Arc<ServiceJwtVerifier>,
    tester: Option<Arc<dyn DestinationTester>>,
}

impl RelayGrpc {
    /// Uses the installed process-wide tester (if any).
    #[must_use]
    pub fn new(auth: Arc<ServiceJwtVerifier>) -> Self {
        Self {
            auth,
            tester: TESTER.get().cloned(),
        }
    }

    /// Explicit tester (tests).
    #[must_use]
    pub fn with_tester(auth: Arc<ServiceJwtVerifier>, tester: Arc<dyn DestinationTester>) -> Self {
        Self {
            auth,
            tester: Some(tester),
        }
    }
}

#[tonic::async_trait]
impl RelayService for RelayGrpc {
    async fn test_destination(
        &self,
        request: Request<TestDestinationRequest>,
    ) -> Result<Response<TestDestinationResponse>, Status> {
        bearer_claims(&self.auth, request.metadata(), &[SCOPE_RELAY_TEST])?;
        let req = request.into_inner();
        if req.api_version != API_VERSION {
            return Err(Status::unimplemented(format!(
                "api_version {} not supported",
                req.api_version
            )));
        }
        let (Ok(community), Ok(destination)) = (
            uuid::Uuid::parse_str(&req.community_uuid),
            uuid::Uuid::parse_str(&req.destination_uuid),
        ) else {
            return Err(Status::invalid_argument(
                "community_uuid and destination_uuid must be UUIDs",
            ));
        };
        let Some(tester) = &self.tester else {
            return Err(Status::unavailable(
                "relay destination testing is not configured",
            ));
        };
        let span = tracing::info_span!("relay.test_destination", destination_uuid = %destination);
        let (code, message) = tracing::Instrument::instrument(
            tester.test(&community.to_string(), &destination.to_string()),
            span,
        )
        .await;
        tracing::info!(destination_uuid = %destination, result = code.label(), "relay: destination test finished");
        Ok(Response::new(TestDestinationResponse {
            result_code: i32::from(code.code()),
            message: message.to_string(),
        }))
    }
}

/// DB-backed tester: resolves the community by UUID, the destination by UUID within that
/// community, opens it with the tenant `stream-relay` key, probes it and persists the result.
pub struct DbDestinationTester {
    db: DbFactory,
    keys: Arc<dyn RelayKeySource>,
    guard: DialGuard,
    tls: Arc<rustls::ClientConfig>,
    flag: fn() -> bool,
}

/// Lazy DB-connection factory (the process-wide pooled connection in production).
pub type DbFactory = Arc<
    dyn Fn() -> futures::future::BoxFuture<'static, anyhow::Result<DatabaseConnection>>
        + Send
        + Sync,
>;

impl DbDestinationTester {
    /// Builds a tester over a lazy DB-connection factory; the relay flag is read from its env
    /// baseline on every test.
    pub fn new(
        db: DbFactory,
        keys: Arc<dyn RelayKeySource>,
        guard: DialGuard,
        tls: Arc<rustls::ClientConfig>,
    ) -> Self {
        Self {
            db,
            keys,
            guard,
            tls,
            flag: relay_flag_enabled,
        }
    }

    /// Overrides the flag source (tests; avoids racing on the process environment).
    #[must_use]
    pub fn with_flag(mut self, flag: fn() -> bool) -> Self {
        self.flag = flag;
        self
    }

    async fn run(
        &self,
        community_uuid: &str,
        destination_uuid: &str,
    ) -> (RelayResultCode, &'static str) {
        if !(self.flag)() {
            return (RelayResultCode::RelayDisabled, "relay is disabled");
        }
        let db = match (self.db)().await {
            Ok(db) => db,
            Err(err) => {
                tracing::error!(error = %err, "relay test: no database connection");
                return (
                    RelayResultCode::KeyUnavailable,
                    "destination store unavailable",
                );
            }
        };
        let Some(row) = find_owned_destination(&db, community_uuid, destination_uuid).await else {
            return (RelayResultCode::NotFound, "destination not found");
        };
        let (row, community_id) = row;
        let ctx = match community_relay_ctx(&db, community_id).await {
            Ok(Some(ctx)) => ctx,
            _ => return (RelayResultCode::NotFound, "destination not found"),
        };
        let (code, message) = match open_row(self.keys.as_ref(), &row, &ctx).await {
            Err(code) => (code, closed_message(code)),
            Ok(secret) => {
                let dest = OpenedDestination {
                    id: row.id,
                    destination_uuid: row.public_id.clone(),
                    platform_code: row.platform_code.unwrap_or(0),
                    secret,
                };
                let (code, _detail) = probe_destination(&self.guard, &self.tls, &dest).await;
                (code, closed_message(code))
            }
        };
        persist_result(&db, row.id, &row.public_id, code).await;
        (code, message)
    }
}

#[async_trait]
impl DestinationTester for DbDestinationTester {
    async fn test(
        &self,
        community_uuid: &str,
        destination_uuid: &str,
    ) -> (RelayResultCode, &'static str) {
        match tokio::time::timeout(TEST_TIMEOUT, self.run(community_uuid, destination_uuid)).await {
            Ok(r) => r,
            Err(_) => (
                RelayResultCode::Timeout,
                closed_message(RelayResultCode::Timeout),
            ),
        }
    }
}

/// The closed, key-free message for each outcome.
#[must_use]
pub fn closed_message(code: RelayResultCode) -> &'static str {
    match code {
        RelayResultCode::Ok => "connected",
        RelayResultCode::ConnectFailed | RelayResultCode::UpstreamLost => "destination unreachable",
        RelayResultCode::PublishRejected => "destination rejected the stream key",
        RelayResultCode::KeyUnavailable | RelayResultCode::DecryptFailed => {
            "destination key unavailable"
        }
        RelayResultCode::Timeout => "destination timed out",
        RelayResultCode::NotFound => "destination not found",
        RelayResultCode::DestinationRejected => "destination address is not allowed",
        RelayResultCode::CapExceeded => "destination cap reached",
        RelayResultCode::TokensExhausted => "relay tokens exhausted",
        RelayResultCode::RelayDisabled => "relay is disabled",
        RelayResultCode::LegacySealRefused => "stream key must be re-entered",
    }
}

/// The destination row with `public_id = destination_uuid` whose config belongs to the
/// community `community_uuid`, plus that community's numeric id.
async fn find_owned_destination(
    db: &DatabaseConnection,
    community_uuid: &str,
    destination_uuid: &str,
) -> Option<(streaming_destination::Model, i32)> {
    let backend = db.get_database_backend();
    let sql = match backend {
        DbBackend::Postgres => "SELECT id FROM communities WHERE CAST(public_id AS TEXT) = $1",
        _ => "SELECT id FROM communities WHERE CAST(public_id AS TEXT) = ?",
    };
    let community_id: i32 = db
        .query_one_raw(Statement::from_sql_and_values(
            backend,
            sql,
            [community_uuid.into()],
        ))
        .await
        .ok()??
        .try_get("", "id")
        .ok()?;
    use sea_orm::{ColumnTrait, QueryFilter};
    let row = streaming_destination::Entity::find()
        .filter(streaming_destination::Column::PublicId.eq(destination_uuid))
        .one(db)
        .await
        .ok()??;
    let config = streaming_config::Entity::find_by_id(row.config_id)
        .one(db)
        .await
        .ok()??;
    (config.community_id == community_id).then_some((row, community_id))
}

#[cfg(test)]
mod tests;
