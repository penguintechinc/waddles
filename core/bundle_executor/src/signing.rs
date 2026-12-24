//! Platform Ed25519 artifact-signature verification (spec
//! `docs/superpowers/specs/2026-09-28-bundle-permissions-and-capability-gate.md`
//! SS5.6, Gemini review condition 9): hub-api signs the approved
//! component's digest at global-tier approval; this executor verifies that
//! signature against a configured platform public key **before**
//! instantiating any component it loads, for every load -- a missing or
//! invalid signature fails closed (the component is never instantiated,
//! never degraded to a warning).
//!
//! **Where the signature travels.** The wire protocol's `LoadBody`
//! (`penguin-bundle-host::wire`, an external, cross-repo crate) has no
//! signature-shaped field, and this crate does not own that schema. The
//! seam this module uses instead is the one already anticipated on both
//! sides of this contract: `hub_api/services/storage_service.py`'s own
//! docstring calls the `.json` sidecar object next to the compiled
//! component "a future milestone's scan-result/signature metadata slot",
//! and this crate's `crate::bucket` module doc already notes "the spec
//! SS7.6 step 4 Ed25519 signature check over the sidecar is a separate,
//! not-yet-wired verification step" -- this module is that wiring.
//! `crate::bucket::BucketComponentSource::fetch` now fetches the sidecar
//! bytes alongside the component bytes; `crate::invoke::Executor::on_load`
//! parses them as a [`SignedSidecar`] and calls [`verify_artifact_signature`].
//!
//! **Signed payload contract (must match
//! `hub_api/services/bundle_signing_service.py::build_signing_payload`
//! byte-for-byte, or every signature fails to verify):** a length-prefixed,
//! domain-separated encoding, not canonical JSON or NUL-delimited
//! concatenation (an earlier revision used the latter -- NUL-delimited
//! fields cannot distinguish `("a\0b", "c")` from `("a", "b\0c")`, a
//! canonicalization ambiguity a length-prefixed encoding does not have):
//!
//! ```text
//! DOMAIN_SEPARATOR                      b"waddles-bundle-sig-v1" (22 bytes, literal)
//! u32be(len(app_id))  || app_id          UTF-8 bytes
//! u32be(len(version)) || version         UTF-8 bytes
//! u32be(len(digest))  || digest          UTF-8 bytes
//! u64be(approval_id)                     big-endian, unsigned
//! ```
//!
//! Signed directly with Ed25519 (no extra hashing layer -- Ed25519 already
//! hashes the message internally). The domain separator's own `-v1` suffix
//! means a future format change is a new, distinguishable domain rather
//! than a silent reinterpretation of old bytes. Including
//! `app_id`/`version`/`digest`/`approval_id` together (task instruction)
//! is what prevents swapping: an attacker who swaps the bucket object at
//! `component_key` for a different, also-signed component cannot reuse
//! that other component's signature here, because the digest embedded in
//! its own signed payload will not match this component's actual bytes
//! (checked independently by `crate::invoke::verify_digest`) or its own
//! `app_id`/`version`/`approval_id`. `app_id`/`version` are further
//! restricted to `[A-Za-z0-9._-]` (see [`validate_id_charset`]) -- neither
//! is attacker-controlled length-prefix-escapable, but a narrow charset
//! also rules out control characters/whitespace ever reaching a log line
//! or bucket key derived from these fields elsewhere in this crate.

use std::collections::HashMap;
use std::sync::Arc;

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine as _;
use ed25519_dalek::{Signature, VerifyingKey};
use serde::Deserialize;

use crate::config::CliConfig;
use crate::error::ExecutorError;

/// The sidecar JSON document hub-api's `bundle_signing_service.
/// upload_signed_sidecar()` writes to `sidecar_key` at approval time.
/// Deliberately does NOT `#[serde(deny_unknown_fields)]`: the sidecar is
/// also a general scan-result/manifest metadata slot
/// (`storage_service.py`'s own doc), so an unrelated future field must
/// never break parsing here.
#[derive(Debug, Deserialize)]
pub struct SignedSidecar {
    pub app_id: String,
    pub version: String,
    /// `sha256:<64 hex>` -- same shape as `LoadBody.digest`.
    pub digest: String,
    pub approval_id: i64,
    pub key_id: String,
    pub algorithm: String,
    /// Base64-encoded 64-byte Ed25519 signature over
    /// [`signing_payload`]`(app_id, version, digest, approval_id)`.
    pub signature: String,
}

/// Domain separator prefixing every signed payload -- see this module's doc.
/// MUST match `bundle_signing_service._DOMAIN_SEPARATOR` byte-for-byte.
pub const DOMAIN_SEPARATOR: &[u8] = b"waddles-bundle-sig-v1";

/// `app_id`/`version` charset (task instruction): ASCII alphanumeric plus
/// `. _ -`, matching the charset every other id-shaped field in this repo
/// (key ids, tenant slugs) already restricts itself to. Digest is
/// deliberately NOT charset-checked here -- its `sha256:<hex>` shape is
/// already validated elsewhere (`crate::invoke::verify_digest`'s
/// `MalformedDigest` path), and this function has no opinion on it beyond
/// including its raw bytes in the signed payload.
fn validate_id_charset(field_name: &'static str, value: &str) -> Result<(), ExecutorError> {
    let ok = !value.is_empty()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'));
    if ok {
        Ok(())
    } else {
        Err(ExecutorError::SignatureInvalid(format!(
            "{field_name} {value:?} contains characters outside [A-Za-z0-9._-]"
        )))
    }
}

pub(crate) fn write_length_prefixed(buf: &mut Vec<u8>, field: &[u8]) {
    buf.extend_from_slice(&(field.len() as u32).to_be_bytes());
    buf.extend_from_slice(field);
}

/// The exact byte payload that was signed -- see this module's doc for the
/// length-prefixed, domain-separated encoding this builds.
pub fn signing_payload(
    app_id: &str,
    version: &str,
    digest: &str,
    approval_id: i64,
) -> Result<Vec<u8>, ExecutorError> {
    validate_id_charset("app_id", app_id)?;
    validate_id_charset("version", version)?;

    let mut buf = Vec::with_capacity(
        DOMAIN_SEPARATOR.len() + 12 + app_id.len() + version.len() + digest.len() + 8,
    );
    buf.extend_from_slice(DOMAIN_SEPARATOR);
    write_length_prefixed(&mut buf, app_id.as_bytes());
    write_length_prefixed(&mut buf, version.as_bytes());
    write_length_prefixed(&mut buf, digest.as_bytes());
    buf.extend_from_slice(&(approval_id as u64).to_be_bytes());
    Ok(buf)
}

/// Platform Ed25519 public keys, keyed by key id -- supports rotation
/// (spec SS5.6: "support rotation via a key id"): a signature made with a
/// retired key still verifies as long as its `key_id` entry remains in
/// this map; a newly-issued key id is added without removing the old one
/// until every artifact signed under it has been re-signed.
#[derive(Debug, Clone, Default)]
pub struct PlatformPublicKeys {
    keys: HashMap<String, VerifyingKey>,
    /// `BUNDLE_SIGNING_KEY_SOURCE=db`: keys come from the platform key cache
    /// (`platform_vault.public_keys`, design T5) instead of `keys`. Mutually
    /// exclusive with the static set: when this is `Some`, `keys` is empty and
    /// is never consulted (no silent fallback to the ConfigMap).
    cache: Option<CachedKeys>,
}

/// The database-backed key source: the shared cache plus the registry type code of the
/// artifact-signing key.
#[derive(Clone)]
struct CachedKeys {
    cache: Arc<platform_keys::KeyCache>,
    key_type: i16,
}

impl std::fmt::Debug for CachedKeys {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CachedKeys")
            .field("key_type", &self.key_type)
            .finish_non_exhaustive()
    }
}

impl PlatformPublicKeys {
    /// Database-backed key set (`BUNDLE_SIGNING_KEY_SOURCE=db`): every lookup goes through
    /// `cache` for `key_type`, so unknown kids fail closed, verify-only keys honour their
    /// `verify_until`, and the ConfigMap is never consulted.
    #[must_use]
    pub fn from_cache(cache: Arc<platform_keys::KeyCache>, key_type: i16) -> Self {
        Self {
            keys: HashMap::new(),
            cache: Some(CachedKeys { cache, key_type }),
        }
    }

    /// Resolves the verifying key for `key_id` from whichever single source is configured.
    async fn resolve(&self, key_id: &str) -> Result<VerifyingKey, ExecutorError> {
        let Some(db) = &self.cache else {
            return self.get(key_id).copied().ok_or_else(|| unknown_kid(key_id));
        };
        let record = db.cache.get(db.key_type, key_id).await.map_err(|e| {
            ExecutorError::SignatureInvalid(format!(
                "artifact-signing key id {key_id:?} refused: {e}"
            ))
        })?;
        let array: [u8; 32] = record.public_material.as_slice().try_into().map_err(|_| {
            ExecutorError::SignatureInvalid(format!(
                "artifact-signing key id {key_id:?} is not a 32-byte Ed25519 key"
            ))
        })?;
        VerifyingKey::from_bytes(&array).map_err(|e| {
            ExecutorError::SignatureInvalid(format!(
                "artifact-signing key id {key_id:?} is not a valid Ed25519 key: {e}"
            ))
        })
    }

    /// Parses `BUNDLE_SIGNING_PUBLIC_KEYS`'s JSON shape: an object mapping
    /// `key_id -> base64(32-byte Ed25519 public key)`. Every entry must
    /// decode to a well-formed key -- a malformed entry is a configuration
    /// error (fails closed at startup, `crate::lib::run`'s validation
    /// path), never a silently-skipped one.
    pub fn from_json(raw: &str) -> Result<Self, ExecutorError> {
        Self::from_json_named(raw, "BUNDLE_SIGNING_PUBLIC_KEYS")
    }

    /// [`Self::from_json`] with the env-var name used in error messages, so a
    /// malformed `PRECOMPILE_SIGNING_PUBLIC_KEYS` is not reported as the bundle
    /// key variable. Error text never contains key material.
    pub fn from_json_named(raw: &str, var: &str) -> Result<Self, ExecutorError> {
        let entries: HashMap<String, String> = serde_json::from_str(raw)
            .map_err(|e| ExecutorError::Config(format!("{var} is not valid JSON: {e}")))?;
        let mut keys = HashMap::with_capacity(entries.len());
        for (key_id, encoded) in entries {
            let bytes = BASE64.decode(encoded.as_bytes()).map_err(|e| {
                ExecutorError::Config(format!("{var}[{key_id:?}] is not valid base64: {e}"))
            })?;
            let array: [u8; 32] = bytes.as_slice().try_into().map_err(|_| {
                ExecutorError::Config(format!(
                    "{var}[{key_id:?}] must decode to exactly 32 bytes, got {}",
                    bytes.len()
                ))
            })?;
            let verifying_key = VerifyingKey::from_bytes(&array).map_err(|e| {
                ExecutorError::Config(format!(
                    "{var}[{key_id:?}] is not a valid Ed25519 public key: {e}"
                ))
            })?;
            keys.insert(key_id, verifying_key);
        }
        Ok(Self { keys, cache: None })
    }

    /// `true` when any key in `self` has the same public-key bytes as a key in
    /// `other` (under any key id). Used to refuse an AOT key set that reuses a
    /// bundle-approval key: one compromised key must never be able to forge
    /// both signature families.
    #[must_use]
    pub fn shares_key_with(&self, other: &Self) -> bool {
        self.keys
            .values()
            .any(|a| other.keys.values().any(|b| a.as_bytes() == b.as_bytes()))
    }

    /// Number of configured key ids (rotation: current + previous).
    #[must_use]
    pub fn len(&self) -> usize {
        self.keys.len()
    }

    /// Resolves `cfg.bundle_signing_public_keys` leniently: unset or blank
    /// yields an empty key set (signature verification is then skipped by
    /// `crate::invoke::Executor::on_load` -- see that field's own doc for
    /// why this is safe: `crate::lib::run`'s production wiring calls
    /// [`Self::from_cli_required`] first and refuses to start otherwise,
    /// so `Executor::new` only ever sees an empty key set in a context
    /// -- tests -- that never claims to be enforcing signatures). A value
    /// that IS set but fails to parse still propagates as a hard `Config`
    /// error -- a typo in a real deployment's env var must never be
    /// silently treated the same as "not configured".
    pub fn from_cli(cfg: &CliConfig) -> Result<Self, ExecutorError> {
        match cfg.bundle_signing_public_keys.as_deref().map(str::trim) {
            None | Some("") => Ok(Self::default()),
            Some(raw) => Self::from_json(raw),
        }
    }

    /// The strict counterpart `crate::lib::run` calls before constructing
    /// the production `Executor`: fails closed if no platform key is
    /// configured at all, rather than silently running with signature
    /// verification off (spec SS5.6 has no "unsigned" mode; that state is
    /// only ever reachable in tests that construct `Executor` directly).
    pub fn from_cli_required(cfg: &CliConfig) -> Result<Self, ExecutorError> {
        let keys = Self::from_cli(cfg)?;
        if keys.is_empty() {
            return Err(ExecutorError::Config(
                "BUNDLE_SIGNING_PUBLIC_KEYS must be set to at least one key id -- artifact \
                 signature verification has no supported \"disabled\" mode in production"
                    .to_string(),
            ));
        }
        Ok(keys)
    }

    pub fn is_empty(&self) -> bool {
        self.cache.is_none() && self.keys.is_empty()
    }

    /// True when keys come from the database-backed cache.
    pub fn is_db_backed(&self) -> bool {
        self.cache.is_some()
    }

    /// Builds a key set from already-decoded keys -- used by
    /// `crate::precompile` to check existing artifacts against the
    /// precompiler's own verifying key.
    pub fn from_keys(keys: HashMap<String, VerifyingKey>) -> Self {
        Self { keys, cache: None }
    }

    pub(crate) fn get(&self, key_id: &str) -> Option<&VerifyingKey> {
        self.keys.get(key_id)
    }
}

/// Strips an optional `sha256:` prefix and lowercases, so bare-hex and
/// prefixed spellings of the same digest compare equal. Comparison-only:
/// never applied to the bytes that get signed/verified.
fn normalize_digest(digest: &str) -> String {
    digest
        .strip_prefix("sha256:")
        .unwrap_or(digest)
        .to_ascii_lowercase()
}

/// Parses `sidecar_bytes` as a [`SignedSidecar`] and verifies its embedded
/// Ed25519 signature against `keys`, cross-checking every swap-prevention
/// field (`app_id`/`version`/`digest`) against the values the **stage**
/// actually sent in the `load` frame -- never trusting the sidecar's own
/// claimed identity over the load frame's, since the sidecar is
/// bucket-fetched content the same untrusted party that could swap
/// `component_key` could also have swapped.
///
/// Fails closed (an `ExecutorError::SignatureInvalid`, mapped to
/// `ErrorCode::LoadFailed` by `crate::invoke::on_load`) on: malformed/
/// non-JSON sidecar bytes, an unsupported `algorithm`, a mismatched
/// `app_id`/`version`/`digest`, an unknown `key_id`, a malformed base64/
/// length signature, or a signature that does not verify.
pub fn verify_artifact_signature(
    sidecar_bytes: &[u8],
    keys: &PlatformPublicKeys,
    expected_app_id: &str,
    expected_version: &str,
    expected_digest: &str,
) -> Result<(), ExecutorError> {
    let sidecar = check_sidecar(
        sidecar_bytes,
        expected_app_id,
        expected_version,
        expected_digest,
    )?;
    if keys.is_db_backed() {
        return Err(ExecutorError::SignatureInvalid(
            "database-backed signing keys need verify_artifact_signature_async".to_string(),
        ));
    }
    let verifying_key = keys
        .get(&sidecar.key_id)
        .ok_or_else(|| unknown_kid(&sidecar.key_id))?;
    verify_with_key(&sidecar, verifying_key)
}

/// Async counterpart of [`verify_artifact_signature`] that resolves the key from whichever
/// single source is configured (static set or the database-backed cache, which may lazy-load an
/// unseen kid). Same checks, same fail-closed outcomes; the production load path uses this.
pub async fn verify_artifact_signature_async(
    sidecar_bytes: &[u8],
    keys: &PlatformPublicKeys,
    expected_app_id: &str,
    expected_version: &str,
    expected_digest: &str,
) -> Result<(), ExecutorError> {
    let sidecar = check_sidecar(
        sidecar_bytes,
        expected_app_id,
        expected_version,
        expected_digest,
    )?;
    let verifying_key = keys.resolve(&sidecar.key_id).await?;
    verify_with_key(&sidecar, &verifying_key)
}

/// Validates `BUNDLE_SIGNING_KEY_SOURCE` for the standalone executor binary. Unset means
/// `configmap` (this credential-less binary has no database role and its dependency policy bans
/// sqlx, so the design's database default cannot apply here). An explicit `db` is refused LOUDLY
/// rather than degraded to the ConfigMap: embedders that own a database-backed
/// `platform_keys::KeyLoader` wire it in with `Executor::with_key_cache` instead.
pub fn require_supported_key_source(cfg: &CliConfig) -> Result<(), ExecutorError> {
    let explicit = cfg.bundle_signing_key_source.as_deref();
    let source = platform_keys::KeySource::resolve(Some(explicit.unwrap_or("configmap")), false)
        .map_err(|e| ExecutorError::Config(format!("BUNDLE_SIGNING_KEY_SOURCE: {e}")))?;
    match source {
        platform_keys::KeySource::ConfigMap => Ok(()),
        platform_keys::KeySource::Db => Err(ExecutorError::Config(
            "BUNDLE_SIGNING_KEY_SOURCE=db is not supported by the standalone executor binary \
             (no database credentials, sqlx banned by its dependency policy); use `configmap` \
             or embed the executor with Executor::with_key_cache"
                .to_string(),
        )),
    }
}

/// The error for a key id no source knows.
fn unknown_kid(key_id: &str) -> ExecutorError {
    ExecutorError::SignatureInvalid(format!("unknown artifact-signing key id {key_id:?}"))
}

/// Parses the sidecar and runs every swap-prevention cross-check against the load frame, before
/// any key is looked up.
fn check_sidecar(
    sidecar_bytes: &[u8],
    expected_app_id: &str,
    expected_version: &str,
    expected_digest: &str,
) -> Result<SignedSidecar, ExecutorError> {
    let sidecar: SignedSidecar = serde_json::from_slice(sidecar_bytes)
        .map_err(|e| ExecutorError::SignatureInvalid(format!("sidecar is not valid JSON: {e}")))?;

    if sidecar.algorithm != "ed25519" {
        return Err(ExecutorError::SignatureInvalid(format!(
            "unsupported signature algorithm {:?}",
            sidecar.algorithm
        )));
    }
    if sidecar.app_id != expected_app_id {
        return Err(ExecutorError::SignatureInvalid(format!(
            "sidecar app_id {:?} does not match the load frame's app_id {expected_app_id:?}",
            sidecar.app_id
        )));
    }
    if sidecar.version != expected_version {
        return Err(ExecutorError::SignatureInvalid(format!(
            "sidecar version {:?} does not match the load frame's version {expected_version:?}",
            sidecar.version
        )));
    }
    // regression: digest-format -- the control plane signs/writes the sidecar with the
    // bare-hex `app_versions.artifact_digest`, while the load frame carries the canonical
    // `sha256:`-prefixed form (bundle_active_set::canonical_digest). Compare the digest
    // VALUE, not the string. The signature below is still verified over `sidecar.digest`
    // exactly as written, so this does not weaken the signed-payload check.
    if normalize_digest(&sidecar.digest) != normalize_digest(expected_digest) {
        return Err(ExecutorError::SignatureInvalid(format!(
            "sidecar digest {:?} does not match the load frame's digest {expected_digest:?}",
            sidecar.digest
        )));
    }

    Ok(sidecar)
}

/// Verifies the sidecar's Ed25519 signature over its signed payload with `verifying_key`.
fn verify_with_key(
    sidecar: &SignedSidecar,
    verifying_key: &VerifyingKey,
) -> Result<(), ExecutorError> {
    let signature_bytes = BASE64.decode(sidecar.signature.as_bytes()).map_err(|e| {
        ExecutorError::SignatureInvalid(format!("signature is not valid base64: {e}"))
    })?;
    let signature_array: [u8; 64] = signature_bytes.as_slice().try_into().map_err(|_| {
        ExecutorError::SignatureInvalid(format!(
            "signature must decode to exactly 64 bytes, got {}",
            signature_bytes.len()
        ))
    })?;
    let signature = Signature::from_bytes(&signature_array);

    let payload = signing_payload(
        &sidecar.app_id,
        &sidecar.version,
        &sidecar.digest,
        sidecar.approval_id,
    )?;
    verifying_key
        .verify_strict(&payload, &signature)
        .map_err(|e| ExecutorError::SignatureInvalid(format!("signature verification failed: {e}")))
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used, clippy::expect_used)]
    use ed25519_dalek::{Signer, SigningKey};
    use serde_json::json;

    use super::*;

    /// Deterministic test keypair -- fine for tests (never a real platform
    /// key), avoids pulling `rand_core`'s OS-RNG feature into this crate's
    /// non-dev dependency set purely for test fixtures.
    fn test_signing_key() -> SigningKey {
        SigningKey::from_bytes(&[7u8; 32])
    }

    fn test_public_keys_json(key_id: &str, signing_key: &SigningKey) -> String {
        let encoded = BASE64.encode(signing_key.verifying_key().to_bytes());
        json!({ key_id: encoded }).to_string()
    }

    fn sign_sidecar(
        signing_key: &SigningKey,
        key_id: &str,
        app_id: &str,
        version: &str,
        digest: &str,
        approval_id: i64,
    ) -> Vec<u8> {
        let payload =
            signing_payload(app_id, version, digest, approval_id).expect("valid test fixture");
        let signature = signing_key.sign(&payload);
        serde_json::to_vec(&json!({
            "app_id": app_id,
            "version": version,
            "digest": digest,
            "approval_id": approval_id,
            "key_id": key_id,
            "algorithm": "ed25519",
            "signature": BASE64.encode(signature.to_bytes()),
        }))
        .expect("serializable fixture")
    }

    const APP_ID: &str = "penguintechinc.waddles.fixture-test-signing";
    const VERSION: &str = "1";
    const DIGEST: &str = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const APPROVAL_ID: i64 = 42;

    #[test]
    fn platform_public_keys_from_cli_is_empty_when_unset() -> Result<(), ExecutorError> {
        use clap::Parser;
        let cfg = CliConfig::try_parse_from([
            "bundle-executor",
            "--stage-host-api-addr",
            "svc-process:8301",
        ])
        .expect("static test args always parse");
        let keys = PlatformPublicKeys::from_cli(&cfg)?;
        assert!(keys.is_empty());
        Ok(())
    }

    const KEY_TYPE: i16 = 11;

    fn db_record(
        kid: &str,
        key: &SigningKey,
        state: platform_keys::KeyState,
    ) -> platform_keys::KeyRecord {
        platform_keys::KeyRecord {
            key_type: KEY_TYPE,
            scope_id: None,
            version: 1,
            kid: kid.to_string(),
            state,
            public_material: key.verifying_key().to_bytes().to_vec(),
            activated_at: None,
            rotated_at: Some(std::time::SystemTime::now()),
        }
    }

    fn db_keys(rows: Vec<platform_keys::KeyRecord>) -> PlatformPublicKeys {
        let loader = Arc::new(platform_keys::MemoryKeyLoader::new(rows));
        let cfg =
            platform_keys::CacheConfig::new(vec![KEY_TYPE], std::time::Duration::from_secs(3600));
        let cache = platform_keys::KeyCache::new(loader, cfg).expect("valid cache config");
        PlatformPublicKeys::from_cache(Arc::new(cache), KEY_TYPE)
    }

    /// `db` source: a key lazy-loaded from the cache verifies, with no static set configured.
    #[tokio::test]
    async fn db_source_verifies_with_a_lazy_loaded_key() {
        let key = test_signing_key();
        let keys = db_keys(vec![db_record("k1", &key, platform_keys::KeyState::Active)]);
        assert!(keys.is_db_backed() && !keys.is_empty());
        let sidecar = sign_sidecar(&key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        verify_artifact_signature_async(&sidecar, &keys, APP_ID, VERSION, DIGEST)
            .await
            .expect("valid signature from a db key verifies");
    }

    /// `db` source fails closed on an unknown kid, a wrong signer, and never consults a ConfigMap.
    #[tokio::test]
    async fn db_source_fails_closed_for_unknown_kid_and_wrong_key() {
        let key = test_signing_key();
        let other = SigningKey::from_bytes(&[8u8; 32]);
        let keys = db_keys(vec![db_record("k1", &key, platform_keys::KeyState::Active)]);
        let unknown = sign_sidecar(&key, "nope", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        assert!(matches!(
            verify_artifact_signature_async(&unknown, &keys, APP_ID, VERSION, DIGEST).await,
            Err(ExecutorError::SignatureInvalid(_))
        ));
        let wrong = sign_sidecar(&other, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        assert!(matches!(
            verify_artifact_signature_async(&wrong, &keys, APP_ID, VERSION, DIGEST).await,
            Err(ExecutorError::SignatureInvalid(_))
        ));
    }

    /// A verify-only db key past its window is refused (verify_until, security review M6).
    #[tokio::test]
    async fn db_source_refuses_an_expired_verify_only_key() {
        let key = test_signing_key();
        let mut rec = db_record("old", &key, platform_keys::KeyState::VerifyOnly);
        rec.rotated_at = Some(std::time::SystemTime::now() - std::time::Duration::from_secs(7200));
        let keys = db_keys(vec![rec]);
        let sidecar = sign_sidecar(&key, "old", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        assert!(matches!(
            verify_artifact_signature_async(&sidecar, &keys, APP_ID, VERSION, DIGEST).await,
            Err(ExecutorError::SignatureInvalid(_))
        ));
    }

    /// A db row whose material is not a 32-byte Ed25519 key is refused, not skipped.
    #[tokio::test]
    async fn db_source_rejects_malformed_key_material() {
        let key = test_signing_key();
        let mut short = db_record("k1", &key, platform_keys::KeyState::Active);
        short.public_material = vec![1; 5];
        let keys = db_keys(vec![short]);
        let sidecar = sign_sidecar(&key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        assert!(matches!(
            verify_artifact_signature_async(&sidecar, &keys, APP_ID, VERSION, DIGEST).await,
            Err(ExecutorError::SignatureInvalid(_))
        ));
    }

    /// The sync verifier refuses a db-backed set instead of pretending the key is unknown or
    /// consulting a static set.
    #[test]
    fn sync_verifier_refuses_db_backed_keys() {
        let key = test_signing_key();
        let loader = Arc::new(platform_keys::MemoryKeyLoader::new(vec![]));
        let cfg =
            platform_keys::CacheConfig::new(vec![KEY_TYPE], std::time::Duration::from_secs(60));
        let keys = PlatformPublicKeys::from_cache(
            Arc::new(platform_keys::KeyCache::new(loader, cfg).expect("cfg")),
            KEY_TYPE,
        );
        let sidecar = sign_sidecar(&key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        assert!(verify_artifact_signature(&sidecar, &keys, APP_ID, VERSION, DIGEST).is_err());
        assert!(format!("{keys:?}").contains("key_type"));
    }

    /// The async path over a static set behaves like the sync one.
    #[tokio::test]
    async fn async_verifier_matches_sync_for_static_keys() -> Result<(), ExecutorError> {
        let key = test_signing_key();
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &key))?;
        let good = sign_sidecar(&key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        verify_artifact_signature_async(&good, &keys, APP_ID, VERSION, DIGEST).await?;
        let unknown = sign_sidecar(&key, "zz", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        assert!(
            verify_artifact_signature_async(&unknown, &keys, APP_ID, VERSION, DIGEST)
                .await
                .is_err()
        );
        Ok(())
    }

    /// `BUNDLE_SIGNING_KEY_SOURCE`: unset/configmap pass; `db` and typos fail loud.
    #[test]
    fn key_source_switch_never_silently_falls_back() {
        use clap::Parser;
        let parse = |extra: &[&str]| {
            let mut a = vec![
                "bundle-executor",
                "--stage-host-api-addr",
                "svc-process:8301",
            ];
            a.extend_from_slice(extra);
            CliConfig::try_parse_from(a).expect("static test args parse")
        };
        assert!(require_supported_key_source(&parse(&[])).is_ok());
        assert!(require_supported_key_source(&parse(&[
            "--bundle-signing-key-source",
            "configmap"
        ]))
        .is_ok());
        for bad in ["db", "DB", "dbb", "env"] {
            assert!(
                matches!(
                    require_supported_key_source(&parse(&["--bundle-signing-key-source", bad])),
                    Err(ExecutorError::Config(_))
                ),
                "{bad}"
            );
        }
    }

    #[test]
    fn platform_public_keys_from_cli_required_fails_closed_when_unset() {
        use clap::Parser;
        let cfg = CliConfig::try_parse_from([
            "bundle-executor",
            "--stage-host-api-addr",
            "svc-process:8301",
        ])
        .expect("static test args always parse");
        assert!(matches!(
            PlatformPublicKeys::from_cli_required(&cfg),
            Err(ExecutorError::Config(_))
        ));
    }

    #[test]
    fn from_json_rejects_malformed_json() {
        assert!(matches!(
            PlatformPublicKeys::from_json("not json"),
            Err(ExecutorError::Config(_))
        ));
    }

    #[test]
    fn from_json_rejects_non_base64_entries() {
        assert!(matches!(
            PlatformPublicKeys::from_json(r#"{"k1":"not-base64!!"}"#),
            Err(ExecutorError::Config(_))
        ));
    }

    #[test]
    fn from_json_rejects_a_wrong_length_key() {
        let short = BASE64.encode([1u8; 16]);
        let raw = json!({ "k1": short }).to_string();
        assert!(matches!(
            PlatformPublicKeys::from_json(&raw),
            Err(ExecutorError::Config(_))
        ));
    }

    #[test]
    fn verify_artifact_signature_accepts_a_valid_signature() -> Result<(), ExecutorError> {
        let signing_key = test_signing_key();
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &signing_key))?;
        let sidecar = sign_sidecar(&signing_key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        verify_artifact_signature(&sidecar, &keys, APP_ID, VERSION, DIGEST)
    }

    /// regression: digest-format -- a sidecar signed over the bare-hex digest
    /// (what the control plane writes) must verify against the `sha256:`-prefixed
    /// load-frame digest, and vice versa.
    #[test]
    fn verify_artifact_signature_accepts_bare_hex_sidecar_vs_prefixed_load_frame(
    ) -> Result<(), ExecutorError> {
        let signing_key = test_signing_key();
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &signing_key))?;
        let bare = DIGEST.strip_prefix("sha256:").expect("prefixed fixture");

        let bare_sidecar = sign_sidecar(&signing_key, "k1", APP_ID, VERSION, bare, APPROVAL_ID);
        verify_artifact_signature(&bare_sidecar, &keys, APP_ID, VERSION, DIGEST)?;
        verify_artifact_signature(&bare_sidecar, &keys, APP_ID, VERSION, bare)?;

        let prefixed_sidecar =
            sign_sidecar(&signing_key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        verify_artifact_signature(&prefixed_sidecar, &keys, APP_ID, VERSION, bare)?;

        // A genuinely different digest still fails, prefixed or not.
        let other = "b".repeat(64);
        assert!(matches!(
            verify_artifact_signature(&bare_sidecar, &keys, APP_ID, VERSION, &other),
            Err(ExecutorError::SignatureInvalid(_))
        ));
        Ok(())
    }

    #[test]
    fn verify_artifact_signature_rejects_a_tampered_digest() -> Result<(), ExecutorError> {
        let signing_key = test_signing_key();
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &signing_key))?;
        // Signed for DIGEST, but the load frame (and the sidecar's own
        // claimed digest check) asks for a different one -- this is
        // exactly the "prevent swapping" property the task requires.
        let tampered_digest =
            "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
        let sidecar = sign_sidecar(&signing_key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        let err = verify_artifact_signature(&sidecar, &keys, APP_ID, VERSION, tampered_digest);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
        Ok(())
    }

    #[test]
    fn verify_artifact_signature_rejects_a_sidecar_forged_with_a_different_digest_field(
    ) -> Result<(), ExecutorError> {
        // A sidecar whose *claimed* digest field was edited after signing
        // (so the claim matches the load frame) must still fail: the
        // signature was computed over the ORIGINAL digest, not the edited
        // claim, so `verify_strict` itself catches this even though the
        // three-field pre-check above would pass.
        let signing_key = test_signing_key();
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &signing_key))?;
        let tampered_digest =
            "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc";
        let payload =
            signing_payload(APP_ID, VERSION, DIGEST, APPROVAL_ID).expect("valid test fixture");
        let signature = signing_key.sign(&payload);
        let forged = serde_json::to_vec(&json!({
            "app_id": APP_ID,
            "version": VERSION,
            "digest": tampered_digest, // claim edited to match the load frame...
            "approval_id": APPROVAL_ID,
            "key_id": "k1",
            "algorithm": "ed25519",
            "signature": BASE64.encode(signature.to_bytes()), // ...but the signature wasn't
        }))
        .expect("serializable fixture");
        let err = verify_artifact_signature(&forged, &keys, APP_ID, VERSION, tampered_digest);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
        Ok(())
    }

    #[test]
    fn verify_artifact_signature_rejects_a_wrong_app_id() -> Result<(), ExecutorError> {
        let signing_key = test_signing_key();
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &signing_key))?;
        let sidecar = sign_sidecar(&signing_key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        let err = verify_artifact_signature(
            &sidecar,
            &keys,
            "penguintechinc.waddles.test-a-different-app",
            VERSION,
            DIGEST,
        );
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
        Ok(())
    }

    #[test]
    fn verify_artifact_signature_rejects_a_wrong_version() -> Result<(), ExecutorError> {
        let signing_key = test_signing_key();
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &signing_key))?;
        let sidecar = sign_sidecar(&signing_key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        let err = verify_artifact_signature(&sidecar, &keys, APP_ID, "2", DIGEST);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
        Ok(())
    }

    #[test]
    fn verify_artifact_signature_rejects_an_unknown_key_id() -> Result<(), ExecutorError> {
        let signing_key = test_signing_key();
        // `keys` only knows about "k1"; the sidecar claims "k2".
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &signing_key))?;
        let sidecar = sign_sidecar(&signing_key, "k2", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        let err = verify_artifact_signature(&sidecar, &keys, APP_ID, VERSION, DIGEST);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
        Ok(())
    }

    #[test]
    fn verify_artifact_signature_rejects_a_signature_from_the_wrong_key(
    ) -> Result<(), ExecutorError> {
        // The sidecar's `key_id` IS known to `keys`, but the bytes were
        // actually signed by a different, unregistered key -- proves
        // verification checks the cryptographic signature itself, not
        // merely that the claimed `key_id` happens to exist.
        let real_key = test_signing_key();
        let impostor_key = SigningKey::from_bytes(&[9u8; 32]);
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &real_key))?;
        let sidecar = sign_sidecar(&impostor_key, "k1", APP_ID, VERSION, DIGEST, APPROVAL_ID);
        let err = verify_artifact_signature(&sidecar, &keys, APP_ID, VERSION, DIGEST);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
        Ok(())
    }

    #[test]
    fn verify_artifact_signature_rejects_an_unsupported_algorithm() -> Result<(), ExecutorError> {
        let signing_key = test_signing_key();
        let keys = PlatformPublicKeys::from_json(&test_public_keys_json("k1", &signing_key))?;
        let payload =
            signing_payload(APP_ID, VERSION, DIGEST, APPROVAL_ID).expect("valid test fixture");
        let signature = signing_key.sign(&payload);
        let sidecar = serde_json::to_vec(&json!({
            "app_id": APP_ID,
            "version": VERSION,
            "digest": DIGEST,
            "approval_id": APPROVAL_ID,
            "key_id": "k1",
            "algorithm": "ed25519ph",
            "signature": BASE64.encode(signature.to_bytes()),
        }))
        .expect("serializable fixture");
        let err = verify_artifact_signature(&sidecar, &keys, APP_ID, VERSION, DIGEST);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
        Ok(())
    }

    #[test]
    fn verify_artifact_signature_rejects_a_missing_signature_field() {
        let sidecar = serde_json::to_vec(&json!({})).expect("serializable fixture");
        let keys = PlatformPublicKeys::default();
        let err = verify_artifact_signature(&sidecar, &keys, APP_ID, VERSION, DIGEST);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
    }

    #[test]
    fn verify_artifact_signature_rejects_an_empty_sidecar_stub() {
        // `storage_service.upload_bundle_component()`'s pre-signing `{}`
        // stub sidecar -- an unsigned, not-yet-approved artifact must
        // never verify.
        let keys = PlatformPublicKeys::default();
        let err = verify_artifact_signature(b"{}", &keys, APP_ID, VERSION, DIGEST);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
    }

    #[test]
    fn key_rotation_a_new_key_id_verifies_alongside_a_retained_old_one() -> Result<(), ExecutorError>
    {
        let old_key = test_signing_key();
        let new_key = SigningKey::from_bytes(&[3u8; 32]);
        let raw = json!({
            "platform-2026-01": BASE64.encode(old_key.verifying_key().to_bytes()),
            "platform-2026-09": BASE64.encode(new_key.verifying_key().to_bytes()),
        })
        .to_string();
        let keys = PlatformPublicKeys::from_json(&raw)?;

        // An artifact signed under the OLD key (before rotation) still
        // verifies -- rotation adds a key, it does not retroactively
        // invalidate artifacts signed under a still-listed old one.
        let old_sidecar = sign_sidecar(
            &old_key,
            "platform-2026-01",
            APP_ID,
            VERSION,
            DIGEST,
            APPROVAL_ID,
        );
        verify_artifact_signature(&old_sidecar, &keys, APP_ID, VERSION, DIGEST)?;

        // A freshly (re-)signed artifact under the NEW key also verifies.
        let new_sidecar = sign_sidecar(
            &new_key,
            "platform-2026-09",
            APP_ID,
            VERSION,
            DIGEST,
            APPROVAL_ID,
        );
        verify_artifact_signature(&new_sidecar, &keys, APP_ID, VERSION, DIGEST)?;

        Ok(())
    }

    #[test]
    fn key_rotation_removing_the_retired_key_id_fails_closed_for_its_old_signatures(
    ) -> Result<(), ExecutorError> {
        let old_key = test_signing_key();
        let sidecar = sign_sidecar(
            &old_key,
            "platform-2026-01",
            APP_ID,
            VERSION,
            DIGEST,
            APPROVAL_ID,
        );

        // Rotation completed and the old key id was removed from the
        // configured set entirely -- its signatures must now fail closed,
        // never silently accepted.
        let new_key = SigningKey::from_bytes(&[3u8; 32]);
        let keys = PlatformPublicKeys::from_json(
            &json!({ "platform-2026-09": BASE64.encode(new_key.verifying_key().to_bytes()) })
                .to_string(),
        )?;
        let err = verify_artifact_signature(&sidecar, &keys, APP_ID, VERSION, DIGEST);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
        Ok(())
    }

    #[test]
    fn signing_payload_is_stable_and_distinguishes_every_field() {
        let sp = |app_id, version, digest, approval_id| {
            signing_payload(app_id, version, digest, approval_id).expect("valid test fixture")
        };
        let a = sp("app.a", "1", "sha256:x", 1);
        let b = sp("app.a", "1", "sha256:x", 2);
        let c = sp("app.a", "2", "sha256:x", 1);
        let d = sp("app.b", "1", "sha256:x", 1);
        let e = sp("app.a", "1", "sha256:y", 1);
        assert_ne!(a, b);
        assert_ne!(a, c);
        assert_ne!(a, d);
        assert_ne!(a, e);
        assert_eq!(a, sp("app.a", "1", "sha256:x", 1));
    }

    #[test]
    fn signing_payload_rejects_an_app_id_outside_the_allowed_charset() {
        let err = signing_payload("app id with spaces", "1", "sha256:x", 1);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
    }

    #[test]
    fn signing_payload_rejects_a_version_outside_the_allowed_charset() {
        let err = signing_payload("app.a", "1.0/../etc", "sha256:x", 1);
        assert!(matches!(err, Err(ExecutorError::SignatureInvalid(_))));
    }

    /// Cross-language golden vector -- MUST match
    /// `test_build_signing_payload_matches_the_cross_language_golden_vector`
    /// in `hub_api/tests/test_bundle_signing_service.py` byte-for-byte. If
    /// either side's encoding ever drifts from the other, this is the test
    /// that catches it (every other test in both files only checks
    /// self-consistency within its own language).
    #[test]
    fn signing_payload_matches_the_cross_language_golden_vector() {
        let payload = signing_payload(
            "penguintechinc.waddles.ping",
            "1.2.3",
            "sha256:deadbeef",
            42,
        )
        .expect("valid golden-vector fixture");
        // Computed independently in Python against the exact same field values -- see
        // hub_api/tests/test_bundle_signing_service.py's own copy of this constant.
        let expected_hex = "776164646c65732d62756e646c652d7369672d76310000001b70656e677569\
6e74656368696e632e776164646c65732e70696e6700000005312e322e3300\
00000f7368613235363a6465616462656566000000000000002a";
        let expected = hex_decode(expected_hex);
        assert_eq!(payload, expected);
    }

    fn hex_decode(s: &str) -> Vec<u8> {
        (0..s.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&s[i..i + 2], 16).expect("valid golden-vector hex"))
            .collect()
    }

    /// RFC 8032 section 7.1 known-answer vectors (TEST 1 and TEST 2). Pins the
    /// ed25519-dalek primitive byte-for-byte across library upgrades (2.x -> 3.x):
    /// same seed must derive the same public key, sign to the same signature, and
    /// previously-produced signatures must keep verifying (incl. `verify_strict`).
    #[test]
    fn ed25519_rfc8032_known_answer_vectors() {
        let cases = [
            (
                "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
                "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
                "",
                "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155\
5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
            ),
            (
                "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
                "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
                "72",
                "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da\
085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
            ),
        ];
        for (seed_hex, pub_hex, msg_hex, sig_hex) in cases {
            let seed: [u8; 32] = hex_decode(seed_hex).try_into().expect("32-byte seed");
            let key = SigningKey::from_bytes(&seed);
            assert_eq!(key.verifying_key().to_bytes().to_vec(), hex_decode(pub_hex));
            let msg = hex_decode(msg_hex);
            let sig = key.sign(&msg);
            assert_eq!(sig.to_bytes().to_vec(), hex_decode(sig_hex));
            let pub_arr: [u8; 32] = hex_decode(pub_hex).try_into().expect("32-byte key");
            let vk = VerifyingKey::from_bytes(&pub_arr).expect("valid public key");
            let sig_arr: [u8; 64] = hex_decode(sig_hex).try_into().expect("64-byte sig");
            let parsed = Signature::from_bytes(&sig_arr);
            vk.verify_strict(&msg, &parsed)
                .expect("RFC vector verifies strictly");
        }
    }
}
