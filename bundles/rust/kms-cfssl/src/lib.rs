//! CFSSL / Cloudflare KMS Service Bundle (Rust) (`penguintechinc.waddles.kms-cfssl`).
//!
//! Reusable, cross-product `kind: service` bundle on `world stage-tools`
//! exporting `kms.*` tools over `waddle:bundle/tool-provider#call`.

pub mod backend;

#[cfg(target_arch = "wasm32")]
#[allow(warnings)]
#[rustfmt::skip]
mod bindings;

#[cfg(target_arch = "wasm32")]
mod wasm_component {
    use std::sync::{Arc, OnceLock};

    use super::bindings::exports::waddle::bundle::tool_provider::Guest;
    use super::bindings::waddle::bundle::http;
    use super::bindings::waddle::bundle::tool::ToolError as WitError;
    use crate::backend::{
        AUTH_HEADER_NAME, HttpFailure, HttpResponse, HttpTransport, ProviderBackend,
        SECRET_REF_NAME,
    };
    use waddle_sdk::kms::register_kms_tools;
    use waddle_sdk::tool::{ToolError, ToolRegistry};

    struct Component;

    struct WasmHttp;

    impl HttpTransport for WasmHttp {
        fn post_json(&self, url: &str, body: &[u8]) -> Result<HttpResponse, HttpFailure> {
            let req = http::Request {
                method: "POST".to_string(),
                url: url.to_string(),
                headers: vec![http::Header {
                    name: "Content-Type".to_string(),
                    value: "application/json".to_string(),
                }],
                body: Some(body.to_vec()),
                secret_refs: vec![(AUTH_HEADER_NAME.to_string(), SECRET_REF_NAME.to_string())],
            };
            match http::send(&req) {
                Ok(r) => Ok(HttpResponse {
                    status: r.status,
                    body: r.body,
                }),
                Err(http::Error::Denied(c)) => Err(HttpFailure::Denied(c)),
                Err(http::Error::Timeout) => Err(HttpFailure::Timeout),
                Err(http::Error::TooLarge(_)) => Err(HttpFailure::TooLarge),
                Err(http::Error::RateLimited(s)) => Err(HttpFailure::RateLimited(u64::from(s))),
                Err(http::Error::Transport(m)) => Err(HttpFailure::Transport(m)),
            }
        }
    }

    fn registry() -> &'static ToolRegistry {
        static REG: OnceLock<ToolRegistry> = OnceLock::new();
        REG.get_or_init(|| {
            let mut reg = ToolRegistry::new();
            register_kms_tools(&mut reg, Arc::new(ProviderBackend::new(WasmHttp)));
            reg
        })
    }

    fn to_wit_err(e: ToolError) -> WitError {
        match e {
            ToolError::NotGranted | ToolError::NoTransport => WitError::NotGranted,
            ToolError::Forbidden => WitError::Forbidden,
            ToolError::Timeout => WitError::Timeout,
            ToolError::DepthExceeded => WitError::DepthExceeded,
            ToolError::PoolExhausted => WitError::PoolExhausted,
            ToolError::TargetUnavailable => WitError::TargetUnavailable,
            ToolError::InvalidArgs(m) => WitError::InvalidArgs(m),
        }
    }

    impl Guest for Component {
        fn call(name: String, args: Vec<u8>) -> Result<Vec<u8>, WitError> {
            registry().call(&name, &args).map_err(to_wit_err)
        }
    }

    super::bindings::export!(Component with_types_in super::bindings);
}
