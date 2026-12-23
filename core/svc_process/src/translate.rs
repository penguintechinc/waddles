//! Host-side `translate-backend` capability (`wit/waddle-bundle/translate.wit`).
//!
//! Bridges the first-party `penguintechinc.waddles.translate-service` bundle to
//! self-hosted in-cluster translation services without ever exposing internal
//! cluster endpoints, API keys, or unguarded LLM access to guest code:
//!
//! * **LibreTranslate** (`translate.libretranslate.translate`,
//!   `translate.libretranslate.detect`) over `LIBRETRANSLATE_BASE_URL`.
//! * **TranslateGemma** (`translate.llm.refine`) over `TRANSLATEGEMMA_BASE_URL`
//!   (Ollama `/api/chat` or WaddleAI OpenAI-compatible `/v1/chat/completions`),
//!   defaulting to `translategemma:4b`.
//!
//! Security & fail-loud guarantees:
//! * Self-hosted endpoints only (`crate::ai::validate_self_hosted_url`) -- public
//!   hosts, embedded credentials, query/fragment components, redirects, and ambient
//!   proxies are refused.
//! * Raw PII / secrets in text or prompts are refused BEFORE a byte leaves this
//!   process (`crate::ai::check_pii` / `crate::ai::prepare_with_system`).
//! * OTel counters/histograms and `tracing` events record closed vocabularies
//!   only -- never message text, usernames, prompts, translations, or keys.

use std::fmt;
use std::future::Future;
use std::pin::Pin;
use std::sync::{Arc, OnceLock};
use std::time::Duration;

use opentelemetry::metrics::{Counter, Histogram};
use opentelemetry::{global, KeyValue};
use serde::{Deserialize, Serialize};

use crate::ai::{validate_self_hosted_url, ChatMessage};
use crate::config::CliConfig;
use crate::license::FeatureGate;

/// Boxed future, matching `crate::ai::BoxFuture` / `crate::license::FeatureGate`.
pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Maximum UTF-8 bytes accepted for a single `libretranslate.*` text argument.
pub const MAX_TEXT_BYTES: usize = 8_192;
/// Maximum completion tokens requested on `translate.llm.refine`.
pub const MAX_REFINE_TOKENS: u32 = 2_048;
/// Default completion tokens when `translate.llm.refine` omits `max_tokens`.
pub const DEFAULT_REFINE_TOKENS: u32 = 512;
/// Default low-variance sampling temperature for translation reconciliation.
pub const DEFAULT_REFINE_TEMPERATURE: f64 = 0.2;
/// Upper bound on sampling temperature for `translate.llm.refine`.
pub const MAX_REFINE_TEMPERATURE: f64 = 2.0;
/// Model context window pinned on Ollama requests so one request cannot reserve
/// unbounded KV cache.
const MODEL_CONTEXT_TOKENS: u32 = 4_096;
/// Hard ceiling on buffered HTTP response bodies from LibreTranslate / Ollama.
const MAX_RESPONSE_BODY_BYTES: usize = 256 * 1024;
/// Margin reserved from an invocation's remaining deadline before returning.
pub const DEADLINE_MARGIN: Duration = Duration::from_millis(150);
/// Minimum remaining budget worth starting a backend call for.
pub const MIN_CALL_BUDGET: Duration = Duration::from_millis(100);

/// Fixed host-authored system instruction for TranslateGemma reconciliation.
pub const TRANSLATE_SYSTEM_PREAMBLE: &str = "\
You are a translation synthesis assistant. Compare the placeholder-masked original message \
and the supplied translation library candidate outputs, then produce the single best, natural, \
faithful translation in the requested target language. Every placeholder token formatted like \
[[PH_0]], [[PH_1]], or {user:<uuid>} represents protected platform code (usernames, mentions, \
emotes, links, commands, or code) and MUST appear verbatim in your output -- never translate, \
omit, rename, or alter placeholder tokens. Return ONLY the final translated text with no quotes, \
preamble, markdown wrapper, or commentary.";

/// Failure modes returned by [`LibreTranslateBackend`] and [`TranslateLlmBackend`].
/// Messages are fixed, content-free diagnostics (never echoing user input or keys).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum TranslateBackendError {
    /// Endpoint unreachable, timed out, overloaded, or returned 5xx/404/429.
    Unavailable(String),
    /// Malformed/oversized response or non-retryable 4xx from backend.
    Backend(String),
    /// The model emitted a tool/function call on a text-only surface.
    ToolCall,
}

/// Output from LibreTranslate `/detect` (`confidence` normalized into `0.0..=1.0`).
#[derive(Clone, Debug, PartialEq)]
pub struct DetectOutput {
    /// Detected ISO language code.
    pub language: String,
    /// Confidence in `[0.0, 1.0]`.
    pub confidence: f32,
}

/// Prompt & generation bounds handed to [`TranslateLlmBackend::refine`].
#[derive(Clone, Debug)]
pub struct RefineRequest {
    /// Host-framed `system` + `user` messages from [`crate::ai::prepare_with_system`].
    pub messages: Vec<ChatMessage>,
    /// Max tokens bounded by [`MAX_REFINE_TOKENS`].
    pub max_tokens: u32,
    /// Sampling temperature bounded by `0.0..=MAX_REFINE_TEMPERATURE`.
    pub temperature: f64,
}

/// Object-safe LibreTranslate backend seam.
pub trait LibreTranslateBackend: Send + Sync {
    /// Translates masked `text` into `target_lang` (auto-detecting when `source_lang` is `None`).
    fn translate<'a>(
        &'a self,
        text: &'a str,
        source_lang: Option<&'a str>,
        target_lang: &'a str,
    ) -> BoxFuture<'a, Result<String, TranslateBackendError>>;

    /// Detects the primary language of masked `text`.
    fn detect<'a>(
        &'a self,
        text: &'a str,
    ) -> BoxFuture<'a, Result<DetectOutput, TranslateBackendError>>;
}

/// Object-safe TranslateGemma LLM refinement backend seam.
pub trait TranslateLlmBackend: Send + Sync {
    /// Operator-configured model name (labels/logs only).
    fn model(&self) -> &str;

    /// Runs one refinement turn over already-guarded messages.
    fn refine<'a>(
        &'a self,
        req: &'a RefineRequest,
    ) -> BoxFuture<'a, Result<String, TranslateBackendError>>;
}

/// Wire style spoken to the TranslateGemma LLM endpoint.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ApiStyle {
    /// Ollama `/api/chat` protocol.
    Ollama,
    /// OpenAI / WaddleAI `/v1/chat/completions` protocol.
    OpenAi,
}

impl ApiStyle {
    /// Parses `"ollama"` or `"openai"` (case-insensitive).
    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "ollama" => Ok(Self::Ollama),
            "openai" => Ok(Self::OpenAi),
            other => Err(format!(
                "unsupported TRANSLATEGEMMA_API_STYLE {other:?} (expected \"ollama\" or \"openai\")"
            )),
        }
    }
}

/// Operator config for [`HttpLibreTranslateBackend`].
#[derive(Clone)]
pub struct LibreTranslateConfig {
    /// Self-hosted LibreTranslate base URL (`http://libretranslate:5000`).
    pub base_url: String,
    /// Optional LibreTranslate API key (redacted in `Debug`).
    pub api_key: Option<String>,
    /// Transport timeout belt (handler also applies deadline-clamped timeout).
    pub request_timeout: Duration,
}

impl fmt::Debug for LibreTranslateConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LibreTranslateConfig")
            .field("base_url", &self.base_url)
            .field("api_key", &self.api_key.as_ref().map(|_| "<redacted>"))
            .field("request_timeout", &self.request_timeout)
            .finish()
    }
}

/// Operator config for [`TranslateGemmaBackend`].
#[derive(Clone)]
pub struct TranslateGemmaConfig {
    /// Self-hosted Ollama or WaddleAI base URL.
    pub base_url: String,
    /// Model identifier (`translategemma:4b`).
    pub model: String,
    /// Optional bearer token (redacted in `Debug`).
    pub api_key: Option<String>,
    /// Protocol (`Ollama` or `OpenAi`).
    pub api_style: ApiStyle,
    /// Transport timeout belt.
    pub request_timeout: Duration,
}

impl fmt::Debug for TranslateGemmaConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TranslateGemmaConfig")
            .field("base_url", &self.base_url)
            .field("model", &self.model)
            .field("api_key", &self.api_key.as_ref().map(|_| "<redacted>"))
            .field("api_style", &self.api_style)
            .field("request_timeout", &self.request_timeout)
            .finish()
    }
}

/// Normalizes a validated base URL so `.join("rel")` preserves any path prefix.
fn join_subpath(
    mut base: reqwest::Url,
    subpath: &str,
    label: &str,
) -> Result<reqwest::Url, String> {
    if !base.path().ends_with('/') {
        let with_slash = format!("{}/", base.path());
        base.set_path(&with_slash);
    }
    base.join(subpath)
        .map_err(|e| format!("invalid {label} base url subpath {subpath:?}: {e}"))
}

/// Shared non-redirecting, proxy-immune rustls `reqwest::Client`.
fn build_http_client(request_timeout: Duration, label: &str) -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .timeout(request_timeout)
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .build()
        .map_err(|e| format!("failed to build {label} HTTP client: {e}"))
}

/// Classifies a `reqwest` transport error without echoing URLs or bodies.
fn transport_error(label: &str, err: &reqwest::Error) -> TranslateBackendError {
    if err.is_timeout() || err.is_connect() {
        TranslateBackendError::Unavailable(format!("{label} backend unreachable"))
    } else {
        TranslateBackendError::Backend(format!("{label} transport error"))
    }
}

/// Maps non-2xx HTTP status codes uniformly without buffering error bodies.
fn status_error(label: &str, status: reqwest::StatusCode) -> TranslateBackendError {
    match status.as_u16() {
        404 | 429 | 502 | 503 | 504 => {
            TranslateBackendError::Unavailable(format!("{label} returned HTTP {status}"))
        }
        _ => TranslateBackendError::Backend(format!("{label} returned HTTP {status}")),
    }
}

/// Reads an HTTP response body up to [`MAX_RESPONSE_BODY_BYTES`].
async fn read_capped_body(
    mut resp: reqwest::Response,
    label: &str,
) -> Result<Vec<u8>, TranslateBackendError> {
    if let Some(len) = resp.content_length() {
        if len > MAX_RESPONSE_BODY_BYTES as u64 {
            return Err(TranslateBackendError::Backend(format!(
                "{label} response exceeds the size bound"
            )));
        }
    }
    let mut body = Vec::new();
    while let Some(chunk) = resp.chunk().await.map_err(|e| transport_error(label, &e))? {
        if body.len() + chunk.len() > MAX_RESPONSE_BODY_BYTES {
            return Err(TranslateBackendError::Backend(format!(
                "{label} response exceeds the size bound"
            )));
        }
        body.extend_from_slice(&chunk);
    }
    Ok(body)
}

/// Production LibreTranslate HTTP client (`/translate`, `/detect`).
pub struct HttpLibreTranslateBackend {
    translate_url: reqwest::Url,
    detect_url: reqwest::Url,
    api_key: Option<String>,
    client: reqwest::Client,
}

#[derive(Serialize)]
struct LibreTranslateRequest<'a> {
    q: &'a str,
    source: &'a str,
    target: &'a str,
    format: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    api_key: Option<&'a str>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct LibreTranslateResponse {
    translated_text: String,
}

#[derive(Serialize)]
struct LibreDetectRequest<'a> {
    q: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    api_key: Option<&'a str>,
}

#[derive(Deserialize)]
struct LibreDetectEntry {
    language: String,
    confidence: f64,
}

impl HttpLibreTranslateBackend {
    /// Builds a LibreTranslate backend after validating that `cfg.base_url` is self-hosted.
    pub fn new(cfg: &LibreTranslateConfig) -> Result<Self, String> {
        let base = validate_self_hosted_url(&cfg.base_url, "libretranslate")?;
        let translate_url = join_subpath(base.clone(), "translate", "libretranslate")?;
        let detect_url = join_subpath(base, "detect", "libretranslate")?;
        let client = build_http_client(cfg.request_timeout, "libretranslate")?;
        Ok(Self {
            translate_url,
            detect_url,
            api_key: cfg.api_key.clone().filter(|k| !k.is_empty()),
            client,
        })
    }
}

impl LibreTranslateBackend for HttpLibreTranslateBackend {
    fn translate<'a>(
        &'a self,
        text: &'a str,
        source_lang: Option<&'a str>,
        target_lang: &'a str,
    ) -> BoxFuture<'a, Result<String, TranslateBackendError>> {
        Box::pin(async move {
            let body = LibreTranslateRequest {
                q: text,
                source: source_lang.unwrap_or("auto"),
                target: target_lang,
                format: "text",
                api_key: self.api_key.as_deref(),
            };
            let resp = self
                .client
                .post(self.translate_url.clone())
                .json(&body)
                .send()
                .await
                .map_err(|e| transport_error("libretranslate", &e))?;
            if !resp.status().is_success() {
                return Err(status_error("libretranslate", resp.status()));
            }
            let bytes = read_capped_body(resp, "libretranslate").await?;
            let parsed: LibreTranslateResponse = serde_json::from_slice(&bytes).map_err(|_| {
                TranslateBackendError::Backend(
                    "libretranslate returned a malformed response".to_string(),
                )
            })?;
            Ok(parsed.translated_text)
        })
    }

    fn detect<'a>(
        &'a self,
        text: &'a str,
    ) -> BoxFuture<'a, Result<DetectOutput, TranslateBackendError>> {
        Box::pin(async move {
            let body = LibreDetectRequest {
                q: text,
                api_key: self.api_key.as_deref(),
            };
            let resp = self
                .client
                .post(self.detect_url.clone())
                .json(&body)
                .send()
                .await
                .map_err(|e| transport_error("libretranslate", &e))?;
            if !resp.status().is_success() {
                return Err(status_error("libretranslate", resp.status()));
            }
            let bytes = read_capped_body(resp, "libretranslate").await?;
            let entries: Vec<LibreDetectEntry> = serde_json::from_slice(&bytes).map_err(|_| {
                TranslateBackendError::Backend(
                    "libretranslate detect returned a malformed response".to_string(),
                )
            })?;
            let best = entries
                .into_iter()
                .filter(|entry| !entry.language.trim().is_empty() && entry.confidence.is_finite())
                .max_by(|a, b| a.confidence.total_cmp(&b.confidence))
                .ok_or_else(|| {
                    TranslateBackendError::Backend(
                        "libretranslate detect returned no candidates".to_string(),
                    )
                })?;
            // LibreTranslate returns 0..=100 in older releases and 0.0..=1.0 in newer ones.
            let norm = if best.confidence > 1.0 {
                best.confidence / 100.0
            } else {
                best.confidence
            };
            Ok(DetectOutput {
                language: best.language,
                confidence: (norm.clamp(0.0, 1.0)) as f32,
            })
        })
    }
}

/// Production TranslateGemma backend supporting Ollama `/api/chat` and OpenAI `/v1/chat/completions`.
pub struct TranslateGemmaBackend {
    endpoint_url: reqwest::Url,
    model: String,
    api_key: Option<String>,
    api_style: ApiStyle,
    client: reqwest::Client,
}

#[derive(Serialize)]
struct OllamaChatRequest<'a> {
    model: &'a str,
    messages: &'a [ChatMessage],
    stream: bool,
    think: bool,
    options: OllamaOptions,
}

#[derive(Serialize)]
struct OllamaOptions {
    temperature: f64,
    num_predict: u32,
    num_ctx: u32,
}

#[derive(Deserialize)]
struct OllamaChatResponse {
    message: Option<LlmMessage>,
}

#[derive(Serialize)]
struct OpenAiChatRequest<'a> {
    model: &'a str,
    messages: &'a [ChatMessage],
    max_tokens: u32,
    temperature: f64,
    stream: bool,
}

#[derive(Deserialize)]
struct OpenAiChatResponse {
    choices: Option<Vec<OpenAiChoice>>,
}

#[derive(Deserialize)]
struct OpenAiChoice {
    message: Option<LlmMessage>,
}

#[derive(Deserialize)]
struct LlmMessage {
    content: Option<String>,
    tool_calls: Option<Vec<serde_json::Value>>,
}

impl TranslateGemmaBackend {
    /// Builds a TranslateGemma backend after validating `cfg.base_url` is self-hosted.
    pub fn new(cfg: &TranslateGemmaConfig) -> Result<Self, String> {
        let model = cfg.model.trim();
        if model.is_empty() {
            return Err("TRANSLATEGEMMA_MODEL must not be empty".to_string());
        }
        let base = validate_self_hosted_url(&cfg.base_url, "translategemma")?;
        let subpath = match cfg.api_style {
            ApiStyle::Ollama => "api/chat",
            ApiStyle::OpenAi => "v1/chat/completions",
        };
        let endpoint_url = join_subpath(base, subpath, "translategemma")?;
        let client = build_http_client(cfg.request_timeout, "translategemma")?;
        Ok(Self {
            endpoint_url,
            model: model.to_string(),
            api_key: cfg.api_key.clone().filter(|k| !k.is_empty()),
            api_style: cfg.api_style,
            client,
        })
    }

    fn extract_message(msg: LlmMessage) -> Result<String, TranslateBackendError> {
        if msg.tool_calls.is_some_and(|calls| !calls.is_empty()) {
            return Err(TranslateBackendError::ToolCall);
        }
        msg.content.ok_or_else(|| {
            TranslateBackendError::Backend("translategemma returned no content".to_string())
        })
    }
}

impl TranslateLlmBackend for TranslateGemmaBackend {
    fn model(&self) -> &str {
        &self.model
    }

    fn refine<'a>(
        &'a self,
        req: &'a RefineRequest,
    ) -> BoxFuture<'a, Result<String, TranslateBackendError>> {
        Box::pin(async move {
            let mut builder = self.client.post(self.endpoint_url.clone());
            if let Some(key) = &self.api_key {
                builder = builder.bearer_auth(key);
            }
            let resp = match self.api_style {
                ApiStyle::Ollama => {
                    let body = OllamaChatRequest {
                        model: &self.model,
                        messages: &req.messages,
                        stream: false,
                        think: false,
                        options: OllamaOptions {
                            temperature: req.temperature,
                            num_predict: req.max_tokens,
                            num_ctx: MODEL_CONTEXT_TOKENS,
                        },
                    };
                    builder.json(&body).send().await
                }
                ApiStyle::OpenAi => {
                    let body = OpenAiChatRequest {
                        model: &self.model,
                        messages: &req.messages,
                        max_tokens: req.max_tokens,
                        temperature: req.temperature,
                        stream: false,
                    };
                    builder.json(&body).send().await
                }
            }
            .map_err(|e| transport_error("translategemma", &e))?;

            if !resp.status().is_success() {
                return Err(status_error("translategemma", resp.status()));
            }
            let bytes = read_capped_body(resp, "translategemma").await?;
            match self.api_style {
                ApiStyle::Ollama => {
                    let parsed: OllamaChatResponse =
                        serde_json::from_slice(&bytes).map_err(|_| {
                            TranslateBackendError::Backend(
                                "translategemma returned a malformed response".to_string(),
                            )
                        })?;
                    let msg = parsed.message.ok_or_else(|| {
                        TranslateBackendError::Backend(
                            "translategemma returned no message".to_string(),
                        )
                    })?;
                    Self::extract_message(msg)
                }
                ApiStyle::OpenAi => {
                    let parsed: OpenAiChatResponse =
                        serde_json::from_slice(&bytes).map_err(|_| {
                            TranslateBackendError::Backend(
                                "translategemma returned a malformed response".to_string(),
                            )
                        })?;
                    let msg = parsed
                        .choices
                        .and_then(|mut c| {
                            if c.is_empty() {
                                None
                            } else {
                                Some(c.remove(0))
                            }
                        })
                        .and_then(|choice| choice.message)
                        .ok_or_else(|| {
                            TranslateBackendError::Backend(
                                "translategemma returned no choices".to_string(),
                            )
                        })?;
                    Self::extract_message(msg)
                }
            }
        })
    }
}

/// Live process-stage wiring for `translate-backend`.
#[derive(Clone)]
pub struct TranslateWiring {
    /// Self-hosted LibreTranslate backend (`None` if unconfigured or invalid).
    pub libretranslate: Option<Arc<dyn LibreTranslateBackend>>,
    /// Self-hosted TranslateGemma LLM backend (`None` if unconfigured or invalid).
    pub llm: Option<Arc<dyn TranslateLlmBackend>>,
    /// Default-OFF `waddles.translate-backend` flag gate.
    pub flag: Arc<dyn FeatureGate>,
    /// Per-call ceiling for LibreTranslate calls.
    pub libretranslate_timeout: Duration,
    /// Per-call ceiling for TranslateGemma refinement calls.
    pub llm_timeout: Duration,
    /// Process-wide concurrency cap shared across backend calls.
    pub concurrency: Arc<tokio::sync::Semaphore>,
}

impl TranslateWiring {
    /// Creates wiring with `max_concurrent >= 1`.
    pub fn new(
        libretranslate: Option<Arc<dyn LibreTranslateBackend>>,
        llm: Option<Arc<dyn TranslateLlmBackend>>,
        flag: Arc<dyn FeatureGate>,
        libretranslate_timeout: Duration,
        llm_timeout: Duration,
        max_concurrent: usize,
    ) -> Self {
        Self {
            libretranslate,
            llm,
            flag,
            libretranslate_timeout,
            llm_timeout,
            concurrency: Arc::new(tokio::sync::Semaphore::new(max_concurrent.max(1))),
        }
    }
}

/// Builds `TranslateWiring` from operator configuration and secrets. Returns `None`
/// (and logs loudly) if neither LibreTranslate nor TranslateGemma has a valid
/// self-hosted endpoint configured.
pub fn build_translate_wiring(
    cli: &CliConfig,
    libretranslate_api_key: Option<&str>,
    translategemma_api_key: Option<&str>,
    flag: Arc<dyn FeatureGate>,
) -> Option<TranslateWiring> {
    let libretranslate_timeout = cli.libretranslate_call_timeout();
    let llm_timeout = cli.translategemma_call_timeout();

    let libretranslate = cli
        .libretranslate_base_url
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .and_then(|base| {
            let cfg = LibreTranslateConfig {
                base_url: base.to_string(),
                api_key: libretranslate_api_key.map(ToString::to_string),
                request_timeout: libretranslate_timeout + Duration::from_secs(1),
            };
            match HttpLibreTranslateBackend::new(&cfg) {
                Ok(b) => Some(Arc::new(b) as Arc<dyn LibreTranslateBackend>),
                Err(reason) => {
                    tracing::error!(
                        reason = %reason,
                        "translate-backend: LIBRETRANSLATE_BASE_URL invalid -- LibreTranslate unavailable"
                    );
                    None
                }
            }
        });

    let llm = cli
        .translategemma_base_url
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .and_then(|base| {
            let api_style = match ApiStyle::parse(&cli.translategemma_api_style) {
                Ok(style) => style,
                Err(reason) => {
                    tracing::error!(
                        reason = %reason,
                        "translate-backend: invalid TRANSLATEGEMMA_API_STYLE -- TranslateGemma unavailable"
                    );
                    return None;
                }
            };
            let cfg = TranslateGemmaConfig {
                base_url: base.to_string(),
                model: cli.translategemma_model.clone(),
                api_key: translategemma_api_key.map(ToString::to_string),
                api_style,
                request_timeout: llm_timeout + Duration::from_secs(1),
            };
            match TranslateGemmaBackend::new(&cfg) {
                Ok(b) => Some(Arc::new(b) as Arc<dyn TranslateLlmBackend>),
                Err(reason) => {
                    tracing::error!(
                        reason = %reason,
                        "translate-backend: TRANSLATEGEMMA_BASE_URL invalid -- TranslateGemma unavailable"
                    );
                    None
                }
            }
        });

    if libretranslate.is_none() && llm.is_none() {
        tracing::warn!(
            "translate-backend capability: neither LIBRETRANSLATE_BASE_URL nor \
             TRANSLATEGEMMA_BASE_URL is configured with a valid self-hosted endpoint -- \
             every translate.* host-call will report not_implemented"
        );
        return None;
    }

    tracing::info!(
        libretranslate_configured = libretranslate.is_some(),
        translategemma_configured = llm.is_some(),
        translategemma_model = %cli.translategemma_model,
        libretranslate_timeout_ms = libretranslate_timeout.as_millis() as u64,
        llm_timeout_ms = llm_timeout.as_millis() as u64,
        "translate-backend capability: configured (flag-gated, default OFF)"
    );
    Some(TranslateWiring::new(
        libretranslate,
        llm,
        flag,
        libretranslate_timeout,
        llm_timeout,
        cli.translate_max_concurrency(),
    ))
}

struct Instruments {
    calls_total: Counter<u64>,
    latency_seconds: Histogram<f64>,
}

static INSTRUMENTS: OnceLock<Instruments> = OnceLock::new();

fn instruments() -> &'static Instruments {
    INSTRUMENTS.get_or_init(|| {
        let meter = global::meter("svc_process_translate");
        Instruments {
            calls_total: meter
                .u64_counter("waddles_translate_backend_calls")
                .with_description("Bundle `translate-backend` calls, by op, provider, and outcome")
                .build(),
            latency_seconds: meter
                .f64_histogram("waddles_translate_backend_latency")
                .with_description(
                    "Bundle `translate-backend` latency in seconds, by op, provider, and outcome",
                )
                .with_unit("s")
                .build(),
        }
    })
}

/// Closed `op` label values for `waddles_translate_backend_*`.
pub mod op_label {
    pub const LIBRETRANSLATE_TRANSLATE: &str = "libretranslate.translate";
    pub const LIBRETRANSLATE_DETECT: &str = "libretranslate.detect";
    pub const LLM_REFINE: &str = "llm.refine";
}

/// Closed `provider` label values for `waddles_translate_backend_*`.
pub mod provider_label {
    pub const LIBRETRANSLATE: &str = "libretranslate";
    pub const TRANSLATEGEMMA: &str = "translategemma";
}

/// Closed `outcome` label values for `waddles_translate_backend_*`.
pub mod outcome {
    pub const OK: &str = "ok";
    pub const PII_REJECTED: &str = "pii_rejected";
    pub const INVALID: &str = "invalid_args";
    pub const TIMEOUT: &str = "timeout";
    pub const DEADLINE: &str = "deadline_exhausted";
    pub const CONTENT_FILTERED: &str = "content_filtered";
    pub const UNAVAILABLE: &str = "unavailable";
    pub const BACKEND_ERROR: &str = "backend_error";
    pub const FEATURE_DISABLED: &str = "feature_disabled";
    pub const DENIED: &str = "denied";
}

/// Records one translate-backend outcome & latency using bounded labels only.
pub fn record_call(op: &'static str, provider: &'static str, outcome: &'static str, seconds: f64) {
    let attrs = [
        KeyValue::new("op", op),
        KeyValue::new("provider", provider),
        KeyValue::new("outcome", outcome),
    ];
    instruments().calls_total.add(1, &attrs);
    instruments().latency_seconds.record(seconds, &attrs);
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used, clippy::expect_used)]

    use super::*;
    use crate::license::test_support::FixedGate;
    use axum::extract::State;
    use axum::http::HeaderMap;
    use axum::http::StatusCode;
    use axum::routing::post;
    use axum::{Json, Router};
    use clap::Parser;
    use std::sync::Mutex;

    #[derive(Clone, Default)]
    struct DoubleState {
        status: Arc<Mutex<StatusCode>>,
        redirect_to: Arc<Mutex<Option<String>>>,
        translate_reply: Arc<Mutex<serde_json::Value>>,
        detect_reply: Arc<Mutex<serde_json::Value>>,
        chat_reply: Arc<Mutex<serde_json::Value>>,
        last_body: Arc<Mutex<Option<serde_json::Value>>>,
        last_auth: Arc<Mutex<Option<String>>>,
        hang: Arc<Mutex<bool>>,
    }

    impl DoubleState {
        fn ok_defaults() -> Self {
            Self {
                status: Arc::new(Mutex::new(StatusCode::OK)),
                redirect_to: Arc::new(Mutex::new(None)),
                translate_reply: Arc::new(Mutex::new(
                    serde_json::json!({"translatedText": "Hola [[PH_0]]"}),
                )),
                detect_reply: Arc::new(Mutex::new(
                    serde_json::json!([{"language": "en", "confidence": 87.5}]),
                )),
                chat_reply: Arc::new(Mutex::new(serde_json::json!({
                    "message": {"role": "assistant", "content": "¡Hola [[PH_0]]!"},
                    "choices": [{"message": {"role": "assistant", "content": "¡Hola [[PH_0]]!"}}]
                }))),
                last_body: Arc::new(Mutex::new(None)),
                last_auth: Arc::new(Mutex::new(None)),
                hang: Arc::new(Mutex::new(false)),
            }
        }
    }

    async fn handle_post(
        state: &DoubleState,
        headers: &HeaderMap,
        body: &serde_json::Value,
        reply: serde_json::Value,
    ) -> (StatusCode, HeaderMap, Json<serde_json::Value>) {
        if *state.hang.lock().unwrap() {
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
        *state.last_body.lock().unwrap() = Some(body.clone());
        *state.last_auth.lock().unwrap() = headers
            .get(axum::http::header::AUTHORIZATION)
            .and_then(|v| v.to_str().ok())
            .map(ToString::to_string);

        let mut out_headers = HeaderMap::new();
        if let Some(target) = state.redirect_to.lock().unwrap().clone() {
            out_headers.insert(axum::http::header::LOCATION, target.parse().unwrap());
            return (StatusCode::FOUND, out_headers, Json(serde_json::json!({})));
        }
        let status = *state.status.lock().unwrap();
        (status, out_headers, Json(reply))
    }

    async fn spawn_double(state: DoubleState) -> String {
        let app = Router::new()
            .route(
                "/translate",
                post(
                    |State(s): State<DoubleState>,
                     headers: HeaderMap,
                     Json(body): Json<serde_json::Value>| async move {
                        let reply = s.translate_reply.lock().unwrap().clone();
                        handle_post(&s, &headers, &body, reply).await
                    },
                ),
            )
            .route(
                "/detect",
                post(
                    |State(s): State<DoubleState>,
                     headers: HeaderMap,
                     Json(body): Json<serde_json::Value>| async move {
                        let reply = s.detect_reply.lock().unwrap().clone();
                        handle_post(&s, &headers, &body, reply).await
                    },
                ),
            )
            .route(
                "/api/chat",
                post(
                    |State(s): State<DoubleState>,
                     headers: HeaderMap,
                     Json(body): Json<serde_json::Value>| async move {
                        let reply = s.chat_reply.lock().unwrap().clone();
                        handle_post(&s, &headers, &body, reply).await
                    },
                ),
            )
            .route(
                "/v1/chat/completions",
                post(
                    |State(s): State<DoubleState>,
                     headers: HeaderMap,
                     Json(body): Json<serde_json::Value>| async move {
                        let reply = s.chat_reply.lock().unwrap().clone();
                        handle_post(&s, &headers, &body, reply).await
                    },
                ),
            )
            .with_state(state);

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        format!("http://{addr}")
    }

    #[test]
    fn api_style_and_debug_redaction_and_public_url_refusal() {
        assert_eq!(ApiStyle::parse("ollama").unwrap(), ApiStyle::Ollama);
        assert_eq!(ApiStyle::parse("OpenAI").unwrap(), ApiStyle::OpenAi);
        assert!(ApiStyle::parse("invalid").is_err());

        let lt_cfg = LibreTranslateConfig {
            base_url: "https://libretranslate.com".to_string(),
            api_key: Some("secret-lt-key".to_string()),
            request_timeout: Duration::from_secs(2),
        };
        assert!(!format!("{lt_cfg:?}").contains("secret-lt-key"));
        assert!(HttpLibreTranslateBackend::new(&lt_cfg).is_err());

        let gemma_cfg = TranslateGemmaConfig {
            base_url: "https://api.openai.com".to_string(),
            model: "translategemma:4b".to_string(),
            api_key: Some("secret-gemma-key".to_string()),
            api_style: ApiStyle::OpenAi,
            request_timeout: Duration::from_secs(2),
        };
        assert!(!format!("{gemma_cfg:?}").contains("secret-gemma-key"));
        assert!(TranslateGemmaBackend::new(&gemma_cfg).is_err());
    }

    #[test]
    fn build_translate_wiring_unconfigured_returns_none_and_configured_succeeds() {
        let gate: Arc<dyn FeatureGate> = Arc::new(FixedGate(false));
        let empty = CliConfig::parse_from(["svc-process"]);
        assert!(build_translate_wiring(&empty, None, None, Arc::clone(&gate)).is_none());

        let configured = CliConfig::parse_from([
            "svc-process",
            "--libretranslate-base-url",
            "http://libretranslate:5000",
            "--translategemma-base-url",
            "http://ollama:11434",
        ]);
        let wiring = build_translate_wiring(&configured, None, None, gate).expect("wiring builds");
        assert!(wiring.libretranslate.is_some());
        assert_eq!(wiring.llm.as_ref().unwrap().model(), "translategemma:4b");
    }

    #[tokio::test]
    async fn libretranslate_translate_and_detect_work_over_http() {
        let state = DoubleState::ok_defaults();
        let base = spawn_double(state.clone()).await;
        let backend = HttpLibreTranslateBackend::new(&LibreTranslateConfig {
            base_url: base,
            api_key: Some("lt-k".to_string()),
            request_timeout: Duration::from_secs(2),
        })
        .unwrap();

        let translated = backend
            .translate("Hello [[PH_0]]", Some("en"), "es")
            .await
            .unwrap();
        assert_eq!(translated, "Hola [[PH_0]]");
        let sent = state.last_body.lock().unwrap().clone().unwrap();
        assert_eq!(sent["q"], "Hello [[PH_0]]");
        assert_eq!(sent["source"], "en");
        assert_eq!(sent["target"], "es");
        assert_eq!(sent["api_key"], "lt-k");

        *state.detect_reply.lock().unwrap() = serde_json::json!([
            {"language": "fr", "confidence": 0.15},
            {"language": "de", "confidence": 92.0}
        ]);
        let detected = backend.detect("Hallo Welt").await.unwrap();
        assert_eq!(detected.language, "de");
        assert!((detected.confidence - 0.92).abs() < 1e-4);

        *state.detect_reply.lock().unwrap() = serde_json::json!([
            {"language": "ja", "confidence": 0.91}
        ]);
        let detected_unit = backend.detect("こんにちは").await.unwrap();
        assert_eq!(detected_unit.language, "ja");
        assert!((detected_unit.confidence - 0.91).abs() < 1e-4);
    }

    #[tokio::test]
    async fn libretranslate_refuses_redirects_oversized_bodies_errors_and_timeouts() {
        let state = DoubleState::ok_defaults();
        let base = spawn_double(state.clone()).await;
        let backend = HttpLibreTranslateBackend::new(&LibreTranslateConfig {
            base_url: base.clone(),
            api_key: None,
            request_timeout: Duration::from_millis(120),
        })
        .unwrap();

        *state.redirect_to.lock().unwrap() = Some("https://evil.example/steal".to_string());
        assert!(backend.translate("hi", None, "es").await.is_err());
        *state.redirect_to.lock().unwrap() = None;

        *state.status.lock().unwrap() = StatusCode::SERVICE_UNAVAILABLE;
        assert!(matches!(
            backend.translate("hi", None, "es").await,
            Err(TranslateBackendError::Unavailable(_))
        ));
        *state.status.lock().unwrap() = StatusCode::OK;

        let big = "x".repeat(MAX_RESPONSE_BODY_BYTES + 1);
        *state.translate_reply.lock().unwrap() = serde_json::json!({ "translatedText": big });
        assert!(matches!(
            backend.translate("hi", None, "es").await,
            Err(TranslateBackendError::Backend(m)) if m.contains("size bound")
        ));

        *state.hang.lock().unwrap() = true;
        assert!(matches!(
            backend.translate("hi", None, "es").await,
            Err(TranslateBackendError::Unavailable(_))
        ));
    }

    #[tokio::test]
    async fn translategemma_supports_ollama_and_openai_protocols() {
        let state = DoubleState::ok_defaults();
        let base = spawn_double(state.clone()).await;

        let ollama = TranslateGemmaBackend::new(&TranslateGemmaConfig {
            base_url: base.clone(),
            model: "translategemma:4b".to_string(),
            api_key: None,
            api_style: ApiStyle::Ollama,
            request_timeout: Duration::from_secs(2),
        })
        .unwrap();
        let req = RefineRequest {
            messages: vec![ChatMessage {
                role: "user",
                content: "Hello [[PH_0]]".to_string(),
            }],
            max_tokens: 128,
            temperature: 0.2,
        };
        assert_eq!(ollama.refine(&req).await.unwrap(), "¡Hola [[PH_0]]!");
        let sent_ollama = state.last_body.lock().unwrap().clone().unwrap();
        assert_eq!(sent_ollama["model"], "translategemma:4b");
        assert_eq!(sent_ollama["think"], false);

        let openai = TranslateGemmaBackend::new(&TranslateGemmaConfig {
            base_url: base,
            model: "translategemma:4b".to_string(),
            api_key: Some("wa-token".to_string()),
            api_style: ApiStyle::OpenAi,
            request_timeout: Duration::from_secs(2),
        })
        .unwrap();
        assert_eq!(openai.refine(&req).await.unwrap(), "¡Hola [[PH_0]]!");
        assert_eq!(
            state.last_auth.lock().unwrap().as_deref(),
            Some("Bearer wa-token")
        );

        *state.chat_reply.lock().unwrap() = serde_json::json!({
            "message": {"role": "assistant", "content": null, "tool_calls": [{"function": "x"}]}
        });
        assert!(matches!(
            ollama.refine(&req).await,
            Err(TranslateBackendError::ToolCall)
        ));
    }

    #[test]
    fn metric_helper_does_not_panic_without_provider() {
        record_call(
            op_label::LIBRETRANSLATE_TRANSLATE,
            provider_label::LIBRETRANSLATE,
            outcome::OK,
            0.02,
        );
    }
}
