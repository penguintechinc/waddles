"""Render tests: OBS ingest (RTMP 1935/tcp, SRT 9000/udp) exposure is alpha-only, and svc-action's
durable Valkey ACL carries the tenant-DEK invalidation read grant.

Every helper reports what it examined; zero matching documents is a hard failure, never a pass
(critical-rules.md Verification Integrity).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_CHART = Path(__file__).resolve().parent.parent
_ALPHA = ("values-alpha.yaml", "values-dal2alpha.yaml")
_NON_ALPHA = (
    "values.yaml",
    "values-beta.yaml",
    "values-gamma.yaml",
    "values-production.yaml",
)
_INGEST_PORTS = {(1935, "TCP"), (9000, "UDP")}
_DEK_GRANT = "%R~keys:tenant-dek:invalidate"


def _render(values: str) -> list[dict[str, Any]]:
    """helm-template one env file at the alpha secret tier; a failed or empty render fails."""
    args = [
        "helm", "template", "w", str(_CHART), "--kube-version", "1.30.0",
        "--set", "global.deploymentTier=alpha",
    ]  # fmt: skip
    if values != "values.yaml":
        args += ["--values", str(_CHART / values)]
    r = subprocess.run(args, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr[-1500:]
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert docs, f"{values}: zero documents rendered -- cannot be a pass"
    return docs


def _streaming_services(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """svc-streaming Services; none rendered fails (a scan of nothing proves nothing)."""
    out = [
        d for d in docs
        if d["kind"] == "Service" and "svc-streaming" in d["metadata"]["name"]
    ]  # fmt: skip
    assert out, "no svc-streaming Service rendered -- cannot be a pass"
    return out


def _exposed_ingest(docs: list[dict[str, Any]]) -> list[str]:
    """Names of non-ClusterIP svc-streaming Services publishing 1935/tcp or 9000/udp."""
    out = []
    for d in _streaming_services(docs):
        spec = d["spec"]
        if spec.get("type", "ClusterIP") == "ClusterIP" and not spec.get("externalIPs"):
            continue
        if any(
            (p["port"], p.get("protocol", "TCP")) in _INGEST_PORTS for p in spec["ports"]
        ):
            out.append(d["metadata"]["name"])
    return out


def _ingest_cnps(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The dedicated ingest CiliumNetworkPolicies."""
    return [
        d for d in docs
        if d["kind"] == "CiliumNetworkPolicy"
        and d["metadata"]["name"].endswith("-svc-streaming-ingest")
    ]  # fmt: skip


@pytest.mark.parametrize("values", _NON_ALPHA)
def test_default_and_shipping_render_has_no_external_ingest_exposure(values: str) -> None:
    """Base/beta/gamma/production: 1935/9000 never published externally, no ingest CNP."""
    docs = _render(values)
    assert _exposed_ingest(docs) == []
    assert _ingest_cnps(docs) == []
    for svc in _streaming_services(docs):
        assert "externalIPs" not in svc["spec"]


@pytest.mark.parametrize("values", _ALPHA)
def test_alpha_publishes_ingest_via_nodeport_and_admits_exact_ports(values: str) -> None:
    """Alpha: dedicated NodePort Service + CNP admitting exactly 1935/tcp + 9000/udp."""
    docs = _render(values)
    exposed = _exposed_ingest(docs)
    assert len(exposed) == 1 and exposed[0].endswith("-svc-streaming-media"), exposed
    svc = next(d for d in docs if d["metadata"]["name"] == exposed[0])
    assert svc["spec"]["type"] == "NodePort"
    (cnp,) = _ingest_cnps(docs)
    (rule,) = cnp["spec"]["ingress"]
    got = {(int(p["port"]), p["protocol"]) for tp in rule["toPorts"] for p in tp["ports"]}
    assert got == _INGEST_PORTS
    assert set(rule["fromEntities"]) == {"world", "host", "remote-node"}


@pytest.mark.parametrize(
    "values", ("values-alpha.yaml", "values-beta.yaml", "values-production.yaml")
)
def test_svc_action_durable_acl_has_tenant_dek_invalidate_grant(values: str) -> None:
    """svc-action's durable Valkey user reads the DEK-invalidation stream (like svc-process)."""
    docs = _render(values)
    (sts,) = [
        d for d in docs
        if d["kind"] == "StatefulSet" and d["metadata"]["name"].endswith("valkey-durable")
    ]  # fmt: skip
    cmd = sts["spec"]["template"]["spec"]["containers"][0]["command"][-1]
    rules = [
        ln for ln in cmd.replace("--user", "\n--user").splitlines()
        if ln.startswith("--user svc-action ")
    ]  # fmt: skip
    assert len(rules) == 1, f"expected exactly one svc-action user rule, got {len(rules)}"
    assert _DEK_GRANT in [t.strip("'") for t in rules[0].split()]
    base = yaml.safe_load((_CHART / "values.yaml").read_text())
    keys = base["infrastructure"]["valkeyAcl"]["users"]["svc-action"]["durable"]["keys"]
    assert _DEK_GRANT in keys
