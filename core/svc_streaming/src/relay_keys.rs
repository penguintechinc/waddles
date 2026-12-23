//! Owner-entered relay destinations: load, cap, and open (`streaming_destinations`, WP3).
//!
//! hub-api seals each destination's `server_url` and `stream_key` (seal_format 2) under the
//! tenant's `stream-relay` key -- the exact key hub-api's `KeyService.GetTenantDek(purpose =
//! TENANT_DEK_PURPOSE_STREAM_RELAY)` hands svc-streaming (and only svc-streaming). The issued key
//! opens a column DIRECTLY (no further HKDF):
//!
//! ```text
//! plaintext = open_with_subkey(key, base64decode(column),
//!     build_aad(["stream-destination", tenant_uuid, community_uuid, destination_uuid, field],
//!               dek_version))        field = "server_url" | "stream_key"
//! ```
//!
//! Fail loud, never a fallback: a legacy (`seal_format = 1`) row, an unavailable key or a failed
//! open skips THAT destination with an ERROR log (destination UUID + reason code, never a URL
//! or key), a `streaming_relay_key_unavailable_total{reason}` count and a `last_result_code`
//! write; the ingest, HLS and every other destination continue. Decrypted secrets live only in
//! [`DestinationSecret`] (zeroized on drop, redacted `Debug`).
//!
//! Defence in depth for the owner's cap decision: a Free community relays to at most
//! [`FREE_MAX_DESTINATIONS`] destinations (oldest first); extras are refused with
//! [`RelayResultCode::CapExceeded`]. Premium is uncapped here.

use std::future::Future;
use std::pin::Pin;

use base64::Engine as _;
use bundle_host_crypto::envelope::{build_aad, open_with_subkey};
use bundle_host_crypto::{Dek, DekProvider};
use sea_orm::{
    ColumnTrait, ConnectionTrait, DatabaseConnection, DbBackend, EntityTrait, QueryFilter,
    QueryOrder, Statement,
};
use zeroize::Zeroizing;

use crate::db::entities::streaming_destination::{self, SEAL_FORMAT_TENANT};
use crate::telemetry::relay::RelayTelemetry;

/// Env baseline of the `waddles.streaming.relay` flag (PostHog -> ENV -> default chain; this
/// service has no PostHog client yet, same as `rooms.moderation`). Unset/unseen = OFF.
pub const RELAY_FLAG_ENV: &str = "FLAG_WADDLES_STREAMING_RELAY";

/// `waddles.streaming.relay`: OFF (default, unseen) means no relay is spawned and destinations
/// are not read. Re-read on every relay start so an operator flip takes effect on the next
/// publish.
#[must_use]
pub fn relay_flag_enabled() -> bool {
    std::env::var(RELAY_FLAG_ENV)
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "on"))
        .unwrap_or(false)
}

/// Free-community destination cap (owner decision 2026-12-03); Premium is unlimited.
pub const FREE_MAX_DESTINATIONS: usize = 3;

/// First AAD part: domain-separates destination ciphertext from every other envelope user.
pub const AAD_DOMAIN: &str = "stream-destination";
/// AAD field label of the `rtmp_url_enc` column.
pub const FIELD_SERVER_URL: &str = "server_url";
/// AAD field label of the `stream_key_enc` column.
pub const FIELD_STREAM_KEY: &str = "stream_key";

/// Relay outcome. Fine-grained for logs/metrics ([`Self::label`]); persisted to
/// `streaming_destinations.last_result_code` and returned by `RelayService.TestDestination` as
/// the CLOSED `TestDestinationResult` set of `relay.proto` ([`Self::code`], values 1-8).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum RelayResultCode {
    /// Connected and publishing (or the test handshake succeeded).
    Ok,
    /// The tenant `stream-relay` key could not be obtained (broker down/denied/unconfigured).
    KeyUnavailable,
    /// `seal_format = 1`: legacy platform-key seal, owner must re-enter the key.
    LegacySealRefused,
    /// The envelope failed to open (tampered, wrong binding, malformed).
    DecryptFailed,
    /// Dial-time validation refused the destination (scheme / non-global address).
    DestinationRejected,
    /// TCP/TLS connect refused / failed.
    ConnectFailed,
    /// Connect, TLS or publish exchange timed out.
    Timeout,
    /// RTMP handshake/connect/publish refused by the platform.
    PublishRejected,
    /// Over the community's destination cap.
    CapExceeded,
    /// Token debit refused (community cap or tenant pool exhausted).
    TokensExhausted,
    /// Relay flag `waddles.streaming.relay` is OFF.
    RelayDisabled,
    /// The upstream connection dropped mid-stream.
    UpstreamLost,
    /// A required row/context is missing (community/tenant/destination not found).
    NotFound,
}

impl RelayResultCode {
    /// The persisted / wire `TestDestinationResult` value (relay.proto, closed set 1-8).
    #[must_use]
    pub fn code(self) -> i16 {
        match self {
            Self::Ok => 1,
            Self::ConnectFailed | Self::UpstreamLost => 2,
            Self::PublishRejected => 3,
            Self::KeyUnavailable | Self::DecryptFailed => 4,
            Self::Timeout => 5,
            Self::NotFound => 6,
            Self::DestinationRejected
            | Self::CapExceeded
            | Self::TokensExhausted
            | Self::RelayDisabled => 7,
            Self::LegacySealRefused => 8,
        }
    }

    /// Stable, low-cardinality metric/log label.
    #[must_use]
    pub fn label(self) -> &'static str {
        match self {
            Self::Ok => "ok",
            Self::KeyUnavailable => "key_unavailable",
            Self::LegacySealRefused => "legacy_seal",
            Self::DecryptFailed => "decrypt_failed",
            Self::DestinationRejected => "destination_rejected",
            Self::ConnectFailed => "connect_failed",
            Self::Timeout => "timeout",
            Self::PublishRejected => "publish_rejected",
            Self::CapExceeded => "cap_exceeded",
            Self::TokensExhausted => "tokens_exhausted",
            Self::RelayDisabled => "relay_disabled",
            Self::UpstreamLost => "upstream_lost",
            Self::NotFound => "not_found",
        }
    }
}

/// A decrypted destination credential. Zeroized on drop; `Debug` never prints it.
pub struct DestinationSecret {
    server_url: Zeroizing<String>,
    stream_key: Zeroizing<String>,
}

impl DestinationSecret {
    /// Builds a secret from already-opened parts (tests and the open path only).
    #[must_use]
    pub fn new(server_url: String, stream_key: String) -> Self {
        Self {
            server_url: Zeroizing::new(server_url),
            stream_key: Zeroizing::new(stream_key),
        }
    }

    /// The ingest server URL (`rtmp[s]://host[:port]/app`). Callers must never log it.
    #[must_use]
    pub fn server_url_unredacted(&self) -> &str {
        &self.server_url
    }

    /// The platform stream key. Callers must never log it.
    #[must_use]
    pub fn stream_key_unredacted(&self) -> &str {
        &self.stream_key
    }
}

impl std::fmt::Debug for DestinationSecret {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("DestinationSecret(<redacted>)")
    }
}

/// One destination ready to relay.
#[derive(Debug)]
pub struct OpenedDestination {
    /// `streaming_destinations.id` (internal; used only for the health write).
    pub id: i32,
    /// `streaming_destinations.public_id` -- the only id that appears in logs/metrics context.
    pub destination_uuid: String,
    /// `platform_code` (1 twitch .. 5 custom), `0` when NULL.
    pub platform_code: i16,
    /// The decrypted credential.
    pub secret: DestinationSecret,
}

/// A destination this relay start refused, and why.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RefusedDestination {
    /// `streaming_destinations.id`.
    pub id: i32,
    /// `streaming_destinations.public_id`.
    pub destination_uuid: String,
    /// The persisted result code.
    pub code: RelayResultCode,
}

/// Everything a relay start produced.
#[derive(Debug, Default)]
pub struct RelayLoad {
    /// Destinations to relay to, oldest first.
    pub opened: Vec<OpenedDestination>,
    /// Destinations refused (legacy seal, key/open failure, cap).
    pub refused: Vec<RefusedDestination>,
}

/// The tenant/community bindings a destination's AAD and cap need.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommunityRelayCtx {
    /// Numeric community id (internal).
    pub community_id: i32,
    /// `communities.public_id`.
    pub community_uuid: String,
    /// Numeric tenant id (the broker contract key).
    pub tenant_id: i32,
    /// `tenants.public_id`.
    pub tenant_uuid: String,
    /// `communities.is_premium` (denormalized copy of the active tier allocation).
    pub is_premium: bool,
}

type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Dyn-safe source of the tenant `stream-relay` key. Production: the TTL-cached gRPC broker
/// provider built with purpose `stream-relay`; tests: a fixed key.
pub trait RelayKeySource: Send + Sync {
    /// The key for `tenant_id` at `dek_version`, or a secret-free reason.
    fn relay_key<'a>(
        &'a self,
        tenant_id: &'a str,
        dek_version: u32,
    ) -> BoxFuture<'a, Result<Dek, String>>;
}

impl<D: DekProvider> RelayKeySource for D {
    fn relay_key<'a>(
        &'a self,
        tenant_id: &'a str,
        dek_version: u32,
    ) -> BoxFuture<'a, Result<Dek, String>> {
        Box::pin(async move {
            self.get_dek_version(tenant_id, dek_version)
                .await
                .map_err(|e| e.reason)
        })
    }
}

/// Opens one sealed column value with the issued `stream-relay` key. The error is a fixed
/// label (never ciphertext, plaintext or key material).
pub fn open_field(
    key: &Dek,
    wire_b64: &str,
    tenant_uuid: &str,
    community_uuid: &str,
    destination_uuid: &str,
    field: &str,
    dek_version: u32,
) -> Result<Zeroizing<String>, &'static str> {
    let envelope = base64::engine::general_purpose::STANDARD
        .decode(wire_b64.trim())
        .map_err(|_| "not base64")?;
    let aad = build_aad(
        &[
            AAD_DOMAIN,
            tenant_uuid,
            community_uuid,
            destination_uuid,
            field,
        ],
        dek_version,
    );
    let plain =
        Zeroizing::new(open_with_subkey(key, &envelope, &aad).map_err(|e| e.result_label())?);
    let text = std::str::from_utf8(&plain).map_err(|_| "not utf-8")?;
    Ok(Zeroizing::new(text.to_string()))
}

/// Resolves the relay context (UUIDs + tier) for a community. `Ok(None)` when the community or
/// its tenant row (or a public id) is missing.
pub async fn community_relay_ctx(
    db: &DatabaseConnection,
    community_id: i32,
) -> Result<Option<CommunityRelayCtx>, sea_orm::DbErr> {
    let backend = db.get_database_backend();
    let sql = match backend {
        DbBackend::Postgres => {
            "SELECT CAST(c.public_id AS TEXT) AS community_uuid, c.tenant_id AS tenant_id, \
             CAST(t.public_id AS TEXT) AS tenant_uuid, COALESCE(c.is_premium, FALSE) AS is_premium \
             FROM communities c JOIN tenants t ON t.id = c.tenant_id WHERE c.id = $1"
        }
        _ => {
            "SELECT CAST(c.public_id AS TEXT) AS community_uuid, c.tenant_id AS tenant_id, \
             CAST(t.public_id AS TEXT) AS tenant_uuid, COALESCE(c.is_premium, 0) AS is_premium \
             FROM communities c JOIN tenants t ON t.id = c.tenant_id WHERE c.id = ?"
        }
    };
    let Some(row) = db
        .query_one_raw(Statement::from_sql_and_values(
            backend,
            sql,
            [community_id.into()],
        ))
        .await?
    else {
        return Ok(None);
    };
    let community_uuid: Option<String> = row.try_get("", "community_uuid")?;
    let tenant_uuid: Option<String> = row.try_get("", "tenant_uuid")?;
    let tenant_id: i32 = row.try_get("", "tenant_id")?;
    let is_premium: bool = row.try_get("", "is_premium")?;
    Ok(match (community_uuid, tenant_uuid) {
        (Some(c), Some(t)) if !c.is_empty() && !t.is_empty() => Some(CommunityRelayCtx {
            community_id,
            community_uuid: c,
            tenant_id,
            tenant_uuid: t,
            is_premium,
        }),
        _ => None,
    })
}

/// Loads the enabled destinations of `config_id`, applies the cap, and opens every eligible
/// one. Never fails as a whole: each problem is a [`RefusedDestination`] (already logged,
/// counted and persisted to `last_result_code`).
pub async fn load_relay_destinations(
    db: &DatabaseConnection,
    keys: &dyn RelayKeySource,
    config_id: i32,
    ctx: &CommunityRelayCtx,
    telemetry: &RelayTelemetry,
) -> Result<RelayLoad, sea_orm::DbErr> {
    let rows = streaming_destination::Entity::find()
        .filter(streaming_destination::Column::ConfigId.eq(config_id))
        .filter(streaming_destination::Column::Enabled.eq(true))
        .filter(streaming_destination::Column::ForceCut.eq(false))
        .order_by_asc(streaming_destination::Column::Id)
        .all(db)
        .await?;
    let mut load = RelayLoad::default();
    let mut eligible = 0usize;
    for row in rows {
        let refuse = |code: RelayResultCode| RefusedDestination {
            id: row.id,
            destination_uuid: row.public_id.clone(),
            code,
        };
        if !ctx.is_premium && eligible >= FREE_MAX_DESTINATIONS {
            tracing::error!(
                destination_uuid = %row.public_id,
                community_uuid = %ctx.community_uuid,
                cap = FREE_MAX_DESTINATIONS,
                reason = RelayResultCode::CapExceeded.label(),
                "relay: destination refused -- Free community destination cap reached (ingest and other destinations continue)"
            );
            telemetry.refusal(RelayResultCode::CapExceeded);
            load.refused.push(refuse(RelayResultCode::CapExceeded));
            continue;
        }
        match open_row(keys, &row, ctx).await {
            Ok(secret) => {
                eligible += 1;
                load.opened.push(OpenedDestination {
                    id: row.id,
                    destination_uuid: row.public_id.clone(),
                    platform_code: row.platform_code.unwrap_or(0),
                    secret,
                });
            }
            Err(code) => {
                tracing::error!(
                    destination_uuid = %row.public_id,
                    community_uuid = %ctx.community_uuid,
                    reason = code.label(),
                    "relay: destination skipped -- its credential could not be opened (no fallback; ingest and other destinations continue)"
                );
                telemetry.key_unavailable(code);
                telemetry.refusal(code);
                load.refused.push(refuse(code));
            }
        }
    }
    for refused in &load.refused {
        persist_result(db, refused.id, &refused.destination_uuid, refused.code).await;
    }
    Ok(load)
}

/// Writes `last_result_code`; a failed write is logged (never fatal to the relay).
pub async fn persist_result(
    db: &DatabaseConnection,
    id: i32,
    destination_uuid: &str,
    code: RelayResultCode,
) {
    if let Err(err) = streaming_destination::record_result(db, id, code.code()).await {
        tracing::error!(destination_uuid, error = %err, "relay: failed to persist last_result_code");
    }
}

/// Opens both sealed columns of one row, mapping every failure to a result code.
pub async fn open_row(
    keys: &dyn RelayKeySource,
    row: &streaming_destination::Model,
    ctx: &CommunityRelayCtx,
) -> Result<DestinationSecret, RelayResultCode> {
    if row.seal_format != SEAL_FORMAT_TENANT {
        return Err(RelayResultCode::LegacySealRefused);
    }
    let dek_version = row
        .dek_version
        .and_then(|v| u32::try_from(v).ok())
        .filter(|v| *v >= 1)
        .ok_or(RelayResultCode::DecryptFailed)?;
    let key = keys
        .relay_key(&ctx.tenant_id.to_string(), dek_version)
        .await
        .map_err(|reason| {
            tracing::error!(destination_uuid = %row.public_id, dek_version, %reason, "relay: tenant stream-relay key unavailable");
            RelayResultCode::KeyUnavailable
        })?;
    let open = |wire: &str, field: &str| {
        open_field(
            &key,
            wire,
            &ctx.tenant_uuid,
            &ctx.community_uuid,
            &row.public_id,
            field,
            dek_version,
        )
        .map_err(|why| {
            tracing::error!(destination_uuid = %row.public_id, field, reason = why, "relay: destination envelope failed to open");
            RelayResultCode::DecryptFailed
        })
    };
    let mut server_url = open(&row.rtmp_url_enc, FIELD_SERVER_URL)?;
    let mut stream_key = open(&row.stream_key_enc, FIELD_STREAM_KEY)?;
    Ok(DestinationSecret::new(
        std::mem::take(&mut *server_url),
        std::mem::take(&mut *stream_key),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use bundle_host_crypto::envelope::seal_with_subkey;
    use sea_orm::{ConnectionTrait, Database};

    const GOLDEN: &str =
        include_str!("../../../hub_api/tests/fixtures/stream_relay_golden_vector.json");

    fn hex(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).unwrap_or_else(|e| panic!("{e}")))
            .collect()
    }

    fn key_from(bytes: &[u8]) -> Dek {
        let mut k = [0u8; 32];
        k.copy_from_slice(bytes);
        Zeroizing::new(k)
    }

    #[test]
    fn golden_vector_from_hub_api_opens_byte_for_byte() {
        let v: serde_json::Value = serde_json::from_str(GOLDEN).unwrap_or_else(|e| panic!("{e}"));
        let key = key_from(&hex(v["subkey_hex"].as_str().unwrap_or_default()));
        let parts: Vec<&str> = v["aad_parts"]
            .as_array()
            .unwrap_or_else(|| panic!("aad_parts"))
            .iter()
            .map(|p| p.as_str().unwrap_or_default())
            .collect();
        let dek_version = u32::try_from(v["dek_version"].as_u64().unwrap_or(0)).unwrap_or(0);
        assert_eq!(
            build_aad(&parts, dek_version),
            hex(v["aad_hex"].as_str().unwrap_or_default())
        );
        assert_eq!(parts[0], AAD_DOMAIN);
        let opened = open_field(
            &key,
            v["wire"].as_str().unwrap_or_default(),
            parts[1],
            parts[2],
            parts[3],
            parts[4],
            dek_version,
        )
        .unwrap_or_else(|e| panic!("{e}"));
        assert_eq!(
            opened.as_bytes(),
            hex(v["plaintext_hex"].as_str().unwrap_or_default()).as_slice()
        );
        // Wrong field binding or version must not open.
        let wire = v["wire"].as_str().unwrap_or_default();
        assert!(open_field(
            &key,
            wire,
            parts[1],
            parts[2],
            parts[3],
            FIELD_SERVER_URL,
            dek_version
        )
        .is_err());
        assert!(open_field(
            &key,
            wire,
            parts[1],
            parts[2],
            parts[3],
            parts[4],
            dek_version + 1
        )
        .is_err());
    }

    #[test]
    fn persisted_codes_are_the_closed_relay_proto_set() {
        use crate::rooms::grpc::pb::TestDestinationResult as T;
        let all = [
            RelayResultCode::Ok,
            RelayResultCode::KeyUnavailable,
            RelayResultCode::LegacySealRefused,
            RelayResultCode::DecryptFailed,
            RelayResultCode::DestinationRejected,
            RelayResultCode::ConnectFailed,
            RelayResultCode::Timeout,
            RelayResultCode::PublishRejected,
            RelayResultCode::CapExceeded,
            RelayResultCode::TokensExhausted,
            RelayResultCode::RelayDisabled,
            RelayResultCode::UpstreamLost,
            RelayResultCode::NotFound,
        ];
        for c in all {
            let v = i32::from(c.code());
            assert!(
                T::try_from(v).is_ok() && v != T::Unspecified as i32,
                "{c:?}"
            );
        }
        assert_eq!(i32::from(RelayResultCode::Ok.code()), T::Ok as i32);
        assert_eq!(
            i32::from(RelayResultCode::LegacySealRefused.code()),
            T::KeyReentryRequired as i32
        );
        assert_eq!(
            i32::from(RelayResultCode::DestinationRejected.code()),
            T::Blocked as i32
        );
        assert_eq!(
            i32::from(RelayResultCode::Timeout.code()),
            T::Timeout as i32
        );
        assert_eq!(
            i32::from(RelayResultCode::PublishRejected.code()),
            T::AuthRejected as i32
        );
        assert_eq!(
            i32::from(RelayResultCode::ConnectFailed.code()),
            T::Unreachable as i32
        );
        assert_eq!(
            i32::from(RelayResultCode::KeyUnavailable.code()),
            T::KeyUnavailable as i32
        );
        assert_eq!(
            i32::from(RelayResultCode::NotFound.code()),
            T::NotFound as i32
        );
    }

    #[test]
    fn secret_debug_is_redacted() {
        let s = DestinationSecret::new("rtmp://h/app".into(), "live_sk_123".into());
        let dbg = format!("{s:?}");
        assert!(!dbg.contains("live_sk_123") && !dbg.contains("rtmp://"));
    }

    struct FixedKey(Option<[u8; 32]>);
    impl RelayKeySource for FixedKey {
        fn relay_key<'a>(&'a self, _t: &'a str, _v: u32) -> BoxFuture<'a, Result<Dek, String>> {
            let k = self.0;
            Box::pin(async move {
                k.map(Zeroizing::new)
                    .ok_or_else(|| "broker down".to_string())
            })
        }
    }

    const KEY: [u8; 32] = [7u8; 32];
    const TENANT: &str = "11111111-1111-4111-8111-111111111111";
    const COMMUNITY: &str = "22222222-2222-4222-8222-222222222222";

    fn seal(dest: &str, field: &str, value: &str) -> String {
        let aad = build_aad(&[AAD_DOMAIN, TENANT, COMMUNITY, dest, field], 1);
        let env = seal_with_subkey(&Zeroizing::new(KEY), 1, &aad, value.as_bytes())
            .unwrap_or_else(|e| panic!("{e}"));
        base64::engine::general_purpose::STANDARD.encode(env)
    }

    async fn db_with(rows: &[(i32, &str, i16, bool)]) -> DatabaseConnection {
        let db = Database::connect("sqlite::memory:")
            .await
            .unwrap_or_else(|e| panic!("{e}"));
        db.execute_unprepared(
            "CREATE TABLE streaming_destinations (id INTEGER PRIMARY KEY, public_id TEXT NOT NULL, \
             config_id INTEGER NOT NULL, rtmp_url_enc TEXT NOT NULL, stream_key_enc TEXT NOT NULL, \
             enabled BOOLEAN NOT NULL, force_cut BOOLEAN NOT NULL DEFAULT 0, seal_format SMALLINT NOT NULL, \
             dek_version INTEGER, platform_code SMALLINT, last_result_code SMALLINT, last_checked_at TIMESTAMP)",
        )
        .await
        .unwrap_or_else(|e| panic!("{e}"));
        for (id, uuid, fmt, enabled) in rows {
            let (url, key, ver) = if *fmt == 2 {
                (
                    seal(uuid, FIELD_SERVER_URL, "rtmp://live.example.net/app"),
                    seal(uuid, FIELD_STREAM_KEY, &format!("live_sk_secret_{id}")),
                    "1",
                )
            } else {
                ("bGVnYWN5".to_string(), "bGVnYWN5".to_string(), "NULL")
            };
            db.execute_unprepared(&format!(
                "INSERT INTO streaming_destinations (id, public_id, config_id, rtmp_url_enc, stream_key_enc, enabled, seal_format, dek_version, platform_code) \
                 VALUES ({id}, '{uuid}', 1, '{url}', '{key}', {}, {fmt}, {ver}, 1)",
                i32::from(*enabled)
            ))
            .await
            .unwrap_or_else(|e| panic!("{e}"));
        }
        db
    }

    fn ctx(premium: bool) -> CommunityRelayCtx {
        CommunityRelayCtx {
            community_id: 9,
            community_uuid: COMMUNITY.into(),
            tenant_id: 4,
            tenant_uuid: TENANT.into(),
            is_premium: premium,
        }
    }

    async fn result_code(db: &DatabaseConnection, id: i32) -> Option<i16> {
        streaming_destination::Entity::find_by_id(id)
            .one(db)
            .await
            .unwrap_or_else(|e| panic!("{e}"))
            .and_then(|r| r.last_result_code)
    }

    #[tokio::test]
    async fn legacy_seal_is_skipped_loudly_and_others_open() {
        let db = db_with(&[
            (1, "d-1", 1, true),
            (2, "d-2", 2, true),
            (3, "d-3", 2, false),
        ])
        .await;
        let load = load_relay_destinations(
            &db,
            &FixedKey(Some(KEY)),
            1,
            &ctx(false),
            &RelayTelemetry::shared(),
        )
        .await
        .unwrap_or_else(|e| panic!("{e}"));
        assert_eq!(load.opened.len(), 1);
        assert_eq!(load.opened[0].destination_uuid, "d-2");
        assert_eq!(
            load.opened[0].secret.stream_key_unredacted(),
            "live_sk_secret_2"
        );
        assert_eq!(load.refused.len(), 1);
        assert_eq!(load.refused[0].code, RelayResultCode::LegacySealRefused);
        assert_eq!(result_code(&db, 1).await, Some(8)); // KEY_REENTRY_REQUIRED
        assert_eq!(result_code(&db, 2).await, None);
    }

    #[tokio::test]
    async fn broker_down_skips_every_destination_without_fallback() {
        let db = db_with(&[(1, "d-1", 2, true)]).await;
        let load = load_relay_destinations(
            &db,
            &FixedKey(None),
            1,
            &ctx(true),
            &RelayTelemetry::shared(),
        )
        .await
        .unwrap_or_else(|e| panic!("{e}"));
        assert!(load.opened.is_empty());
        assert_eq!(load.refused[0].code, RelayResultCode::KeyUnavailable);
        assert_eq!(result_code(&db, 1).await, Some(4)); // KEY_UNAVAILABLE
    }

    #[tokio::test]
    async fn wrong_key_is_a_decrypt_failure() {
        let db = db_with(&[(1, "d-1", 2, true)]).await;
        let load = load_relay_destinations(
            &db,
            &FixedKey(Some([8u8; 32])),
            1,
            &ctx(true),
            &RelayTelemetry::shared(),
        )
        .await
        .unwrap_or_else(|e| panic!("{e}"));
        assert_eq!(load.refused[0].code, RelayResultCode::DecryptFailed);
    }

    #[tokio::test]
    async fn free_community_cap_refuses_extras_oldest_kept_premium_uncapped() {
        let rows: Vec<(i32, String)> = (1..=5).map(|i| (i, format!("d-{i}"))).collect();
        let spec: Vec<(i32, &str, i16, bool)> = rows
            .iter()
            .map(|(i, u)| (*i, u.as_str(), 2, true))
            .collect();
        let db = db_with(&spec).await;
        let load = load_relay_destinations(
            &db,
            &FixedKey(Some(KEY)),
            1,
            &ctx(false),
            &RelayTelemetry::shared(),
        )
        .await
        .unwrap_or_else(|e| panic!("{e}"));
        let kept: Vec<&str> = load
            .opened
            .iter()
            .map(|d| d.destination_uuid.as_str())
            .collect();
        assert_eq!(kept, ["d-1", "d-2", "d-3"]);
        assert_eq!(load.refused.len(), 2);
        assert!(load
            .refused
            .iter()
            .all(|r| r.code == RelayResultCode::CapExceeded));
        assert_eq!(result_code(&db, 5).await, Some(7)); // BLOCKED

        let db = db_with(&spec).await;
        let load = load_relay_destinations(
            &db,
            &FixedKey(Some(KEY)),
            1,
            &ctx(true),
            &RelayTelemetry::shared(),
        )
        .await
        .unwrap_or_else(|e| panic!("{e}"));
        assert_eq!(load.opened.len(), 5);
    }

    #[tokio::test]
    async fn community_ctx_resolves_uuids_and_tier() {
        let db = Database::connect("sqlite::memory:")
            .await
            .unwrap_or_else(|e| panic!("{e}"));
        db.execute_unprepared(
            "CREATE TABLE tenants (id INTEGER PRIMARY KEY, slug TEXT, public_id TEXT); \
             CREATE TABLE communities (id INTEGER PRIMARY KEY, tenant_id INTEGER, public_id TEXT, is_premium BOOLEAN); \
             INSERT INTO tenants VALUES (4, 't', 'tu'); INSERT INTO communities VALUES (9, 4, 'cu', 1); \
             INSERT INTO communities VALUES (10, 4, NULL, 0);",
        )
        .await
        .unwrap_or_else(|e| panic!("{e}"));
        let c = community_relay_ctx(&db, 9)
            .await
            .unwrap_or_else(|e| panic!("{e}"));
        assert_eq!(
            c,
            Some(CommunityRelayCtx {
                community_id: 9,
                community_uuid: "cu".into(),
                tenant_id: 4,
                tenant_uuid: "tu".into(),
                is_premium: true
            })
        );
        assert_eq!(
            community_relay_ctx(&db, 10)
                .await
                .unwrap_or_else(|e| panic!("{e}")),
            None
        );
        assert_eq!(
            community_relay_ctx(&db, 99)
                .await
                .unwrap_or_else(|e| panic!("{e}")),
            None
        );
    }
}
