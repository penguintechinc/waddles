"""Community security config, blocked words, warnings, and moderation logs.

Storage:
- `community_moderation_config` (`alembic/versions/0008_moderation_config.py`):
  `enabled_categories` is JSONB with no array CHECK constraint. Legacy rows may store a
  JSON list of category names; this service reads both list and dict shapes and writes
  `{"categories": [...], "securityConfig": {...}, "blockedWords": [...]}` so existing
  category toggles are preserved without requiring a new migration.
- Warnings / moderation logs: read from `music_moderation_log` (`072_music_station.sql`)
  and `audit_log` (`000_create_base_schema.sql`) scoped strictly to `community_id`.
  Empty tables return empty lists (zero mocks).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from services.errors import bad_request, conflict, not_found
from services.schema import bind_community_security_tables

logger = logging.getLogger(__name__)

VALID_FILTER_ACTIONS: Final = frozenset({"warn", "delete", "timeout"})

DEFAULT_SECURITY_CONFIG: dict[str, Any] = {
    "spamDetectionEnabled": False,
    "autoDeleteSpam": False,
    "contentFilterEnabled": False,
    "use_default_profanity_list": False,
    "filterCaseSensitive": False,
    "filterAction": "warn",
}


@dataclass(slots=True, frozen=True)
class SecurityConfigDTO:
    """Wire DTO for `GET/PUT .../security/config`."""

    spamDetectionEnabled: bool
    autoDeleteSpam: bool
    contentFilterEnabled: bool
    use_default_profanity_list: bool
    filterCaseSensitive: bool
    filterAction: str
    enabledCategories: list[str]


@dataclass(slots=True, frozen=True)
class BlockedWordDTO:
    """One blocked word/phrase entry stored in `community_moderation_config` JSONB."""

    id: int
    word: str
    reason: str
    createdAt: str
    updatedAt: str


@dataclass(slots=True, frozen=True)
class SecurityWarningDTO:
    """One warning record scoped to the community."""

    id: int
    userId: str | None
    reason: str
    count: int
    createdAt: str | None


@dataclass(slots=True, frozen=True)
class ModerationLogEntryDTO:
    """One moderation log entry scoped to the community."""

    id: int
    action: str
    userId: str | None
    status: str
    details: str
    createdAt: str | None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _unpack_blob(raw: Any) -> tuple[list[str], dict[str, Any], list[dict[str, Any]]]:
    """Read legacy list or structured dict from `community_moderation_config.enabled_categories`."""
    if isinstance(raw, list):
        cats = [str(c) for c in raw if isinstance(c, str)]
        return cats, dict(DEFAULT_SECURITY_CONFIG), []
    if isinstance(raw, dict):
        raw_cats = raw.get("categories")
        cats = (
            [str(c) for c in raw_cats if isinstance(c, str)] if isinstance(raw_cats, list) else []
        )
        raw_cfg = raw.get("securityConfig")
        cfg = dict(DEFAULT_SECURITY_CONFIG)
        if isinstance(raw_cfg, dict):
            cfg.update({k: v for k, v in raw_cfg.items() if k in DEFAULT_SECURITY_CONFIG})
        raw_words = raw.get("blockedWords")
        words = [w for w in raw_words if isinstance(w, dict)] if isinstance(raw_words, list) else []
        return cats, cfg, words
    return [], dict(DEFAULT_SECURITY_CONFIG), []


def _load_blob_sync(
    dal: Any, community_id: int
) -> tuple[list[str], dict[str, Any], list[dict[str, Any]], bool]:
    bind_community_security_tables(dal)
    tbl = dal.community_moderation_config
    row = dal(tbl.community_id == community_id).select().first()
    if row is None:
        return [], dict(DEFAULT_SECURITY_CONFIG), [], False
    cats, cfg, words = _unpack_blob(row.enabled_categories)
    return cats, cfg, words, True


def _save_blob_sync(
    dal: Any,
    community_id: int,
    cats: list[str],
    cfg: dict[str, Any],
    words: list[dict[str, Any]],
    exists: bool,
) -> None:
    bind_community_security_tables(dal)
    tbl = dal.community_moderation_config
    now = datetime.now(UTC)
    payload = {
        "categories": cats,
        "securityConfig": cfg,
        "blockedWords": words,
    }
    if exists:
        dal(tbl.community_id == community_id).update(enabled_categories=payload, updated_at=now)
    else:
        tbl.insert(
            community_id=community_id,
            enabled_categories=payload,
            created_at=now,
            updated_at=now,
        )
    dal.commit()


def _config_dto(cats: list[str], cfg: dict[str, Any]) -> SecurityConfigDTO:
    action = str(cfg.get("filterAction") or "warn")
    if action not in VALID_FILTER_ACTIONS:
        action = "warn"
    return SecurityConfigDTO(
        spamDetectionEnabled=bool(cfg.get("spamDetectionEnabled", False)),
        autoDeleteSpam=bool(cfg.get("autoDeleteSpam", False)),
        contentFilterEnabled=bool(cfg.get("contentFilterEnabled", False)),
        use_default_profanity_list=bool(cfg.get("use_default_profanity_list", False)),
        filterCaseSensitive=bool(cfg.get("filterCaseSensitive", False)),
        filterAction=action,
        enabledCategories=cats,
    )


def _word_dto(entry: dict[str, Any]) -> BlockedWordDTO:
    now_iso = datetime.now(UTC).isoformat()
    return BlockedWordDTO(
        id=int(entry.get("id", 0)),
        word=str(entry.get("word") or ""),
        reason=str(entry.get("reason") or "User blocked"),
        createdAt=str(entry.get("createdAt") or now_iso),
        updatedAt=str(entry.get("updatedAt") or entry.get("createdAt") or now_iso),
    )


async def get_security_config(dal: Any, *, community_id: int) -> SecurityConfigDTO:
    """Return security configuration defaults or persisted settings for `community_id`."""
    cats, cfg, _words, _exists = await asyncio.to_thread(_load_blob_sync, dal, community_id)
    return _config_dto(cats, cfg)


def _update_config_sync(dal: Any, community_id: int, updates: dict[str, Any]) -> SecurityConfigDTO:
    cats, cfg, words, exists = _load_blob_sync(dal, community_id)
    if "enabledCategories" in updates and isinstance(updates["enabledCategories"], list):
        cats = [str(c).strip() for c in updates["enabledCategories"] if str(c).strip()]
    for key in DEFAULT_SECURITY_CONFIG:
        if key in updates and updates[key] is not None:
            cfg[key] = updates[key]
    _save_blob_sync(dal, community_id, cats, cfg, words, exists)
    return _config_dto(cats, cfg)


async def update_security_config(
    dal: Any, *, community_id: int, updates: dict[str, Any]
) -> SecurityConfigDTO:
    """Persist security configuration updates inside `community_moderation_config` JSONB."""
    if "filterAction" in updates and updates["filterAction"] is not None:
        action = str(updates["filterAction"]).strip().lower()
        if action not in VALID_FILTER_ACTIONS:
            allowed = ", ".join(sorted(VALID_FILTER_ACTIONS))
            raise bad_request(f"filterAction must be one of: {allowed}")
        updates["filterAction"] = action
    return await asyncio.to_thread(_update_config_sync, dal, community_id, updates)


async def list_blocked_words(dal: Any, *, community_id: int) -> list[BlockedWordDTO]:
    """Return all blocked words configured for `community_id`."""
    _cats, _cfg, words, _exists = await asyncio.to_thread(_load_blob_sync, dal, community_id)
    return [_word_dto(w) for w in words]


def _add_word_sync(dal: Any, community_id: int, *, word: str, reason: str) -> BlockedWordDTO:
    cats, cfg, words, exists = _load_blob_sync(dal, community_id)
    lowered = word.lower()
    if any(str(w.get("word") or "").lower() == lowered for w in words):
        raise conflict("That word is already on the block list")
    next_id = max((int(w.get("id", 0)) for w in words), default=0) + 1
    now_iso = datetime.now(UTC).isoformat()
    entry: dict[str, Any] = {
        "id": next_id,
        "word": word,
        "reason": reason,
        "createdAt": now_iso,
        "updatedAt": now_iso,
    }
    words.append(entry)
    _save_blob_sync(dal, community_id, cats, cfg, words, exists)
    return _word_dto(entry)


async def add_blocked_word(
    dal: Any, *, community_id: int, word: str, reason: str = "User blocked"
) -> BlockedWordDTO:
    """Add a blocked word/phrase to `community_id`."""
    clean_word = (word or "").strip()
    if not clean_word:
        raise bad_request("word is required")
    if len(clean_word) > 200:
        raise bad_request("word must be 200 characters or fewer")
    clean_reason = (reason or "User blocked").strip()[:500] or "User blocked"
    return await asyncio.to_thread(
        _add_word_sync, dal, community_id, word=clean_word, reason=clean_reason
    )


def _update_word_sync(
    dal: Any, community_id: int, word_id: int, *, word: str | None, reason: str | None
) -> BlockedWordDTO:
    cats, cfg, words, exists = _load_blob_sync(dal, community_id)
    for entry in words:
        if int(entry.get("id", 0)) == word_id:
            if word is not None:
                lowered = word.lower()
                if any(
                    int(other.get("id", 0)) != word_id
                    and str(other.get("word") or "").lower() == lowered
                    for other in words
                ):
                    raise conflict("That word is already on the block list")
                entry["word"] = word
            if reason is not None:
                entry["reason"] = reason
            entry["updatedAt"] = datetime.now(UTC).isoformat()
            _save_blob_sync(dal, community_id, cats, cfg, words, exists)
            return _word_dto(entry)
    raise not_found("Blocked word not found")


async def update_blocked_word(
    dal: Any,
    *,
    community_id: int,
    word_id: int,
    word: str | None = None,
    reason: str | None = None,
) -> BlockedWordDTO:
    """Update a blocked word entry belonging to `community_id`."""
    clean_word = word.strip() if word is not None else None
    if clean_word is not None and (not clean_word or len(clean_word) > 200):
        raise bad_request("word must be 1..200 characters")
    clean_reason = reason.strip()[:500] if reason is not None else None
    if clean_word is None and clean_reason is None:
        raise bad_request("No updates provided")
    return await asyncio.to_thread(
        _update_word_sync, dal, community_id, word_id, word=clean_word, reason=clean_reason
    )


def _delete_word_sync(dal: Any, community_id: int, word_id: int) -> None:
    cats, cfg, words, exists = _load_blob_sync(dal, community_id)
    remaining = [w for w in words if int(w.get("id", 0)) != word_id]
    if len(remaining) == len(words):
        raise not_found("Blocked word not found")
    _save_blob_sync(dal, community_id, cats, cfg, remaining, exists)


async def delete_blocked_word(dal: Any, *, community_id: int, word_id: int) -> None:
    """Delete a blocked word entry belonging to `community_id`."""
    await asyncio.to_thread(_delete_word_sync, dal, community_id, word_id)


def _list_warnings_sync(dal: Any, community_id: int, *, limit: int) -> list[SecurityWarningDTO]:
    bind_community_security_tables(dal)
    tbl = dal.audit_log
    rows = dal((tbl.target_type == "community") & (tbl.target_id == str(community_id))).select(
        orderby=~tbl.created_at | ~tbl.id, limitby=(0, limit)
    )
    warnings: list[SecurityWarningDTO] = []
    for row in rows:
        action = str(row.action or "")
        if "warn" not in action.lower() and "violation" not in action.lower():
            continue
        details = row.details if isinstance(row.details, dict) else {}
        warnings.append(
            SecurityWarningDTO(
                id=int(row.id),
                userId=str(row.user_id) if row.user_id is not None else None,
                reason=str(details.get("reason") or action),
                count=int(details.get("count") or 1),
                createdAt=_iso(row.created_at),
            )
        )
    return warnings


async def list_warnings(
    dal: Any, *, community_id: int, limit: int = 50
) -> list[SecurityWarningDTO]:
    """Return community-scoped warning entries recorded in `audit_log` (empty list if none)."""
    bounded = max(1, min(200, limit))
    return await asyncio.to_thread(_list_warnings_sync, dal, community_id, limit=bounded)


def _list_moderation_log_sync(
    dal: Any, community_id: int, *, limit: int
) -> list[ModerationLogEntryDTO]:
    bind_community_security_tables(dal)
    entries: list[ModerationLogEntryDTO] = []

    ml = dal.music_moderation_log
    music_rows = dal(ml.community_id == community_id).select(
        orderby=~ml.created_at | ~ml.id, limitby=(0, limit)
    )
    for row in music_rows:
        entries.append(
            ModerationLogEntryDTO(
                id=int(row.id),
                action=str(row.action or "moderation"),
                userId=str(row.actor_user_id) if row.actor_user_id is not None else None,
                status="success",
                details=str(row.reason or ""),
                createdAt=_iso(row.created_at),
            )
        )

    al = dal.audit_log
    audit_rows = dal((al.target_type == "community") & (al.target_id == str(community_id))).select(
        orderby=~al.created_at | ~al.id, limitby=(0, limit)
    )
    for row in audit_rows:
        details = row.details if isinstance(row.details, dict) else {}
        entries.append(
            ModerationLogEntryDTO(
                id=int(row.id),
                action=str(row.action or "action"),
                userId=str(row.user_id) if row.user_id is not None else None,
                status=str(details.get("status") or "success"),
                details=str(details.get("reason") or details.get("details") or ""),
                createdAt=_iso(row.created_at),
            )
        )

    entries.sort(key=lambda e: e.createdAt or "", reverse=True)
    return entries[:limit]


async def list_moderation_log(
    dal: Any, *, community_id: int, limit: int = 50
) -> list[ModerationLogEntryDTO]:
    """Return community-scoped moderation log entries from `music_moderation_log` + `audit_log`."""
    bounded = max(1, min(200, limit))
    return await asyncio.to_thread(_list_moderation_log_sync, dal, community_id, limit=bounded)
