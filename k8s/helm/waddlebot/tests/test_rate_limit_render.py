"""Helm render assertions for hub-api rate-limit and proxy-hop env wiring.

Defaults must preserve behaviour (hops 0 ignores X-Forwarded-For; 100 and 10 requests per
window). Overrides must reach hub-api. Zero rendered documents is a hard failure.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

_CHART_DIR = Path(__file__).resolve().parents[1]
_VALUES = _CHART_DIR / "values-dal2alpha.yaml"
_API = "waddlebot-hub-api-v3"


def _render(*sets: str) -> subprocess.CompletedProcess[str]:
    """helm template with values-dal2alpha.yaml plus --set overrides."""
    argv = [
        "helm",
        "template",
        "waddlebot",
        str(_CHART_DIR),
        "-f",
        str(_VALUES),
        "--kube-version",
        "1.31.0",
    ]
    for item in sets:
        argv += ["--set", item]
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def _env(out: str) -> dict[str, str]:
    """Env name->value map of the hub-api Deployment's first container."""
    docs = [d for d in yaml.safe_load_all(out) if d]
    assert docs, "helm rendered zero documents"
    for d in docs:
        if d.get("kind") == "Deployment" and d["metadata"]["name"] == _API:
            return {
                e["name"]: e.get("value", "")
                for e in d["spec"]["template"]["spec"]["containers"][0]["env"]
            }
    raise AssertionError(f"deployment {_API} not rendered")


def test_defaults_preserve_current_behaviour() -> None:
    """Unset overrides render hops 0, 100 and 10."""
    res = _render()
    assert res.returncode == 0, res.stderr
    env = _env(res.stdout)
    assert env["TRUSTED_PROXY_HOPS"] == "0"
    assert env["RATE_LIMIT_MAX_REQUESTS"] == "100"
    assert env["RATE_LIMIT_AUTH_MAX_REQUESTS"] == "10"


def test_overrides_reach_hub_api() -> None:
    """Explicit values render into hub-api env as strings."""
    res = _render(
        "hubApi.trustedProxyHops=1",
        "hubApi.rateLimitMaxRequests=250",
        "hubApi.rateLimitAuthMaxRequests=20",
    )
    assert res.returncode == 0, res.stderr
    env = _env(res.stdout)
    assert env["TRUSTED_PROXY_HOPS"] == "1"
    assert env["RATE_LIMIT_MAX_REQUESTS"] == "250"
    assert env["RATE_LIMIT_AUTH_MAX_REQUESTS"] == "20"
