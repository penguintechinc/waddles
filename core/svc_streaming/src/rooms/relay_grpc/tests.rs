use super::*;
use crate::egress::relay::forwarder::default_tls_config;
use base64::Engine as _;
use bundle_host_crypto::envelope::{build_aad, seal_with_subkey};
use bundle_host_crypto::Dek;
use jsonwebtoken::{encode, Algorithm, EncodingKey, Header};
use sea_orm::Database;
use serde_json::json;
use zeroize::Zeroizing;

const TENANT: &str = "11111111-1111-4111-8111-111111111111";
const COMMUNITY: &str = "22222222-2222-4222-8222-222222222222";
const OTHER_COMMUNITY: &str = "44444444-4444-4444-8444-444444444444";
const DEST_OK: &str = "33333333-3333-4333-8333-333333333333";
const DEST_LEGACY: &str = "55555555-5555-4555-8555-555555555555";
const KEY: [u8; 32] = [9u8; 32];

struct FixedKey;
impl RelayKeySource for FixedKey {
    fn relay_key<'a>(
        &'a self,
        _t: &'a str,
        _v: u32,
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Result<Dek, String>> + Send + 'a>> {
        Box::pin(async { Ok(Zeroizing::new(KEY)) })
    }
}

fn seal(dest: &str, field: &str, value: &str) -> String {
    let aad = build_aad(&["stream-destination", TENANT, COMMUNITY, dest, field], 1);
    let env = seal_with_subkey(&Zeroizing::new(KEY), 1, &aad, value.as_bytes())
        .unwrap_or_else(|e| panic!("{e}"));
    base64::engine::general_purpose::STANDARD.encode(env)
}

async fn seeded() -> DatabaseConnection {
    let db = Database::connect("sqlite::memory:")
        .await
        .unwrap_or_else(|e| panic!("{e}"));
    let url = seal(DEST_OK, "server_url", "rtmp://127.0.0.1:1935/app");
    let key = seal(DEST_OK, "stream_key", "live_sk_grpc_test");
    db.execute_unprepared(&format!(
        "CREATE TABLE tenants (id INTEGER PRIMARY KEY, slug TEXT, public_id TEXT);
         CREATE TABLE communities (id INTEGER PRIMARY KEY, tenant_id INTEGER, public_id TEXT, is_premium BOOLEAN);
         CREATE TABLE streaming_configs (id INTEGER PRIMARY KEY, community_id INTEGER NOT NULL, source_url TEXT NOT NULL DEFAULT '',
            source_type TEXT NOT NULL DEFAULT 'rtmp', enabled BOOLEAN NOT NULL DEFAULT 1, record_enabled BOOLEAN NOT NULL DEFAULT 0,
            transcode_enabled BOOLEAN NOT NULL DEFAULT 0, transcode_bitrate_kbps INTEGER NOT NULL DEFAULT 4000,
            video_codec TEXT NOT NULL DEFAULT 'h264', audio_codec TEXT NOT NULL DEFAULT 'copy', stream_key_hash TEXT);
         CREATE TABLE streaming_destinations (id INTEGER PRIMARY KEY, public_id TEXT NOT NULL, config_id INTEGER NOT NULL,
            rtmp_url_enc TEXT NOT NULL, stream_key_enc TEXT NOT NULL, enabled BOOLEAN NOT NULL, force_cut BOOLEAN NOT NULL DEFAULT 0,
            seal_format SMALLINT NOT NULL, dek_version INTEGER, platform_code SMALLINT, last_result_code SMALLINT, last_checked_at TIMESTAMP);
         INSERT INTO tenants VALUES (4, 't', '{TENANT}');
         INSERT INTO communities VALUES (9, 4, '{COMMUNITY}', 0);
         INSERT INTO communities VALUES (10, 4, '{OTHER_COMMUNITY}', 0);
         INSERT INTO streaming_configs (id, community_id) VALUES (1, 9);
         INSERT INTO streaming_destinations VALUES (1, '{DEST_OK}', 1, '{url}', '{key}', 1, 0, 2, 1, 1, NULL, NULL);
         INSERT INTO streaming_destinations VALUES (2, '{DEST_LEGACY}', 1, 'bGVnYWN5', 'bGVnYWN5', 1, 0, 1, NULL, 1, NULL, NULL);"
    ))
    .await
    .unwrap_or_else(|e| panic!("{e}"));
    db
}

fn tester(db: DatabaseConnection, flag: fn() -> bool) -> DbDestinationTester {
    let factory: DbFactory = Arc::new(move || {
        let db = db.clone();
        Box::pin(async move { Ok(db) })
    });
    DbDestinationTester::new(
        factory,
        Arc::new(FixedKey),
        DialGuard::system(),
        Arc::new(default_tls_config().unwrap_or_else(|e| panic!("{e}"))),
    )
    .with_flag(flag)
}

async fn last_code(db: &DatabaseConnection, id: i32) -> Option<i16> {
    streaming_destination::Entity::find_by_id(id)
        .one(db)
        .await
        .unwrap_or_else(|e| panic!("{e}"))
        .and_then(|r| r.last_result_code)
}

#[tokio::test]
async fn opened_destination_is_validated_at_dial_time_and_the_result_persisted() {
    let db = seeded().await;
    let t = tester(db.clone(), || true);
    // The opened server URL is loopback: the production dial guard blocks it (no connect).
    let (code, msg) = t.test(COMMUNITY, DEST_OK).await;
    assert_eq!(code, RelayResultCode::DestinationRejected);
    assert!(!msg.contains("127.0.0.1") && !msg.contains("live_sk"));
    assert_eq!(last_code(&db, 1).await, Some(7));
}

#[tokio::test]
async fn legacy_seal_requires_key_reentry() {
    let db = seeded().await;
    let (code, _) = tester(db.clone(), || true)
        .test(COMMUNITY, DEST_LEGACY)
        .await;
    assert_eq!(code, RelayResultCode::LegacySealRefused);
    assert_eq!(last_code(&db, 2).await, Some(8));
}

#[tokio::test]
async fn another_communitys_destination_is_not_found_and_untouched() {
    let db = seeded().await;
    let (code, _) = tester(db.clone(), || true)
        .test(OTHER_COMMUNITY, DEST_OK)
        .await;
    assert_eq!(code, RelayResultCode::NotFound);
    assert_eq!(last_code(&db, 1).await, None);
    let (code, _) = tester(db.clone(), || true)
        .test(COMMUNITY, "66666666-6666-4666-8666-666666666666")
        .await;
    assert_eq!(code, RelayResultCode::NotFound);
}

#[tokio::test]
async fn flag_off_refuses_without_reading_the_destination() {
    let db = seeded().await;
    let (code, _) = tester(db.clone(), || false).test(COMMUNITY, DEST_OK).await;
    assert_eq!(code, RelayResultCode::RelayDisabled);
    assert_eq!(last_code(&db, 1).await, None);
}

const KID: &str = "k1";
const SUB: &str = "spiffe://penguintech.io/test/hub-api";

fn verifier(pub_pem: &str) -> Arc<ServiceJwtVerifier> {
    let keys =
        ServiceJwtVerifier::keys_from_pem([(KID, pub_pem)]).unwrap_or_else(|e| panic!("{e}"));
    Arc::new(ServiceJwtVerifier::new(
        keys,
        "waddlebot-internal",
        vec!["hub-api".to_string()],
        vec![SUB.to_string()],
    ))
}

fn mint(k: &rcgen::KeyPair, scope: &str) -> String {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let mut header = Header::new(Algorithm::ES256);
    header.kid = Some(KID.into());
    encode(
        &header,
        &json!({"iss": "hub-api", "aud": "waddlebot-internal", "sub": SUB, "scope": scope,
                "iat": now, "nbf": now, "exp": now + 60, "jti": "0b7c6a66-9a52-4a0e-9a3c-0d4f2f2c2222"}),
        &EncodingKey::from_ec_pem(k.serialize_pem().as_bytes()).unwrap_or_else(|e| panic!("{e}")),
    )
    .unwrap_or_else(|e| panic!("{e}"))
}

struct Scripted;
#[async_trait]
impl DestinationTester for Scripted {
    async fn test(&self, _c: &str, _d: &str) -> (RelayResultCode, &'static str) {
        (RelayResultCode::Ok, closed_message(RelayResultCode::Ok))
    }
}

fn req(token: Option<&str>, api_version: &str) -> Request<TestDestinationRequest> {
    let mut r = Request::new(TestDestinationRequest {
        api_version: api_version.into(),
        community_uuid: COMMUNITY.into(),
        destination_uuid: DEST_OK.into(),
    });
    if let Some(t) = token {
        r.metadata_mut().insert(
            "authorization",
            format!("Bearer {t}")
                .parse()
                .unwrap_or_else(|e| panic!("{e:?}")),
        );
    }
    r
}

#[tokio::test]
async fn rpc_requires_the_relay_test_scope_and_v1() {
    let k = rcgen::KeyPair::generate().unwrap_or_else(|e| panic!("{e}"));
    let svc = RelayGrpc::with_tester(verifier(&k.public_key_pem()), Arc::new(Scripted));

    let ok = svc
        .test_destination(req(Some(&mint(&k, SCOPE_RELAY_TEST)), "v1"))
        .await
        .unwrap_or_else(|e| panic!("{e}"))
        .into_inner();
    assert_eq!(
        ok.result_code,
        super::super::grpc::pb::TestDestinationResult::Ok as i32
    );
    assert_eq!(ok.message, "connected");

    let denied = svc
        .test_destination(req(Some(&mint(&k, "streaming.rooms:read")), "v1"))
        .await
        .err()
        .map(|s| s.code());
    assert_eq!(denied, Some(tonic::Code::PermissionDenied));

    let missing = svc
        .test_destination(req(None, "v1"))
        .await
        .err()
        .map(|s| s.code());
    assert_eq!(missing, Some(tonic::Code::Unauthenticated));

    let version = svc
        .test_destination(req(Some(&mint(&k, SCOPE_RELAY_TEST)), "v2"))
        .await
        .err()
        .map(|s| s.code());
    assert_eq!(version, Some(tonic::Code::Unimplemented));

    let unconfigured = RelayGrpc {
        auth: verifier(&k.public_key_pem()),
        tester: None,
    };
    let code = unconfigured
        .test_destination(req(Some(&mint(&k, SCOPE_RELAY_TEST)), "v1"))
        .await
        .err()
        .map(|s| s.code());
    assert_eq!(code, Some(tonic::Code::Unavailable));
}
