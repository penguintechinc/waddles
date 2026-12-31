"""v1 `ai_insights` blueprint -- read AI-generated insights for a community."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from flask_core.tenancy import tenant_middleware
from quart import Blueprint, current_app, request
from quart_schema import validate_response

from services import ai_insights_service as svc
from services.community_common import api_error
from services.community_public_id import lookup_public_id
from services.errors import ApiError
from services.route_guards import community_admin_guard

logger = logging.getLogger(__name__)

ai_insights_bp = Blueprint("v1_ai_insights", __name__, url_prefix="/api/v1/admin")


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
class AIInsightsListResponse:
    """Response DTO for `GET .../ai-insights`."""

    success: bool
    insights: list[svc.AIInsightDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class AIInsightResponse:
    """Response DTO for `GET .../ai-insights/<insight_id>`."""

    success: bool
    insight: svc.AIInsightDTO


@ai_insights_bp.route("/<cuuid:community_id>/ai-insights", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(AIInsightsListResponse)
async def list_ai_insights(community_id: int) -> AIInsightsListResponse:
    """List AI insights for a community (empty list when none exist)."""
    public_id = await lookup_public_id(community_id)
    insight_type = request.args.get("type")
    status = request.args.get("status")
    limit = _int_param("limit", 50, minimum=1, maximum=200)
    offset = _int_param("offset", 0, minimum=0, maximum=100_000)
    insights = await svc.list_insights(
        current_app.config["dal"],
        community_id=community_id,
        public_community_id=public_id,
        insight_type=insight_type,
        status=status,
        limit=limit,
        offset=offset,
    )
    return AIInsightsListResponse(success=True, insights=insights)


@ai_insights_bp.route("/<cuuid:community_id>/ai-insights/<int:insight_id>", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(AIInsightResponse)
async def get_ai_insight(
    community_id: int, insight_id: int
) -> AIInsightResponse | tuple[dict[str, Any], int]:
    """Fetch one AI insight belonging to a community."""
    try:
        public_id = await lookup_public_id(community_id)
        insight = await svc.get_insight(
            current_app.config["dal"],
            community_id=community_id,
            public_community_id=public_id,
            insight_id=insight_id,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return api_error(exc.message, status_code=exc.status_code, code=exc.code)
    return AIInsightResponse(success=True, insight=insight)


BLUEPRINTS: list[Blueprint] = [ai_insights_bp]
