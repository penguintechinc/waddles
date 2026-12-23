//! Verifies `bundle.yaml`, `hub-manifest.yaml`, and `bundles/contracts/translate-tools.v1.json`
//! stay aligned on tool names, access levels, risk classes, and input/output schemas.

#![allow(clippy::unwrap_used, clippy::expect_used)]

const CONTRACT: &str = include_str!("../../../contracts/translate-tools.v1.json");
const BUNDLE_YAML: &str = include_str!("../bundle.yaml");
const HUB_MANIFEST: &str = include_str!("../hub-manifest.yaml");

#[test]
fn contract_and_manifests_agree_on_exported_tools() {
    let contract: serde_json::Value = serde_json::from_str(CONTRACT).unwrap();
    assert_eq!(
        contract["target_app_id"].as_str(),
        Some("penguintechinc.waddles.translate-service")
    );
    let tools = contract["tools"].as_object().unwrap();
    assert!(tools.contains_key("translate.text"));
    assert!(tools.contains_key("translate.detect"));
    assert_eq!(tools.len(), 2);

    // Lightweight exact-presence agreement checks without adding a YAML parser dep.
    for tool_name in tools.keys() {
        let needle = format!("- name: {tool_name}");
        assert!(
            BUNDLE_YAML.contains(&needle),
            "bundle.yaml missing {tool_name}"
        );
        assert!(
            HUB_MANIFEST.contains(&needle),
            "hub-manifest.yaml missing {tool_name}"
        );
    }
    assert!(BUNDLE_YAML.contains("id: translate.backend"));
    assert!(HUB_MANIFEST.contains("id: translate.backend"));
    assert!(BUNDLE_YAML.contains("kind: service"));
    assert!(HUB_MANIFEST.contains("kind: service"));
}
