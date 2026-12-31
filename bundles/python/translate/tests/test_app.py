"""Host-native tests for `translate` v1.1.0 delegating to `translate-service`."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from app import (
    MAX_REPLY_LEN,
    MAX_TEXT_LEN,
    SERVICE_APP_ID,
    dispatch,
    normalize_target_lang,
    transform,
)
from conftest import MockHost
from waddle_sdk.flask_core.stream_pipeline import PlatformEvent, StageEnvelope

SECRET_TEXT = "my zebra password is hunter2-xyzzy"


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _event(text: str, platform: str = "twitch") -> PlatformEvent:
    return PlatformEvent(
        platform=platform,
        event_type="chat.message",
        actor="viewer-1",
        payload={"text": text, "channel_id": "12345"},
        occurred_at="2026-10-21T00:00:00.000Z",
    )


def _envelope(reply: PlatformEvent) -> StageEnvelope:
    return StageEnvelope(
        tenant="tenant-1",
        community=None,
        app_id="penguintechinc.waddles.translate",
        stage="action",
        event=reply,
        ts="2026-10-21T00:00:00.000Z",
    )


def test_translates_with_masked_platform_codes_and_default_free_compare(host: MockHost) -> None:
    host.tools.script(
        SERVICE_APP_ID,
        "translate.text",
        {
            "translated_text": "Hola [[PH_0]] [[PH_1]] [[PH_2]]",
            "detected_source_lang": "en",
            "target_lang": "es",
            "provider_used": "libretranslate",
            "candidates": [
                {"provider": "libretranslate", "text": "Hola [[PH_0]] [[PH_1]] [[PH_2]]"},
                {"provider": "googletrans", "text": "Hola [[PH_0]] [[PH_1]] [[PH_2]]"},
            ],
            "gemma_used": False,
            "cached": False,
        },
    )
    out = _run(transform(_event("!translate Spanish Hello @alice_real :kappa: :)")))
    assert out is not None
    assert out.payload["command"] == "translate"
    assert out.payload["text"] == "[spanish] Hola @alice_real :kappa: :)"

    assert len(host.tools.calls) == 1
    call = host.tools.calls[0]
    assert call.target == SERVICE_APP_ID
    assert call.tool == "translate.text"
    args = json.loads(call.args.decode())
    assert args["target_lang"] == "es"
    assert args["provider_mode"] == "free_compare"
    assert args["enable_translategemma"] is False
    assert args["masked_text"] == "Hello [[PH_0]] [[PH_1]] [[PH_2]]"
    assert "@alice_real" not in call.args.decode()
    assert ":kappa:" not in call.args.decode()
    assert [p["kind"] for p in args["placeholders"]] == ["mention", "emote", "emoticon"]


def test_opt_in_translategemma_and_provider_from_community_config(host: MockHost) -> None:
    host.config = {
        "translation_provider": "google_cloud",
        "enable_translategemma": True,
        "custom_emotes": ["waddleHype"],
    }
    host.tools.script(
        SERVICE_APP_ID,
        "translate.text",
        {
            "translated_text": "¡Genial [[PH_0]]!",
            "detected_source_lang": "en",
            "target_lang": "es",
            "provider_used": "translategemma",
            "candidates": [{"provider": "google_cloud", "text": "Genial [[PH_0]]"}],
            "gemma_used": True,
            "cached": False,
        },
    )
    out = _run(transform(_event("!translate spanish Amazing waddleHype!")))
    assert out is not None
    assert out.payload["text"] == "[spanish] ¡Genial waddleHype!"
    args = json.loads(host.tools.calls[0].args.decode())
    assert args["provider_mode"] == "google_cloud"
    assert args["enable_translategemma"] is True


@pytest.mark.parametrize(("raw", "expected"), [("Spanish", "es"), ("pt-br", "pt-br"), ("Japanese", "ja")])
def test_normalize_target_lang(raw: str, expected: str) -> None:
    assert normalize_target_lang(raw) == expected


@pytest.mark.parametrize(
    "text",
    [
        "!translate",
        "!translate es",
        "!translate   es   ",
        "!translate 123 hello",
        "!translate e hello",
        "!translate es;ignore hello",
        "!translate list",
        "!translate set es hello",
    ],
)
def test_missing_or_invalid_input_replies_usage_without_calling_service(
    text: str, host: MockHost
) -> None:
    out = _run(transform(_event(text)))
    assert out is not None
    assert out.payload["command"] == "usage"
    assert host.tools.calls == []


def test_overlong_input_is_rejected_before_service_call(host: MockHost) -> None:
    out = _run(transform(_event("!translate es " + "a" * (MAX_TEXT_LEN + 1))))
    assert out is not None and out.payload["command"] == "usage"
    assert str(MAX_TEXT_LEN) in out.payload["text"]
    assert host.tools.calls == []


def test_reply_is_one_bounded_line(host: MockHost) -> None:
    host.tools.script(
        SERVICE_APP_ID,
        "translate.text",
        {
            "translated_text": "line one\n\nline two " + "x" * 2000,
            "detected_source_lang": "en",
            "target_lang": "fr",
            "provider_used": "libretranslate",
            "candidates": [],
            "gemma_used": False,
            "cached": False,
        },
    )
    out = _run(transform(_event("!translate fr hi")))
    assert out is not None
    text = out.payload["text"]
    assert "\n" not in text and len(text) <= len("[fr] ") + MAX_REPLY_LEN


@pytest.mark.parametrize(
    ("code", "needle"),
    [
        ("not_granted", "not enabled"),
        ("pool_exhausted", "busy"),
        ("target_unavailable", "unavailable"),
    ],
)
def test_service_errors_fail_loud_and_raise_after_relay(
    code: str, needle: str, host: MockHost
) -> None:
    host.tools.script_error(SERVICE_APP_ID, "translate.text", code)
    out = _run(transform(_event("!translate de hello there")))
    assert out is not None
    assert out.payload["command"] == "error"
    assert needle in out.payload["text"].lower()
    with pytest.raises(RuntimeError, match="translate failed"):
        _run(dispatch(_envelope(out), {}, http_client=None))
    assert host.relays and needle in host.relays[0][1]["text"].lower()


@pytest.mark.parametrize("platform", ["twitch", "discord"])
def test_dispatch_relays_to_origin_platform(platform: str, host: MockHost) -> None:
    out = _run(transform(_event("!translate es hello", platform)))
    assert out is not None
    result = _run(dispatch(_envelope(out), {}, http_client=None))
    assert result.transport == platform
    assert host.relays == [(platform, {"channel": "12345", "text": "[es] buenos dias"})]


def test_logs_are_pii_free(host: MockHost) -> None:
    host.tools.script(
        SERVICE_APP_ID,
        "translate.text",
        {
            "translated_text": "SECRET-TRANSLATION-OUTPUT",
            "detected_source_lang": "en",
            "target_lang": "es",
            "provider_used": "libretranslate",
            "candidates": [],
            "gemma_used": False,
            "cached": False,
        },
    )
    _run(transform(_event(f"!translate es {SECRET_TEXT}")))
    host.tools.script_error(SERVICE_APP_ID, "translate.text", "not_granted")
    bad = _run(transform(_event(f"!translate es {SECRET_TEXT}")))
    try:
        assert bad is not None
        _run(dispatch(_envelope(bad), {}, http_client=None))
    except RuntimeError:
        pass
    logged = host.log_text()
    assert host.logs
    assert SECRET_TEXT not in logged
    assert "hunter2" not in logged
    assert "SECRET-TRANSLATION-OUTPUT" not in logged
