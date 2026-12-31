"""Helm-template assertions for `pipeline.rustDataPlane.svcProcess.translateBackend`."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_CHART_DIR = Path(__file__).resolve().parents[1]


def _render_docs(*extra: str) -> list[dict[str, Any]]:
    proc = subprocess.run(
        ["helm", "template", "waddlebot", str(_CHART_DIR), "--kube-version", "1.30.0", *extra],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _find_deployment(docs: list[dict[str, Any]], suffix: str) -> dict[str, Any]:
    for doc in docs:
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"].endswith(suffix):
            return doc
    raise AssertionError(f"Deployment ending with {suffix!r} not rendered")


def _find_configmap(docs: list[dict[str, Any]]) -> dict[str, Any]:
    for doc in docs:
        if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"].endswith("-config"):
            return doc["data"]
    raise AssertionError("shared -config ConfigMap not rendered")


def _find_cnp(docs: list[dict[str, Any]], suffix: str) -> dict[str, Any] | None:
    for doc in docs:
        if doc.get("kind") == "CiliumNetworkPolicy" and doc["metadata"]["name"].endswith(suffix):
            return doc
    return None


def test_base_values_render_translate_backend_disabled() -> None:
    docs = _render_docs(
        "--set",
        "global.deploymentTier=alpha",
        "--set",
        "pipeline.rustDataPlane.enabled=true",
    )
    dep = _find_deployment(docs, "-svc-process-rust")
    labels = dep["spec"]["template"]["metadata"]["labels"]
    assert "waddles.penguintech.io/libretranslate-client" not in labels
    assert "waddles.penguintech.io/ollama-client" not in labels
    env_names = {e["name"] for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert "LIBRETRANSLATE_BASE_URL" not in env_names
    assert "TRANSLATEGEMMA_BASE_URL" not in env_names
    assert "FLAG_WADDLES_TRANSLATE_BACKEND" not in _find_configmap(docs)
    assert _find_cnp(docs, "-svc-process-translate-egress") is None


@pytest.mark.parametrize("values_file", ["values-alpha.yaml", "values-dal2alpha.yaml"])
def test_alpha_values_wire_translate_backend_env_labels_and_egress(values_file: str) -> None:
    docs = _render_docs("-f", str(_CHART_DIR / values_file))
    assert _find_configmap(docs).get("FLAG_WADDLES_TRANSLATE_BACKEND") == "true"

    dep = _find_deployment(docs, "-svc-process-rust")
    labels = dep["spec"]["template"]["metadata"]["labels"]
    assert labels["waddles.penguintech.io/libretranslate-client"] == "true"
    assert labels["waddles.penguintech.io/ollama-client"] == "true"

    env_map = {
        e["name"]: e.get("value")
        for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert env_map["LIBRETRANSLATE_BASE_URL"] == "http://libretranslate.libretranslate.svc:5000"
    assert env_map["TRANSLATEGEMMA_BASE_URL"] == "http://ollama.waddleai.svc:11434"
    assert env_map["TRANSLATEGEMMA_MODEL"] == "translategemma:4b"
    assert env_map["TRANSLATEGEMMA_API_STYLE"] == "ollama"

    cnp = _find_cnp(docs, "-svc-process-translate-egress")
    assert cnp is not None
    egress = cnp["spec"]["egress"]
    assert len(egress) == 2
    ports = {entry["toPorts"][0]["ports"][0]["port"] for entry in egress}
    assert ports == {"5000", "11434"}
