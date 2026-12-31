"""AI insights read service backed by `ai_insights` (`004_add_missing_tables.sql`)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from services.errors import not_found
from services.schema import bind_ai_insights_tables


@dataclass(slots=True, frozen=True)
class AIInsightDTO:
    """Wire DTO for one `ai_insights` row (matches `AdminAIInsights.jsx`)."""

    id: int
    communityId: str
    type: str
    title: str
    content: str
    summary: str
    metadata: dict[str, Any] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    confidenceScore: float | None = None
    priority: str = "normal"
    status: str = "active"
    created_at: str | None = None
    expires_at: str | None = None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _to_dto(row: Any, public_community_id: str) -> AIInsightDTO:
    summary = str(row.summary or "")
    metadata = row.metadata if isinstance(row.metadata, dict) else {}
    data = row.data if isinstance(row.data, dict) else {}
    confidence = float(row.confidence_score) if row.confidence_score is not None else None
    return AIInsightDTO(
        id=int(row.id),
        communityId=public_community_id,
        type=str(row.insight_type),
        title=str(row.title or "Untitled Insight"),
        content=summary,
        summary=summary,
        metadata=metadata,
        data=data,
        confidenceScore=confidence,
        priority=str(row.priority or "normal"),
        status=str(row.status or "active"),
        created_at=_iso(row.created_at),
        expires_at=_iso(row.expires_at),
    )


def _list_insights_sync(
    dal: Any,
    community_id: int,
    public_community_id: str,
    *,
    insight_type: str | None,
    status: str | None,
    limit: int,
    offset: int,
) -> list[AIInsightDTO]:
    bind_ai_insights_tables(dal)
    tbl = dal.ai_insights
    query = tbl.community_id == community_id
    if insight_type and insight_type != "all":
        query &= tbl.insight_type == insight_type
    if status and status != "all":
        query &= tbl.status == status
    rows = dal(query).select(orderby=~tbl.created_at | ~tbl.id, limitby=(offset, offset + limit))
    return [_to_dto(r, public_community_id) for r in rows]


async def list_insights(
    dal: Any,
    *,
    community_id: int,
    public_community_id: str,
    insight_type: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[AIInsightDTO]:
    """List AI insights for `community_id`, optionally filtered by type/status."""
    bounded_limit = max(1, min(200, limit))
    bounded_offset = max(0, offset)
    return await asyncio.to_thread(
        _list_insights_sync,
        dal,
        community_id,
        public_community_id,
        insight_type=insight_type,
        status=status,
        limit=bounded_limit,
        offset=bounded_offset,
    )


def _get_insight_sync(
    dal: Any, community_id: int, public_community_id: str, insight_id: int
) -> AIInsightDTO:
    bind_ai_insights_tables(dal)
    tbl = dal.ai_insights
    row = dal((tbl.id == insight_id) & (tbl.community_id == community_id)).select().first()
    if row is None:
        raise not_found("AI insight not found")
    return _to_dto(row, public_community_id)


async def get_insight(
    dal: Any, *, community_id: int, public_community_id: str, insight_id: int
) -> AIInsightDTO:
    """Return one AI insight scoped to `community_id` (404 when absent or foreign)."""
    return await asyncio.to_thread(
        _get_insight_sync, dal, community_id, public_community_id, insight_id
    )
