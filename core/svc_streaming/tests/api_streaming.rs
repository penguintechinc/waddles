//! Integration tests for the `/communities/{cid}/streaming/*` and
//! `/communities/{cid}/live-channels` control-plane routes -- exercised
//! through `svc_streaming::api::router_for_testing` (a real axum `Router`,
//! not handler functions directly) against an in-memory sqlite SeaORM DB
//! seeded with DDL matching migration 079 plus the minimal `tenants`/
//! `communities`/`community_servers` slice `crate::api::tenancy` reads, and
//! a fake `PipelineEngine`.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use axum::body::Body;
use axum::http::header::AUTHORIZATION;
use axum::http::{Request, StatusCode};
use clap::Parser;
use http_body_util::BodyExt;
use sea_orm::{ConnectionTrait, Database, DatabaseConnection};
use tower::ServiceExt;

use svc_streaming::api::{router_for_testing, SharedEngine};
use svc_streaming::billing::token_ledger::{ServiceBearer, TokenLedgerClient};
use svc_streaming::config::{CliConfig, Config, Secret};
use svc_streaming::http::auth::Claims;
use svc_streaming::http::AppState;
use svc_streaming::pipeline::{
    PipelineEngine, PipelineError, PipelineHandle, PipelineId, PipelineSpec, PipelineState,
    PipelineStatus,
};

mod jwt_common;
/// Seeded in `tenants`/`communities` below: tenant id 1 ("tenant-abc") owns
/// community 10; community 20 belongs to a different tenant (id 2) and has
/// no matching row in `tenants`, exercising the cross-tenant 403 path.
const OWNED_COMMUNITY: i32 = 10;
const OTHER_TENANT_COMMUNITY: i32 = 20;

async fn seed_db() -> DatabaseConnection {
    let db = Database::connect("sqlite::memory:")
        .await
        .expect("connect in-memory sqlite");
    let schema = r#"
        CREATE TABLE tenants (id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE);
        CREATE TABLE communities (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, public_id TEXT);
        CREATE TABLE community_servers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            community_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            platform_server_id TEXT NOT NULL,
            platform_server_name TEXT
        );
        CREATE TABLE streaming_configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            community_id INTEGER NOT NULL UNIQUE,
            source_url TEXT NOT NULL,
            stream_key_hash TEXT,
            source_type TEXT NOT NULL DEFAULT 'rtmp',
            enabled INTEGER NOT NULL DEFAULT 1,
            record_enabled INTEGER NOT NULL DEFAULT 0,
            transcode_enabled INTEGER NOT NULL DEFAULT 0,
            transcode_bitrate_kbps INTEGER NOT NULL DEFAULT 4000,
            video_codec TEXT NOT NULL DEFAULT 'h264',
            audio_codec TEXT NOT NULL DEFAULT 'copy'
        );
        CREATE TABLE streaming_targets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            config_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            forward_url TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            protocol TEXT NOT NULL DEFAULT 'rtmp',
            video_codec TEXT,
            audio_codec TEXT
        );
        INSERT INTO tenants (id, slug) VALUES (1, 'tenant-abc');
        INSERT INTO communities (id, tenant_id, public_id) VALUES (10, 1, '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f');
        INSERT INTO communities (id, tenant_id, public_id) VALUES (20, 2, '9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d');
        INSERT INTO community_servers (community_id, platform, platform_server_id, platform_server_name)
            VALUES (10, 'twitch', 'twitch-123', 'Cool Channel');
    "#;
    for stmt in schema.split(';') {
        let stmt = stmt.trim();
        if !stmt.is_empty() {
            db.execute_unprepared(stmt)
                .await
                .unwrap_or_else(|err| panic!("seed statement failed ({stmt:?}): {err}"));
        }
    }
    db
}

/// In-memory fake [`PipelineEngine`] -- `start` records `Running`, `stop`
/// flips to `Stopped`, `status` reports whatever was last recorded (or
/// `NotFound` for an id never started).
#[derive(Clone, Default)]
struct FakeEngine {
    state: Arc<Mutex<HashMap<PipelineId, PipelineStatus>>>,
    /// Every spec `start` was called with, in order -- lets a test assert
    /// on the codecs/outputs the API actually built.
    specs: Arc<Mutex<Vec<PipelineSpec>>>,
}

impl PipelineEngine for FakeEngine {
    async fn start(&self, spec: PipelineSpec) -> Result<PipelineHandle, PipelineError> {
        let status = PipelineStatus {
            id: spec.id,
            state: PipelineState::Running,
            detail: None,
        };
        self.state.lock().unwrap().insert(spec.id, status);
        let id = spec.id;
        self.specs.lock().unwrap().push(spec);
        Ok(PipelineHandle { id })
    }

    async fn stop(&self, id: PipelineId) -> Result<(), PipelineError> {
        if let Some(status) = self.state.lock().unwrap().get_mut(&id) {
            status.state = PipelineState::Stopped;
        }
        Ok(())
    }

    async fn status(&self, id: PipelineId) -> Result<PipelineStatus, PipelineError> {
        self.state
            .lock()
            .unwrap()
            .get(&id)
            .cloned()
            .ok_or(PipelineError::NotFound(id))
    }
}

fn fake_engine() -> SharedEngine {
    Arc::new(FakeEngine::default())
}

fn test_state() -> AppState {
    let cli = CliConfig::try_parse_from(["svc-streaming"]).expect("defaults parse");
    let config = Config {
        cli,
        db_password: Secret::new("db-pass"),
        cache_password: None,
        service_api_key: Secret::new("service-key"),
        jwt_keys: jwt_common::keys(),
    };
    AppState::new(config, prometheus::Registry::new())
}

async fn build_app() -> (axum::Router, DatabaseConnection, SharedEngine) {
    let db = seed_db().await;
    let engine = fake_engine();
    let app = router_for_testing(db.clone(), engine.clone()).with_state(test_state());
    (app, db, engine)
}

fn sign_token(claims: &Claims) -> String {
    jwt_common::sign(claims)
}

fn claims_for_tenant(state: &AppState, tenant: &str) -> Claims {
    let now = time::OffsetDateTime::now_utc().unix_timestamp();
    Claims {
        // A numeric `hub_users.id`: transcode admission bills this member as the debit actor.
        sub: MEMBER_USER_ID.to_string(),
        iss: state.config.cli.jwt_issuer.clone(),
        aud: state.config.cli.jwt_audience.clone(),
        iat: now,
        exp: now + 3600,
        scope: "streaming:read".into(),
        tenant: tenant.into(),
        teams: vec![],
        roles: vec![],
    }
}

/// The acting member's hub-api user id (the JWT `sub`) used by every request in this file.
const MEMBER_USER_ID: i64 = 42;

fn bearer_for_owned_tenant() -> String {
    let token = sign_token(&claims_for_tenant(&test_state(), "tenant-abc"));
    format!("Bearer {token}")
}

async fn body_json(response: axum::response::Response) -> serde_json::Value {
    let bytes = response.into_body().collect().await.unwrap().to_bytes();
    serde_json::from_slice(&bytes).unwrap()
}

fn configs_path(cid: i32) -> String {
    format!("/communities/{cid}/streaming/configs")
}

async fn create_config(
    app: &axum::Router,
    cid: i32,
    body: serde_json::Value,
) -> axum::response::Response {
    app.clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(configs_path(cid))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .header("content-type", "application/json")
                .body(Body::from(body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap()
}

#[tokio::test]
async fn list_configs_without_auth_is_401() {
    let (app, ..) = build_app().await;
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(configs_path(OWNED_COMMUNITY))
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
}

#[tokio::test]
async fn list_configs_wrong_tenant_is_403() {
    let (app, ..) = build_app().await;
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(configs_path(OTHER_TENANT_COMMUNITY))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::FORBIDDEN);
}

#[tokio::test]
async fn list_configs_unknown_community_is_403_not_404() {
    let (app, ..) = build_app().await;
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(configs_path(999_999))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    // Must not leak whether the community exists in another tenant.
    assert_eq!(response.status(), StatusCode::FORBIDDEN);
}

#[tokio::test]
async fn create_then_get_config_round_trips() {
    let (app, ..) = build_app().await;
    let created = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({"source_url": "rtmp://ingest.example/live"}),
    )
    .await;
    assert_eq!(created.status(), StatusCode::CREATED);
    let body = body_json(created).await;
    assert_eq!(body["status"], "success");
    assert_eq!(body["data"]["source_type"], "rtmp");
    assert_eq!(body["data"]["transcode_bitrate_kbps"], 4000);
    // A client that never heard of codec selection gets today's behaviour.
    assert_eq!(body["data"]["video_codec"], "h264");
    assert_eq!(body["data"]["audio_codec"], "copy");
    let config_id = body["data"]["id"].as_i64().unwrap();

    let fetched = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(fetched.status(), StatusCode::OK);
    let body = body_json(fetched).await;
    assert_eq!(body["data"]["source_url"], "rtmp://ingest.example/live");
}

#[tokio::test]
async fn create_config_twice_is_bad_request() {
    let (app, ..) = build_app().await;
    let first = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({"source_url": "rtmp://a"}),
    )
    .await;
    assert_eq!(first.status(), StatusCode::CREATED);
    let second = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({"source_url": "rtmp://b"}),
    )
    .await;
    assert_eq!(second.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn create_config_invalid_source_type_is_bad_request() {
    let (app, ..) = build_app().await;
    let response = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({"source_url": "rtmp://a", "source_type": "webrtc"}),
    )
    .await;
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn create_config_invalid_bitrate_is_bad_request() {
    let (app, ..) = build_app().await;
    let response = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({"source_url": "rtmp://a", "transcode_bitrate_kbps": 0}),
    )
    .await;
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn update_config_invalid_bitrate_is_bad_request() {
    let (app, ..) = build_app().await;
    let config_id = create_config_and_id(&app).await;
    let response = app
        .oneshot(
            Request::builder()
                .method("PUT")
                .uri(format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .header("content-type", "application/json")
                .body(Body::from(
                    serde_json::json!({"transcode_bitrate_kbps": -1}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn update_config_invalid_source_type_is_bad_request() {
    let (app, ..) = build_app().await;
    let config_id = create_config_and_id(&app).await;
    let response = app
        .oneshot(
            Request::builder()
                .method("PUT")
                .uri(format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .header("content-type", "application/json")
                .body(Body::from(
                    serde_json::json!({"source_type": "webrtc"}).to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn update_config_partial_fields() {
    let (app, ..) = build_app().await;
    let created = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({"source_url": "rtmp://a"}),
    )
    .await;
    let body = body_json(created).await;
    let config_id = body["data"]["id"].as_i64().unwrap();

    let updated = app
        .clone()
        .oneshot(
            Request::builder()
                .method("PUT")
                .uri(format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .header("content-type", "application/json")
                .body(Body::from(
                    serde_json::json!({"enabled": false, "transcode_bitrate_kbps": 6000})
                        .to_string(),
                ))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(updated.status(), StatusCode::OK);
    let body = body_json(updated).await;
    assert_eq!(body["data"]["enabled"], false);
    assert_eq!(body["data"]["transcode_bitrate_kbps"], 6000);
    // Untouched field survives the partial update.
    assert_eq!(body["data"]["source_url"], "rtmp://a");
}

#[tokio::test]
async fn delete_config_then_get_is_not_found() {
    let (app, ..) = build_app().await;
    let created = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({"source_url": "rtmp://a"}),
    )
    .await;
    let body = body_json(created).await;
    let config_id = body["data"]["id"].as_i64().unwrap();

    let deleted = app
        .clone()
        .oneshot(
            Request::builder()
                .method("DELETE")
                .uri(format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(deleted.status(), StatusCode::OK);

    let refetched = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(refetched.status(), StatusCode::NOT_FOUND);
}

async fn create_config_and_id(app: &axum::Router) -> i64 {
    let created = create_config(
        app,
        OWNED_COMMUNITY,
        serde_json::json!({"source_url": "rtmp://a"}),
    )
    .await;
    let body = body_json(created).await;
    body["data"]["id"].as_i64().unwrap()
}

#[tokio::test]
async fn retired_targets_routes_return_410_gone_with_pointer() {
    let (app, ..) = build_app().await;
    let config_id = create_config_and_id(&app).await;

    let requests = [
        Request::builder()
            .method("GET")
            .uri(format!(
                "{}/{config_id}/targets",
                configs_path(OWNED_COMMUNITY)
            ))
            .header(AUTHORIZATION, bearer_for_owned_tenant())
            .body(Body::empty())
            .unwrap(),
        Request::builder()
            .method("POST")
            .uri(format!(
                "{}/{config_id}/targets",
                configs_path(OWNED_COMMUNITY)
            ))
            .header(AUTHORIZATION, bearer_for_owned_tenant())
            .header("content-type", "application/json")
            .body(Body::from(
                serde_json::json!({
                    "platform": "twitch",
                    "url_secret_ref": {"source": "env", "var": "TWITCH_RELAY_URL"}
                })
                .to_string(),
            ))
            .unwrap(),
        Request::builder()
            .method("DELETE")
            .uri(format!(
                "/communities/{OWNED_COMMUNITY}/streaming/targets/1"
            ))
            .header(AUTHORIZATION, bearer_for_owned_tenant())
            .body(Body::empty())
            .unwrap(),
    ];

    for req in requests {
        let response = app.clone().oneshot(req).await.unwrap();
        assert_eq!(response.status(), StatusCode::GONE);
        let body = body_json(response).await;
        assert_eq!(body["error"]["code"], "streaming_targets_retired");
        assert!(body["error"]["message"]
            .as_str()
            .unwrap()
            .contains("destinations"));
    }
}

#[tokio::test]
async fn start_then_status_reports_running() {
    let (app, ..) = build_app().await;
    let config_id = create_config_and_id(&app).await;

    let started = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!(
                    "{}/{config_id}/start",
                    configs_path(OWNED_COMMUNITY)
                ))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(started.status(), StatusCode::OK);
    let body = body_json(started).await;
    assert_eq!(body["data"]["state"], "running");

    let status = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!(
                    "{}/{config_id}/status",
                    configs_path(OWNED_COMMUNITY)
                ))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(status.status(), StatusCode::OK);
    let body = body_json(status).await;
    assert_eq!(body["data"]["state"], "running");
}

#[tokio::test]
async fn stop_reports_stopped() {
    let (app, ..) = build_app().await;
    let config_id = create_config_and_id(&app).await;

    app.clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!(
                    "{}/{config_id}/start",
                    configs_path(OWNED_COMMUNITY)
                ))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();

    let stopped = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!(
                    "{}/{config_id}/stop",
                    configs_path(OWNED_COMMUNITY)
                ))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(stopped.status(), StatusCode::OK);
    let body = body_json(stopped).await;
    assert_eq!(body["data"]["state"], "stopped");
}

#[tokio::test]
async fn status_before_start_is_not_found() {
    let (app, ..) = build_app().await;
    let config_id = create_config_and_id(&app).await;

    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!(
                    "{}/{config_id}/status",
                    configs_path(OWNED_COMMUNITY)
                ))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn live_channels_lists_seeded_community_server() {
    let (app, ..) = build_app().await;
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri(format!("/communities/{OWNED_COMMUNITY}/live-channels"))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let body = body_json(response).await;
    let channels = body["data"].as_array().unwrap();
    assert_eq!(channels.len(), 1);
    assert_eq!(channels[0]["platform"], "twitch");
    assert_eq!(channels[0]["channel_name"], "Cool Channel");
    assert!(channels[0]["live"].is_null());
}

#[tokio::test]
async fn start_with_transcode_and_record_enabled_succeeds() {
    let (app, ..) = build_app().await;
    let created = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({
            "source_url": "rtmp://ingest.example/live",
            "record_enabled": true,
            "transcode_enabled": true,
            "transcode_bitrate_kbps": 8000
        }),
    )
    .await;
    let body = body_json(created).await;
    let config_id = body["data"]["id"].as_i64().unwrap();

    let started = app
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!(
                    "{}/{config_id}/start",
                    configs_path(OWNED_COMMUNITY)
                ))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(started.status(), StatusCode::OK);
    let body = body_json(started).await;
    assert_eq!(body["data"]["state"], "running");
}

// ---------------------------------------------------------------------
// Codec selection (H.265 / AV1), protocol, and loud container rejection
// ---------------------------------------------------------------------

async fn send_json(
    app: &axum::Router,
    method: &str,
    uri: String,
    body: serde_json::Value,
) -> axum::response::Response {
    app.clone()
        .oneshot(
            Request::builder()
                .method(method)
                .uri(uri)
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .header("content-type", "application/json")
                .body(Body::from(body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap()
}

/// Creates a config with the given extra JSON fields and returns its id.
async fn config_with(app: &axum::Router, extra: serde_json::Value) -> i64 {
    let mut body = serde_json::json!({"source_url": "rtmp://ingest.example/live"});
    body.as_object_mut()
        .unwrap()
        .extend(extra.as_object().unwrap().clone());
    let created = create_config(app, OWNED_COMMUNITY, body).await;
    assert_eq!(created.status(), StatusCode::CREATED);
    body_json(created).await["data"]["id"].as_i64().unwrap()
}

async fn error_message(response: axum::response::Response) -> String {
    body_json(response).await["message"]
        .as_str()
        .expect("error body carries a message")
        .to_string()
}

#[tokio::test]
async fn create_config_accepts_h265_with_transcoding_and_canonicalizes_the_name() {
    let (app, ..) = build_app().await;
    let created = create_config(
        &app,
        OWNED_COMMUNITY,
        serde_json::json!({
            "source_url": "rtmp://ingest.example/live",
            "transcode_enabled": true,
            "video_codec": "HEVC",
            "audio_codec": "Opus"
        }),
    )
    .await;
    assert_eq!(created.status(), StatusCode::CREATED);
    let body = body_json(created).await;
    assert_eq!(body["data"]["video_codec"], "h265");
    assert_eq!(body["data"]["audio_codec"], "opus");
}

#[tokio::test]
async fn create_config_with_a_codec_but_no_transcoding_is_rejected() {
    let (app, ..) = build_app().await;
    for extra in [
        serde_json::json!({"video_codec": "av1"}),
        serde_json::json!({"audio_codec": "aac"}),
    ] {
        let mut body = serde_json::json!({"source_url": "rtmp://x"});
        body.as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        let response = create_config(&app, OWNED_COMMUNITY, body).await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        assert!(error_message(response).await.contains("transcode_enabled"));
    }
}

#[tokio::test]
async fn create_config_with_an_unknown_codec_is_rejected_not_defaulted() {
    let (app, ..) = build_app().await;
    for extra in [
        serde_json::json!({"transcode_enabled": true, "video_codec": "vp9"}),
        serde_json::json!({"transcode_enabled": true, "audio_codec": "flac"}),
    ] {
        let mut body = serde_json::json!({"source_url": "rtmp://x"});
        body.as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        let response = create_config(&app, OWNED_COMMUNITY, body).await;
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        assert!(error_message(response).await.contains("expected one of"));
    }
}

#[tokio::test]
async fn update_config_switches_codec_and_canonicalizes() {
    let (app, ..) = build_app().await;
    let config_id = config_with(&app, serde_json::json!({"transcode_enabled": true})).await;
    let response = send_json(
        &app,
        "PUT",
        format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)),
        serde_json::json!({"video_codec": "AV1", "audio_codec": "opus"}),
    )
    .await;
    assert_eq!(response.status(), StatusCode::OK);
    let body = body_json(response).await;
    assert_eq!(body["data"]["video_codec"], "av1");
    assert_eq!(body["data"]["audio_codec"], "opus");
}

#[tokio::test]
async fn update_config_cannot_turn_transcoding_off_while_a_codec_is_selected() {
    let (app, ..) = build_app().await;
    let config_id = config_with(
        &app,
        serde_json::json!({"transcode_enabled": true, "video_codec": "h265"}),
    )
    .await;
    let response = send_json(
        &app,
        "PUT",
        format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)),
        serde_json::json!({"transcode_enabled": false}),
    )
    .await;
    assert_eq!(response.status(), StatusCode::BAD_REQUEST);
    // Turning it off together with resetting the codec is fine.
    let ok = send_json(
        &app,
        "PUT",
        format!("{}/{config_id}", configs_path(OWNED_COMMUNITY)),
        serde_json::json!({"transcode_enabled": false, "video_codec": "h264"}),
    )
    .await;
    assert_eq!(ok.status(), StatusCode::OK);
}

/// Service-credential stand-in for the machine-JWT mint (the real client needs hub-api gRPC).
struct FixedServiceBearer;

#[async_trait::async_trait]
impl ServiceBearer for FixedServiceBearer {
    async fn bearer_for(&self, community_id: i64) -> Result<Arc<str>, String> {
        Ok(Arc::from(format!("service-jwt-c{community_id}")))
    }
}

/// Public UUID of the owned community (seeded as `communities.public_id`); hub-api's debit URL
/// carries it, never the numeric id (a numeric segment is a 404 there).
const OWNED_COMMUNITY_UUID: &str = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f";

/// Spawns a mock hub-api whose INTERNAL token-ledger route admits the debit, but only when the
/// request carries the service credential and names the JWT's member as `actor_user_id` (a
/// forwarded member token or a missing actor would be refused, like the real hub-api). The path
/// segment must be the owned community's public UUID: the real route resolves it to the numeric id
/// the community-bound JWT claims (`service-jwt-c10`).
async fn spawn_admitting_ledger() -> String {
    let app = axum::Router::new().route(
        "/api/v1/internal/communities/{community_public_id}/tokens/debit",
        axum::routing::post(
            |axum::extract::Path(community_public_id): axum::extract::Path<String>,
             headers: axum::http::HeaderMap,
             axum::Json(body): axum::Json<serde_json::Value>| async move {
                let expected = "Bearer service-jwt-c10";
                let authed = community_public_id == OWNED_COMMUNITY_UUID
                    && headers
                        .get(AUTHORIZATION)
                        .and_then(|v| v.to_str().ok())
                        .is_some_and(|v| v == expected);
                if authed && body["actor_user_id"] == MEMBER_USER_ID {
                    (
                        StatusCode::OK,
                        axum::Json(serde_json::json!({"success": true, "balance_after": 55})),
                    )
                } else {
                    (StatusCode::FORBIDDEN, axum::Json(serde_json::json!({})))
                }
            },
        ),
    );
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    format!("http://{addr}")
}

/// An app whose engine records specs and whose hub-api (token ledger) is
/// `hub_api_url`.
async fn build_app_capturing(hub_api_url: &str) -> (axum::Router, DatabaseConnection, FakeEngine) {
    let db = seed_db().await;
    let engine = FakeEngine::default();
    let cli = CliConfig::try_parse_from(["svc-streaming", "--hub-api-url", hub_api_url])
        .expect("cli parses");
    let mut state = AppState::new(
        Config {
            cli,
            db_password: Secret::new("db-pass"),
            cache_password: None,
            service_api_key: Secret::new("service-key"),
            jwt_keys: jwt_common::keys(),
        },
        prometheus::Registry::new(),
    );
    state.token_ledger =
        Arc::new(TokenLedgerClient::new().with_bearer_source(Arc::new(FixedServiceBearer)));
    let shared: SharedEngine = Arc::new(engine.clone());
    let app = router_for_testing(db.clone(), shared).with_state(state);
    (app, db, engine)
}

async fn start_config(app: &axum::Router, config_id: i64) -> axum::response::Response {
    app.clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(format!(
                    "{}/{config_id}/start",
                    configs_path(OWNED_COMMUNITY)
                ))
                .header(AUTHORIZATION, bearer_for_owned_tenant())
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap()
}

#[tokio::test]
async fn start_with_an_admitted_h265_config_builds_the_h265_profile_and_record_output() {
    let ledger = spawn_admitting_ledger().await;
    let (app, _db, engine) = build_app_capturing(&ledger).await;
    let config_id = config_with(
        &app,
        serde_json::json!({
            "transcode_enabled": true,
            "video_codec": "h265",
            "audio_codec": "aac",
            "record_enabled": true
        }),
    )
    .await;

    let started = start_config(&app, config_id).await;
    assert_eq!(started.status(), StatusCode::OK);

    let specs = engine.specs.lock().unwrap();
    let spec = specs.last().expect("engine started");
    assert_eq!(spec.profiles.len(), 1, "default H.265 profile");
    assert_eq!(spec.profiles[0].name, "default");
    assert!(matches!(
        spec.profiles[0].video,
        svc_streaming::pipeline::VideoCodec::H265 { .. }
    ));
    assert!(matches!(
        spec.profiles[0].audio,
        svc_streaming::pipeline::AudioCodec::Aac { .. }
    ));

    let kinds: Vec<(&str, Option<&str>)> = spec
        .outputs
        .iter()
        .map(|o| match o {
            svc_streaming::pipeline::OutputSpec::Record { .. } => ("record", None),
            other => panic!("unexpected output {other:?}"),
        })
        .collect();
    assert_eq!(kinds, vec![("record", None)]);
}

#[tokio::test]
async fn start_with_an_unreachable_ledger_still_starts_under_interval_metering() {
    // Under resource-metered transcode (WP3), there is no upfront flat debit at start:
    // an unreachable ledger does not block live-stream start (metering carries over per interval).
    let (app, _db, engine) = build_app_capturing("http://127.0.0.1:9").await;
    let config_id = config_with(
        &app,
        serde_json::json!({"transcode_enabled": true, "video_codec": "av1"}),
    )
    .await;
    assert_eq!(start_config(&app, config_id).await.status(), StatusCode::OK);
    let specs = engine.specs.lock().unwrap();
    let spec = specs.last().expect("engine started");
    assert!(matches!(
        spec.profiles[0].video,
        svc_streaming::pipeline::VideoCodec::Av1Svt { .. }
    ));
}

#[tokio::test]
async fn start_ignores_legacy_streaming_targets_rows() {
    let ledger = spawn_admitting_ledger().await;
    let (app, db, engine) = build_app_capturing(&ledger).await;
    let config_id = config_with(&app, serde_json::json!({"transcode_enabled": true})).await;
    // Legacy streaming_targets rows are no longer read (retired in WP3 Q5; relay destinations
    // live in streaming_destinations).
    db.execute_unprepared(&format!(
        "INSERT INTO streaming_targets (config_id, platform, forward_url, enabled, protocol, video_codec) \
         VALUES ({config_id}, 'custom', '{{\"source\":\"env\",\"var\":\"X\"}}', 1, 'rtmp', 'h265')"
    ))
    .await
    .expect("insert");

    let response = start_config(&app, config_id).await;
    assert_eq!(response.status(), StatusCode::OK);
    let specs = engine.specs.lock().unwrap();
    let spec = specs.last().expect("engine started");
    assert!(
        spec.outputs.is_empty(),
        "legacy streaming_targets rows must not produce outputs"
    );
}
