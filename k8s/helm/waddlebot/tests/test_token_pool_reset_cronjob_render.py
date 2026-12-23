"""Helm render assertions for the weekly token-pool reset CronJob + token rate-card ConfigMap."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_CHART_DIR = Path(__file__).resolve().parents[1]
_VALUES = _CHART_DIR / "values-alpha.yaml"


def _render(extra: list[str] | None = None) -> list[dict[str, Any]]:
    helm = shutil.which("helm") or shutil.which("helm3")
    if not helm:
        pytest.skip("helm CLI not available")
    args = [
        helm,
        "template",
        "waddlebot",
        str(_CHART_DIR),
        "--kube-version",
        "1.30.0",
        "--values",
        str(_VALUES),
    ]
    for kv in extra or []:
        args += ["--set", kv]
    res = subprocess.run(args, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]
    assert docs
    return docs


def _cron(docs: list[dict[str, Any]]) -> dict[str, Any] | None:
    for d in docs:
        if d.get("kind") == "CronJob" and d["metadata"]["name"].endswith(
            "-token-pool-reset"
        ):
            return d
    return None


def test_cronjob_rendered_weekly_and_hardened() -> None:
    docs = _render()
    cron = _cron(docs)
    assert cron is not None
    spec = cron["spec"]
    assert spec["schedule"] == "0 0 * * 0"
    assert spec["concurrencyPolicy"] == "Forbid"
    pod = spec["jobTemplate"]["spec"]["template"]["spec"]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["restartPolicy"] == "Never"
    c = pod["containers"][0]
    assert c["command"] == ["python3", "-m", "cli.reset_token_pools"]
    sc = c["securityContext"]
    assert sc["readOnlyRootFilesystem"] is True
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["capabilities"]["drop"] == ["ALL"]
    env = {e["name"]: e.get("value") for e in c["env"]}
    assert env["MODULE_NAME"] == "token-pool-reset"


def test_cronjob_can_be_disabled() -> None:
    assert _cron(_render(["pipeline.hubApi.tokenPoolReset.enabled=false"])) is None


def test_rate_card_in_shared_configmap() -> None:
    cm = next(
        d for d in _render() if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "waddlebot-config"
    )
    data = cm["data"]
    assert data["TOKEN_RATE_NET_PER_GB"] == "2"
    assert data["TOKEN_RATE_CPU_PER_VCPU_HOUR"] == "2"
    assert data["TOKEN_RATE_GPU_PER_SESSION_HOUR"] == "10"
    assert data["TOKEN_CAP_FREE_DEFAULT"] == "100"
    assert data["TOKEN_CAP_PREMIUM_MULTIPLIER"] == "10"
    assert data["TOKEN_POOL_RESET_WEEKDAY"] == "6"
