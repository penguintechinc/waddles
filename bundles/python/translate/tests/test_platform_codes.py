"""Unit tests for platform-code masking, safe placeholder metadata, and restoration."""

from __future__ import annotations

from platform_codes import (
    MaskConfig,
    has_translatable_content,
    mask_platform_codes,
    restore_placeholders,
)


def test_masks_mentions_user_tokens_emotes_emoticons_urls_and_code_without_leaking_originals() -> None:
    raw = (
        "Hey @alice_real and {user:11111111-1111-1111-1111-111111111111} "
        ":kappa: PogChamp :) check https://example.com/a?b=1 and `fmt()`"
    )
    res = mask_platform_codes(raw)
    assert "@alice_real" not in res.masked_text
    assert "11111111-1111-1111-1111-111111111111" not in res.masked_text
    assert ":kappa:" not in res.masked_text
    assert "PogChamp" not in res.masked_text
    assert ":)" not in res.masked_text
    assert "https://example.com" not in res.masked_text
    assert "`fmt()`" not in res.masked_text

    # Safe placeholders contain ONLY token + kind, never raw usernames or values.
    for item in res.safe_placeholders:
        assert set(item.keys()) == {"token", "kind"}
        assert "alice" not in repr(item)
        assert "kappa" not in repr(item)

    assert len(res.entries) == 7
    assert has_translatable_content(res) is True

    # Simulate translated text reordering two placeholders cleanly.
    translated = f"Oye {res.entries[1].token} y {res.entries[2].token} mire {res.entries[5].token} {res.entries[4].token} {res.entries[6].token} {res.entries[3].token} {res.entries[0].token}"
    restored = restore_placeholders(translated, res.entries)
    assert "@alice_real" in restored
    assert "{user:11111111-1111-1111-1111-111111111111}" in restored
    assert ":kappa:" in restored
    assert "PogChamp" in restored
    assert ":)" in restored
    assert "https://example.com/a?b=1" in restored
    assert "`fmt()`" in restored


def test_prose_times_like_10_30_are_not_mistaken_for_emoticons() -> None:
    res = mask_platform_codes("Meeting starts at 10:30 today")
    assert res.masked_text == "Meeting starts at 10:30 today"
    assert res.entries == []


def test_custom_channel_emotes_and_placeholders_only_detection() -> None:
    cfg = MaskConfig(custom_emotes=frozenset({"waddleWave", "bongoTap"}))
    only_emotes = mask_platform_codes(":kappa: waddleWave :)", cfg)
    assert has_translatable_content(only_emotes) is False
    assert only_emotes.masked_text == "[[PH_0]] [[PH_1]] [[PH_2]]"


def test_mass_mentions_stay_unmasked_and_sanitized_before_restoration() -> None:
    res = mask_platform_codes("Alert @everyone and @alice")
    # @everyone is NOT masked so sanitize_user_text neutralizes it; @alice IS masked.
    assert "@everyone" in res.masked_text
    assert "@alice" not in res.masked_text

    untrusted_llm_output = "Alerta @everyone \u202e{user:forged} [[PH_0]]"
    restored = restore_placeholders(untrusted_llm_output, res.entries)
    assert "@\u200beveryone" in restored
    assert "\\{user:forged\\}" in restored
    assert "\u202e" not in restored
    assert "@alice" in restored
