"""v1 `bot_detection` blueprint -- community bot detections, score, suspected bots, review."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from flask_core.tenancy import tenant_middleware
from quart import Blueprint, current_app, request
from quart_schema import validate_request, validate_response

from services import bot_detection_service as svc
from services.community_common import api_error
from services.current_user import get_optional_current_user_id
from services.errors import ApiError
from services.route_guards import community_admin_guard

logger = logging.getLogger(__name__)

bot_detection_bp = Blueprint("v1_bot_detection", __name__, url_prefix="/api/v1/admin")


def _err(exc: ApiError) -> tuple[dict[str, Any], int]:
    return api_error(exc.message, status_code=exc.status_code, code=exc.code)


def _int_param(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = request.args.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        logger.debug("invalid integer query param, using default: %s", type(exc).__name__)
        return default
    return max(minimum, min(maximum, value))


@dataclass(slots=True, frozen=True)
class BotDetectionsResponse:
    """Response DTO for `GET .../bot-detection`."""

    success: bool
    detections: list[svc.BotDetectionItemDTO] = field(default_factory=list)
    pagination: svc.PaginationDTO = field(
        default_factory=lambda: svc.PaginationDTO(page=1, limit=25, total=0, totalPages=0)
    )


@dataclass(slots=True, frozen=True)
class BotScoreResponse:
    """Response DTO for `GET .../bot-score`."""

    success: bool
    botScore: svc.BotScoreDTO


@dataclass(slots=True, frozen=True)
class SuspectedBotsResponse:
    """Response DTO for `GET .../suspected-bots`."""

    success: bool
    suspectedBots: list[svc.SuspectedBotDTO] = field(default_factory=list)
    pagination: svc.PaginationDTO = field(
        default_factory=lambda: svc.PaginationDTO(page=1, limit=25, total=0, totalPages=0)
    )


@dataclass(slots=True, frozen=True)
class ReviewBotDetectionRequest:
    """Request DTO for `POST .../bot-detection/<result_id>/review`."""

    action: str
    notes: str = ""


@dataclass(slots=True, frozen=True)
class BotDetectionDetailResponse:
    """Response DTO for review / mark-reviewed mutations."""

    success: bool
    detection: svc.BotDetectionItemDTO


@bot_detection_bp.route("/<cuuid:community_id>/bot-detection", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(BotDetectionsResponse)
async def get_bot_detections(
    community_id: int,
) -> BotDetectionsResponse | tuple[dict[str, Any], int]:
    """List paginated bot-detection results for a community."""
    page = _int_param("page", 1, minimum=1, maximum=10_000)
    limit = _int_param("limit", 25, minimum=1, maximum=200)
    status = request.args.get("status", "all")
    min_confidence = _int_param("minConfidence", 0, minimum=0, maximum=100)
    detections, pagination = await svc.list_bot_detections(
        current_app.config["dal"],
        community_id=community_id,
        page=page,
        limit=limit,
        status=status,
        min_confidence=min_confidence,
    )
    return BotDetectionsResponse(success=True, detections=detections, pagination=pagination)


@bot_detection_bp.route("/<cuuid:community_id>/bot-score", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(BotScoreResponse)
async def get_community_bot_score(community_id: int) -> BotScoreResponse:
    """Return the community's stored bot-score snapshot (or `isCalculated=False`)."""
    score = await svc.get_bot_score(current_app.config["dal"], community_id=community_id)
    return BotScoreResponse(success=True, botScore=score)


@bot_detection_bp.route("/<cuuid:community_id>/suspected-bots", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(SuspectedBotsResponse)
async def get_suspected_bots(community_id: int) -> SuspectedBotsResponse:
    """List suspected bot rows from `analytics_suspected_bots`."""
    page = _int_param("page", 1, minimum=1, maximum=10_000)
    limit = _int_param("limit", 25, minimum=1, maximum=200)
    min_confidence = _int_param("minConfidence", 0, minimum=0, maximum=100)
    items, pagination = await svc.list_suspected_bots(
        current_app.config["dal"],
        community_id=community_id,
        page=page,
        limit=limit,
        min_confidence=min_confidence,
    )
    return SuspectedBotsResponse(success=True, suspectedBots=items, pagination=pagination)


@bot_detection_bp.route(
    "/<cuuid:community_id>/bot-detection/<int:result_id>/review", methods=["POST"]
)
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(ReviewBotDetectionRequest)
@validate_response(BotDetectionDetailResponse)
async def review_bot_detection(
    data: ReviewBotDetectionRequest, community_id: int, result_id: int
) -> BotDetectionDetailResponse | tuple[dict[str, Any], int]:
    """Record an admin review action and notes on one bot-detection result."""
    reviewer_id = get_optional_current_user_id(request) or 0
    try:
        detection = await svc.review_detection(
            current_app.config["dal"],
            community_id=community_id,
            result_id=result_id,
            action=data.action,
            notes=data.notes,
            reviewer_id=reviewer_id,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return BotDetectionDetailResponse(success=True, detection=detection)


@bot_detection_bp.route(
    "/<cuuid:community_id>/bot-detection/<int:result_id>/mark-reviewed", methods=["POST"]
)
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(BotDetectionDetailResponse)
async def mark_bot_detection_reviewed(
    community_id: int, result_id: int
) -> BotDetectionDetailResponse | tuple[dict[str, Any], int]:
    """Mark one bot-detection result as reviewed without changing action/notes."""
    reviewer_id = get_optional_current_user_id(request) or 0
    try:
        detection = await svc.mark_detection_reviewed(
            current_app.config["dal"],
            community_id=community_id,
            result_id=result_id,
            reviewer_id=reviewer_id,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return BotDetectionDetailResponse(success=True, detection=detection)


BLUEPRINTS: list[Blueprint] = [bot_detection_bp]
