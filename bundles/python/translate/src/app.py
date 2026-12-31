"""`!translate <target-lang> <text>` -> multi-provider translation bundle.

Delegates actual translation execution to the trusted service bundle
`penguintechinc.waddles.translate-service`:
- Free comparison (`free_compare`, default): runs self-hosted LibreTranslate +
  free GoogleTrans side by side.
- Paid Google Cloud Translation v2 (`google_cloud`): selected when opted into
  Google Cloud billing/API credentials.
- Opt-in TranslateGemma (`enable_translategemma`): strongly recommended AI
  reconciliation over placeholder-masked text + translation library outputs.

All usernames, `{user:<uuid>}` tokens, `@mentions`, custom emotes, ASCII
emoticons, commands, URLs, emails, and code blocks are masked locally in
[`platform_codes`] BEFORE leaving this bundle, and restored AFTER untrusted
provider output passes `sanitize_user_text`.
"""

from __future__ import annotations

import json
import re
from typing import Any, NoReturn

from platform_codes import (
    MaskConfig,
    has_translatable_content,
    mask_platform_codes,
    restore_placeholders,
)
from waddle_sdk import log, relay, tool
from waddle_sdk.command import VERBS, CommandSpec, CommandUsageError, parse_command
from waddle_sdk.flask_core.stream_pipeline import PlatformEvent, StageEnvelope
from waddle_sdk.safe_text import sanitize_user_text

SPEC = CommandSpec(name="translate")
SERVICE_APP_ID = "penguintechinc.waddles.translate-service"

MAX_TEXT_LEN = 400
MAX_REPLY_LEN = 450

_LANG_RE = re.compile(r"^[A-Za-z][A-Za-z_-]{1,31}$")
_USAGE = "Usage: !translate <target-language> <text>  (e.g. !translate spanish good morning)"

_LANG_ALIASES: dict[str, str] = {
    "arabic": "ar",
    "chinese": "zh",
    "czech": "cs",
    "danish": "da",
    "dutch": "nl",
    "english": "en",
    "finnish": "fi",
    "french": "fr",
    "german": "de",
    "greek": "el",
    "hebrew": "he",
    "hindi": "hi",
    "hungarian": "hu",
    "indonesian": "id",
    "italian": "it",
    "japanese": "ja",
    "korean": "ko",
    "norwegian": "no",
    "polish": "pl",
    "portuguese": "pt",
    "romanian": "ro",
    "russian": "ru",
    "spanish": "es",
    "swedish": "sv",
    "thai": "th",
    "turkish": "tr",
    "ukrainian": "uk",
    "vietnamese": "vi",
}

_VALID_PROVIDERS = frozenset(
    {"auto", "free_compare", "google_cloud", "libretranslate", "googletrans"}
)

_ERROR_MESSAGES: dict[str, str] = {
    "invalid_args": "Invalid translation request.",
    "not_granted": "Translation service is not enabled or missing required credentials for this community.",
    "forbidden": "Translation service permission denied.",
    "timeout": "Translation timed out, please try again.",
    "pool_exhausted": "Translation service is busy right now, please try again shortly.",
    "target_unavailable": "Translation service is temporarily unavailable, please try again later.",
    "too_long": f"That text is too long to translate (max {MAX_TEXT_LEN} characters).",
    "empty": "Translation service returned no usable output.",
}
_GENERIC_ERROR = "Translation failed due to an internal error, please try again later."


def normalize_target_lang(raw: str) -> str:
    """Resolve friendly language names (`spanish` -> `es`) or keep validated ISO codes."""
    lowered = raw.strip().lower()
    return _LANG_ALIASES.get(lowered, lowered)


def _community_config() -> dict[str, Any]:
    """Read live per-community settings from `wit_world.imports.context.get_context()`."""
    try:
        import wit_world

        ctx_mod = getattr(getattr(wit_world, "imports", None), "context", None)
        if ctx_mod is None or not hasattr(ctx_mod, "get_context"):
            return {}
        raw_json = getattr(ctx_mod.get_context(), "config_json", "") or ""
        if not raw_json.strip():
            return {}
        parsed = json.loads(raw_json)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError, ImportError, AttributeError):
        log.warn("translate.invalid_community_config")
        return {}


def _mask_config_from(cfg: dict[str, Any]) -> MaskConfig:
    raw_emotes = cfg.get("custom_emotes")
    extra: frozenset[str] = frozenset()
    if isinstance(raw_emotes, list):
        extra = frozenset(e.strip() for e in raw_emotes if isinstance(e, str) and e.strip())
    return MaskConfig(custom_emotes=extra)


def _clean_reply(raw: str) -> str:
    """Collapse output onto one bounded chat line."""
    one_line = " ".join(raw.split())
    if len(one_line) > MAX_REPLY_LEN:
        one_line = one_line[: MAX_REPLY_LEN - 1].rstrip() + "…"
    return one_line


def _parse(rest: str) -> tuple[str, str]:
    """Parse `!translate <target-language> <text>`, returning `(display_lang, text)`."""
    if not rest:
        parse_command(f"!{SPEC.name}", SPEC)
        raise CommandUsageError(_USAGE)
    tok1, _, tail = rest.partition(" ")
    if tok1.lower() in VERBS:
        parse_command(f"!{SPEC.name} {rest}", SPEC)
        raise CommandUsageError(_USAGE)
    if not _LANG_RE.match(tok1):
        raise CommandUsageError(
            f"'{sanitize_user_text(tok1[:32])}' is not a valid language. {_USAGE}"
        )
    text = tail.strip()
    if not text:
        raise CommandUsageError(f"Nothing to translate. {_USAGE}")
    if len(text) > MAX_TEXT_LEN:
        raise CommandUsageError(_ERROR_MESSAGES["too_long"])
    return tok1.lower(), text


async def transform(event: PlatformEvent) -> PlatformEvent | None:
    """Match `!translate`, mask platform codes, invoke `translate-service`, and restore."""
    text = event.payload.get("text")
    if not isinstance(text, str):
        return None
    head, _, rest = text.strip().partition(" ")
    if head.lower() != f"!{SPEC.name}":
        return None

    channel_id = event.payload.get("channel_id")
    command = "translate"
    reply: str
    try:
        display_lang, body = _parse(rest.strip())
    except CommandUsageError as exc:
        command, reply = "usage", str(exc)
        log.info("translate.usage", platform=event.platform)
    else:
        cfg = _community_config()
        provider_mode = str(cfg.get("translation_provider") or "free_compare").strip().lower()
        if provider_mode not in _VALID_PROVIDERS:
            provider_mode = "free_compare"
        enable_gemma = bool(cfg.get("enable_translategemma", False))
        target_iso = normalize_target_lang(display_lang)

        mask = mask_platform_codes(body, _mask_config_from(cfg))
        if not has_translatable_content(mask):
            reply = f"[{display_lang}] {restore_placeholders(mask.masked_text, mask.entries)}"
            log.info("translate.placeholders_only", platform=event.platform, lang=target_iso)
        else:
            try:
                res = await tool.invoke(
                    SERVICE_APP_ID,
                    "translate.text",
                    {
                        "masked_text": mask.masked_text,
                        "placeholders": mask.safe_placeholders,
                        "target_lang": target_iso,
                        "provider_mode": provider_mode,
                        "enable_translategemma": enable_gemma,
                    },
                )
            except tool.ToolError as exc:
                command = "error"
                reply = _ERROR_MESSAGES.get(exc.code, _GENERIC_ERROR)
                log.error(
                    "translate.service_error",
                    platform=event.platform,
                    code=exc.code,
                    lang=target_iso,
                    provider_mode=provider_mode,
                    gemma=enable_gemma,
                    input_len=len(mask.masked_text),
                )
            else:
                translated = str(res.get("translated_text") or "")
                restored = restore_placeholders(translated, mask.entries)
                cleaned = _clean_reply(restored)
                if not cleaned:
                    command, reply = "error", _ERROR_MESSAGES["empty"]
                    log.error(
                        "translate.empty_result",
                        platform=event.platform,
                        lang=target_iso,
                    )
                else:
                    reply = f"[{display_lang}] {cleaned}"
                    log.info(
                        "translate.transform matched",
                        platform=event.platform,
                        lang=target_iso,
                        provider_used=res.get("provider_used"),
                        gemma_used=bool(res.get("gemma_used", False)),
                        cached=bool(res.get("cached", False)),
                        placeholder_count=len(mask.entries),
                        input_len=len(mask.masked_text),
                        output_len=len(cleaned),
                    )

    return PlatformEvent(
        platform=event.platform,
        event_type=event.event_type,
        actor=event.actor,
        payload={"text": reply, "channel_id": channel_id, "command": command},
        occurred_at=event.occurred_at,
    )


class DispatchResult:
    """`waddle_transports.TransportResult`-shaped result for `action-stage.dispatch`."""

    __slots__ = ("detail", "http_status", "sub_type", "transport")

    def __init__(self, *, transport: str, detail: str) -> None:
        self.transport = transport
        self.detail = detail
        self.sub_type = None
        self.http_status = None


def _fail(detail: str) -> NoReturn:
    raise RuntimeError(f"translate failed: {detail}")


async def dispatch(
    envelope: StageEnvelope, config: dict[str, Any], *, http_client: Any
) -> DispatchResult:
    """Relay the pre-built reply and raise after relaying on recorded failures."""
    payload = envelope.event.payload
    channel_id = payload.get("channel_id")
    if not channel_id:
        raise ValueError("translate reply requires a channel_id from the inbound chat.message")

    provider = envelope.event.platform
    command = payload.get("command", "translate")
    await relay.push(provider, {"channel": channel_id, "text": payload.get("text", "")})
    log.info("translate.dispatch relayed", platform=provider, command=command)
    if command == "error":
        _fail("translate service refused or failed (error reply relayed)")
    return DispatchResult(transport=provider, detail=str(command))
