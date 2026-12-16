//! Host side of the `stage-tools-translate` world's `translate-backend`
//! import (`wit/waddle-bundle/translate.wit`).
//!
//! Every call rides [`imports::call`](crate::host::imports::call) as
//! `capability = db`, `op = "translate.<op>"`; `core/svc_process::capabilities`
//! dispatches on that prefix BEFORE `storage.tables` and authorizes
//! `translate.backend` first. **This executor performs no network I/O and holds
//! no model/endpoint URLs** -- LibreTranslate URLs, TranslateGemma routing,
//! PII rejection, prompt framing, and timeouts all live stage-side.

use penguin_bundle_host::wire::CapabilityKind;

use crate::engine::stage_tools_translate_world::waddle::bundle::translate_backend as tb;
use crate::error::ExecutorError;
use crate::host::imports::call;
use crate::host::ExecState;

#[derive(Debug, serde::Deserialize)]
struct TranslateWire {
    translated_text: String,
}

#[derive(Debug, serde::Deserialize)]
struct DetectWire {
    language: String,
    confidence: f32,
}

#[derive(Debug, serde::Deserialize)]
struct RefineWire {
    text: String,
}

fn malformed(e: impl std::fmt::Display) -> tb::Error {
    tb::Error::Backend(format!("malformed host-result: {e}"))
}

fn decode_translated_text(value: serde_json::Value) -> Result<String, tb::Error> {
    serde_json::from_value::<TranslateWire>(value)
        .map(|w| w.translated_text)
        .map_err(malformed)
}

fn decode_detect(value: serde_json::Value) -> Result<tb::DetectResult, tb::Error> {
    serde_json::from_value::<DetectWire>(value)
        .map(|w| tb::DetectResult {
            language: w.language,
            confidence: w.confidence,
        })
        .map_err(malformed)
}

fn decode_refined_text(value: serde_json::Value) -> Result<String, tb::Error> {
    serde_json::from_value::<RefineWire>(value)
        .map(|w| w.text)
        .map_err(malformed)
}

fn translate_args(text: &str, source_lang: Option<&str>, target_lang: &str) -> serde_json::Value {
    serde_json::json!({
        "text": text,
        "source_lang": source_lang,
        "target_lang": target_lang,
    })
}

fn detect_args(text: &str) -> serde_json::Value {
    serde_json::json!({ "text": text })
}

fn refine_args(
    prompt: &str,
    max_tokens: Option<u32>,
    temperature: Option<f32>,
) -> serde_json::Value {
    serde_json::json!({
        "prompt": prompt,
        "max_tokens": max_tokens,
        "temperature": temperature,
    })
}

fn translate_error_from(err: ExecutorError) -> tb::Error {
    match &err {
        ExecutorError::HostCallDenied { code, message, .. } => match code.as_str() {
            "invalid_args" => tb::Error::Invalid(message.clone()),
            "rate_limited" => tb::Error::RateLimited,
            "content_filtered" => tb::Error::ContentFiltered,
            "not_implemented" | "feature_disabled" | "unavailable" => {
                tb::Error::Unavailable(message.clone())
            }
            "backend" => tb::Error::Backend(message.clone()),
            other => tb::Error::Denied(other.to_string()),
        },
        other => tb::Error::Backend(other.to_string()),
    }
}

impl tb::Host for ExecState {
    async fn libretranslate_translate(
        &mut self,
        text: String,
        source_lang: Option<String>,
        target_lang: String,
    ) -> Result<String, tb::Error> {
        let args = translate_args(&text, source_lang.as_deref(), &target_lang);
        match call(
            self,
            CapabilityKind::Db,
            "translate.libretranslate.translate",
            args,
        )
        .await
        {
            Ok(value) => decode_translated_text(value),
            Err(e) => Err(translate_error_from(e)),
        }
    }

    async fn libretranslate_detect(&mut self, text: String) -> Result<tb::DetectResult, tb::Error> {
        let args = detect_args(&text);
        match call(
            self,
            CapabilityKind::Db,
            "translate.libretranslate.detect",
            args,
        )
        .await
        {
            Ok(value) => decode_detect(value),
            Err(e) => Err(translate_error_from(e)),
        }
    }

    async fn llm_refine(
        &mut self,
        prompt: String,
        max_tokens: Option<u32>,
        temperature: Option<f32>,
    ) -> Result<String, tb::Error> {
        let args = refine_args(&prompt, max_tokens, temperature);
        match call(self, CapabilityKind::Db, "translate.llm.refine", args).await {
            Ok(value) => decode_refined_text(value),
            Err(e) => Err(translate_error_from(e)),
        }
    }
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used, clippy::expect_used)]

    use super::*;

    fn denied(code: &str, message: &str) -> ExecutorError {
        ExecutorError::HostCallDenied {
            capability: "db",
            op: "translate.libretranslate.translate",
            code: code.to_string(),
            message: message.to_string(),
        }
    }

    #[test]
    fn error_codes_map_to_expected_variants() {
        assert!(matches!(
            translate_error_from(denied("invalid_args", "bad lang")),
            tb::Error::Invalid(m) if m == "bad lang"
        ));
        assert!(matches!(
            translate_error_from(denied("rate_limited", "slow down")),
            tb::Error::RateLimited
        ));
        assert!(matches!(
            translate_error_from(denied("content_filtered", "empty")),
            tb::Error::ContentFiltered
        ));
        for code in ["not_implemented", "feature_disabled", "unavailable"] {
            assert!(matches!(
                translate_error_from(denied(code, "down")),
                tb::Error::Unavailable(m) if m == "down"
            ));
        }
        assert!(matches!(
            translate_error_from(denied("backend", "bad json")),
            tb::Error::Backend(m) if m == "bad json"
        ));
        for code in [
            "not_granted",
            "quota_exceeded",
            "instance_denied",
            "contains_pii",
        ] {
            assert!(matches!(
                translate_error_from(denied(code, "m")),
                tb::Error::Denied(c) if c == code
            ));
        }
        assert!(matches!(
            translate_error_from(ExecutorError::ConnectionUnavailable),
            tb::Error::Backend(_)
        ));
    }

    #[test]
    fn payload_decoders_handle_valid_and_malformed_shapes() {
        assert_eq!(
            decode_translated_text(serde_json::json!({"translated_text": "hola"})).unwrap(),
            "hola"
        );
        let det = decode_detect(serde_json::json!({"language": "es", "confidence": 0.92})).unwrap();
        assert_eq!(det.language, "es");
        assert!((det.confidence - 0.92).abs() < 1e-5);
        assert_eq!(
            decode_refined_text(serde_json::json!({"text": "refined"})).unwrap(),
            "refined"
        );

        for bad in [
            serde_json::json!({}),
            serde_json::json!(null),
            serde_json::json!({"text": 123}),
        ] {
            assert!(matches!(
                decode_translated_text(bad.clone()),
                Err(tb::Error::Backend(_))
            ));
            assert!(matches!(
                decode_detect(bad.clone()),
                Err(tb::Error::Backend(_))
            ));
            assert!(matches!(
                decode_refined_text(bad),
                Err(tb::Error::Backend(_))
            ));
        }
    }

    #[test]
    fn wire_args_carry_only_expected_fields() {
        let tr = translate_args("hi", Some("en"), "es");
        assert_eq!(
            tr,
            serde_json::json!({"text": "hi", "source_lang": "en", "target_lang": "es"})
        );
        let dt = detect_args("hola");
        assert_eq!(dt, serde_json::json!({"text": "hola"}));
        let rf = refine_args("prompt", Some(128), Some(0.2));
        assert_eq!(rf["prompt"], "prompt");
        assert_eq!(rf["max_tokens"], 128);
        assert!(rf["temperature"].as_f64().is_some());
    }
}
