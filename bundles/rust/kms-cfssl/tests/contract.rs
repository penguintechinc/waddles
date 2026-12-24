//! Verifies `kms-cfssl` `bundle.yaml`, `hub-manifest.yaml`, and `kms-tools.v1.json` stay aligned.

#![allow(clippy::unwrap_used, clippy::expect_used)]

const CONTRACT: &str = include_str!("../../../contracts/kms-tools.v1.json");
const BUNDLE_YAML: &str = include_str!("../bundle.yaml");
const HUB_MANIFEST: &str = include_str!("../hub-manifest.yaml");

#[test]
fn contract_and_manifests_agree_on_exported_tools() {
    let contract: serde_json::Value = serde_json::from_str(CONTRACT).unwrap();
    let providers = contract["providers"].as_array().unwrap();
    assert!(
        providers
            .iter()
            .any(|v| v.as_str() == Some("penguintechinc.waddles.kms-cfssl"))
    );

    let tools = contract["tools"].as_object().unwrap();
    assert_eq!(tools.len(), 8);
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
    assert!(BUNDLE_YAML.contains("kind: service"));
    assert!(HUB_MANIFEST.contains("kind: service"));
}
