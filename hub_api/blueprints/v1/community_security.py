"""v1 `community_security` blueprint -- config, blocked words, warnings, moderation log."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from flask_core.tenancy import tenant_middleware
from quart import Blueprint, current_app, request
from quart_schema import validate_request, validate_response

from services import community_security_service as svc
from services.community_common import api_error
from services.errors import ApiError
from services.route_guards import community_admin_guard

logger = logging.getLogger(__name__)

security_bp = Blueprint("v1_community_security", __name__, url_prefix="/api/v1/admin")


def _err(exc: ApiError) -> tuple[dict[str, Any], int]:
    return api_error(exc.message, status_code=exc.status_code, code=exc.code)


def _limit_param(default: int = 50) -> int:
    raw = request.args.get("limit")
    if raw is None:
        return default
    try:
        return max(1, min(200, int(raw)))
    except ValueError as exc:
        logger.debug("invalid integer query param, using default: %s", type(exc).__name__)
        return default


@dataclass(slots=True, frozen=True)
class SecurityConfigResponse:
    """Response DTO for `GET/PUT .../security/config`."""

    success: bool
    data: svc.SecurityConfigDTO


@dataclass(slots=True, frozen=True)
class UpdateSecurityConfigRequest:
    """Request DTO for `PUT .../security/config`."""

    spamDetectionEnabled: bool | None = None
    autoDeleteSpam: bool | None = None
    contentFilterEnabled: bool | None = None
    use_default_profanity_list: bool | None = None
    filterCaseSensitive: bool | None = None
    filterAction: str | None = None
    enabledCategories: list[str] | None = None


@dataclass(slots=True, frozen=True)
class BlockedWordsResponse:
    """Response DTO for `GET .../security/blocked-words`."""

    success: bool
    data: list[svc.BlockedWordDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class BlockedWordResponse:
    """Response DTO for create/update blocked-word endpoints."""

    success: bool
    data: svc.BlockedWordDTO


@dataclass(slots=True, frozen=True)
class AddBlockedWordRequest:
    """Request DTO for `POST .../security/blocked-words`."""

    word: str
    reason: str = "User blocked"


@dataclass(slots=True, frozen=True)
class UpdateBlockedWordRequest:
    """Request DTO for `PUT .../security/blocked-words/<word_id>`."""

    word: str | None = None
    reason: str | None = None


@dataclass(slots=True, frozen=True)
class SecurityMessageResponse:
    """Response DTO for delete endpoints."""

    success: bool
    message: str


@dataclass(slots=True, frozen=True)
class WarningsResponse:
    """Response DTO for `GET .../security/warnings`."""

    success: bool
    data: list[svc.SecurityWarningDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class ModerationLogResponse:
    """Response DTO for `GET .../security/moderation-log`."""

    success: bool
    data: list[svc.ModerationLogEntryDTO] = field(default_factory=list)


@security_bp.route("/<cuuid:community_id>/security/config", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(SecurityConfigResponse)
async def get_security_config(community_id: int) -> SecurityConfigResponse:
    """Return community security and content-filtering configuration."""
    cfg = await svc.get_security_config(current_app.config["dal"], community_id=community_id)
    return SecurityConfigResponse(success=True, data=cfg)


@security_bp.route("/<cuuid:community_id>/security/config", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(UpdateSecurityConfigRequest)
@validate_response(SecurityConfigResponse)
async def update_security_config(
    data: UpdateSecurityConfigRequest, community_id: int
) -> SecurityConfigResponse | tuple[dict[str, Any], int]:
    """Persist community security configuration updates."""
    updates: dict[str, Any] = {
        "spamDetectionEnabled": data.spamDetectionEnabled,
        "autoDeleteSpam": data.autoDeleteSpam,
        "contentFilterEnabled": data.contentFilterEnabled,
        "use_default_profanity_list": data.use_default_profanity_list,
        "filterCaseSensitive": data.filterCaseSensitive,
        "filterAction": data.filterAction,
        "enabledCategories": data.enabledCategories,
    }
    try:
        cfg = await svc.update_security_config(
            current_app.config["dal"], community_id=community_id, updates=updates
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return SecurityConfigResponse(success=True, data=cfg)


@security_bp.route("/<cuuid:community_id>/security/blocked-words", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(BlockedWordsResponse)
async def get_blocked_words(community_id: int) -> BlockedWordsResponse:
    """List blocked words for a community."""
    words = await svc.list_blocked_words(current_app.config["dal"], community_id=community_id)
    return BlockedWordsResponse(success=True, data=words)


@security_bp.route("/<cuuid:community_id>/security/blocked-words", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(AddBlockedWordRequest)
@validate_response(BlockedWordResponse, 201)
async def add_blocked_word(
    data: AddBlockedWordRequest, community_id: int
) -> tuple[BlockedWordResponse, int] | tuple[dict[str, Any], int]:
    """Add a blocked word/phrase to a community."""
    try:
        entry = await svc.add_blocked_word(
            current_app.config["dal"],
            community_id=community_id,
            word=data.word,
            reason=data.reason,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return BlockedWordResponse(success=True, data=entry), 201


@security_bp.route("/<cuuid:community_id>/security/blocked-words/<int:word_id>", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(UpdateBlockedWordRequest)
@validate_response(BlockedWordResponse)
async def update_blocked_word(
    data: UpdateBlockedWordRequest, community_id: int, word_id: int
) -> BlockedWordResponse | tuple[dict[str, Any], int]:
    """Update a blocked word/phrase entry."""
    try:
        entry = await svc.update_blocked_word(
            current_app.config["dal"],
            community_id=community_id,
            word_id=word_id,
            word=data.word,
            reason=data.reason,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return BlockedWordResponse(success=True, data=entry)


@security_bp.route("/<cuuid:community_id>/security/blocked-words/<int:word_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(SecurityMessageResponse)
async def delete_blocked_word(
    community_id: int, word_id: int
) -> SecurityMessageResponse | tuple[dict[str, Any], int]:
    """Remove a blocked word/phrase entry."""
    try:
        await svc.delete_blocked_word(
            current_app.config["dal"], community_id=community_id, word_id=word_id
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return SecurityMessageResponse(success=True, message="Blocked word removed")


@security_bp.route("/<cuuid:community_id>/security/warnings", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(WarningsResponse)
async def get_security_warnings(community_id: int) -> WarningsResponse:
    """List recent community-scoped warning entries."""
    warnings = await svc.list_warnings(
        current_app.config["dal"], community_id=community_id, limit=_limit_param()
    )
    return WarningsResponse(success=True, data=warnings)


@security_bp.route("/<cuuid:community_id>/security/moderation-log", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(ModerationLogResponse)
async def get_moderation_log(community_id: int) -> ModerationLogResponse:
    """List community-scoped moderation log entries."""
    entries = await svc.list_moderation_log(
        current_app.config["dal"], community_id=community_id, limit=_limit_param()
    )
    return ModerationLogResponse(success=True, data=entries)


BLUEPRINTS: list[Blueprint] = [security_bp]
