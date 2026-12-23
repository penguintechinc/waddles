//! `translate-backend` (`translate.*`) host-capability handler tests:
//! exercises the REAL `CapabilityGate` (core-only namespace guard + 60/min quota),
//! default-OFF `FeatureGate`, PII rejection, deadline-clamped timeout, output
//! sanitization, and `for_tool_target` propagation from calling bundles to
//! `penguintechinc.waddles.translate-service`.

use super::*;
use crate::capabilities::tool::ToolContext;
use crate::host_api::ConnectionRegistry;
use crate::license::test_support::FixedGate;
use crate::translate::{
    BoxFuture, DetectOutput, LibreTranslateBackend, RefineRequest, TranslateBackendError,
    TranslateLlmBackend, TranslateWiring,
};
use bundle_active_set::ActiveVersionSnapshot;
use bundle_capability_gate::{
    GrantScopeKey, GrantSet, GrantedPermission, InMemoryGrantSnapshot,
    InMemoryInstancePolicySnapshot, InMemoryMembership, InMemoryQuotaLedger,
};
use bundle_host_http::egress::ReqwestTransport;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

const TENANT_ID: i32 = 7;
const COMMUNITY_ID: i32 = 3;
const CORE_SERVICE_APP: &str = "penguintechinc.waddles.translate-service";
const THIRD_PARTY_APP: &str = "com.example.translate";
const VERSION: i64 = 1;

struct StubLibreTranslate {
    calls: AtomicUsize,
    translate_result: Mutex<Result<String, TranslateBackendError>>,
    detect_result: Mutex<Result<DetectOutput, TranslateBackendError>>,
    hang: Mutex<bool>,
}

impl StubLibreTranslate {
    fn ok() -> Arc<Self> {
        Arc::new(Self {
            calls: AtomicUsize::new(0),
            translate_result: Mutex::new(Ok("Hola [[PH_0]]".to_string())),
            detect_result: Mutex::new(Ok(DetectOutput {
                language: "en".to_string(),
                confidence: 0.93,
            })),
            hang: Mutex::new(false),
        })
    }

    fn calls(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

impl LibreTranslateBackend for StubLibreTranslate {
    fn translate<'a>(
        &'a self,
        _text: &'a str,
        _source_lang: Option<&'a str>,
        _target_lang: &'a str,
    ) -> BoxFuture<'a, Result<String, TranslateBackendError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            if *self.hang.lock().unwrap() {
                std::future::pending::<()>().await;
            }
            self.translate_result.lock().unwrap().clone()
        })
    }

    fn detect<'a>(
        &'a self,
        _text: &'a str,
    ) -> BoxFuture<'a, Result<DetectOutput, TranslateBackendError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            if *self.hang.lock().unwrap() {
                std::future::pending::<()>().await;
            }
            self.detect_result.lock().unwrap().clone()
        })
    }
}

struct StubTranslateGemma {
    calls: AtomicUsize,
    reply: Mutex<Result<String, TranslateBackendError>>,
    last_request: Mutex<Option<RefineRequest>>,
    hang: Mutex<bool>,
}

impl StubTranslateGemma {
    fn replying(text: &str) -> Arc<Self> {
        Arc::new(Self {
            calls: AtomicUsize::new(0),
            reply: Mutex::new(Ok(text.to_string())),
            last_request: Mutex::new(None),
            hang: Mutex::new(false),
        })
    }

    fn calls(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

impl TranslateLlmBackend for StubTranslateGemma {
    fn model(&self) -> &str {
        "translategemma:4b"
    }

    fn refine<'a>(
        &'a self,
        req: &'a RefineRequest,
    ) -> BoxFuture<'a, Result<String, TranslateBackendError>> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            *self.last_request.lock().unwrap() = Some(req.clone());
            if *self.hang.lock().unwrap() {
                std::future::pending::<()>().await;
            }
            self.reply.lock().unwrap().clone()
        })
    }
}

fn grants(ids: &[&str]) -> GrantSet {
    GrantSet {
        permission_snapshot_hash: "test".to_string(),
        grants: ids
            .iter()
            .map(|id| {
                (
                    (*id).to_string(),
                    GrantedPermission {
                        permission_id: (*id).to_string(),
                        params: serde_json::json!({}),
                    },
                )
            })
            .collect(),
    }
}

fn gate_for(app_ids: &[(&str, bool)]) -> Arc<CapabilityGate> {
    let snapshot = InMemoryGrantSnapshot::new();
    for (app_id, granted) in app_ids {
        let ids: &[&str] = if *granted {
            &["translate.backend"]
        } else {
            &[]
        };
        snapshot.set(
            GrantScopeKey {
                tenant_id: TENANT_ID,
                community_id: COMMUNITY_ID,
                app_id: (*app_id).to_string(),
                app_version: VERSION,
            },
            grants(ids),
        );
    }
    Arc::new(CapabilityGate::new(
        Arc::new(snapshot),
        Arc::new(InMemoryMembership::new()),
        Arc::new(InMemoryQuotaLedger::new()),
        Arc::new(InMemoryInstancePolicySnapshot::new()),
    ))
}

fn test_egress() -> Arc<EgressGuard> {
    Arc::new(EgressGuard::new(
        Arc::new(ReqwestTransport::new()),
        bundle_host_http::egress::EgressLimits {
            allow_private_hosts: false,
            rate_limit_rps: 10,
            rate_limit_burst: 20,
            timeout: Duration::from_secs(5),
            max_redirects: 3,
            max_response_bytes: 1_048_576,
            allowed_ports: vec![443],
            proxy_url: None,
        },
        HttpEgressCatalog::new(),
        prometheus::IntCounterVec::new(
            prometheus::Opts::new("test_translate_egress_denied_total", "test"),
            &["app_id", "reason"],
        )
        .unwrap(),
        bundle_host_http::egress::boxed(bundle_host_http::egress::StaticFlag(true)),
    ))
}

fn caps_with_gate(
    app_id: &str,
    gate: Arc<CapabilityGate>,
    wiring: Option<TranslateWiring>,
    deadline_secs: u64,
) -> StageCapabilities {
    let mut caps = StageCapabilities::new(
        "acme".to_string(),
        Some("main".to_string()),
        app_id.to_string(),
        TENANT_ID,
        COMMUNITY_ID,
        VERSION,
        test_egress(),
        gate,
    );
    if let Some(w) = wiring {
        caps = caps.with_translate(w, Instant::now() + Duration::from_secs(deadline_secs));
    }
    caps
}

fn caps_for(
    app_id: &str,
    granted: bool,
    wiring: Option<TranslateWiring>,
    deadline_secs: u64,
) -> StageCapabilities {
    caps_with_gate(
        app_id,
        gate_for(&[(app_id, granted)]),
        wiring,
        deadline_secs,
    )
}

fn host_call(app_id: &str, op: &str, args: serde_json::Value) -> HostCallBody {
    HostCallBody {
        app_id: app_id.to_string(),
        capability: CapabilityKind::Db,
        op: op.to_string(),
        args,
        call_id: 1,
    }
}

#[tokio::test]
async fn ungranted_and_third_party_apps_are_denied_before_wiring() {
    let lt = StubLibreTranslate::ok();
    let llm = StubTranslateGemma::replying("Hola");
    let wiring = TranslateWiring::new(
        Some(lt.clone()),
        Some(llm.clone()),
        Arc::new(FixedGate(true)),
        Duration::from_secs(2),
        Duration::from_secs(2),
        4,
    );

    let ungranted = caps_for(CORE_SERVICE_APP, false, Some(wiring.clone()), 5);
    let err = ungranted
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.libretranslate.translate",
            serde_json::json!({"text": "Hello", "source_lang": null, "target_lang": "es"}),
        ))
        .await
        .unwrap_err();
    assert_eq!(err.code, "not_granted");
    assert_eq!(lt.calls(), 0);

    let third_party = caps_for(THIRD_PARTY_APP, true, Some(wiring), 5);
    let err = third_party
        .handle(host_call(
            THIRD_PARTY_APP,
            "translate.libretranslate.translate",
            serde_json::json!({"text": "Hello", "source_lang": null, "target_lang": "es"}),
        ))
        .await
        .unwrap_err();
    assert_eq!(err.code, "not_granted");
    assert_eq!(lt.calls(), 0);
}

#[tokio::test]
async fn unwired_or_flag_off_fails_loud_before_backend() {
    let unwired = caps_for(CORE_SERVICE_APP, true, None, 5);
    let err = unwired
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.libretranslate.detect",
            serde_json::json!({"text": "Hello"}),
        ))
        .await
        .unwrap_err();
    assert_eq!(err.code, "not_implemented");

    let lt = StubLibreTranslate::ok();
    let wiring = TranslateWiring::new(
        Some(lt.clone()),
        None,
        Arc::new(FixedGate(false)),
        Duration::from_secs(2),
        Duration::from_secs(2),
        4,
    );
    let flag_off = caps_for(CORE_SERVICE_APP, true, Some(wiring), 5);
    let err = flag_off
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.libretranslate.translate",
            serde_json::json!({"text": "Hello", "source_lang": "en", "target_lang": "es"}),
        ))
        .await
        .unwrap_err();
    assert_eq!(err.code, "feature_disabled");
    assert_eq!(lt.calls(), 0);
}

#[tokio::test]
async fn pii_is_refused_before_reaching_libretranslate_or_translategemma() {
    let lt = StubLibreTranslate::ok();
    let llm = StubTranslateGemma::replying("ok");
    let wiring = TranslateWiring::new(
        Some(lt.clone()),
        Some(llm.clone()),
        Arc::new(FixedGate(true)),
        Duration::from_secs(2),
        Duration::from_secs(2),
        4,
    );
    let caps = caps_for(CORE_SERVICE_APP, true, Some(wiring), 5);

    let err = caps
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.libretranslate.translate",
            serde_json::json!({"text": "Email alice@example.com", "source_lang": null, "target_lang": "es"}),
        ))
        .await
        .unwrap_err();
    assert_eq!(err.code, "contains_pii");
    assert_eq!(lt.calls(), 0);

    let err = caps
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.llm.refine",
            serde_json::json!({"prompt": "Translate @alice_real", "max_tokens": 64, "temperature": 0.2}),
        ))
        .await
        .unwrap_err();
    assert_eq!(err.code, "contains_pii");
    assert_eq!(llm.calls(), 0);
}

#[tokio::test]
async fn libretranslate_and_translategemma_succeed_sanitize_and_timeout() {
    let lt = StubLibreTranslate::ok();
    let llm = StubTranslateGemma::replying("¡Hola [[PH_0]]! <script>alert(1)</script>");
    let wiring = TranslateWiring::new(
        Some(lt.clone()),
        Some(llm.clone()),
        Arc::new(FixedGate(true)),
        Duration::from_secs(2),
        Duration::from_secs(2),
        4,
    );
    let caps = caps_for(CORE_SERVICE_APP, true, Some(wiring.clone()), 5);

    let tr = caps
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.libretranslate.translate",
            serde_json::json!({"text": "Hello [[PH_0]]", "source_lang": "en", "target_lang": "es"}),
        ))
        .await
        .unwrap();
    assert_eq!(tr["translated_text"], "Hola [[PH_0]]");

    let det = caps
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.libretranslate.detect",
            serde_json::json!({"text": "Hello [[PH_0]]"}),
        ))
        .await
        .unwrap();
    assert_eq!(det["language"], "en");

    let refined = caps
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.llm.refine",
            serde_json::json!({"prompt": "Original: Hello [[PH_0]]", "max_tokens": 128, "temperature": 0.1}),
        ))
        .await
        .unwrap();
    let text = refined["text"].as_str().unwrap();
    assert!(text.contains("¡Hola [[PH_0]]!"));
    assert!(!text.contains("<script>"));
    let recorded_req = llm.last_request.lock().unwrap().clone().unwrap();
    assert!(recorded_req.messages[0].content.contains("[[PH_0]]"));
    assert!(recorded_req.messages[1].content.contains("<user_input>"));

    // Empty completion after sanitization refuses with `content_filtered`.
    *llm.reply.lock().unwrap() = Ok("   \u{200b}  ".to_string());
    let err = caps
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.llm.refine",
            serde_json::json!({"prompt": "Hello", "max_tokens": 64, "temperature": 0.2}),
        ))
        .await
        .unwrap_err();
    assert_eq!(err.code, "content_filtered");

    // Deadline exhaustion before call returns `unavailable`.
    let expired = caps_for(CORE_SERVICE_APP, true, Some(wiring), 0);
    let err = expired
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.libretranslate.translate",
            serde_json::json!({"text": "Hello", "source_lang": null, "target_lang": "es"}),
        ))
        .await
        .unwrap_err();
    assert_eq!(err.code, "unavailable");
}

#[tokio::test]
async fn for_tool_target_propagates_translate_wiring_and_deadline() {
    let lt = StubLibreTranslate::ok();
    let wiring = TranslateWiring::new(
        Some(lt),
        None,
        Arc::new(FixedGate(true)),
        Duration::from_secs(2),
        Duration::from_secs(2),
        4,
    );
    let gate = gate_for(&[
        ("penguintechinc.waddles.translate", false),
        (CORE_SERVICE_APP, true),
    ]);
    let caller = caps_with_gate("penguintechinc.waddles.translate", gate, Some(wiring), 10);
    let plan = bundle_tool_call::ToolPlan {
        target_app_id: CORE_SERVICE_APP.to_string(),
        tool: "translate.text".to_string(),
        args: serde_json::json!({}),
        idempotency_key: None,
        target_digest: "sha256:00".to_string(),
        target_version: VERSION,
        write: false,
        next_chain: vec![
            "penguintechinc.waddles.translate".to_string(),
            CORE_SERVICE_APP.to_string(),
        ],
        caller_app_id: "penguintechinc.waddles.translate".to_string(),
        actor: bundle_tool_call::ActorContext::none(),
        tenant_id: TENANT_ID,
        community_id: COMMUNITY_ID,
    };
    let target = caller.for_tool_target(
        &plan,
        ToolContext {
            connections: Arc::new(ConnectionRegistry::new()),
            snapshot: ActiveVersionSnapshot::default(),
            chain: plan.next_chain.clone(),
            deadline: Some(Instant::now() + Duration::from_secs(3)),
            trace: None,
            read_only: true,
        },
    );
    let resp = target
        .handle(host_call(
            CORE_SERVICE_APP,
            "translate.libretranslate.translate",
            serde_json::json!({"text": "Hello [[PH_0]]", "source_lang": "en", "target_lang": "es"}),
        ))
        .await
        .unwrap();
    assert_eq!(resp["translated_text"], "Hola [[PH_0]]");
}
