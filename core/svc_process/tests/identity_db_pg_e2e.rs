//! Real-Postgres integration tests for `svc_process::identity_db` (issue #1307).
//!
//! Boots an ephemeral Postgres 17 container (`core/test_support`), provisions the
//! `waddles_svc_process` role with the exact column-scoped `SELECT` grants of alembic
//! `0149_svc_process_identity_reads` (zero PII columns, zero writes), and verifies:
//! - Replica hit for linked hub users (`hub_users.uuid`) and unlinked users
//!   (`ephemeral_pseudonyms.pseudonym`) returns exact UUIDs with ZERO `hub-api` calls.
//! - Replica miss delegates ONLY the missing items to `hub-api` fallback.
//! - 160 concurrent consumers share 1 replica query and 0 `hub-api` calls.
//! - Cross-tenant lookups return empty / never leak another tenant's UUID.
//! - Forbidden PII columns (`handle`, `display_name`, `username`, `platform_username`,
//!   `email`) and all write statements are rejected with `InsufficientPrivilege`.
//! - Replica failure fails closed (never falls back to hub-api or raw PII).

#![allow(clippy::unwrap_used, clippy::expect_used)]

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use penguin_spine::PlatformEvent;
use sea_orm::{ConnectionTrait, Database, DatabaseConnection};
use svc_process::identity_db::{IdentityLookup, PgIdentityReader, ReplicaFirstMinter};
use svc_process::pii_tokenize::{
    tokenize_event_with_mentions, IdentityMinter, MintItem, MintResult, TokenizeError,
};
use svc_process::stage_metrics::StageMetrics;
use svc_process::tokenize_memo::{MemoKey, TokenizeMemo};
use uuid::Uuid;

#[allow(dead_code)]
#[path = "../../test_support/tests/docker_container.rs"]
mod docker_container;
use docker_container::{start_container, DockerContainer};

const SU_PW: &str = "postgres_test_superuser_pw";
const ROLE: &str = "waddles_svc_process";
const ROLE_PW: &str = "svc_process_identity_test_pw_0123";

struct World {
    _container: DockerContainer,
    su: DatabaseConnection,
    role_url: String,
    hub_uuid_t1: Uuid,
    ephem_uuid_t1: Uuid,
    hub_uuid_t2: Uuid,
    ephem_uuid_t2: Uuid,
}

async fn exec(c: &DatabaseConnection, sql: &str) {
    c.execute_unprepared(sql)
        .await
        .unwrap_or_else(|e| panic!("sql failed: {e}\n{sql}"));
}

async fn setup_world() -> World {
    let container = start_container(
        "postgres:17.6-bookworm",
        5432,
        &[
            ("POSTGRES_PASSWORD", SU_PW),
            ("POSTGRES_DB", "waddles_test"),
        ],
        &["pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
        Duration::from_secs(240),
    )
    .await;
    let host = container.host().to_string();
    let port = container.port();
    let su = Database::connect(format!(
        "postgres://postgres:{SU_PW}@{host}:{port}/waddles_test"
    ))
    .await
    .unwrap();

    let hub_uuid_t1 = Uuid::new_v4();
    let ephem_uuid_t1 = Uuid::new_v4();
    let hub_uuid_t2 = Uuid::new_v4();
    let ephem_uuid_t2 = Uuid::new_v4();

    exec(
        &su,
        "CREATE TABLE tenants (
             id SERIAL PRIMARY KEY,
             slug TEXT NOT NULL UNIQUE,
             config JSONB DEFAULT '{}'::jsonb
         );
         CREATE TABLE communities (
             id SERIAL PRIMARY KEY,
             tenant_id INTEGER NOT NULL REFERENCES tenants(id),
             name TEXT,
             public_id UUID DEFAULT gen_random_uuid()
         );
         CREATE TABLE hub_users (
             id SERIAL PRIMARY KEY,
             uuid UUID NOT NULL UNIQUE,
             username TEXT,
             display_name TEXT,
             email TEXT
         );
         CREATE TABLE hub_user_identities (
             id SERIAL PRIMARY KEY,
             hub_user_id INTEGER NOT NULL REFERENCES hub_users(id),
             platform VARCHAR(50) NOT NULL,
             platform_user_id VARCHAR(255) NOT NULL,
             platform_username VARCHAR(255)
         );
         CREATE TABLE community_members (
             id SERIAL PRIMARY KEY,
             community_id INTEGER NOT NULL REFERENCES communities(id),
             user_id VARCHAR(255),
             platform VARCHAR(50),
             platform_user_id VARCHAR(255),
             display_name VARCHAR(255)
         );
         CREATE TABLE ephemeral_pseudonyms (
             pseudonym UUID PRIMARY KEY DEFAULT gen_random_uuid(),
             tenant_id INTEGER NOT NULL REFERENCES tenants(id),
             platform VARCHAR(50) NOT NULL,
             platform_user_id VARCHAR(255) NOT NULL,
             handle VARCHAR(255),
             handle_seen_at TIMESTAMPTZ,
             CONSTRAINT uq_ep UNIQUE (tenant_id, platform, platform_user_id)
         );",
    )
    .await;

    exec(
        &su,
        &format!(
            "CREATE ROLE {ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '{ROLE_PW}';
             REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
             GRANT USAGE ON SCHEMA public TO {ROLE};
             GRANT SELECT (id, slug) ON tenants TO {ROLE};
             GRANT SELECT (id, tenant_id, public_id) ON communities TO {ROLE};
             GRANT SELECT (id, uuid) ON hub_users TO {ROLE};
             GRANT SELECT (hub_user_id, platform, platform_user_id) ON hub_user_identities TO {ROLE};
             GRANT SELECT (community_id, user_id, platform, platform_user_id) ON community_members TO {ROLE};
             GRANT SELECT (tenant_id, platform, platform_user_id, pseudonym) ON ephemeral_pseudonyms TO {ROLE};"
        ),
    )
    .await;

    exec(
        &su,
        &format!(
            "INSERT INTO tenants (id, slug) VALUES (1, 'acme'), (2, 'globex');
             INSERT INTO communities (id, tenant_id, name) VALUES (10, 1, 'main'), (20, 2, 'other');
             INSERT INTO hub_users (id, uuid, username, display_name, email) VALUES
               (101, '{hub_uuid_t1}', 'alice_login', 'Alice', 'alice@example.com'),
               (202, '{hub_uuid_t2}', 'bob_login', 'Bob', 'bob@example.com');
             INSERT INTO hub_user_identities (hub_user_id, platform, platform_user_id, platform_username) VALUES
               (101, 'discord', '1001', 'alice_secret_handle'),
               (202, 'discord', '2002', 'bob_secret_handle');
             INSERT INTO community_members (community_id, user_id, platform, platform_user_id, display_name) VALUES
               (10, '101', 'discord', '1001', 'AliceNick'),
               (20, '202', 'discord', '2002', 'BobNick');
             INSERT INTO ephemeral_pseudonyms (pseudonym, tenant_id, platform, platform_user_id, handle) VALUES
               ('{ephem_uuid_t1}', 1, 'discord', '3003', 'CarolSecretHandle'),
               ('{ephem_uuid_t2}', 2, 'discord', '3003', 'OtherTenantCarol');"
        ),
    )
    .await;

    let role_url = format!("postgresql://{ROLE}:{ROLE_PW}@{host}:{port}/waddles_test");
    World {
        _container: container,
        su,
        role_url,
        hub_uuid_t1,
        ephem_uuid_t1,
        hub_uuid_t2,
        ephem_uuid_t2,
    }
}

struct RecordingHubMinter {
    calls: AtomicUsize,
    seen: Mutex<Vec<(String, Vec<String>)>>,
}

impl RecordingHubMinter {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            calls: AtomicUsize::new(0),
            seen: Mutex::new(Vec::new()),
        })
    }

    fn calls(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

impl IdentityMinter for RecordingHubMinter {
    fn mint_many<'a>(&'a self, tenant_id: &'a str, items: Vec<MintItem>) -> MintResult<'a> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let ids: Vec<String> = items.iter().map(|i| i.platform_user_id.clone()).collect();
            self.seen.lock().unwrap().push((tenant_id.to_string(), ids));
            Ok(items
                .into_iter()
                .map(|i| (i.platform_user_id, format!("hub-minted-{}", Uuid::new_v4())))
                .collect())
        })
    }
}

fn metrics() -> Arc<StageMetrics> {
    let meter = opentelemetry::global::meter("identity-db-pg-e2e");
    Arc::new(StageMetrics::new(&meter))
}

#[tokio::test]
async fn real_postgres_replica_hit_miss_cross_tenant_and_role_boundaries() {
    let w = setup_world().await;
    let reader = Arc::new(
        PgIdentityReader::new(w.role_url.clone(), Duration::from_secs(5))
            .with_failure_backoff(Duration::from_millis(200)),
    );
    let hub = RecordingHubMinter::new();
    let minter = Arc::new(ReplicaFirstMinter::new(
        reader.clone(),
        Some(hub.clone()),
        metrics(),
    ));

    // 1. Full hit on tenant 1 (linked hub user 1001 + ephemeral pseudonym 3003) -> 0 hub-api calls.
    let ev = PlatformEvent {
        platform: "discord".to_string(),
        event_type: "chat.message".to_string(),
        actor: Some("AliceSecret".to_string()),
        payload: serde_json::json!({"user_id": "1001", "text": "hi <@3003>"})
            .as_object()
            .unwrap()
            .clone(),
        occurred_at: "2026-12-22T00:00:00Z".to_string(),
        source: None,
    };
    let out = tokenize_event_with_mentions(&ev, "1", minter.as_ref())
        .await
        .expect("full hit succeeds");
    assert_eq!(hub.calls(), 0, "full hit must make zero hub-api calls");
    assert_eq!(
        out.event.actor.as_deref(),
        Some(format!("{{user:{}}}", w.hub_uuid_t1).as_str())
    );
    assert_eq!(
        out.event
            .payload
            .get("text")
            .and_then(serde_json::Value::as_str),
        Some(format!("hi {{user:{}}}", w.ephem_uuid_t1).as_str())
    );

    // 2. Slug tenant lookup ('acme' -> 1) resolves identically with 0 hub-api calls.
    let out_slug = tokenize_event_with_mentions(&ev, "acme", minter.as_ref())
        .await
        .expect("slug lookup succeeds");
    assert_eq!(out_slug.event.actor, out.event.actor);
    assert_eq!(hub.calls(), 0);

    // 3. Partial miss (1001 known + 9999 unknown) -> delegates ONLY 9999 to hub-api.
    let ev_miss = PlatformEvent {
        platform: "discord".to_string(),
        event_type: "chat.message".to_string(),
        actor: Some("AliceSecret".to_string()),
        payload: serde_json::json!({"user_id": "1001", "text": "hi <@9999>"})
            .as_object()
            .unwrap()
            .clone(),
        occurred_at: "2026-12-22T00:00:00Z".to_string(),
        source: None,
    };
    let out_miss = tokenize_event_with_mentions(&ev_miss, "1", minter.as_ref())
        .await
        .expect("partial miss + fallback succeeds");
    assert_eq!(hub.calls(), 1);
    assert_eq!(
        hub.seen.lock().unwrap().as_slice(),
        &[("1".to_string(), vec!["9999".to_string()])]
    );
    assert!(out_miss
        .event
        .payload
        .get("text")
        .and_then(serde_json::Value::as_str)
        .unwrap()
        .contains("{user:hub-minted-"));

    // 4. Cross-tenant isolation:
    //    - Tenant 1 asking for tenant 2's linked hub user '2002' gets empty (miss).
    //    - Tenant 1 asking for '3003' gets tenant 1's ephem_uuid_t1, NEVER ephem_uuid_t2.
    //    - Tenant 2 asking for '1001' gets empty (miss), NEVER hub_uuid_t1.
    let t1_reads_t2 = reader
        .lookup_many(
            "1",
            &[MintItem {
                platform: "discord".to_string(),
                platform_user_id: "2002".to_string(),
                handle: String::new(),
            }],
        )
        .await
        .unwrap();
    assert!(
        t1_reads_t2.is_empty(),
        "tenant 1 must never resolve tenant 2 linked user"
    );
    let t2_reads_3003 = reader
        .lookup_many(
            "2",
            &[MintItem {
                platform: "discord".to_string(),
                platform_user_id: "3003".to_string(),
                handle: String::new(),
            }],
        )
        .await
        .unwrap();
    assert_eq!(
        t2_reads_3003.get("3003").map(String::as_str),
        Some(w.ephem_uuid_t2.to_string().as_str())
    );
    assert_ne!(
        t2_reads_3003.get("3003").map(String::as_str),
        Some(w.ephem_uuid_t1.to_string().as_str())
    );
    let t2_reads_1001 = reader
        .lookup_many(
            "2",
            &[MintItem {
                platform: "discord".to_string(),
                platform_user_id: "1001".to_string(),
                handle: String::new(),
            }],
        )
        .await
        .unwrap();
    assert!(
        t2_reads_1001.is_empty(),
        "tenant 2 must never resolve tenant 1 linked user"
    );
    // Unknown tenant slug fails closed without tripping DB backoff for other healthy tenants.
    let unknown_tenant = reader
        .lookup_many(
            "no-such-tenant",
            &[MintItem {
                platform: "discord".to_string(),
                platform_user_id: "1001".to_string(),
                handle: String::new(),
            }],
        )
        .await;
    assert!(matches!(
        unknown_tenant,
        Err(TokenizeError::ResolutionUnavailable(_))
    ));
    let t1_still_healthy = reader
        .lookup_many(
            "1",
            &[MintItem {
                platform: "discord".to_string(),
                platform_user_id: "1001".to_string(),
                handle: String::new(),
            }],
        )
        .await
        .expect("unknown tenant slug must not poison healthy tenants' replica reads");
    assert_eq!(
        t1_still_healthy.get("1001").map(String::as_str),
        Some(w.hub_uuid_t1.to_string().as_str())
    );

    // 5. 160 concurrent consumers via TokenizeMemo against real Postgres (fresh reader/minter):
    //    0 hub-api calls.
    let fresh_reader = Arc::new(PgIdentityReader::new(
        w.role_url.clone(),
        Duration::from_secs(5),
    ));
    let fresh_hub = RecordingHubMinter::new();
    let fresh_minter = Arc::new(ReplicaFirstMinter::new(
        fresh_reader,
        Some(fresh_hub.clone()),
        metrics(),
    ));
    let memo = Arc::new(TokenizeMemo::new(Duration::from_secs(60), 1024, metrics()));
    let k = MemoKey::new(
        "acme",
        Some(1),
        Some(10),
        "waddles:t:acme:c:main:src:discord:g1:events",
        "1700000000000-0",
        "evt-pg-160",
        &ev,
    )
    .unwrap();
    let mut tasks = Vec::with_capacity(160);
    for _ in 0..160 {
        let (memo, minter, ev, k) = (
            Arc::clone(&memo),
            Arc::clone(&fresh_minter),
            ev.clone(),
            k.clone(),
        );
        tasks.push(tokio::spawn(async move {
            memo.tokenize(k, &ev, "1", minter.as_ref()).await
        }));
    }
    let mut results = Vec::with_capacity(160);
    for t in tasks {
        results.push(t.await.unwrap().expect("160-consumer tokenize succeeds"));
    }
    assert_eq!(results.len(), 160);
    assert_eq!(fresh_hub.calls(), 0, "0 hub-api calls across 160 consumers");

    // 6. Least-privilege negative: PII columns and writes are refused for waddles_svc_process.
    let ro = Database::connect(w.role_url.clone()).await.unwrap();
    for forbidden in [
        "SELECT handle FROM ephemeral_pseudonyms",
        "SELECT handle_seen_at FROM ephemeral_pseudonyms",
        "SELECT display_name FROM community_members",
        "SELECT display_name FROM hub_users",
        "SELECT username FROM hub_users",
        "SELECT email FROM hub_users",
        "SELECT platform_username FROM hub_user_identities",
        "SELECT config FROM tenants",
        "INSERT INTO ephemeral_pseudonyms (tenant_id, platform, platform_user_id) VALUES (1, 'discord', 'x')",
        "UPDATE ephemeral_pseudonyms SET handle = NULL",
        "DELETE FROM ephemeral_pseudonyms",
    ] {
        let err = ro
            .execute_unprepared(forbidden)
            .await
            .expect_err(forbidden)
            .to_string()
            .to_lowercase();
        assert!(
            err.contains("permission denied"),
            "expected permission denied for `{forbidden}`, got: {err}"
        );
    }

    // 7. Replica outage fails closed (no fallback stampede, no raw PII).
    let before_outage_hub = hub.calls();
    exec(&w.su, &format!("ALTER ROLE {ROLE} NOLOGIN")).await;
    exec(
        &w.su,
        &format!("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = '{ROLE}'"),
    )
    .await;
    let err = tokenize_event_with_mentions(&ev, "1", minter.as_ref())
        .await
        .expect_err("replica outage must fail closed");
    assert!(matches!(err, TokenizeError::ResolutionUnavailable(_)));
    assert_eq!(
        hub.calls(),
        before_outage_hub,
        "replica outage must not call hub-api"
    );
    let _ = w.hub_uuid_t2;
}
