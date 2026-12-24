//! Integration tests for `waddle_sdk::kms` covering all 8 `kms.*` tools,
//! algorithm negotiation, purpose bindings, input validation, and serde.

use std::sync::{Arc, Mutex};

use serde_json::{Value, json};
use waddle_sdk::ToolRegistry;
use waddle_sdk::kms::{
    CertPurpose, EmptyArgs, IssueCertRequest, IssueCertResponse, KeyPurpose, KmsAlgorithm,
    KmsBackend, KmsTier, ProviderCapabilities, RequestedAlgorithm, RevocationReason,
    RevokeKeyRequest, RevokeKeyResponse, RotateKeyRequest, RotateKeyResponse, SignRequest,
    SignResponse, UnwrapDekRequest, UnwrapDekResponse, VerifyRequest, VerifyResponse,
    WrapDekRequest, WrapDekResponse, negotiate_algorithm, register_kms_tools,
};
use waddle_sdk::tool::ToolError;

#[derive(Debug, Default)]
struct RecordedCalls {
    last_sign_alg: Option<KmsAlgorithm>,
    last_cert_ttl: Option<u32>,
    last_cert_alg: Option<KmsAlgorithm>,
    last_rotate_alg: Option<KmsAlgorithm>,
    last_revoke_reason: Option<RevocationReason>,
    last_wrap_aad: Option<Option<String>>,
    last_unwrap_aad: Option<Option<String>>,
}

struct MockKms {
    caps: ProviderCapabilities,
    fail_with: Option<ToolError>,
    verify_valid: bool,
    recorded: Mutex<RecordedCalls>,
}

impl MockKms {
    fn new(caps: ProviderCapabilities) -> Self {
        Self {
            caps,
            fail_with: None,
            verify_valid: true,
            recorded: Mutex::new(RecordedCalls::default()),
        }
    }

    fn failing(caps: ProviderCapabilities, err: ToolError) -> Self {
        Self {
            caps,
            fail_with: Some(err),
            verify_valid: false,
            recorded: Mutex::new(RecordedCalls::default()),
        }
    }

    fn check_err(&self) -> Result<(), ToolError> {
        if let Some(err) = &self.fail_with {
            return Err(err.clone());
        }
        Ok(())
    }
}

impl KmsBackend for MockKms {
    fn capabilities(&self) -> ProviderCapabilities {
        self.caps.clone()
    }

    fn wrap_dek(&self, req: &WrapDekRequest) -> Result<WrapDekResponse, ToolError> {
        self.check_err()?;
        self.recorded.lock().unwrap().last_wrap_aad = Some(req.aad.clone());
        Ok(WrapDekResponse {
            wrapped_dek_b64: format!("wrapped:{}", req.plaintext_dek_b64),
            key_ref: req.key_ref.clone(),
            provider: self.caps.provider.clone(),
            key_version: Some("v1".to_string()),
        })
    }

    fn unwrap_dek(&self, req: &UnwrapDekRequest) -> Result<UnwrapDekResponse, ToolError> {
        self.check_err()?;
        self.recorded.lock().unwrap().last_unwrap_aad = Some(req.aad.clone());
        Ok(UnwrapDekResponse {
            plaintext_dek_b64: format!("plain:{}", req.wrapped_dek_b64),
            key_ref: req.key_ref.clone(),
            provider: self.caps.provider.clone(),
        })
    }

    fn sign(&self, req: &SignRequest, algorithm: KmsAlgorithm) -> Result<SignResponse, ToolError> {
        self.check_err()?;
        self.recorded.lock().unwrap().last_sign_alg = Some(algorithm);
        Ok(SignResponse {
            signature_b64: format!("sig:{}", req.payload_b64),
            algorithm_used: algorithm,
            key_ref: req.key_ref.clone(),
            provider: self.caps.provider.clone(),
        })
    }

    fn verify(&self, req: &VerifyRequest) -> Result<VerifyResponse, ToolError> {
        self.check_err()?;
        Ok(VerifyResponse {
            valid: self.verify_valid,
            algorithm: req.algorithm,
            key_ref: req.key_ref.clone(),
            provider: self.caps.provider.clone(),
        })
    }

    fn issue_cert(
        &self,
        req: &IssueCertRequest,
        algorithm: KmsAlgorithm,
    ) -> Result<IssueCertResponse, ToolError> {
        self.check_err()?;
        let mut rec = self.recorded.lock().unwrap();
        rec.last_cert_ttl = Some(req.ttl_hours);
        rec.last_cert_alg = Some(algorithm);
        Ok(IssueCertResponse {
            cert_pem: format!("CERT({})", req.common_name),
            ca_chain_pem: Some("CA-CHAIN".to_string()),
            serial_number: "01ab".to_string(),
            algorithm_used: algorithm,
            purpose: req.purpose,
            provider: self.caps.provider.clone(),
        })
    }

    fn rotate_key(
        &self,
        req: &RotateKeyRequest,
        algorithm: KmsAlgorithm,
    ) -> Result<RotateKeyResponse, ToolError> {
        self.check_err()?;
        self.recorded.lock().unwrap().last_rotate_alg = Some(algorithm);
        Ok(RotateKeyResponse {
            new_key_ref: format!("{}/v2", req.key_ref),
            key_version: "v2".to_string(),
            algorithm_used: algorithm,
            provider: self.caps.provider.clone(),
        })
    }

    fn revoke_key(&self, req: &RevokeKeyRequest) -> Result<RevokeKeyResponse, ToolError> {
        self.check_err()?;
        self.recorded.lock().unwrap().last_revoke_reason = Some(req.reason);
        Ok(RevokeKeyResponse {
            revoked: true,
            key_ref: req.key_ref.clone(),
            provider: self.caps.provider.clone(),
        })
    }
}

fn pqc_caps() -> ProviderCapabilities {
    ProviderCapabilities {
        provider: "kms-cfssl".to_string(),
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

fn setup(caps: ProviderCapabilities) -> (Arc<MockKms>, ToolRegistry) {
    let backend = Arc::new(MockKms::new(caps));
    let mut reg = ToolRegistry::new();
    register_kms_tools(&mut reg, Arc::clone(&backend));
    (backend, reg)
}

fn call_json(reg: &ToolRegistry, tool: &str, args: &Value) -> Result<Value, ToolError> {
    let raw = serde_json::to_vec(args).unwrap();
    let out = reg.call(tool, &raw)?;
    Ok(serde_json::from_slice(&out).unwrap())
}

#[test]
fn purpose_as_str_and_serde_round_trips() {
    assert_eq!(KeyPurpose::DatabaseEnvelope.as_str(), "database-envelope");
    assert_eq!(KeyPurpose::ObjectStorage.as_str(), "object-storage");
    assert_eq!(KeyPurpose::DocumentSigning.as_str(), "document-signing");
    assert_eq!(KeyPurpose::WalletSigning.as_str(), "wallet-signing");
    assert_eq!(KeyPurpose::DataPlane.as_str(), "data-plane");

    assert_eq!(CertPurpose::DocumentSigning.as_str(), "document-signing");
    assert_eq!(CertPurpose::WalletSigning.as_str(), "wallet-signing");
    assert_eq!(CertPurpose::DataPlane.as_str(), "data-plane");

    for kp in [
        KeyPurpose::DatabaseEnvelope,
        KeyPurpose::ObjectStorage,
        KeyPurpose::DocumentSigning,
        KeyPurpose::WalletSigning,
        KeyPurpose::DataPlane,
    ] {
        let s = serde_json::to_string(&kp).unwrap();
        assert_eq!(s, format!("\"{}\"", kp.as_str()));
        let back: KeyPurpose = serde_json::from_str(&s).unwrap();
        assert_eq!(back, kp);
    }

    for cp in [
        CertPurpose::DocumentSigning,
        CertPurpose::WalletSigning,
        CertPurpose::DataPlane,
    ] {
        let s = serde_json::to_string(&cp).unwrap();
        assert_eq!(s, format!("\"{}\"", cp.as_str()));
        let back: CertPurpose = serde_json::from_str(&s).unwrap();
        assert_eq!(back, cp);
    }

    for alg in [
        KmsAlgorithm::MlDsa44,
        KmsAlgorithm::MlDsa65,
        KmsAlgorithm::MlDsa87,
        KmsAlgorithm::EcdsaP521,
        KmsAlgorithm::Rsa4096,
    ] {
        let s = serde_json::to_string(&alg).unwrap();
        let back: KmsAlgorithm = serde_json::from_str(&s).unwrap();
        assert_eq!(back, alg);
    }

    assert_eq!(RequestedAlgorithm::default(), RequestedAlgorithm::Auto);
    for req_alg in [
        RequestedAlgorithm::Auto,
        RequestedAlgorithm::MlDsa44,
        RequestedAlgorithm::MlDsa65,
        RequestedAlgorithm::MlDsa87,
        RequestedAlgorithm::EcdsaP521,
        RequestedAlgorithm::Rsa4096,
    ] {
        let s = serde_json::to_string(&req_alg).unwrap();
        let back: RequestedAlgorithm = serde_json::from_str(&s).unwrap();
        assert_eq!(back, req_alg);
    }

    for tier in [KmsTier::Professional, KmsTier::Enterprise] {
        let s = serde_json::to_string(&tier).unwrap();
        let back: KmsTier = serde_json::from_str(&s).unwrap();
        assert_eq!(back, tier);
    }

    for reason in [
        RevocationReason::Unspecified,
        RevocationReason::KeyCompromise,
        RevocationReason::AffiliationChanged,
        RevocationReason::Superseded,
        RevocationReason::Cessation,
    ] {
        let s = serde_json::to_string(&reason).unwrap();
        let back: RevocationReason = serde_json::from_str(&s).unwrap();
        assert_eq!(back, reason);
    }

    let caps = pqc_caps();
    let caps_json = serde_json::to_string(&caps).unwrap();
    let caps_back: ProviderCapabilities = serde_json::from_str(&caps_json).unwrap();
    assert_eq!(caps_back, caps);

    let _empty: EmptyArgs = serde_json::from_str("{}").unwrap();
}

#[test]
fn negotiate_algorithm_covers_all_auto_fallbacks_and_explicit_variants() {
    // 1. Auto prefers ML-DSA-65 when supports_ml_dsa is true and MlDsa65 is supported
    let all = pqc_caps();
    assert_eq!(
        negotiate_algorithm(&all, RequestedAlgorithm::Auto).unwrap(),
        KmsAlgorithm::MlDsa65
    );

    // 2. Auto falls back to ECDSA-P521 when supports_ml_dsa is false
    let ecdsa_only = ProviderCapabilities {
        provider: "kms-azure".to_string(),
        tier: KmsTier::Enterprise,
        supports_ml_dsa: false,
        supports_pqc_ca: false,
        supported_algorithms: vec![KmsAlgorithm::EcdsaP521, KmsAlgorithm::Rsa4096],
        default_algorithm: KmsAlgorithm::EcdsaP521,
        supports_dek_wrap: true,
    };
    assert_eq!(
        negotiate_algorithm(&ecdsa_only, RequestedAlgorithm::Auto).unwrap(),
        KmsAlgorithm::EcdsaP521
    );

    // Also falls back to ECDSA-P521 when supports_ml_dsa is true but MlDsa65 is absent
    let ml_dsa_without_65 = ProviderCapabilities {
        provider: "kms-partial".to_string(),
        tier: KmsTier::Professional,
        supports_ml_dsa: true,
        supports_pqc_ca: false,
        supported_algorithms: vec![KmsAlgorithm::MlDsa44, KmsAlgorithm::EcdsaP521],
        default_algorithm: KmsAlgorithm::MlDsa44,
        supports_dek_wrap: false,
    };
    assert_eq!(
        negotiate_algorithm(&ml_dsa_without_65, RequestedAlgorithm::Auto).unwrap(),
        KmsAlgorithm::EcdsaP521
    );

    // 3. Auto falls back to RSA-4096 when neither ML-DSA-65 nor ECDSA-P521 is supported
    let rsa_only = ProviderCapabilities {
        provider: "kms-legacy".to_string(),
        tier: KmsTier::Professional,
        supports_ml_dsa: false,
        supports_pqc_ca: false,
        supported_algorithms: vec![KmsAlgorithm::Rsa4096],
        default_algorithm: KmsAlgorithm::Rsa4096,
        supports_dek_wrap: true,
    };
    assert_eq!(
        negotiate_algorithm(&rsa_only, RequestedAlgorithm::Auto).unwrap(),
        KmsAlgorithm::Rsa4096
    );

    // 4. Auto falls back to caps.default_algorithm when none of MlDsa65/EcdsaP521/Rsa4096 exist
    let custom_default = ProviderCapabilities {
        provider: "kms-ml44".to_string(),
        tier: KmsTier::Enterprise,
        supports_ml_dsa: true,
        supports_pqc_ca: true,
        supported_algorithms: vec![KmsAlgorithm::MlDsa44, KmsAlgorithm::MlDsa87],
        default_algorithm: KmsAlgorithm::MlDsa87,
        supports_dek_wrap: true,
    };
    assert_eq!(
        negotiate_algorithm(&custom_default, RequestedAlgorithm::Auto).unwrap(),
        KmsAlgorithm::MlDsa87
    );

    // Auto fails closed if default_algorithm is not in supported_algorithms
    let empty_caps = ProviderCapabilities {
        provider: "kms-empty".to_string(),
        tier: KmsTier::Professional,
        supports_ml_dsa: false,
        supports_pqc_ca: false,
        supported_algorithms: vec![],
        default_algorithm: KmsAlgorithm::Rsa4096,
        supports_dek_wrap: false,
    };
    assert!(matches!(
        negotiate_algorithm(&empty_caps, RequestedAlgorithm::Auto),
        Err(ToolError::InvalidArgs(msg)) if msg.contains("kms-empty")
    ));

    // Every explicit RequestedAlgorithm variant: supported on `all`, rejected on `empty_caps`
    let explicit_pairs = [
        (RequestedAlgorithm::MlDsa44, KmsAlgorithm::MlDsa44),
        (RequestedAlgorithm::MlDsa65, KmsAlgorithm::MlDsa65),
        (RequestedAlgorithm::MlDsa87, KmsAlgorithm::MlDsa87),
        (RequestedAlgorithm::EcdsaP521, KmsAlgorithm::EcdsaP521),
        (RequestedAlgorithm::Rsa4096, KmsAlgorithm::Rsa4096),
    ];
    for (req, expected) in explicit_pairs {
        assert_eq!(negotiate_algorithm(&all, req).unwrap(), expected);
        assert!(matches!(
            negotiate_algorithm(&empty_caps, req),
            Err(ToolError::InvalidArgs(_))
        ));
    }
}

#[test]
fn capabilities_tool_works_and_rejects_bad_args() {
    let (_backend, reg) = setup(pqc_caps());

    let out = call_json(&reg, "kms.capabilities", &json!({})).unwrap();
    let parsed: ProviderCapabilities = serde_json::from_value(out).unwrap();
    assert_eq!(parsed, pqc_caps());

    // deny_unknown_fields
    assert!(matches!(
        call_json(&reg, "kms.capabilities", &json!({"extra": true})),
        Err(ToolError::InvalidArgs(msg)) if msg.contains("invalid args")
    ));

    // invalid JSON bytes
    assert!(matches!(
        reg.call("kms.capabilities", b"not-json"),
        Err(ToolError::InvalidArgs(_))
    ));
}

#[test]
fn wrap_and_unwrap_dek_tools_validate_and_round_trip() {
    let (backend, reg) = setup(pqc_caps());

    // Valid wrap with AAD
    let wrapped = call_json(
        &reg,
        "kms.wrap_dek",
        &json!({
            "tenant_id": "t-1",
            "key_ref": "key/1",
            "purpose": "database-envelope",
            "plaintext_dek_b64": "AAAA",
            "aad": "ctx-1"
        }),
    )
    .unwrap();
    assert_eq!(wrapped["wrapped_dek_b64"], "wrapped:AAAA");
    assert_eq!(wrapped["provider"], "kms-cfssl");
    assert_eq!(wrapped["key_version"], "v1");
    assert_eq!(
        backend.recorded.lock().unwrap().last_wrap_aad,
        Some(Some("ctx-1".to_string()))
    );

    // Valid wrap without AAD (default None)
    call_json(
        &reg,
        "kms.wrap_dek",
        &json!({
            "tenant_id": "t-1",
            "key_ref": "key/1",
            "purpose": "object-storage",
            "plaintext_dek_b64": "BBBB"
        }),
    )
    .unwrap();
    assert_eq!(backend.recorded.lock().unwrap().last_wrap_aad, Some(None));

    // Valid unwrap with and without AAD
    let unwrapped = call_json(
        &reg,
        "kms.unwrap_dek",
        &json!({
            "tenant_id": "t-1",
            "key_ref": "key/1",
            "purpose": "database-envelope",
            "wrapped_dek_b64": "wrapped:AAAA",
            "aad": "ctx-1"
        }),
    )
    .unwrap();
    assert_eq!(unwrapped["plaintext_dek_b64"], "plain:wrapped:AAAA");
    assert_eq!(
        backend.recorded.lock().unwrap().last_unwrap_aad,
        Some(Some("ctx-1".to_string()))
    );

    // require_non_empty & max_len boundaries for wrap_dek
    for (field, bad_val) in [
        ("tenant_id", ""),
        ("tenant_id", "   "),
        ("tenant_id", &"a".repeat(129)),
        ("key_ref", ""),
        ("key_ref", "\t\n"),
        ("key_ref", &"k".repeat(513)),
        ("plaintext_dek_b64", ""),
        ("plaintext_dek_b64", " "),
        ("plaintext_dek_b64", &"d".repeat(257)),
    ] {
        let mut args = json!({
            "tenant_id": "t-1",
            "key_ref": "key/1",
            "purpose": "database-envelope",
            "plaintext_dek_b64": "AAAA"
        });
        args[field] = json!(bad_val);
        assert!(
            matches!(
                call_json(&reg, "kms.wrap_dek", &args),
                Err(ToolError::InvalidArgs(msg)) if msg.contains(field)
            ),
            "expected InvalidArgs for {field}"
        );
    }

    // Exact max_len succeeds for wrap_dek
    call_json(
        &reg,
        "kms.wrap_dek",
        &json!({
            "tenant_id": "a".repeat(128),
            "key_ref": "k".repeat(512),
            "purpose": "data-plane",
            "plaintext_dek_b64": "d".repeat(256)
        }),
    )
    .unwrap();

    // require_non_empty & max_len for unwrap_dek
    for (field, bad_val) in [
        ("tenant_id", ""),
        ("key_ref", "  "),
        ("wrapped_dek_b64", ""),
        ("wrapped_dek_b64", "   "),
        ("wrapped_dek_b64", &"w".repeat(4097)),
    ] {
        let mut args = json!({
            "tenant_id": "t-1",
            "key_ref": "key/1",
            "purpose": "database-envelope",
            "wrapped_dek_b64": "AAAA"
        });
        args[field] = json!(bad_val);
        assert!(matches!(
            call_json(&reg, "kms.unwrap_dek", &args),
            Err(ToolError::InvalidArgs(_))
        ));
    }

    // deny_unknown_fields on wrap_dek and unwrap_dek
    assert!(matches!(
        call_json(
            &reg,
            "kms.wrap_dek",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/1",
                "purpose": "database-envelope",
                "plaintext_dek_b64": "AAAA",
                "extra": 1
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
    assert!(matches!(
        call_json(
            &reg,
            "kms.unwrap_dek",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/1",
                "purpose": "database-envelope",
                "wrapped_dek_b64": "AAAA",
                "extra": 1
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
}

#[test]
fn sign_and_verify_tools_validate_and_enforce_algorithm_support() {
    let mut caps = pqc_caps();
    caps.supported_algorithms = vec![KmsAlgorithm::EcdsaP521, KmsAlgorithm::Rsa4096];
    caps.supports_ml_dsa = false;
    caps.default_algorithm = KmsAlgorithm::EcdsaP521;

    let (backend, reg) = setup(caps);

    // Sign with default requested_algorithm ("auto") -> negotiates ecdsa-p521
    let signed = call_json(
        &reg,
        "kms.sign",
        &json!({
            "tenant_id": "t-1",
            "key_ref": "key/sign",
            "purpose": "document-signing",
            "payload_b64": "aGVsbG8="
        }),
    )
    .unwrap();
    assert_eq!(signed["algorithm_used"], "ecdsa-p521");
    assert_eq!(signed["signature_b64"], "sig:aGVsbG8=");
    assert_eq!(
        backend.recorded.lock().unwrap().last_sign_alg,
        Some(KmsAlgorithm::EcdsaP521)
    );

    // Sign with explicit rsa-4096
    let signed_rsa = call_json(
        &reg,
        "kms.sign",
        &json!({
            "tenant_id": "t-1",
            "key_ref": "key/sign",
            "purpose": "wallet-signing",
            "payload_b64": "aGVsbG8=",
            "requested_algorithm": "rsa-4096"
        }),
    )
    .unwrap();
    assert_eq!(signed_rsa["algorithm_used"], "rsa-4096");

    // Sign with unsupported ml-dsa-65 fails closed
    assert!(matches!(
        call_json(
            &reg,
            "kms.sign",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/sign",
                "purpose": "document-signing",
                "payload_b64": "aGVsbG8=",
                "requested_algorithm": "ml-dsa-65"
            })
        ),
        Err(ToolError::InvalidArgs(msg)) if msg.contains("not supported")
    ));

    // Sign validation errors (empty/overlong) and deny_unknown_fields
    assert!(matches!(
        call_json(
            &reg,
            "kms.sign",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/sign",
                "purpose": "document-signing",
                "payload_b64": &"p".repeat(65537)
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
    assert!(matches!(
        call_json(
            &reg,
            "kms.sign",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/sign",
                "purpose": "document-signing",
                "payload_b64": "aGVsbG8=",
                "bogus": 1
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));

    // Verify valid
    let verified = call_json(
        &reg,
        "kms.verify",
        &json!({
            "tenant_id": "t-1",
            "key_ref": "key/sign",
            "purpose": "document-signing",
            "payload_b64": "aGVsbG8=",
            "signature_b64": "sig:aGVsbG8=",
            "algorithm": "ecdsa-p521"
        }),
    )
    .unwrap();
    assert_eq!(verified["valid"], true);
    assert_eq!(verified["algorithm"], "ecdsa-p521");

    // Verify unsupported algorithm fails closed
    assert!(matches!(
        call_json(
            &reg,
            "kms.verify",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/sign",
                "purpose": "document-signing",
                "payload_b64": "aGVsbG8=",
                "signature_b64": "sig:aGVsbG8=",
                "algorithm": "ml-dsa-87"
            })
        ),
        Err(ToolError::InvalidArgs(msg)) if msg.contains("not supported by provider")
    ));

    // Verify signature_b64 bounds & deny_unknown_fields
    assert!(matches!(
        call_json(
            &reg,
            "kms.verify",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/sign",
                "purpose": "document-signing",
                "payload_b64": "aGVsbG8=",
                "signature_b64": "   ",
                "algorithm": "ecdsa-p521"
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
    assert!(matches!(
        call_json(
            &reg,
            "kms.verify",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/sign",
                "purpose": "document-signing",
                "payload_b64": "aGVsbG8=",
                "signature_b64": &"s".repeat(32769),
                "algorithm": "ecdsa-p521"
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
    assert!(matches!(
        call_json(
            &reg,
            "kms.verify",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/sign",
                "purpose": "document-signing",
                "payload_b64": "aGVsbG8=",
                "signature_b64": "sig",
                "algorithm": "ecdsa-p521",
                "extra": "nope"
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
}

#[test]
fn issue_cert_rotate_key_and_revoke_key_tools() {
    let (backend, reg) = setup(pqc_caps());

    // issue_cert with default ttl_hours (8760) and default algorithm (ml-dsa-65)
    let cert = call_json(
        &reg,
        "kms.issue_cert",
        &json!({
            "tenant_id": "t-1",
            "identity_id": "svc-process",
            "purpose": "data-plane",
            "common_name": "svc-process.internal"
        }),
    )
    .unwrap();
    assert_eq!(cert["cert_pem"], "CERT(svc-process.internal)");
    assert_eq!(cert["ca_chain_pem"], "CA-CHAIN");
    assert_eq!(cert["algorithm_used"], "ml-dsa-65");
    assert_eq!(cert["purpose"], "data-plane");
    {
        let rec = backend.recorded.lock().unwrap();
        assert_eq!(rec.last_cert_ttl, Some(8760));
        assert_eq!(rec.last_cert_alg, Some(KmsAlgorithm::MlDsa65));
    }

    // issue_cert ttl_hours bounds: 1 and 87600 succeed; 0 and 87601 fail
    for ok_ttl in [1u32, 87600u32] {
        call_json(
            &reg,
            "kms.issue_cert",
            &json!({
                "tenant_id": "t-1",
                "identity_id": "svc-process",
                "purpose": "document-signing",
                "common_name": "doc.internal",
                "requested_algorithm": "ml-dsa-87",
                "ttl_hours": ok_ttl
            }),
        )
        .unwrap();
        assert_eq!(backend.recorded.lock().unwrap().last_cert_ttl, Some(ok_ttl));
    }

    for bad_ttl in [0u32, 87601u32] {
        assert!(matches!(
            call_json(
                &reg,
                "kms.issue_cert",
                &json!({
                    "tenant_id": "t-1",
                    "identity_id": "svc-process",
                    "purpose": "wallet-signing",
                    "common_name": "wallet.internal",
                    "ttl_hours": bad_ttl
                })
            ),
            Err(ToolError::InvalidArgs(msg)) if msg.contains("ttl_hours")
        ));
    }

    // issue_cert string bounds & deny_unknown_fields
    for (field, val) in [
        ("identity_id", ""),
        ("identity_id", &"i".repeat(129)),
        ("common_name", "   "),
        ("common_name", &"c".repeat(254)),
    ] {
        let mut args = json!({
            "tenant_id": "t-1",
            "identity_id": "id-1",
            "purpose": "data-plane",
            "common_name": "a.b"
        });
        args[field] = json!(val);
        assert!(matches!(
            call_json(&reg, "kms.issue_cert", &args),
            Err(ToolError::InvalidArgs(_))
        ));
    }
    assert!(matches!(
        call_json(
            &reg,
            "kms.issue_cert",
            &json!({
                "tenant_id": "t-1",
                "identity_id": "id-1",
                "purpose": "data-plane",
                "common_name": "a.b",
                "extra": 1
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));

    // rotate_key
    let rotated = call_json(
        &reg,
        "kms.rotate_key",
        &json!({
            "tenant_id": "t-1",
            "key_ref": "key/1",
            "purpose": "database-envelope",
            "requested_algorithm": "ml-dsa-44"
        }),
    )
    .unwrap();
    assert_eq!(rotated["new_key_ref"], "key/1/v2");
    assert_eq!(rotated["key_version"], "v2");
    assert_eq!(rotated["algorithm_used"], "ml-dsa-44");
    assert_eq!(
        backend.recorded.lock().unwrap().last_rotate_alg,
        Some(KmsAlgorithm::MlDsa44)
    );

    assert!(matches!(
        call_json(
            &reg,
            "kms.rotate_key",
            &json!({
                "tenant_id": "",
                "key_ref": "key/1",
                "purpose": "database-envelope"
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
    assert!(matches!(
        call_json(
            &reg,
            "kms.rotate_key",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/1",
                "purpose": "database-envelope",
                "extra": true
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));

    // revoke_key across all reasons
    for (reason_str, expected) in [
        ("unspecified", RevocationReason::Unspecified),
        ("key_compromise", RevocationReason::KeyCompromise),
        ("affiliation_changed", RevocationReason::AffiliationChanged),
        ("superseded", RevocationReason::Superseded),
        ("cessation", RevocationReason::Cessation),
    ] {
        let revoked = call_json(
            &reg,
            "kms.revoke_key",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/1",
                "reason": reason_str
            }),
        )
        .unwrap();
        assert_eq!(revoked["revoked"], true);
        assert_eq!(
            backend.recorded.lock().unwrap().last_revoke_reason,
            Some(expected)
        );
    }

    assert!(matches!(
        call_json(
            &reg,
            "kms.revoke_key",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "",
                "reason": "unspecified"
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
    assert!(matches!(
        call_json(
            &reg,
            "kms.revoke_key",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "key/1",
                "reason": "unknown_reason"
            })
        ),
        Err(ToolError::InvalidArgs(_))
    ));
}

#[test]
fn backend_errors_propagate_across_tools() {
    let backend = Arc::new(MockKms::failing(pqc_caps(), ToolError::Forbidden));
    let mut reg = ToolRegistry::new();
    register_kms_tools(&mut reg, backend);

    assert_eq!(
        call_json(
            &reg,
            "kms.wrap_dek",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "k",
                "purpose": "database-envelope",
                "plaintext_dek_b64": "AAAA"
            })
        )
        .unwrap_err(),
        ToolError::Forbidden
    );
    assert_eq!(
        call_json(
            &reg,
            "kms.unwrap_dek",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "k",
                "purpose": "database-envelope",
                "wrapped_dek_b64": "AAAA"
            })
        )
        .unwrap_err(),
        ToolError::Forbidden
    );
    assert_eq!(
        call_json(
            &reg,
            "kms.sign",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "k",
                "purpose": "document-signing",
                "payload_b64": "AAAA"
            })
        )
        .unwrap_err(),
        ToolError::Forbidden
    );
    assert_eq!(
        call_json(
            &reg,
            "kms.verify",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "k",
                "purpose": "document-signing",
                "payload_b64": "AAAA",
                "signature_b64": "BBBB",
                "algorithm": "ml-dsa-65"
            })
        )
        .unwrap_err(),
        ToolError::Forbidden
    );
    assert_eq!(
        call_json(
            &reg,
            "kms.issue_cert",
            &json!({
                "tenant_id": "t-1",
                "identity_id": "id",
                "purpose": "data-plane",
                "common_name": "a.b"
            })
        )
        .unwrap_err(),
        ToolError::Forbidden
    );
    assert_eq!(
        call_json(
            &reg,
            "kms.rotate_key",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "k",
                "purpose": "database-envelope"
            })
        )
        .unwrap_err(),
        ToolError::Forbidden
    );
    assert_eq!(
        call_json(
            &reg,
            "kms.revoke_key",
            &json!({
                "tenant_id": "t-1",
                "key_ref": "k",
                "reason": "key_compromise"
            })
        )
        .unwrap_err(),
        ToolError::Forbidden
    );
}
