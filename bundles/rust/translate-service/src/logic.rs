//! Pure translation orchestration logic (`translate.text`, `translate.detect`).
//!
//! Host-testable behind three narrow trait seams ([`HttpHost`], [`TranslateBackendHost`],
//! [`KvHost`]) so unit and contract tests execute natively without WASM runtime mocking.

use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use waddle_sdk::tool::{ToolContext, ToolError, ToolRegistry};

use crate::prompt::{
    PlaceholderSpec, TranslationCandidate, build_refine_prompt, verify_placeholders_preserved,
};
use crate::providers::{
    BackendFail, HttpHost, KvHost, TranslateBackendHost, google_cloud_detect,
    google_cloud_translate, googletrans_translate,
};

const MAX_MASKED_TEXT_CHARS: usize = 4_000;
const MAX_PLACEHOLDERS: usize = 128;
const DEFAULT_CACHE_TTL_SECS: u32 = 3_600;
const MAX_CACHE_TTL_SECS: u32 = 86_400;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProviderMode {
    Auto,
    GoogleCloud,
    FreeCompare,
    LibreTranslate,
    GoogleTrans,
}

impl ProviderMode {
    pub fn parse(raw: Option<&str>) -> Result<Self, ToolError> {
        match raw.map(str::trim).unwrap_or("free_compare") {
            "auto" => Ok(Self::Auto),
            "google_cloud" => Ok(Self::GoogleCloud),
            "free_compare" => Ok(Self::FreeCompare),
            "libretranslate" => Ok(Self::LibreTranslate),
            "googletrans" => Ok(Self::GoogleTrans),
            other => Err(ToolError::InvalidArgs(format!(
                "unsupported provider_mode {other:?}"
            ))),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::GoogleCloud => "google_cloud",
            Self::FreeCompare => "free_compare",
            Self::LibreTranslate => "libretranslate",
            Self::GoogleTrans => "googletrans",
        }
    }
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TranslateArgs {
    pub masked_text: String,
    #[serde(default)]
    pub placeholders: Vec<PlaceholderSpec>,
    pub target_lang: String,
    #[serde(default)]
    pub source_lang: Option<String>,
    #[serde(default)]
    pub provider_mode: Option<String>,
    #[serde(default)]
    pub enable_translategemma: Option<bool>,
    #[serde(default)]
    pub cache_ttl_secs: Option<u32>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct TranslateReply {
    pub translated_text: String,
    pub detected_source_lang: Option<String>,
    pub target_lang: String,
    pub provider_used: String,
    pub candidates: Vec<TranslationCandidate>,
    pub gemma_used: bool,
    pub cached: bool,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DetectArgs {
    pub masked_text: String,
    #[serde(default)]
    pub provider_mode: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DetectReply {
    pub language: String,
    pub confidence: f32,
    pub provider_used: String,
}

pub struct TranslateService<H, B, K> {
    http: Arc<H>,
    backend: Arc<B>,
    kv: Arc<K>,
}

impl<H, B, K> TranslateService<H, B, K>
where
    H: HttpHost + 'static,
    B: TranslateBackendHost + 'static,
    K: KvHost + 'static,
{
    pub fn new(http: Arc<H>, backend: Arc<B>, kv: Arc<K>) -> Self {
        Self { http, backend, kv }
    }

    pub fn translate_text(&self, args: TranslateArgs) -> Result<TranslateReply, ToolError> {
        let masked_text = validate_masked_text(&args.masked_text)?;
        validate_placeholders(&args.placeholders)?;
        let target_lang = validate_lang_code(&args.target_lang, "target_lang", false)?;
        let source_lang = args
            .source_lang
            .as_deref()
            .map(|s| validate_lang_code(s, "source_lang", true))
            .transpose()?;
        let mode = ProviderMode::parse(args.provider_mode.as_deref())?;
        let use_gemma = args.enable_translategemma.unwrap_or(false);
        let ttl_secs = args
            .cache_ttl_secs
            .unwrap_or(DEFAULT_CACHE_TTL_SECS)
            .min(MAX_CACHE_TTL_SECS);

        let cache_key = build_cache_key(
            mode,
            source_lang.as_deref(),
            &target_lang,
            use_gemma,
            masked_text,
            &args.placeholders,
        );
        if ttl_secs > 0
            && let Ok(Some(raw)) = self.kv.get(&cache_key)
            && let Ok(mut cached_reply) = serde_json::from_slice::<TranslateReply>(&raw)
        {
            cached_reply.cached = true;
            return Ok(cached_reply);
        }

        let mut candidates: Vec<TranslationCandidate> = Vec::new();
        let mut detected_source_lang: Option<String> = None;
        let mut baseline_provider: Option<&'static str> = None;
        let mut baseline_text: Option<String> = None;

        match mode {
            ProviderMode::GoogleCloud => {
                let res = google_cloud_translate(
                    self.http.as_ref(),
                    masked_text,
                    source_lang.as_deref(),
                    &target_lang,
                )
                .map_err(map_backend_fail)?;
                detected_source_lang = res.detected_source_lang;
                baseline_provider = Some("google_cloud");
                baseline_text = Some(res.text.clone());
                candidates.push(TranslationCandidate {
                    provider: "google_cloud".to_string(),
                    text: res.text,
                });
            }
            ProviderMode::LibreTranslate => {
                let text = self
                    .backend
                    .libretranslate_translate(masked_text, source_lang.as_deref(), &target_lang)
                    .map_err(map_backend_fail)?;
                baseline_provider = Some("libretranslate");
                baseline_text = Some(text.clone());
                candidates.push(TranslationCandidate {
                    provider: "libretranslate".to_string(),
                    text,
                });
            }
            ProviderMode::GoogleTrans => {
                let res = googletrans_translate(
                    self.http.as_ref(),
                    masked_text,
                    source_lang.as_deref(),
                    &target_lang,
                )
                .map_err(map_backend_fail)?;
                detected_source_lang = res.detected_source_lang;
                baseline_provider = Some("googletrans");
                baseline_text = Some(res.text.clone());
                candidates.push(TranslationCandidate {
                    provider: "googletrans".to_string(),
                    text: res.text,
                });
            }
            ProviderMode::FreeCompare => {
                self.collect_free_comparison(
                    masked_text,
                    source_lang.as_deref(),
                    &target_lang,
                    &mut candidates,
                    &mut detected_source_lang,
                    &mut baseline_provider,
                    &mut baseline_text,
                )?;
            }
            ProviderMode::Auto => {
                match google_cloud_translate(
                    self.http.as_ref(),
                    masked_text,
                    source_lang.as_deref(),
                    &target_lang,
                ) {
                    Ok(res) => {
                        detected_source_lang = res.detected_source_lang;
                        baseline_provider = Some("google_cloud");
                        baseline_text = Some(res.text.clone());
                        candidates.push(TranslationCandidate {
                            provider: "google_cloud".to_string(),
                            text: res.text,
                        });
                    }
                    Err(BackendFail::Denied(_)) => {
                        self.collect_free_comparison(
                            masked_text,
                            source_lang.as_deref(),
                            &target_lang,
                            &mut candidates,
                            &mut detected_source_lang,
                            &mut baseline_provider,
                            &mut baseline_text,
                        )?;
                    }
                    Err(other) => return Err(map_backend_fail(other)),
                }
            }
        }

        let (final_text, provider_used, gemma_used) = if use_gemma {
            let prompt = build_refine_prompt(
                masked_text,
                source_lang.as_deref().or(detected_source_lang.as_deref()),
                &target_lang,
                &args.placeholders,
                &candidates,
            );
            let refined = self
                .backend
                .llm_refine(&prompt, Some(512), Some(0.2))
                .map_err(map_backend_fail)?;
            let trimmed = refined.trim().to_string();
            verify_placeholders_preserved(masked_text, &trimmed, &args.placeholders)
                .map_err(|_| ToolError::TargetUnavailable)?;
            (trimmed, "translategemma".to_string(), true)
        } else {
            let text = baseline_text.ok_or(ToolError::TargetUnavailable)?;
            let provider = baseline_provider.ok_or(ToolError::TargetUnavailable)?;
            (text, provider.to_string(), false)
        };

        let reply = TranslateReply {
            translated_text: final_text,
            detected_source_lang,
            target_lang,
            provider_used,
            candidates,
            gemma_used,
            cached: false,
        };
        if ttl_secs > 0
            && let Ok(encoded) = serde_json::to_vec(&reply)
        {
            let _ = self.kv.set(&cache_key, &encoded, ttl_secs);
        }
        Ok(reply)
    }

    #[allow(clippy::too_many_arguments)]
    fn collect_free_comparison(
        &self,
        masked_text: &str,
        source_lang: Option<&str>,
        target_lang: &str,
        candidates: &mut Vec<TranslationCandidate>,
        detected_source_lang: &mut Option<String>,
        baseline_provider: &mut Option<&'static str>,
        baseline_text: &mut Option<String>,
    ) -> Result<(), ToolError> {
        let lt_res = self
            .backend
            .libretranslate_translate(masked_text, source_lang, target_lang);
        let gt_res =
            googletrans_translate(self.http.as_ref(), masked_text, source_lang, target_lang);

        let lt_err = match lt_res {
            Ok(text) => {
                baseline_provider.get_or_insert("libretranslate");
                if baseline_text.is_none() {
                    *baseline_text = Some(text.clone());
                }
                candidates.push(TranslationCandidate {
                    provider: "libretranslate".to_string(),
                    text,
                });
                None
            }
            Err(err) => Some(err),
        };

        let gt_err = match gt_res {
            Ok(res) => {
                if detected_source_lang.is_none() {
                    *detected_source_lang = res.detected_source_lang;
                }
                if baseline_provider.is_none() {
                    *baseline_provider = Some("googletrans");
                }
                if baseline_text.is_none() {
                    *baseline_text = Some(res.text.clone());
                }
                candidates.push(TranslationCandidate {
                    provider: "googletrans".to_string(),
                    text: res.text,
                });
                None
            }
            Err(err) => Some(err),
        };

        if candidates.is_empty() {
            return Err(map_backend_fail(lt_err.or(gt_err).unwrap_or_else(|| {
                BackendFail::Unavailable("no free translation library succeeded".to_string())
            })));
        }
        Ok(())
    }

    pub fn detect(&self, args: DetectArgs) -> Result<DetectReply, ToolError> {
        let masked_text = validate_masked_text(&args.masked_text)?;
        let mode = ProviderMode::parse(args.provider_mode.as_deref())?;

        match mode {
            ProviderMode::GoogleCloud => {
                let d = google_cloud_detect(self.http.as_ref(), masked_text)
                    .map_err(map_backend_fail)?;
                Ok(DetectReply {
                    language: d.language,
                    confidence: d.confidence,
                    provider_used: "google_cloud".to_string(),
                })
            }
            ProviderMode::LibreTranslate | ProviderMode::FreeCompare => {
                let d = self
                    .backend
                    .libretranslate_detect(masked_text)
                    .map_err(map_backend_fail)?;
                Ok(DetectReply {
                    language: d.language,
                    confidence: d.confidence,
                    provider_used: "libretranslate".to_string(),
                })
            }
            ProviderMode::GoogleTrans => {
                let res = googletrans_translate(self.http.as_ref(), masked_text, None, "en")
                    .map_err(map_backend_fail)?;
                Ok(DetectReply {
                    language: res
                        .detected_source_lang
                        .unwrap_or_else(|| "und".to_string()),
                    confidence: 0.7,
                    provider_used: "googletrans".to_string(),
                })
            }
            ProviderMode::Auto => match google_cloud_detect(self.http.as_ref(), masked_text) {
                Ok(d) => Ok(DetectReply {
                    language: d.language,
                    confidence: d.confidence,
                    provider_used: "google_cloud".to_string(),
                }),
                Err(BackendFail::Denied(_)) => {
                    let d = self
                        .backend
                        .libretranslate_detect(masked_text)
                        .map_err(map_backend_fail)?;
                    Ok(DetectReply {
                        language: d.language,
                        confidence: d.confidence,
                        provider_used: "libretranslate".to_string(),
                    })
                }
                Err(other) => Err(map_backend_fail(other)),
            },
        }
    }
}

/// Registers `translate.text` and `translate.detect` on a SDK `ToolRegistry`.
pub fn build_registry<H, B, K>(http: Arc<H>, backend: Arc<B>, kv: Arc<K>) -> ToolRegistry
where
    H: HttpHost + 'static,
    B: TranslateBackendHost + 'static,
    K: KvHost + 'static,
{
    let svc_text = Arc::new(TranslateService::new(http, backend, kv));
    let svc_detect = Arc::clone(&svc_text);

    let mut reg = ToolRegistry::new();
    reg.register("translate.text", move |_ctx: &ToolContext, args: Value| {
        let parsed: TranslateArgs = serde_json::from_value(args)
            .map_err(|e| ToolError::InvalidArgs(format!("invalid translate.text args: {e}")))?;
        let reply = svc_text.translate_text(parsed)?;
        serde_json::to_value(reply).map_err(|e| ToolError::InvalidArgs(e.to_string()))
    });
    reg.register(
        "translate.detect",
        move |_ctx: &ToolContext, args: Value| {
            let parsed: DetectArgs = serde_json::from_value(args).map_err(|e| {
                ToolError::InvalidArgs(format!("invalid translate.detect args: {e}"))
            })?;
            let reply = svc_detect.detect(parsed)?;
            serde_json::to_value(reply).map_err(|e| ToolError::InvalidArgs(e.to_string()))
        },
    );
    reg
}

/// Closed tool label for PII-free debug logs.
pub fn tool_log_label(name: &str) -> &'static str {
    match name {
        "translate.text" => "translate.text",
        "translate.detect" => "translate.detect",
        _ => "unknown",
    }
}

fn validate_masked_text(raw: &str) -> Result<&str, ToolError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(ToolError::InvalidArgs(
            "masked_text must not be empty".to_string(),
        ));
    }
    if trimmed.chars().count() > MAX_MASKED_TEXT_CHARS {
        return Err(ToolError::InvalidArgs(format!(
            "masked_text exceeds {MAX_MASKED_TEXT_CHARS} chars"
        )));
    }
    Ok(trimmed)
}

fn validate_placeholders(placeholders: &[PlaceholderSpec]) -> Result<(), ToolError> {
    if placeholders.len() > MAX_PLACEHOLDERS {
        return Err(ToolError::InvalidArgs(format!(
            "placeholders exceeds {MAX_PLACEHOLDERS} entries"
        )));
    }
    for ph in placeholders {
        if ph.token.is_empty() || ph.token.len() > 32 || ph.kind.is_empty() || ph.kind.len() > 32 {
            return Err(ToolError::InvalidArgs(
                "placeholder token and kind must be 1..=32 bytes".to_string(),
            ));
        }
    }
    Ok(())
}

fn validate_lang_code(raw: &str, field: &str, allow_auto: bool) -> Result<String, ToolError> {
    let trimmed = raw.trim();
    let valid = trimmed
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_');
    if !valid || trimmed.len() < 2 || trimmed.len() > 16 {
        return Err(ToolError::InvalidArgs(format!(
            "{field} must be a 2..=16 char language code"
        )));
    }
    if !allow_auto && trimmed.eq_ignore_ascii_case("auto") {
        return Err(ToolError::InvalidArgs(
            "target_lang must not be \"auto\"".to_string(),
        ));
    }
    Ok(trimmed.to_ascii_lowercase())
}

fn map_backend_fail(err: BackendFail) -> ToolError {
    match err {
        BackendFail::Denied(msg) if msg == "not_granted" || msg == "missing_secret" => {
            ToolError::NotGranted
        }
        BackendFail::Denied(msg) => ToolError::InvalidArgs(format!("denied:{msg}")),
        BackendFail::Invalid(msg) => ToolError::InvalidArgs(msg),
        BackendFail::RateLimited
        | BackendFail::Unavailable(_)
        | BackendFail::Backend(_)
        | BackendFail::ContentFiltered => ToolError::TargetUnavailable,
    }
}

fn build_cache_key(
    mode: ProviderMode,
    source_lang: Option<&str>,
    target_lang: &str,
    use_gemma: bool,
    masked_text: &str,
    placeholders: &[PlaceholderSpec],
) -> String {
    let mut hash: u64 = 0xcbf29ce484222325;
    let feed = |h: &mut u64, bytes: &[u8]| {
        for &b in bytes {
            *h ^= u64::from(b);
            *h = h.wrapping_mul(0x100000001b3);
        }
        *h ^= 0x1f;
        *h = h.wrapping_mul(0x100000001b3);
    };
    feed(&mut hash, mode.as_str().as_bytes());
    feed(&mut hash, source_lang.unwrap_or("auto").as_bytes());
    feed(&mut hash, target_lang.as_bytes());
    feed(&mut hash, if use_gemma { b"1" } else { b"0" });
    feed(&mut hash, masked_text.as_bytes());
    for ph in placeholders {
        feed(&mut hash, ph.token.as_bytes());
        feed(&mut hash, ph.kind.as_bytes());
    }
    format!("tr.v1.{hash:016x}")
}

#[cfg(test)]
pub(crate) mod tests {
    #![allow(clippy::unwrap_used, clippy::expect_used)]

    use super::*;
    use crate::providers::HttpResp;
    use std::collections::HashMap;
    use std::sync::Mutex;

    type HttpHandler = Box<
        dyn Fn(&str, &str, &[(String, String)]) -> Result<HttpResp, crate::providers::HttpFail>
            + Send,
    >;

    pub(crate) struct FakeHttp {
        pub(crate) handler: Mutex<HttpHandler>,
        pub(crate) calls: Mutex<Vec<String>>,
    }

    impl FakeHttp {
        pub(crate) fn with_fn<F>(f: F) -> Arc<Self>
        where
            F: Fn(&str, &str, &[(String, String)]) -> Result<HttpResp, crate::providers::HttpFail>
                + Send
                + 'static,
        {
            Arc::new(Self {
                handler: Mutex::new(Box::new(f)),
                calls: Mutex::new(Vec::new()),
            })
        }
    }

    impl HttpHost for FakeHttp {
        fn send(
            &self,
            _method: &str,
            url: &str,
            _headers: &[(&str, &str)],
            _body: Option<Vec<u8>>,
            secret_refs: &[(String, String)],
        ) -> Result<HttpResp, crate::providers::HttpFail> {
            self.calls.lock().unwrap().push(url.to_string());
            (self.handler.lock().unwrap())("", url, secret_refs)
        }
    }

    pub(crate) struct FakeBackend {
        pub(crate) lt_translate: Mutex<Result<String, BackendFail>>,
        pub(crate) lt_detect: Mutex<Result<crate::providers::BackendDetect, BackendFail>>,
        pub(crate) llm_reply: Mutex<Result<String, BackendFail>>,
        pub(crate) llm_prompts: Mutex<Vec<String>>,
    }

    impl Default for FakeBackend {
        fn default() -> Self {
            Self {
                lt_translate: Mutex::new(Ok("Hola [[PH_0]]".to_string())),
                lt_detect: Mutex::new(Ok(crate::providers::BackendDetect {
                    language: "en".to_string(),
                    confidence: 0.94,
                })),
                llm_reply: Mutex::new(Ok("¡Hola [[PH_0]]!".to_string())),
                llm_prompts: Mutex::new(Vec::new()),
            }
        }
    }

    impl TranslateBackendHost for FakeBackend {
        fn libretranslate_translate(
            &self,
            _text: &str,
            _source_lang: Option<&str>,
            _target_lang: &str,
        ) -> Result<String, BackendFail> {
            self.lt_translate.lock().unwrap().clone()
        }

        fn libretranslate_detect(
            &self,
            _text: &str,
        ) -> Result<crate::providers::BackendDetect, BackendFail> {
            self.lt_detect.lock().unwrap().clone()
        }

        fn llm_refine(
            &self,
            prompt: &str,
            _max_tokens: Option<u32>,
            _temperature: Option<f32>,
        ) -> Result<String, BackendFail> {
            self.llm_prompts.lock().unwrap().push(prompt.to_string());
            self.llm_reply.lock().unwrap().clone()
        }
    }

    #[derive(Default)]
    pub(crate) struct FakeKv {
        store: Mutex<HashMap<String, Vec<u8>>>,
    }

    impl KvHost for FakeKv {
        fn get(&self, key: &str) -> Result<Option<Vec<u8>>, String> {
            Ok(self.store.lock().unwrap().get(key).cloned())
        }

        fn set(&self, key: &str, value: &[u8], _ttl_seconds: u32) -> Result<(), String> {
            self.store
                .lock()
                .unwrap()
                .insert(key.to_string(), value.to_vec());
            Ok(())
        }
    }

    fn googletrans_ok_http() -> Arc<FakeHttp> {
        FakeHttp::with_fn(|_, url, _| {
            if url.contains("translation.googleapis.com") {
                return Err(crate::providers::HttpFail::Denied(
                    "missing_secret".to_string(),
                ));
            }
            Ok(HttpResp {
                status: 200,
                body: serde_json::to_vec(&serde_json::json!([
                    [["Buenos días [[PH_0]]", "Good morning [[PH_0]]"]],
                    null,
                    "en"
                ]))
                .unwrap(),
                truncated: false,
            })
        })
    }

    #[test]
    fn free_compare_runs_both_libretranslate_and_googletrans_and_caches() {
        let http = googletrans_ok_http();
        let backend = Arc::new(FakeBackend::default());
        let kv = Arc::new(FakeKv::default());
        let reg = build_registry(http, backend, kv);

        let args = serde_json::to_vec(&serde_json::json!({
            "masked_text": "Good morning [[PH_0]]",
            "placeholders": [{ "token": "[[PH_0]]", "kind": "mention" }],
            "target_lang": "es",
            "provider_mode": "free_compare",
            "enable_translategemma": false
        }))
        .unwrap();

        let first: TranslateReply =
            serde_json::from_slice(&reg.call("translate.text", &args).unwrap()).unwrap();
        assert!(!first.gemma_used);
        assert!(!first.cached);
        assert_eq!(first.provider_used, "libretranslate");
        assert_eq!(first.candidates.len(), 2);
        assert_eq!(first.candidates[0].provider, "libretranslate");
        assert_eq!(first.candidates[1].provider, "googletrans");
        assert_eq!(first.detected_source_lang.as_deref(), Some("en"));

        let second: TranslateReply =
            serde_json::from_slice(&reg.call("translate.text", &args).unwrap()).unwrap();
        assert!(second.cached);
    }

    #[test]
    fn translategemma_receives_masked_original_placeholders_and_library_outputs() {
        let http = googletrans_ok_http();
        let backend = Arc::new(FakeBackend::default());
        let kv = Arc::new(FakeKv::default());
        let reg = build_registry(http, backend.clone(), kv);

        let args = serde_json::to_vec(&serde_json::json!({
            "masked_text": "Good morning [[PH_0]]",
            "placeholders": [{ "token": "[[PH_0]]", "kind": "mention" }],
            "target_lang": "es",
            "provider_mode": "free_compare",
            "enable_translategemma": true
        }))
        .unwrap();

        let reply: TranslateReply =
            serde_json::from_slice(&reg.call("translate.text", &args).unwrap()).unwrap();
        assert!(reply.gemma_used);
        assert_eq!(reply.provider_used, "translategemma");
        assert_eq!(reply.translated_text, "¡Hola [[PH_0]]!");
        assert_eq!(reply.candidates.len(), 2);

        let prompts = backend.llm_prompts.lock().unwrap();
        assert_eq!(prompts.len(), 1);
        assert!(prompts[0].contains("PLACEHOLDER"));
        assert!(prompts[0].contains("[[PH_0]]: placeholder for a platform mention"));
        assert!(prompts[0].contains("[libretranslate]: Hola [[PH_0]]"));
        assert!(prompts[0].contains("[googletrans]: Buenos días [[PH_0]]"));
    }

    #[test]
    fn translategemma_dropping_placeholder_fails_loud() {
        let http = googletrans_ok_http();
        let backend = Arc::new(FakeBackend::default());
        *backend.llm_reply.lock().unwrap() = Ok("¡Hola!".to_string());
        let kv = Arc::new(FakeKv::default());
        let reg = build_registry(http, backend, kv);

        let args = serde_json::to_vec(&serde_json::json!({
            "masked_text": "Hello [[PH_0]]",
            "placeholders": [{ "token": "[[PH_0]]", "kind": "emote" }],
            "target_lang": "es",
            "provider_mode": "free_compare",
            "enable_translategemma": true
        }))
        .unwrap();

        assert!(matches!(
            reg.call("translate.text", &args),
            Err(ToolError::TargetUnavailable)
        ));
    }

    #[test]
    fn google_cloud_paid_mode_fails_loud_without_key_and_succeeds_with_secret_ref() {
        let http_no_key = FakeHttp::with_fn(|_, _, _| {
            Err(crate::providers::HttpFail::Denied(
                "missing_secret".to_string(),
            ))
        });
        let backend = Arc::new(FakeBackend::default());
        let kv = Arc::new(FakeKv::default());
        let reg = build_registry(http_no_key, backend.clone(), kv);

        let args = serde_json::to_vec(&serde_json::json!({
            "masked_text": "Hello",
            "target_lang": "es",
            "provider_mode": "google_cloud"
        }))
        .unwrap();
        assert!(matches!(
            reg.call("translate.text", &args),
            Err(ToolError::NotGranted)
        ));

        let http_ok = FakeHttp::with_fn(|_, url, refs| {
            assert_eq!(
                url,
                "https://translation.googleapis.com/language/translate/v2"
            );
            assert_eq!(
                refs,
                &[("?key".to_string(), "GOOGLE_TRANSLATE_API_KEY".to_string())]
            );
            Ok(HttpResp {
                status: 200,
                body: serde_json::to_vec(&serde_json::json!({
                    "data": {
                        "translations": [{
                            "translatedText": "Hola",
                            "detectedSourceLanguage": "en"
                        }]
                    }
                }))
                .unwrap(),
                truncated: false,
            })
        });
        let reg_ok = build_registry(http_ok, backend, Arc::new(FakeKv::default()));
        let reply: TranslateReply =
            serde_json::from_slice(&reg_ok.call("translate.text", &args).unwrap()).unwrap();
        assert_eq!(reply.provider_used, "google_cloud");
        assert_eq!(reply.translated_text, "Hola");
    }

    #[test]
    fn detect_and_unknown_tool_and_invalid_args() {
        let http = googletrans_ok_http();
        let backend = Arc::new(FakeBackend::default());
        let reg = build_registry(http, backend, Arc::new(FakeKv::default()));

        let det_args = serde_json::to_vec(&serde_json::json!({
            "masked_text": "Hello world"
        }))
        .unwrap();
        let det: DetectReply =
            serde_json::from_slice(&reg.call("translate.detect", &det_args).unwrap()).unwrap();
        assert_eq!(det.language, "en");
        assert_eq!(det.provider_used, "libretranslate");

        assert!(matches!(
            reg.call("translate.nope", b"{}"),
            Err(ToolError::InvalidArgs(_))
        ));
        assert!(matches!(
            reg.call(
                "translate.text",
                b"{\"masked_text\":\"hi\",\"target_lang\":\"auto\"}"
            ),
            Err(ToolError::InvalidArgs(_))
        ));
    }
}
