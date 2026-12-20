//! Shared contract types and algorithm negotiation for External KMS Service Bundles (#1565).
//!
//! All 4 external KMS bundles (`kms-cfssl`, `kms-aws`, `kms-azure`, `kms-gcp`)
//! implement [`KmsBackend`] and route `tool-provider.call` through
//! [`register_kms_tools`], guaranteeing identical schemas, purpose-separation,
//! and algorithm fallback (`ML-DSA` -> `ECDSA P-521` -> `RSA-4096`).

use std::sync::Arc;

use serde::{Deserialize, Serialize};

use crate::tool::{ToolError, ToolRegistry};

/// Cryptographic algorithms supported across the External KMS Service Bundles.
///
/// Preference order:
/// 1. `ML-DSA` (`ml-dsa-65` / `ml-dsa-87` / `ml-dsa-44`) on supporting providers (CFSSL, AWS, GCP)
/// 2. `ECDSA P-521` classical fallback (e.g., Azure Key Vault)
/// 3. `RSA-4096` backward-compatibility layer
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum KmsAlgorithm {
    #[serde(rename = "ml-dsa-44")]
    MlDsa44,
    #[serde(rename = "ml-dsa-65")]
    MlDsa65,
    #[serde(rename = "ml-dsa-87")]
    MlDsa87,
    #[serde(rename = "ecdsa-p521")]
    EcdsaP521,
    #[serde(rename = "rsa-4096")]
    Rsa4096,
}

/// Requested algorithm input (supports `"auto"` negotiation).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
pub enum RequestedAlgorithm {
    #[default]
    #[serde(rename = "auto")]
    Auto,
    #[serde(rename = "ml-dsa-44")]
    MlDsa44,
    #[serde(rename = "ml-dsa-65")]
    MlDsa65,
    #[serde(rename = "ml-dsa-87")]
    MlDsa87,
    #[serde(rename = "ecdsa-p521")]
    EcdsaP521,
    #[serde(rename = "rsa-4096")]
    Rsa4096,
}

/// License tier associated with the KMS bundle.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum KmsTier {
    Professional,
    Enterprise,
}

/// Purpose binding for keys and certificates (prevents cross-domain key reuse).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum KeyPurpose {
    #[serde(rename = "database-envelope")]
    DatabaseEnvelope,
    #[serde(rename = "object-storage")]
    ObjectStorage,
    #[serde(rename = "document-signing")]
    DocumentSigning,
    #[serde(rename = "wallet-signing")]
    WalletSigning,
    #[serde(rename = "data-plane")]
    DataPlane,
}

impl KeyPurpose {
    /// Canonical context string bound into KMS AAD / EncryptionContext.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::DatabaseEnvelope => "database-envelope",
            Self::ObjectStorage => "object-storage",
            Self::DocumentSigning => "document-signing",
            Self::WalletSigning => "wallet-signing",
            Self::DataPlane => "data-plane",
        }
    }
}

/// Purpose binding restricted to X.509 certificate issuance.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum CertPurpose {
    #[serde(rename = "document-signing")]
    DocumentSigning,
    #[serde(rename = "wallet-signing")]
    WalletSigning,
    #[serde(rename = "data-plane")]
    DataPlane,
}

impl CertPurpose {
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::DocumentSigning => "document-signing",
            Self::WalletSigning => "wallet-signing",
            Self::DataPlane => "data-plane",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RevocationReason {
    Unspecified,
    KeyCompromise,
    AffiliationChanged,
    Superseded,
    Cessation,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ProviderCapabilities {
    pub provider: String,
    pub tier: KmsTier,
    pub supports_ml_dsa: bool,
    pub supports_pqc_ca: bool,
    pub supported_algorithms: Vec<KmsAlgorithm>,
    pub default_algorithm: KmsAlgorithm,
    pub supports_dek_wrap: bool,
}

/// Negotiate the effective algorithm for a provider:
/// - `Auto`: selects `caps.default_algorithm` (`ml-dsa-65` on CFSSL/AWS/GCP, `ecdsa-p521` on Azure).
/// - Explicit request: returns it if supported by `caps`, otherwise fails closed with `InvalidArgs`.
pub fn negotiate_algorithm(
    caps: &ProviderCapabilities,
    requested: RequestedAlgorithm,
) -> Result<KmsAlgorithm, ToolError> {
    let resolved = match requested {
        RequestedAlgorithm::Auto => {
            if caps.supports_ml_dsa && caps.supported_algorithms.contains(&KmsAlgorithm::MlDsa65) {
                KmsAlgorithm::MlDsa65
            } else if caps.supported_algorithms.contains(&KmsAlgorithm::EcdsaP521) {
                KmsAlgorithm::EcdsaP521
            } else if caps.supported_algorithms.contains(&KmsAlgorithm::Rsa4096) {
                KmsAlgorithm::Rsa4096
            } else {
                caps.default_algorithm
            }
        }
        RequestedAlgorithm::MlDsa44 => KmsAlgorithm::MlDsa44,
        RequestedAlgorithm::MlDsa65 => KmsAlgorithm::MlDsa65,
        RequestedAlgorithm::MlDsa87 => KmsAlgorithm::MlDsa87,
        RequestedAlgorithm::EcdsaP521 => KmsAlgorithm::EcdsaP521,
        RequestedAlgorithm::Rsa4096 => KmsAlgorithm::Rsa4096,
    };

    if caps.supported_algorithms.contains(&resolved) {
        Ok(resolved)
    } else {
        Err(ToolError::InvalidArgs(format!(
            "algorithm {:?} is not supported by provider {}",
            resolved, caps.provider
        )))
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EmptyArgs {}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WrapDekRequest {
    pub tenant_id: String,
    pub key_ref: String,
    pub purpose: KeyPurpose,
    pub plaintext_dek_b64: String,
    #[serde(default)]
    pub aad: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct WrapDekResponse {
    pub wrapped_dek_b64: String,
    pub key_ref: String,
    pub provider: String,
    pub key_version: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UnwrapDekRequest {
    pub tenant_id: String,
    pub key_ref: String,
    pub purpose: KeyPurpose,
    pub wrapped_dek_b64: String,
    #[serde(default)]
    pub aad: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct UnwrapDekResponse {
    pub plaintext_dek_b64: String,
    pub key_ref: String,
    pub provider: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SignRequest {
    pub tenant_id: String,
    pub key_ref: String,
    pub purpose: KeyPurpose,
    pub payload_b64: String,
    #[serde(default)]
    pub requested_algorithm: RequestedAlgorithm,
}

#[derive(Debug, Clone, Serialize)]
pub struct SignResponse {
    pub signature_b64: String,
    pub algorithm_used: KmsAlgorithm,
    pub key_ref: String,
    pub provider: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VerifyRequest {
    pub tenant_id: String,
    pub key_ref: String,
    pub purpose: KeyPurpose,
    pub payload_b64: String,
    pub signature_b64: String,
    pub algorithm: KmsAlgorithm,
}

#[derive(Debug, Clone, Serialize)]
pub struct VerifyResponse {
    pub valid: bool,
    pub algorithm: KmsAlgorithm,
    pub key_ref: String,
    pub provider: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct IssueCertRequest {
    pub tenant_id: String,
    pub identity_id: String,
    pub purpose: CertPurpose,
    pub common_name: String,
    #[serde(default)]
    pub requested_algorithm: RequestedAlgorithm,
    #[serde(default = "default_cert_ttl_hours")]
    pub ttl_hours: u32,
}

const fn default_cert_ttl_hours() -> u32 {
    8760
}

#[derive(Debug, Clone, Serialize)]
pub struct IssueCertResponse {
    pub cert_pem: String,
    pub ca_chain_pem: Option<String>,
    pub serial_number: String,
    pub algorithm_used: KmsAlgorithm,
    pub purpose: CertPurpose,
    pub provider: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RotateKeyRequest {
    pub tenant_id: String,
    pub key_ref: String,
    pub purpose: KeyPurpose,
    #[serde(default)]
    pub requested_algorithm: RequestedAlgorithm,
}

#[derive(Debug, Clone, Serialize)]
pub struct RotateKeyResponse {
    pub new_key_ref: String,
    pub key_version: String,
    pub algorithm_used: KmsAlgorithm,
    pub provider: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RevokeKeyRequest {
    pub tenant_id: String,
    pub key_ref: String,
    pub reason: RevocationReason,
}

#[derive(Debug, Clone, Serialize)]
pub struct RevokeKeyResponse {
    pub revoked: bool,
    pub key_ref: String,
    pub provider: String,
}

fn require_non_empty(field: &str, value: &str, max_len: usize) -> Result<(), ToolError> {
    if value.trim().is_empty() || value.len() > max_len {
        return Err(ToolError::InvalidArgs(format!(
            "{field} must be 1..={max_len} non-whitespace characters"
        )));
    }
    Ok(())
}

/// Provider backend trait implemented by each External KMS Service Bundle.
pub trait KmsBackend: Send + Sync + 'static {
    fn capabilities(&self) -> ProviderCapabilities;
    fn wrap_dek(&self, req: &WrapDekRequest) -> Result<WrapDekResponse, ToolError>;
    fn unwrap_dek(&self, req: &UnwrapDekRequest) -> Result<UnwrapDekResponse, ToolError>;
    fn sign(
        &self,
        req: &SignRequest,
        algorithm: KmsAlgorithm,
    ) -> Result<SignResponse, ToolError>;
    fn verify(&self, req: &VerifyRequest) -> Result<VerifyResponse, ToolError>;
    fn issue_cert(
        &self,
        req: &IssueCertRequest,
        algorithm: KmsAlgorithm,
    ) -> Result<IssueCertResponse, ToolError>;
    fn rotate_key(
        &self,
        req: &RotateKeyRequest,
        algorithm: KmsAlgorithm,
    ) -> Result<RotateKeyResponse, ToolError>;
    fn revoke_key(&self, req: &RevokeKeyRequest) -> Result<RevokeKeyResponse, ToolError>;
}

fn register_json<Req, Resp, F>(registry: &mut ToolRegistry, name: &str, f: F)
where
    Req: serde::de::DeserializeOwned,
    Resp: Serialize,
    F: Fn(Req) -> Result<Resp, ToolError> + Send + Sync + 'static,
{
    registry.register(name, move |_ctx, raw| {
        let req: Req = serde_json::from_value(raw)
            .map_err(|e| ToolError::InvalidArgs(format!("invalid args: {e}")))?;
        let resp = f(req)?;
        serde_json::to_value(resp)
            .map_err(|e| ToolError::InvalidArgs(format!("serialize response: {e}")))
    });
}

/// Register the 8 canonical `kms.*` tools on a [`ToolRegistry`] backed by `backend`.
pub fn register_kms_tools<B: KmsBackend>(registry: &mut ToolRegistry, backend: Arc<B>) {
    let b = Arc::clone(&backend);
    register_json(registry, "kms.capabilities", move |_args: EmptyArgs| {
        Ok(b.capabilities())
    });

    let b = Arc::clone(&backend);
    register_json(registry, "kms.wrap_dek", move |req: WrapDekRequest| {
        require_non_empty("tenant_id", &req.tenant_id, 128)?;
        require_non_empty("key_ref", &req.key_ref, 512)?;
        require_non_empty("plaintext_dek_b64", &req.plaintext_dek_b64, 256)?;
        b.wrap_dek(&req)
    });

    let b = Arc::clone(&backend);
    register_json(registry, "kms.unwrap_dek", move |req: UnwrapDekRequest| {
        require_non_empty("tenant_id", &req.tenant_id, 128)?;
        require_non_empty("key_ref", &req.key_ref, 512)?;
        require_non_empty("wrapped_dek_b64", &req.wrapped_dek_b64, 4096)?;
        b.unwrap_dek(&req)
    });

    let b = Arc::clone(&backend);
    register_json(registry, "kms.sign", move |req: SignRequest| {
        require_non_empty("tenant_id", &req.tenant_id, 128)?;
        require_non_empty("key_ref", &req.key_ref, 512)?;
        require_non_empty("payload_b64", &req.payload_b64, 65536)?;
        let caps = b.capabilities();
        let alg = negotiate_algorithm(&caps, req.requested_algorithm)?;
        b.sign(&req, alg)
    });

    let b = Arc::clone(&backend);
    register_json(registry, "kms.verify", move |req: VerifyRequest| {
        require_non_empty("tenant_id", &req.tenant_id, 128)?;
        require_non_empty("key_ref", &req.key_ref, 512)?;
        require_non_empty("payload_b64", &req.payload_b64, 65536)?;
        require_non_empty("signature_b64", &req.signature_b64, 32768)?;
        let caps = b.capabilities();
        if !caps.supported_algorithms.contains(&req.algorithm) {
            return Err(ToolError::InvalidArgs(format!(
                "algorithm {:?} is not supported by provider {}",
                req.algorithm, caps.provider
            )));
        }
        b.verify(&req)
    });

    let b = Arc::clone(&backend);
    register_json(registry, "kms.issue_cert", move |req: IssueCertRequest| {
        require_non_empty("tenant_id", &req.tenant_id, 128)?;
        require_non_empty("identity_id", &req.identity_id, 128)?;
        require_non_empty("common_name", &req.common_name, 253)?;
        if !(1..=87600).contains(&req.ttl_hours) {
            return Err(ToolError::InvalidArgs(
                "ttl_hours must be between 1 and 87600".to_string(),
            ));
        }
        let caps = b.capabilities();
        let alg = negotiate_algorithm(&caps, req.requested_algorithm)?;
        b.issue_cert(&req, alg)
    });

    let b = Arc::clone(&backend);
    register_json(registry, "kms.rotate_key", move |req: RotateKeyRequest| {
        require_non_empty("tenant_id", &req.tenant_id, 128)?;
        require_non_empty("key_ref", &req.key_ref, 512)?;
        let caps = b.capabilities();
        let alg = negotiate_algorithm(&caps, req.requested_algorithm)?;
        b.rotate_key(&req, alg)
    });

    let b = Arc::clone(&backend);
    register_json(registry, "kms.revoke_key", move |req: RevokeKeyRequest| {
        require_non_empty("tenant_id", &req.tenant_id, 128)?;
        require_non_empty("key_ref", &req.key_ref, 512)?;
        b.revoke_key(&req)
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pqc_caps() -> ProviderCapabilities {
        ProviderCapabilities {
            provider: "test-pqc".to_string(),
            tier: KmsTier::Enterprise,
            supports_ml_dsa: true,
            supports_pqc_ca: true,
            supported_algorithms: vec![
                KmsAlgorithm::MlDsa44,
                KmsAlgorithm::MlDsa65,
                KmsAlgorithm::MlDsa87,
                KmsAlgorithm::EcdsaP521,
                KmsAlgorithm::Rsa4096,
            ],
            default_algorithm: KmsAlgorithm::MlDsa65,
            supports_dek_wrap: true,
        }
    }

    fn azure_caps() -> ProviderCapabilities {
        ProviderCapabilities {
            provider: "kms-azure".to_string(),
            tier: KmsTier::Enterprise,
            supports_ml_dsa: false,
            supports_pqc_ca: false,
            supported_algorithms: vec![KmsAlgorithm::EcdsaP521, KmsAlgorithm::Rsa4096],
            default_algorithm: KmsAlgorithm::EcdsaP521,
            supports_dek_wrap: true,
        }
    }

    #[test]
    fn auto_prefers_ml_dsa_then_ecdsa_p521_then_rsa_4096() {
        assert_eq!(
            negotiate_algorithm(&pqc_caps(), RequestedAlgorithm::Auto).unwrap(),
            KmsAlgorithm::MlDsa65
        );
        assert_eq!(
            negotiate_algorithm(&azure_caps(), RequestedAlgorithm::Auto).unwrap(),
            KmsAlgorithm::EcdsaP521
        );
        assert_eq!(
            negotiate_algorithm(&azure_caps(), RequestedAlgorithm::Rsa4096).unwrap(),
            KmsAlgorithm::Rsa4096
        );
        assert!(negotiate_algorithm(&azure_caps(), RequestedAlgorithm::MlDsa65).is_err());
    }
}
