//! Translation SERVICE bundle.
//!
//! Always-on `kind: service` bundle on `world stage-tools-translate` exporting
//! `tool-provider` (`translate.text`, `translate.detect`). All orchestration logic
//! lives in host-testable [`logic`]/[`providers`]/[`prompt`]; this crate root
//! binds the real WIT host imports (`translate-backend`, `http`, `kv`, `log`).
#[allow(warnings)]
#[rustfmt::skip]
mod bindings;
mod logic;
mod prompt;
mod providers;

use std::sync::{Arc, OnceLock};

use bindings::exports::waddle::bundle::tool_provider::Guest;
use bindings::waddle::bundle::tool::ToolError as WitError;
use bindings::waddle::bundle::{http, kv, log, translate_backend};
use providers::{
    BackendDetect, BackendFail, HttpFail, HttpHost, HttpResp, KvHost, TranslateBackendHost,
};
use waddle_sdk::tool::{ToolError, ToolRegistry};

struct Component;

struct WasmHttp;

impl HttpHost for WasmHttp {
    fn send(
        &self,
        method: &str,
        url: &str,
        headers: &[(&str, &str)],
        body: Option<Vec<u8>>,
        secret_refs: &[(String, String)],
    ) -> Result<HttpResp, HttpFail> {
        let req = http::Request {
            method: method.to_string(),
            url: url.to_string(),
            headers: headers
                .iter()
                .map(|(n, v)| http::Header {
                    name: (*n).to_string(),
                    value: (*v).to_string(),
                })
                .collect(),
            body,
            secret_refs: secret_refs.to_vec(),
        };
        match http::send(&req) {
            Ok(r) => Ok(HttpResp {
                status: r.status,
                body: r.body,
                truncated: r.truncated,
            }),
            Err(http::Error::Denied(c)) => Err(HttpFail::Denied(c)),
            Err(http::Error::Timeout) => Err(HttpFail::Timeout),
            Err(http::Error::TooLarge(_)) => Err(HttpFail::TooLarge),
            Err(http::Error::RateLimited(s)) => Err(HttpFail::RateLimited(u64::from(s))),
            Err(http::Error::Transport(m)) => Err(HttpFail::Transport(m)),
        }
    }
}

struct WasmBackend;

fn map_tb_err(e: translate_backend::Error) -> BackendFail {
    match e {
        translate_backend::Error::Denied(c) => BackendFail::Denied(c),
        translate_backend::Error::Invalid(m) => BackendFail::Invalid(m),
        translate_backend::Error::RateLimited => BackendFail::RateLimited,
        translate_backend::Error::ContentFiltered => BackendFail::ContentFiltered,
        translate_backend::Error::Unavailable(m) => BackendFail::Unavailable(m),
        translate_backend::Error::Backend(m) => BackendFail::Backend(m),
    }
}

impl TranslateBackendHost for WasmBackend {
    fn libretranslate_translate(
        &self,
        text: &str,
        source_lang: Option<&str>,
        target_lang: &str,
    ) -> Result<String, BackendFail> {
        translate_backend::libretranslate_translate(text, source_lang, target_lang)
            .map_err(map_tb_err)
    }

    fn libretranslate_detect(&self, text: &str) -> Result<BackendDetect, BackendFail> {
        translate_backend::libretranslate_detect(text)
            .map(|d| BackendDetect {
                language: d.language,
                confidence: d.confidence,
            })
            .map_err(map_tb_err)
    }

    fn llm_refine(
        &self,
        prompt: &str,
        max_tokens: Option<u32>,
        temperature: Option<f32>,
    ) -> Result<String, BackendFail> {
        translate_backend::llm_refine(prompt, max_tokens, temperature).map_err(map_tb_err)
    }
}

struct WasmKv;

impl KvHost for WasmKv {
    fn get(&self, key: &str) -> Result<Option<Vec<u8>>, String> {
        kv::get(key).map_err(|_| "kv unavailable".to_string())
    }

    fn set(&self, key: &str, value: &[u8], ttl_seconds: u32) -> Result<(), String> {
        kv::set(key, value, ttl_seconds).map_err(|_| "kv unavailable".to_string())
    }
}

fn to_wit(e: ToolError) -> WitError {
    match e {
        ToolError::NotGranted => WitError::NotGranted,
        ToolError::Forbidden => WitError::Forbidden,
        ToolError::Timeout => WitError::Timeout,
        ToolError::DepthExceeded => WitError::DepthExceeded,
        ToolError::PoolExhausted => WitError::PoolExhausted,
        ToolError::TargetUnavailable => WitError::TargetUnavailable,
        ToolError::InvalidArgs(m) => WitError::InvalidArgs(m),
        ToolError::NoTransport => WitError::InvalidArgs("no tool transport installed".to_string()),
    }
}

fn log_outcome(tool: &str, outcome: &str) {
    let fields = serde_json::json!({ "tool": tool, "outcome": outcome }).to_string();
    log::write(log::Level::Debug, "translate service tool call", &fields);
}

static REGISTRY: OnceLock<ToolRegistry> = OnceLock::new();

fn registry() -> &'static ToolRegistry {
    REGISTRY.get_or_init(|| {
        logic::build_registry(Arc::new(WasmHttp), Arc::new(WasmBackend), Arc::new(WasmKv))
    })
}

impl Guest for Component {
    fn call(name: String, args: Vec<u8>) -> Result<Vec<u8>, WitError> {
        let result = registry().call(&name, &args);
        log_outcome(
            logic::tool_log_label(&name),
            match &result {
                Ok(_) => "ok",
                Err(ToolError::InvalidArgs(_)) => "invalid_args",
                Err(ToolError::NotGranted) => "not_granted",
                Err(ToolError::Forbidden) => "forbidden",
                Err(_) => "error",
            },
        );
        result.map_err(to_wit)
    }
}

bindings::export!(Component with_types_in bindings);
