//! The verified-manifest interface the per-component `Linker`
//! (`crate::engine::build_linker_for`/`LinkerCache`) codes against.
//!
//! `docs/superpowers/specs/2026-09-28-connector-bundles.md` S3.2.1 gate 1
//! is Ed25519 artifact-signature verification (PR #431,
//! `feature/bundle-artifact-signing`) that must run BEFORE a `Linker` is
//! ever constructed for a component. That branch is not yet merged into
//! this branch's base (`release/v3.0.X`) at the time of this task, so per
//! this task's own instruction this module is the seam: [`VerifiedManifest`]
//! is what gate 1's output looks like from gate 2's (this module's
//! `Linker`-isolation) point of view. Once PR #431 lands, its signature
//! verification becomes the sole producer of this type in the real load
//! path (`crate::invoke`) -- gate 2 below does not change.

use std::collections::HashSet;

/// The WIT world a signed manifest declares (spec S3.2.1 gate 1: "a
/// vendor-submitted component is never signed under a manifest declaring
/// `wit-world: connector`"). `StageV1_1` is reserved for when
/// `docs/wit-stage-v1-1-design.md`'s own per-component Linker isolation
/// lands; `Stage`/`StageNext`/`Connector` are wired.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum WitWorld {
    Stage,
    /// `world stage-next` (issue #726): `stage` plus the additive
    /// `overlay`/`reputation` imports.
    StageNext,
    /// `world stage-v2`: `stage-next` plus the AUTHORITATIVE numeric scope
    /// (`context-v2`/`action-stage-v2`); a v1/`stage-next` bundle never
    /// declares it and keeps running untouched.
    StageV2,
    /// `world stage-tools` (P3b): `stage-v2`'s imports plus the `tool` host
    /// import (bundle-to-bundle tool invoke); exports `tool-provider`.
    StageTools,
    /// `world stage-tools-translate`: `stage-tools` plus the
    /// `translate-backend` host import (`wit/waddle-bundle/translate.wit`).
    /// Core-only service bundle world for `penguintechinc.waddles.translate-service`.
    StageToolsTranslate,
    Connector,
    /// `world connector-tools` (P6a T4): `connector` plus the `tool` import and
    /// the `tool-provider` export, so a connector service bundle can expose and call
    /// tools. Same core-only trust gate as `Connector`.
    ConnectorTools,
}

impl WitWorld {
    /// True for the core-only connector worlds (`connector`, `connector-tools`).
    #[must_use]
    pub fn is_connector(self) -> bool {
        matches!(self, Self::Connector | Self::ConnectorTools)
    }
}

/// Namespace prefix reserved for first-party core bundles and the strict
/// "prefix + exactly one valid segment" check -- re-exported from the ONE
/// implementation, `bundle_capability_gate::resource`, so the connector-world
/// "no exceptions" carve-out (`connector.*`/`connector.pii.read` are never
/// grantable to a non-core `app_id`) can never drift from the `storage.tables`
/// schema choice. Golden vectors: `testdata/bundle_app_id/vectors.json`.
pub use bundle_capability_gate::{is_core_namespace, CORE_NAMESPACE_PREFIX};

/// Gates `identity.lookup` (spec S1, S3.1, S3.2.1 gate 2).
pub const PERM_CONNECTOR_PII_READ: &str = "connector.pii.read";
/// Gates `translate-backend` (`wit/waddle-bundle/translate.wit`).
pub const PERM_TRANSLATE_BACKEND: &str = "translate.backend";

/// The already-signature-verified permission set for one component
/// instantiation -- see this module's doc comment for what "verified"
/// means today vs. once PR #431 lands.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerifiedManifest {
    pub app_id: String,
    pub digest: String,
    pub world: WitWorld,
    pub granted_permissions: HashSet<String>,
}

impl VerifiedManifest {
    #[must_use]
    pub fn new(
        app_id: impl Into<String>,
        digest: impl Into<String>,
        world: WitWorld,
        granted_permissions: HashSet<String>,
    ) -> Self {
        Self {
            app_id: app_id.into(),
            digest: digest.into(),
            world,
            granted_permissions,
        }
    }

    #[must_use]
    pub fn is_core_namespace(&self) -> bool {
        is_core_namespace(&self.app_id)
    }

    #[must_use]
    pub fn has_permission(&self, id: &str) -> bool {
        self.granted_permissions.contains(id)
    }

    /// Spec S3.2.1 gate 2: `identity.lookup` links only for a
    /// `connector`-world component that is BOTH first-party core-namespaced
    /// AND was granted `connector.pii.read`. Either condition failing means
    /// `crate::engine::build_linker_for` never registers `identity.lookup`
    /// at all -- not merely a call that returns `denied` (the exact
    /// distinction spec S3.2.1's test requirement draws).
    #[must_use]
    pub fn may_link_identity(&self) -> bool {
        self.world.is_connector()
            && self.is_core_namespace()
            && self.has_permission(PERM_CONNECTOR_PII_READ)
    }

    /// `translate-backend` links only for a `stage-tools-translate` component
    /// that is BOTH first-party core-namespaced AND granted `translate.backend`.
    #[must_use]
    pub fn may_link_translate_backend(&self) -> bool {
        self.world == WitWorld::StageToolsTranslate
            && self.is_core_namespace()
            && self.has_permission(PERM_TRANSLATE_BACKEND)
    }

    /// Cache key for `crate::engine::LinkerCache`'s per-(digest,
    /// permission-set) cache (task requirement: "linking is cached per
    /// (digest, permission-set)"). Permissions are sorted so two manifests
    /// granting the identical set in a different iteration order collide on
    /// the same key rather than diverging.
    #[must_use]
    pub fn linker_cache_key(&self) -> LinkerCacheKey {
        let mut permissions: Vec<String> = self.granted_permissions.iter().cloned().collect();
        permissions.sort();
        LinkerCacheKey {
            digest: self.digest.clone(),
            world: self.world,
            permissions,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct LinkerCacheKey {
    digest: String,
    world: WitWorld,
    permissions: Vec<String>,
}

#[cfg(test)]
mod tests {
    #[test]
    fn core_namespace_trust_is_new_org_only() {
        assert!(super::is_core_namespace("penguintechinc.waddles.x"));
        assert!(super::is_core_namespace(
            "penguintechinc.waddles.discord-invite"
        ));
        for bad in [
            "penguintechinc-waddles.x",
            "penguintechinc.waddles.",
            "penguintechinc.waddles.a.b",
            "psychoboy.penguintwitchbot.roll",
        ] {
            assert!(!super::is_core_namespace(bad), "{bad}");
        }
    }

    use super::*;

    fn perms(ids: &[&str]) -> HashSet<String> {
        ids.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn core_connector_with_grant_may_link_identity() {
        let m = VerifiedManifest::new(
            "penguintechinc.waddles.connector-discord",
            "sha256:aa",
            WitWorld::Connector,
            perms(&[PERM_CONNECTOR_PII_READ]),
        );
        assert!(m.may_link_identity());
    }

    #[test]
    fn vendor_namespace_never_links_identity_even_if_granted() {
        // Defense in depth: gate 1 (artifact signing) should already
        // prevent this manifest from ever being signed, but gate 2 must
        // independently refuse it too (spec S3.2.1 "why both, not just
        // one").
        let m = VerifiedManifest::new(
            "vendor.acme.connector.discord",
            "sha256:bb",
            WitWorld::Connector,
            perms(&[PERM_CONNECTOR_PII_READ]),
        );
        assert!(!m.may_link_identity());
    }

    #[test]
    fn core_connector_without_grant_never_links_identity() {
        let m = VerifiedManifest::new(
            "penguintechinc.waddles.connector-discord",
            "sha256:cc",
            WitWorld::Connector,
            perms(&["connector.receive:discord"]),
        );
        assert!(!m.may_link_identity());
    }

    #[test]
    fn connector_tools_world_shares_the_connector_identity_gate() {
        let granted = VerifiedManifest::new(
            "penguintechinc.waddles.connector-twitch",
            "sha256:c1",
            WitWorld::ConnectorTools,
            perms(&[PERM_CONNECTOR_PII_READ]),
        );
        assert!(granted.may_link_identity());
        let ungranted = VerifiedManifest::new(
            "penguintechinc.waddles.connector-twitch",
            "sha256:c2",
            WitWorld::ConnectorTools,
            perms(&[]),
        );
        assert!(!ungranted.may_link_identity());
        let vendor = VerifiedManifest::new(
            "vendor.acme.connector.twitch",
            "sha256:c3",
            WitWorld::ConnectorTools,
            perms(&[PERM_CONNECTOR_PII_READ]),
        );
        assert!(!vendor.may_link_identity());
    }

    #[test]
    fn is_connector_covers_exactly_the_connector_worlds() {
        assert!(WitWorld::Connector.is_connector());
        assert!(WitWorld::ConnectorTools.is_connector());
        for w in [
            WitWorld::Stage,
            WitWorld::StageNext,
            WitWorld::StageV2,
            WitWorld::StageTools,
            WitWorld::StageToolsTranslate,
        ] {
            assert!(!w.is_connector(), "{w:?}");
        }
    }

    #[test]
    fn stage_tools_translate_links_only_for_core_with_grant() {
        let granted = VerifiedManifest::new(
            "penguintechinc.waddles.translate-service",
            "sha256:t1",
            WitWorld::StageToolsTranslate,
            perms(&[PERM_TRANSLATE_BACKEND]),
        );
        assert!(granted.may_link_translate_backend());

        let ungranted = VerifiedManifest::new(
            "penguintechinc.waddles.translate-service",
            "sha256:t2",
            WitWorld::StageToolsTranslate,
            perms(&[]),
        );
        assert!(!ungranted.may_link_translate_backend());

        let vendor = VerifiedManifest::new(
            "vendor.acme.translate-service",
            "sha256:t3",
            WitWorld::StageToolsTranslate,
            perms(&[PERM_TRANSLATE_BACKEND]),
        );
        assert!(!vendor.may_link_translate_backend());

        let wrong_world = VerifiedManifest::new(
            "penguintechinc.waddles.translate-service",
            "sha256:t4",
            WitWorld::StageTools,
            perms(&[PERM_TRANSLATE_BACKEND]),
        );
        assert!(!wrong_world.may_link_translate_backend());
    }

    #[test]
    fn stage_world_never_links_identity_regardless_of_grants() {
        let m = VerifiedManifest::new(
            "penguintechinc.waddles.some-app",
            "sha256:dd",
            WitWorld::Stage,
            perms(&[PERM_CONNECTOR_PII_READ]),
        );
        assert!(!m.may_link_identity());
    }

    #[test]
    fn cache_key_is_stable_under_permission_iteration_order() {
        let a = VerifiedManifest::new(
            "penguintechinc.waddles.x",
            "sha256:ee",
            WitWorld::Connector,
            perms(&["b", "a"]),
        );
        let b = VerifiedManifest::new(
            "penguintechinc.waddles.x",
            "sha256:ee",
            WitWorld::Connector,
            perms(&["a", "b"]),
        );
        assert_eq!(a.linker_cache_key(), b.linker_cache_key());
    }

    #[test]
    fn cache_key_diverges_on_permission_set_or_digest() {
        let base = VerifiedManifest::new(
            "penguintechinc.waddles.x",
            "sha256:ff",
            WitWorld::Connector,
            perms(&["a"]),
        );
        let diff_perms = VerifiedManifest::new(
            "penguintechinc.waddles.x",
            "sha256:ff",
            WitWorld::Connector,
            perms(&["a", "b"]),
        );
        let diff_digest = VerifiedManifest::new(
            "penguintechinc.waddles.x",
            "sha256:00",
            WitWorld::Connector,
            perms(&["a"]),
        );
        assert_ne!(base.linker_cache_key(), diff_perms.linker_cache_key());
        assert_ne!(base.linker_cache_key(), diff_digest.linker_cache_key());
    }
}
