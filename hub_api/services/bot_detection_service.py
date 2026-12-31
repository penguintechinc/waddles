"""Community bot-detection reads and review mutations.

Tables:
- `bot_detection_results` (`config/postgres/migrations/045_add_admin_feature_tables.sql`)
- `analytics_bot_scores` (`config/postgres/migrations/000_create_base_schema.sql`)
- `analytics_suspected_bots` (`config/postgres/migrations/000_create_base_schema.sql`)
- `analytics_fp.member_signals_daily` (`alembic/versions/0129_analytics_foundation.py`, optional)

Zero mock fallbacks: empty tables return empty lists and `isCalculated=False`.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from services.errors import bad_request, not_found
from services.schema import bind_bot_detection_tables
from services.sql_util import execute_positional

logger = logging.getLogger(__name__)

VALID_REVIEW_ACTIONS: Final = frozenset({"none", "monitor", "warn", "timeout", "ban"})


@dataclass(slots=True, frozen=True)
class PaginationDTO:
    """Pagination metadata matching `AdminBotDetection.jsx`."""

    page: int
    limit: int
    total: int
    totalPages: int


@dataclass(slots=True, frozen=True)
class BotDetectionItemDTO:
    """Wire DTO for one `bot_detection_results` row."""

    id: int
    userId: str | None
    username: str | None
    platform: str
    confidenceScore: int
    recommendedAction: str
    reasons: list[Any]
    signals: dict[str, Any] | None
    reviewed: bool
    reviewStatus: str
    reviewAction: str | None
    reviewNotes: str | None
    detectedAt: str | None
    reviewedAt: str | None


@dataclass(slots=True, frozen=True)
class BotScoreFactorsDTO:
    """Breakdown scores from `analytics_bot_scores`."""

    badActor: int
    reputation: int
    security: int
    aiBehavioral: int


@dataclass(slots=True, frozen=True)
class BotScoreStatsDTO:
    """Summary counts from `analytics_bot_scores`."""

    suspectedBotCount: int
    highConfidenceBotCount: int
    totalUsersAnalyzed: int


@dataclass(slots=True, frozen=True)
class BotScoreDTO:
    """Wire DTO for `GET .../bot-score` (`isCalculated=False` when no row exists)."""

    isCalculated: bool
    score: int | None = None
    grade: str | None = None
    factors: BotScoreFactorsDTO | None = None
    stats: BotScoreStatsDTO | None = None
    communitySizeCategory: str | None = None
    calculatedAt: str | None = None


@dataclass(slots=True, frozen=True)
class SuspectedBotDTO:
    """Wire DTO for one `analytics_suspected_bots` row."""

    id: int
    platform: str
    platformUserId: str
    username: str | None
    confidenceScore: int
    detectionReasons: list[Any] = field(default_factory=list)
    behavioralFlags: list[Any] = field(default_factory=list)
    aiAnalysis: str | None = None
    isConfirmedBot: bool = False
    isFalsePositive: bool = False
    firstDetectedAt: str | None = None
    lastActivityAt: str | None = None
    reviewedAt: str | None = None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _normalize_confidence_pct(raw: Any) -> int:
    """Normalize `DECIMAL(5,4)` (0..1) or percentage (0..100) into an integer 0..100."""
    try:
        value = float(raw or 0)
    except (TypeError, ValueError):
        return 0
    if 0.0 <= value <= 1.0:
        return round(value * 100)
    return max(0, min(100, round(value)))


def _is_missing_relation(exc: Exception) -> bool:
    code = getattr(exc, "pgcode", None)
    msg = str(exc).lower()
    return code in {"42P01", "3F000"} or "no such table" in msg or "no such schema" in msg


def _load_member_signals_sync(dal: Any, community_id: int) -> dict[str, dict[str, int]]:
    """Load latest per-user signal scores from `analytics_fp.member_signals_daily` (if present)."""
    try:
        rows = execute_positional(
            dal,
            """
            SELECT user_uuid, signal_code, score
            FROM analytics_fp.member_signals_daily
            WHERE community_id = $1
            ORDER BY day DESC
            LIMIT 500
            """,
            placeholders=[community_id],
        )
    except Exception as exc:  # noqa: BLE001 - optional analytics_fp schema
        try:
            dal.rollback()
        except Exception:  # noqa: BLE001 - best-effort rollback
            logger.debug("bot_signals_rollback_failed", exc_info=True)
        if _is_missing_relation(exc):
            return {}
        logger.warning("bot_signals_query_failed error_type=%s", type(exc).__name__)
        return {}
    by_user: dict[str, dict[str, int]] = {}
    for row in rows or []:
        user_key = str(row[0])
        bucket = by_user.setdefault(user_key, {})
        sig_key = f"signal_{int(row[1])}"
        if sig_key not in bucket:
            bucket[sig_key] = int(row[2] or 0)
    return by_user


def _lookup_user_uuids(dal: Any, user_ids: set[int]) -> dict[int, str]:
    if not user_ids or "hub_users" not in dal.tables or "uuid" not in dal.hub_users.fields:
        return {}
    rows = dal(dal.hub_users.id.belongs(sorted(user_ids))).select(
        dal.hub_users.id, dal.hub_users.uuid
    )
    return {int(r.id): str(r.uuid) for r in rows if r.uuid}


def _recommended_action(confidence_pct: int, existing_action: str | None) -> str:
    if existing_action:
        return str(existing_action)
    if confidence_pct >= 90:
        return "ban"
    if confidence_pct >= 75:
        return "timeout"
    if confidence_pct >= 60:
        return "warn"
    if confidence_pct >= 50:
        return "monitor"
    return "none"


def _list_detections_sync(
    dal: Any,
    community_id: int,
    *,
    page: int,
    limit: int,
    status: str,
    min_confidence: int,
) -> tuple[list[BotDetectionItemDTO], PaginationDTO]:
    bind_bot_detection_tables(dal)
    tbl = dal.bot_detection_results
    query = tbl.community_id == community_id
    norm_status = status.strip().lower()
    if norm_status in {"unreviewed", "pending"}:
        query &= tbl.review_status == "pending"
    elif norm_status == "reviewed":
        query &= tbl.review_status == "reviewed"
    elif norm_status == "dismissed":
        query &= tbl.review_status == "dismissed"

    rows = list(dal(query).select(orderby=~tbl.confidence | ~tbl.detected_at))
    filtered = [r for r in rows if _normalize_confidence_pct(r.confidence) >= min_confidence]
    total = len(filtered)
    total_pages = math.ceil(total / limit) if limit else 0
    offset = (page - 1) * limit
    page_rows = filtered[offset : offset + limit]

    user_ids = {int(r.user_id) for r in page_rows if r.user_id is not None}
    uuids = _lookup_user_uuids(dal, user_ids)
    signals_map = _load_member_signals_sync(dal, community_id)

    items: list[BotDetectionItemDTO] = []
    for row in page_rows:
        pct = _normalize_confidence_pct(row.confidence)
        user_uuid = uuids.get(int(row.user_id)) if row.user_id is not None else None
        raw_reasons = row.reasons if isinstance(row.reasons, list) else []
        signals = signals_map.get(user_uuid) if user_uuid else None
        review_status = str(row.review_status or "pending")
        items.append(
            BotDetectionItemDTO(
                id=int(row.id),
                userId=user_uuid,
                username=row.username,
                platform="community",
                confidenceScore=pct,
                recommendedAction=_recommended_action(pct, row.review_action),
                reasons=raw_reasons,
                signals=signals,
                reviewed=review_status in {"reviewed", "dismissed"},
                reviewStatus=review_status,
                reviewAction=row.review_action,
                reviewNotes=row.review_notes,
                detectedAt=_iso(row.detected_at),
                reviewedAt=_iso(row.reviewed_at),
            )
        )
    return items, PaginationDTO(page=page, limit=limit, total=total, totalPages=total_pages)


async def list_bot_detections(
    dal: Any,
    *,
    community_id: int,
    page: int,
    limit: int,
    status: str = "all",
    min_confidence: int = 0,
) -> tuple[list[BotDetectionItemDTO], PaginationDTO]:
    """Return paginated `bot_detection_results` enriched with `analytics_fp` signals if present."""
    return await asyncio.to_thread(
        _list_detections_sync,
        dal,
        community_id,
        page=page,
        limit=limit,
        status=status,
        min_confidence=min_confidence,
    )


def _get_bot_score_sync(dal: Any, community_id: int) -> BotScoreDTO:
    bind_bot_detection_tables(dal)
    row = dal(dal.analytics_bot_scores.community_id == community_id).select().first()
    if row is None:
        return BotScoreDTO(isCalculated=False)
    return BotScoreDTO(
        isCalculated=True,
        score=int(row.score),
        grade=str(row.grade),
        factors=BotScoreFactorsDTO(
            badActor=int(row.bad_actor_score or 0),
            reputation=int(row.reputation_score or 0),
            security=int(row.security_score or 0),
            aiBehavioral=int(row.ai_behavioral_score or 0),
        ),
        stats=BotScoreStatsDTO(
            suspectedBotCount=int(row.suspected_bot_count or 0),
            highConfidenceBotCount=int(row.high_confidence_bot_count or 0),
            totalUsersAnalyzed=int(row.total_users_analyzed or 0),
        ),
        communitySizeCategory=row.community_size_category,
        calculatedAt=_iso(row.calculated_at),
    )


async def get_bot_score(dal: Any, *, community_id: int) -> BotScoreDTO:
    """Return the community's `analytics_bot_scores` snapshot, or `isCalculated=False`."""
    return await asyncio.to_thread(_get_bot_score_sync, dal, community_id)


def _list_suspected_bots_sync(
    dal: Any, community_id: int, *, page: int, limit: int, min_confidence: int
) -> tuple[list[SuspectedBotDTO], PaginationDTO]:
    bind_bot_detection_tables(dal)
    tbl = dal.analytics_suspected_bots
    query = (tbl.community_id == community_id) & (tbl.confidence_score >= min_confidence)
    total = int(dal(query).count())
    total_pages = math.ceil(total / limit) if limit else 0
    offset = (page - 1) * limit
    rows = dal(query).select(
        orderby=~tbl.confidence_score | ~tbl.first_detected_at,
        limitby=(offset, offset + limit),
    )
    items = [
        SuspectedBotDTO(
            id=int(r.id),
            platform=str(r.platform),
            platformUserId=str(r.platform_user_id),
            username=r.username,
            confidenceScore=int(r.confidence_score or 0),
            detectionReasons=r.detection_reasons if isinstance(r.detection_reasons, list) else [],
            behavioralFlags=r.behavioral_flags if isinstance(r.behavioral_flags, list) else [],
            aiAnalysis=r.ai_analysis,
            isConfirmedBot=bool(r.is_confirmed_bot),
            isFalsePositive=bool(r.is_false_positive),
            firstDetectedAt=_iso(r.first_detected_at),
            lastActivityAt=_iso(r.last_activity_at),
            reviewedAt=_iso(r.reviewed_at),
        )
        for r in rows
    ]
    return items, PaginationDTO(page=page, limit=limit, total=total, totalPages=total_pages)


async def list_suspected_bots(
    dal: Any,
    *,
    community_id: int,
    page: int,
    limit: int,
    min_confidence: int = 0,
) -> tuple[list[SuspectedBotDTO], PaginationDTO]:
    """Return paginated `analytics_suspected_bots` rows for `community_id`."""
    return await asyncio.to_thread(
        _list_suspected_bots_sync,
        dal,
        community_id,
        page=page,
        limit=limit,
        min_confidence=min_confidence,
    )


def _review_detection_sync(
    dal: Any,
    community_id: int,
    result_id: int,
    *,
    action: str | None,
    notes: str | None,
    reviewer_id: int,
) -> BotDetectionItemDTO:
    bind_bot_detection_tables(dal)
    tbl = dal.bot_detection_results
    row = dal((tbl.id == result_id) & (tbl.community_id == community_id)).select().first()
    if row is None:
        raise not_found("Bot detection result not found")
    now = datetime.now(UTC)
    updates: dict[str, Any] = {
        "review_status": "reviewed",
        "reviewed_at": now,
        "reviewed_by": reviewer_id if reviewer_id > 0 else None,
    }
    if action is not None:
        updates["review_action"] = action
    if notes is not None:
        updates["review_notes"] = notes[:2000]
    dal((tbl.id == result_id) & (tbl.community_id == community_id)).update(**updates)
    dal.commit()
    updated = dal((tbl.id == result_id) & (tbl.community_id == community_id)).select().first()
    pct = _normalize_confidence_pct(updated.confidence)
    uuids = _lookup_user_uuids(dal, {int(updated.user_id)}) if updated.user_id is not None else {}
    user_uuid = uuids.get(int(updated.user_id)) if updated.user_id is not None else None
    return BotDetectionItemDTO(
        id=int(updated.id),
        userId=user_uuid,
        username=updated.username,
        platform="community",
        confidenceScore=pct,
        recommendedAction=_recommended_action(pct, updated.review_action),
        reasons=updated.reasons if isinstance(updated.reasons, list) else [],
        signals=None,
        reviewed=True,
        reviewStatus=str(updated.review_status or "reviewed"),
        reviewAction=updated.review_action,
        reviewNotes=updated.review_notes,
        detectedAt=_iso(updated.detected_at),
        reviewedAt=_iso(updated.reviewed_at),
    )


async def review_detection(
    dal: Any,
    *,
    community_id: int,
    result_id: int,
    action: str,
    notes: str,
    reviewer_id: int,
) -> BotDetectionItemDTO:
    """Persist an admin review decision (`action` + `notes`) on one bot detection result."""
    clean_action = (action or "").strip().lower()
    if clean_action not in VALID_REVIEW_ACTIONS:
        raise bad_request(f"action must be one of: {', '.join(sorted(VALID_REVIEW_ACTIONS))}")
    return await asyncio.to_thread(
        _review_detection_sync,
        dal,
        community_id,
        result_id,
        action=clean_action,
        notes=(notes or "").strip(),
        reviewer_id=reviewer_id,
    )


async def mark_detection_reviewed(
    dal: Any, *, community_id: int, result_id: int, reviewer_id: int
) -> BotDetectionItemDTO:
    """Mark one bot detection result reviewed without changing its action/notes."""
    return await asyncio.to_thread(
        _review_detection_sync,
        dal,
        community_id,
        result_id,
        action=None,
        notes=None,
        reviewer_id=reviewer_id,
    )
