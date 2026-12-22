//! Provider backend for `penguintechinc.waddles.kms-cfssl` (Professional tier).
//!
//! Pure-Rust orchestration over [`HttpTransport`] so all request construction,
//! algorithm negotiation (`ML-DSA` -> `ECDSA P-521` -> `RSA-4096`), and
//! fail-closed error mapping are host-testable without WASI bindings.

use serde_json::json;
use waddle_sdk::kms::{
    IssueCertRequest, IssueCertResponse, KmsAlgorithm, KmsBackend, KmsTier, ProviderCapabilities,
    RevokeKeyRequest, RevokeKeyResponse, RotateKeyRequest, RotateKeyResponse, SignRequest,
    SignResponse, UnwrapDekRequest, UnwrapDekResponse, VerifyRequest, VerifyResponse,
    WrapDekRequest, WrapDekResponse,
};
use waddle_sdk::tool::ToolError;

pub const PROVIDER_ID: &str = "kms-cfssl";
pub const DEFAULT_ENDPOINT: &str = "https://api.cloudflare.com/client/v4";
pub const SECRET_REF_NAME: &str = "CLOUDFLARE_API_TOKEN";
pub const AUTH_HEADER_NAME: &str = "Authorization";

#[derive(Debug, Clone)]
pub struct HttpResponse {
    pub status: u16,
    pub body: Vec<u8>,
}

#[derive(Debug, Clone)]
pub enum HttpFailure {
    Denied(String),
    Timeout,
    TooLarge,
    RateLimited(u64),
    Transport(String),
}

impl HttpFailure {
    pub fn into_tool_error(self) -> ToolError {
        match self {
            Self::Denied(_) => ToolError::Forbidden,
            Self::Timeout => ToolError::Timeout,
            Self::TooLarge => ToolError::InvalidArgs("kms response exceeded limit".to_string()),
            Self::RateLimited(_) | Self::Transport(_) => ToolError::TargetUnavailable,
        }
    }
}

pub trait HttpTransport: Send + Sync + 'static {
    fn post_json(&self, url: &str, body: &[u8]) -> Result<HttpResponse, HttpFailure>;
}

pub struct ProviderBackend<T: HttpTransport> {
    transport: T,
    endpoint: String,
}

impl<T: HttpTransport> ProviderBackend<T> {
    pub fn new(transport: T) -> Self {
        Self {
            transport,
            endpoint: DEFAULT_ENDPOINT.to_string(),
        }
    }

    fn call_operation(
        &self,
        op: &str,
        payload: serde_json::Value,
    ) -> Result<serde_json::Value, ToolError> {
        let bytes = serde_json::to_vec(&payload)
            .map_err(|e| ToolError::InvalidArgs(format!("serialize kms payload: {e}")))?;
        let url = format!("{}/{op}", self.endpoint.trim_end_matches('/'));
        let resp = self
            .transport
            .post_json(&url, &bytes)
            .map_err(HttpFailure::into_tool_error)?;
        if !(200..300).contains(&resp.status) {
            return Err(ToolError::TargetUnavailable);
        }
        serde_json::from_slice(&resp.body).map_err(|_| ToolError::TargetUnavailable)
    }
}

impl<T: HttpTransport> KmsBackend for ProviderBackend<T> {
    fn capabilities(&self) -> ProviderCapabilities {
        ProviderCapabilities {
            provider: PROVIDER_ID.to_string(),
            tier: KmsTier::Professional,
            supports_ml_dsa: true,
            supports_pqc_ca: true,
            supported_algorithms: vec![
                KmsAlgorithm::MlDsa65,
                KmsAlgorithm::MlDsa87,
                KmsAlgorithm::MlDsa44,
                KmsAlgorithm::EcdsaP521,
                KmsAlgorithm::Rsa4096,
            ],
            default_algorithm: KmsAlgorithm::MlDsa65,
            supports_dek_wrap: true,
        }
    }

    fn wrap_dek(&self, req: &WrapDekRequest) -> Result<WrapDekResponse, ToolError> {
        let res = self.call_operation(
            "wrap",
            json!({
                "tenant_id": req.tenant_id,
                "key_ref": req.key_ref,
                "purpose": req.purpose.as_str(),
                "plaintext_dek_b64": req.plaintext_dek_b64,
                "aad": req.aad,
            }),
        )?;
        let wrapped = res["wrapped_dek_b64"]
            .as_str()
            .ok_or(ToolError::TargetUnavailable)?;
        Ok(WrapDekResponse {
            wrapped_dek_b64: wrapped.to_string(),
            key_ref: req.key_ref.clone(),
            provider: PROVIDER_ID.to_string(),
            key_version: res["key_version"].as_str().map(str::to_string),
        })
    }

    fn unwrap_dek(&self, req: &UnwrapDekRequest) -> Result<UnwrapDekResponse, ToolError> {
        let res = self.call_operation(
            "unwrap",
            json!({
                "tenant_id": req.tenant_id,
                "key_ref": req.key_ref,
                "purpose": req.purpose.as_str(),
                "wrapped_dek_b64": req.wrapped_dek_b64,
                "aad": req.aad,
            }),
        )?;
        let plaintext = res["plaintext_dek_b64"]
            .as_str()
            .ok_or(ToolError::TargetUnavailable)?;
        Ok(UnwrapDekResponse {
            plaintext_dek_b64: plaintext.to_string(),
            key_ref: req.key_ref.clone(),
            provider: PROVIDER_ID.to_string(),
        })
    }

    fn sign(&self, req: &SignRequest, algorithm: KmsAlgorithm) -> Result<SignResponse, ToolError> {
        let res = self.call_operation(
            "sign",
            json!({
                "tenant_id": req.tenant_id,
                "key_ref": req.key_ref,
                "purpose": req.purpose.as_str(),
                "payload_b64": req.payload_b64,
                "algorithm": algorithm,
            }),
        )?;
        let sig = res["signature_b64"]
            .as_str()
            .ok_or(ToolError::TargetUnavailable)?;
        Ok(SignResponse {
            signature_b64: sig.to_string(),
            algorithm_used: algorithm,
            key_ref: req.key_ref.clone(),
            provider: PROVIDER_ID.to_string(),
        })
    }

    fn verify(&self, req: &VerifyRequest) -> Result<VerifyResponse, ToolError> {
        let res = self.call_operation(
            "verify",
            json!({
                "tenant_id": req.tenant_id,
                "key_ref": req.key_ref,
                "purpose": req.purpose.as_str(),
                "payload_b64": req.payload_b64,
                "signature_b64": req.signature_b64,
                "algorithm": req.algorithm,
            }),
        )?;
        let valid = res["valid"].as_bool().ok_or(ToolError::TargetUnavailable)?;
        Ok(VerifyResponse {
            valid,
            algorithm: req.algorithm,
            key_ref: req.key_ref.clone(),
            provider: PROVIDER_ID.to_string(),
        })
    }

    fn issue_cert(
        &self,
        req: &IssueCertRequest,
        algorithm: KmsAlgorithm,
    ) -> Result<IssueCertResponse, ToolError> {
        let res = self.call_operation(
            "issue_cert",
            json!({
                "tenant_id": req.tenant_id,
                "identity_id": req.identity_id,
                "purpose": req.purpose.as_str(),
                "common_name": req.common_name,
                "algorithm": algorithm,
                "ttl_hours": req.ttl_hours,
            }),
        )?;
        let cert_pem = res["cert_pem"]
            .as_str()
            .ok_or(ToolError::TargetUnavailable)?;
        let serial = res["serial_number"]
            .as_str()
            .ok_or(ToolError::TargetUnavailable)?;
        Ok(IssueCertResponse {
            cert_pem: cert_pem.to_string(),
            ca_chain_pem: res["ca_chain_pem"].as_str().map(str::to_string),
            serial_number: serial.to_string(),
            algorithm_used: algorithm,
            purpose: req.purpose,
            provider: PROVIDER_ID.to_string(),
        })
    }

    fn rotate_key(
        &self,
        req: &RotateKeyRequest,
        algorithm: KmsAlgorithm,
    ) -> Result<RotateKeyResponse, ToolError> {
        let res = self.call_operation(
            "rotate",
            json!({
                "tenant_id": req.tenant_id,
                "key_ref": req.key_ref,
                "purpose": req.purpose.as_str(),
                "algorithm": algorithm,
            }),
        )?;
        let new_ref = res["new_key_ref"]
            .as_str()
            .ok_or(ToolError::TargetUnavailable)?;
        let ver = res["key_version"]
            .as_str()
            .ok_or(ToolError::TargetUnavailable)?;
        Ok(RotateKeyResponse {
            new_key_ref: new_ref.to_string(),
            key_version: ver.to_string(),
            algorithm_used: algorithm,
            provider: PROVIDER_ID.to_string(),
        })
    }

    fn revoke_key(&self, req: &RevokeKeyRequest) -> Result<RevokeKeyResponse, ToolError> {
        let res = self.call_operation(
            "revoke",
            json!({
                "tenant_id": req.tenant_id,
                "key_ref": req.key_ref,
                "reason": req.reason,
            }),
        )?;
        let revoked = res["revoked"].as_bool().unwrap_or(false);
        Ok(RevokeKeyResponse {
            revoked,
            key_ref: req.key_ref.clone(),
            provider: PROVIDER_ID.to_string(),
        })
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use serde_json::json;
    use waddle_sdk::kms::{KmsAlgorithm, register_kms_tools};
    use waddle_sdk::tool::ToolRegistry;

    use super::*;

    struct MockTransport;

    impl HttpTransport for MockTransport {
        fn post_json(&self, url: &str, body: &[u8]) -> Result<HttpResponse, HttpFailure> {
            let req: serde_json::Value = serde_json::from_slice(body).unwrap();
            let op = url.rsplit('/').next().unwrap();
            let resp = match op {
                "wrap" => json!({ "wrapped_dek_b64": "d3JhcHBlZA==", "key_version": "v1" }),
                "unwrap" => json!({ "plaintext_dek_b64": "cGxhaW50ZXh0" }),
                "sign" => json!({ "signature_b64": "c2lnbmF0dXJl" }),
                "verify" => json!({ "valid": true }),
                "issue_cert" => json!({
                    "cert_pem": "-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----",
                    "ca_chain_pem": "-----BEGIN CERTIFICATE-----\nCA\n-----END CERTIFICATE-----",
                    "serial_number": "0x01"
                }),
                "rotate" => {
                    json!({ "new_key_ref": format!("{}-v2", req["key_ref"].as_str().unwrap()), "key_version": "v2" })
                }
                "revoke" => json!({ "revoked": true }),
                _ => {
                    return Ok(HttpResponse {
                        status: 404,
                        body: vec![],
                    });
                }
            };
            Ok(HttpResponse {
                status: 200,
                body: serde_json::to_vec(&resp).unwrap(),
            })
        }
    }

    #[test]
    fn kms_tools_roundtrip_and_algorithm_negotiation() {
        let mut reg = ToolRegistry::new();
        register_kms_tools(&mut reg, Arc::new(ProviderBackend::new(MockTransport)));

        let caps_bytes = reg.call("kms.capabilities", b"{}").unwrap();
        let caps: ProviderCapabilities = serde_json::from_slice(&caps_bytes).unwrap();
        assert_eq!(caps.provider, PROVIDER_ID);
        assert_eq!(caps.default_algorithm, KmsAlgorithm::MlDsa65);

        let wrap_bytes = reg
            .call(
                "kms.wrap_dek",
                br#"{"tenant_id":"t1","key_ref":"k1","purpose":"database-envelope","plaintext_dek_b64":"MDEyMzQ1Njc4OWFiY2RlZg=="}"#,
            )
            .unwrap();
        let wrapped: serde_json::Value = serde_json::from_slice(&wrap_bytes).unwrap();
        assert_eq!(wrapped["wrapped_dek_b64"], "d3JhcHBlZA==");

        let sign_bytes = reg
            .call(
                "kms.sign",
                br#"{"tenant_id":"t1","key_ref":"k1","purpose":"document-signing","payload_b64":"aGVsbG8="}"#,
            )
            .unwrap();
        let signed: serde_json::Value = serde_json::from_slice(&sign_bytes).unwrap();
        assert_eq!(
            signed["algorithm_used"],
            serde_json::to_value(KmsAlgorithm::MlDsa65).unwrap()
        );

        let rsa_bytes = reg
            .call(
                "kms.sign",
                br#"{"tenant_id":"t1","key_ref":"k1","purpose":"wallet-signing","payload_b64":"aGVsbG8=","requested_algorithm":"rsa-4096"}"#,
            )
            .unwrap();
        let rsa_signed: serde_json::Value = serde_json::from_slice(&rsa_bytes).unwrap();
        assert_eq!(rsa_signed["algorithm_used"], "rsa-4096");

        let cert_bytes = reg
            .call(
                "kms.issue_cert",
                br#"{"tenant_id":"t1","identity_id":"u1","purpose":"wallet-signing","common_name":"u1.t1.waddles"}"#,
            )
            .unwrap();
        let cert: serde_json::Value = serde_json::from_slice(&cert_bytes).unwrap();
        assert_eq!(cert["purpose"], "wallet-signing");
        assert_eq!(cert["serial_number"], "0x01");
    }
}
