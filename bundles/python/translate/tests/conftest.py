"""Test-only `sys.path` wiring and mocked WIT host (`tool.invoke` + `context` + `relay` + `log`)."""

from __future__ import annotations

import sys
from pathlib import Path

_BUNDLE_SRC = Path(__file__).resolve().parent.parent / "src"
_SDK_SRC = Path(__file__).resolve().parents[4] / "sdk" / "waddle-sdk" / "src"

for _path in (_BUNDLE_SRC, _SDK_SRC):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


import json as _json
import types
from dataclasses import dataclass, field
from typing import Any

import pytest
from waddle_sdk.testing import FakeToolHost, install_fake_tool_host


@dataclass(slots=True)
class MockHost:
    """Mocked WIT host for `translate` v1.1.0."""

    tools: FakeToolHost
    config: dict[str, Any] = field(default_factory=dict)
    flag_enabled: bool = True
    relays: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    logs: list[tuple[int, str, str]] = field(default_factory=list)

    def log_text(self) -> str:
        """Every recorded log line joined for PII assertions."""
        return "\n".join(f"{m} {f}" for _l, m, f in self.logs)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> MockHost:
    """Install mocked `wit_world` (`tool`, `context`, `flags`, `relay`, `log`)."""
    fake_tools = install_fake_tool_host(monkeypatch)
    fake_tools.script(
        "penguintechinc.waddles.translate-service",
        "translate.text",
        {
            "translated_text": "buenos dias",
            "detected_source_lang": "en",
            "target_lang": "es",
            "provider_used": "libretranslate",
            "candidates": [{"provider": "libretranslate", "text": "buenos dias"}],
            "gemma_used": False,
            "cached": False,
        },
    )
    mock = MockHost(tools=fake_tools)
    import wit_world

    wit_world.imports.context = types.SimpleNamespace(
        get_context=lambda: types.SimpleNamespace(
            tenant="tenant-1",
            community="community-1",
            app_id="penguintechinc.waddles.translate",
            feature="translate",
            version="1.1.0",
            message_id="1-0",
            config_json=_json.dumps(mock.config),
        )
    )
    wit_world.imports.flags = types.SimpleNamespace(
        enabled=lambda key, default: mock.flag_enabled
    )
    wit_world.imports.relay = types.SimpleNamespace(
        push=lambda p, m: mock.relays.append((p, _json.loads(m)))
    )
    wit_world.imports.log = types.SimpleNamespace(
        Level={"ERROR": 0, "WARN": 1, "INFO": 2, "DEBUG": 3},
        write=lambda lvl, msg, fields: mock.logs.append((lvl, msg, fields)),
    )
    return mock
