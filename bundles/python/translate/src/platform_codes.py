"""Platform-code masking and restoration for safe, high-fidelity translation.

Extracts chat-platform constructs (usernames, `{user:<uuid>}` tokens, `@mentions`,
`#channels`, Discord/Slack structured tags, bot commands, `:shortcodes:`, known
Twitch/BTTV/FFZ/7TV custom emotes, classic ASCII emoticons, URLs, emails, and
code spans) into deterministic placeholder tokens `[[PH_0]]`, `[[PH_1]]`, ...

The service bundle and TranslateGemma receive ONLY `masked_text` plus safe
placeholder metadata `[{"token": "[[PH_0]]", "kind": "emote"}, ...]` -- never the
original usernames or platform tokens. Untrusted provider output is passed
through `waddle_sdk.safe_text.sanitize_user_text` FIRST, then valid placeholders
are restored in a single non-recursive pass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from waddle_sdk.safe_text import sanitize_user_text

#: Curated baseline of common global Twitch / BTTV / FFZ / 7TV emotes (extendable
#: per community via `MaskConfig.custom_emotes`).
DEFAULT_CUSTOM_EMOTES: frozenset[str] = frozenset(
    {
        "Kappa",
        "Keepo",
        "PogChamp",
        "Pog",
        "LUL",
        "LULW",
        "KEKW",
        "OMEGALUL",
        "monkaS",
        "monkaW",
        "Pepega",
        "PepeHands",
        "PepeLaugh",
        "Sadge",
        "catJAM",
        "CatJam",
        "POGGERS",
        "FeelsBadMan",
        "FeelsGoodMan",
        "5Head",
        "BibleThump",
        "4Head",
        "HeyGuys",
        "SeemsGood",
        "ResidentSleeper",
    }
)

#: Mass mentions must never be masked so `sanitize_user_text` always defangs them.
_MASS_MENTIONS = frozenset({"@everyone", "@here", "<!everyone>", "<!here>", "<!channel>"})

#: Bidirectional override/isolate controls that must never remain in provider output.
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")

_PH_TOKEN_RE = re.compile(r"\[\[PH_\d+\]\]")
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_USER_UUID_RE = re.compile(
    r"\{user:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}"
)
_URL_RE = re.compile(r"https?://[^\s<>()]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,}")
_DISCORD_CUSTOM_EMOTE_RE = re.compile(r"<a?:[A-Za-z0-9_]{1,64}:[0-9]{1,32}>")
_STRUCTURED_TAG_RE = re.compile(
    r"<@[!&]?[0-9]{1,32}>|<#[0-9]{1,32}>|<t:[0-9]+(?::[A-Za-z])?>|<@[UW][A-Z0-9]{2,32}>|<#[C][A-Z0-9]{2,32}(?:\|[^>\s]+)?>"
)
_LEADING_COMMAND_RE = re.compile(r"^(?P<cmd>[!/][A-Za-z0-9_-]{1,32})(?=\s|$)")
_MENTION_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[\"'.,]))@[A-Za-z0-9_.-]{2,32}\b")
_CHANNEL_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[\"'.,]))#[A-Za-z0-9_-]{2,32}\b")
_SHORTCODE_EMOTE_RE = re.compile(r":[A-Za-z0-9_+-]{2,40}:")
_ASCII_EMOTICON_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\[\"']))(?:"
    r"¯\\_\(ツ\)_/¯"
    r"|:\'\(?|:-?[)D(/\\pPoO0*]"
    r"|;-?[)pPD]"
    r"|</?3"
    r"|[xX]D"
    r"|[oO]_[oO]"
    r"|\^_\^"
    r"|T_T"
    r"|>_<"
    r")(?=$|[\s)\].,!?\"'])"
)
_WORD_BOUNDED_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[\"']))([^\s(\[\"'.,!?]+)(?=$|[\s)\].,!?\"'])")


@dataclass(frozen=True, slots=True)
class MaskConfig:
    """Feature switches controlling which platform code categories are masked."""

    mask_code: bool = True
    mask_user_tokens: bool = True
    mask_urls_and_emails: bool = True
    mask_structured_tags: bool = True
    mask_commands: bool = True
    mask_mentions_and_channels: bool = True
    mask_emotes: bool = True
    mask_emoticons: bool = True
    custom_emotes: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class PlaceholderEntry:
    """Mapping from deterministic placeholder token to original platform text."""

    token: str
    kind: str
    original: str


@dataclass(frozen=True, slots=True)
class MaskResult:
    """Result of masking platform codes before sending text upstream."""

    masked_text: str
    entries: list[PlaceholderEntry]

    @property
    def safe_placeholders(self) -> list[dict[str, str]]:
        """Metadata-only view `{token, kind}` safe for third-party APIs and LLMs."""
        return [{"token": entry.token, "kind": entry.kind} for entry in self.entries]


def _overlaps(occupied: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(not (end <= s or start >= e) for s, e in occupied)


def mask_platform_codes(text: str, config: MaskConfig | None = None) -> MaskResult:
    """Replace recognized platform codes with deterministic `[[PH_n]]` placeholders."""
    cfg = config or MaskConfig()
    occupied: list[tuple[int, int]] = []
    accepted: list[tuple[int, int, str]] = []

    def reserve(pattern: re.Pattern[str], kind: str) -> None:
        for match in pattern.finditer(text):
            start, end = match.span()
            if end <= start or _overlaps(occupied, start, end):
                continue
            fragment = text[start:end]
            if fragment.lower() in _MASS_MENTIONS:
                continue
            occupied.append((start, end))
            accepted.append((start, end, kind))

    if cfg.mask_code:
        reserve(_FENCED_CODE_RE, "code")
        reserve(_INLINE_CODE_RE, "code")
    if cfg.mask_user_tokens:
        reserve(_USER_UUID_RE, "user_token")
    if cfg.mask_urls_and_emails:
        reserve(_URL_RE, "url")
        reserve(_EMAIL_RE, "email")
    if cfg.mask_structured_tags:
        reserve(_DISCORD_CUSTOM_EMOTE_RE, "emote")
        reserve(_STRUCTURED_TAG_RE, "tag")
    if cfg.mask_commands:
        reserve(_LEADING_COMMAND_RE, "command")
    if cfg.mask_mentions_and_channels:
        reserve(_MENTION_RE, "mention")
        reserve(_CHANNEL_RE, "channel")
    if cfg.mask_emotes:
        reserve(_SHORTCODE_EMOTE_RE, "emote")
        emote_vocab = DEFAULT_CUSTOM_EMOTES | cfg.custom_emotes
        for match in _WORD_BOUNDED_RE.finditer(text):
            start, end = match.span(1)
            if end <= start or _overlaps(occupied, start, end):
                continue
            if text[start:end] in emote_vocab:
                occupied.append((start, end))
                accepted.append((start, end, "emote"))
    if cfg.mask_emoticons:
        reserve(_ASCII_EMOTICON_RE, "emoticon")

    if not accepted:
        return MaskResult(masked_text=text, entries=[])

    accepted.sort(key=lambda item: item[0])
    parts: list[str] = []
    entries: list[PlaceholderEntry] = []
    cursor = 0
    for idx, (start, end, kind) in enumerate(accepted):
        token = f"[[PH_{idx}]]"
        parts.append(text[cursor:start])
        parts.append(token)
        entries.append(PlaceholderEntry(token=token, kind=kind, original=text[start:end]))
        cursor = end
    parts.append(text[cursor:])
    return MaskResult(masked_text="".join(parts), entries=entries)


def has_translatable_content(result: MaskResult) -> bool:
    """Return `True` if any non-whitespace prose remains outside placeholder tokens."""
    stripped = _PH_TOKEN_RE.sub("", result.masked_text).strip()
    return bool(stripped)


def restore_placeholders(
    translated_text: str,
    entries: list[PlaceholderEntry],
    *,
    sanitize_first: bool = True,
) -> str:
    """Sanitize untrusted translation output FIRST, then restore placeholders in one pass."""
    base = _BIDI_RE.sub("", sanitize_user_text(translated_text)) if sanitize_first else translated_text
    if not entries:
        return base
    mapping = {entry.token: entry.original for entry in entries}
    return _PH_TOKEN_RE.sub(lambda m: mapping.get(m.group(0), m.group(0)), base)
