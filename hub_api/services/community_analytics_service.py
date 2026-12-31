"""Community analytics computed directly from Postgres (replaces dead analytics-core proxy).

Tables queried (all existing migrations; zero mock fallbacks):
- `analytics_fp.community_hourly` (`alembic/versions/0129_analytics_foundation.py`)
- `analytics_fp.member_daily` (`alembic/versions/0129_analytics_foundation.py`)
- `analytics_fp.member_sessions` (`alembic/versions/0129_analytics_foundation.py`)
- `analytics_fp.cohort_weekly` (`alembic/versions/0129_analytics_foundation.py`)
- `analytics_fp.member_signals_daily` (`alembic/versions/0129_analytics_foundation.py`)
- `activity_stats_daily` (`config/postgres/migrations/044_add_activity_tables.sql`)
- `community_members` (`config/postgres/migrations/000_create_base_schema.sql`)
- `analytics_bot_scores` (`config/postgres/migrations/000_create_base_schema.sql`)

Missing optional `analytics_fp` schema/tables yield real empty series/zeroes rather than 500s
or fabricated values. Bad-actor rows expose `user_uuid` tokens only (no raw PII).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from services.community_common import ensure_community_tables
from services.schema import bind_bot_detection_tables
from services.sql_util import execute_positional

logger = logging.getLogger(__name__)


@dataclass(slots=True, frozen=True)
class ActivityChartPointDTO:
    """One daily point in the activity bar chart."""

    date: str
    messages: int
    watchTimeMinutes: int
    activeUsers: int


@dataclass(slots=True, frozen=True)
class BasicAnalyticsDTO:
    """Response payload for `GET .../analytics/basic`."""

    totalChatters: int
    totalStreamTime: int
    totalMessages: int
    avgMessagesPerUser: float
    totalMembers: int
    activeMembers: int
    activityChart: list[ActivityChartPointDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class HealthScoreDTO:
    """Response payload for `GET .../analytics/health-score`."""

    score: int
    status: str
    grade: str | None = None
    activeMemberRatio: float = 0.0
    totalMembers: int = 0
    activeMembers: int = 0


@dataclass(slots=True, frozen=True)
class BadActorDTO:
    """One flagged member signal summary (UUID token only, never raw PII)."""

    userId: str
    riskLevel: str
    score: int
    signalCode: int
    reason: str


@dataclass(slots=True, frozen=True)
class CohortRetentionPointDTO:
    """One weekly cohort offset row from `analytics_fp.cohort_weekly`."""

    cohortWeek: str
    weekOffset: int
    activeMembers: int
    cohortSize: int
    retentionPct: float


@dataclass(slots=True, frozen=True)
class RetentionDTO:
    """Response payload for `GET .../analytics/retention`."""

    day1: float
    day7: float
    day30: float
    cohorts: list[CohortRetentionPointDTO] = field(default_factory=list)


_SIGNAL_REASONS: dict[int, str] = {
    1: "Unusual message burst rate",
    2: "Repetitive message pattern",
    3: "Abnormal command frequency",
    4: "Coordinated join/activity spike",
    5: "Automated session regularity",
}


def _is_missing_relation(exc: Exception) -> bool:
    code = getattr(exc, "pgcode", None)
    msg = str(exc).lower()
    return code in {"42P01", "3F000"} or "no such table" in msg or "no such schema" in msg


def _safe_query(dal: Any, sql: str, params: list[Any]) -> list[Any]:
    """Execute positional SQL; return `[]` only when the optional table/schema is absent."""
    try:
        rows = execute_positional(dal, sql, placeholders=params)
        return list(rows or [])
    except Exception as exc:  # noqa: BLE001 - optional analytics_fp schema check
        try:
            dal.rollback()
        except Exception:  # noqa: BLE001 - best-effort rollback
            logger.debug("community_analytics_rollback_failed", exc_info=True)
        if _is_missing_relation(exc):
            return []
        raise


def _member_counts(dal: Any, community_id: int) -> tuple[int, int]:
    if "community_members" not in dal.tables:
        return 0, 0
    cm = dal.community_members
    total = int(dal(cm.community_id == community_id).count())
    active = int(dal((cm.community_id == community_id) & (cm.is_active == True)).count())  # noqa: E712
    return total, active


def _basic_analytics_sync(dal: Any, community_id: int) -> BasicAnalyticsDTO:
    ensure_community_tables(dal)
    total_members, active_members = _member_counts(dal, community_id)

    fp_daily = _safe_query(
        dal,
        """
        SELECT day,
               COALESCE(SUM(msgs), 0),
               COALESCE(SUM(presence_s), 0),
               COUNT(DISTINCT user_uuid)
        FROM analytics_fp.member_daily
        WHERE community_id = $1
        GROUP BY day
        ORDER BY day ASC
        """,
        [community_id],
    )

    if fp_daily:
        chart = [
            ActivityChartPointDTO(
                date=str(r[0]),
                messages=int(r[1] or 0),
                watchTimeMinutes=int(round(int(r[2] or 0) / 60.0)),
                activeUsers=int(r[3] or 0),
            )
            for r in fp_daily
        ]
        chatters_rows = _safe_query(
            dal,
            "SELECT COUNT(DISTINCT user_uuid) FROM analytics_fp.member_daily "
            "WHERE community_id = $1",
            [community_id],
        )
        total_chatters = int(chatters_rows[0][0] or 0) if chatters_rows else 0
        total_messages = sum(p.messages for p in chart)
        total_stream_minutes = sum(p.watchTimeMinutes for p in chart)
    else:
        hourly_rows = _safe_query(
            dal,
            """
            SELECT SUBSTR(CAST(hour_ts AS TEXT), 1, 10) AS day_key,
                   COALESCE(SUM(value), 0)
            FROM analytics_fp.community_hourly
            WHERE community_id = $1
            GROUP BY day_key
            ORDER BY day_key ASC
            """,
            [community_id],
        )
        stats_rows = _safe_query(
            dal,
            """
            SELECT stat_date,
                   COALESCE(SUM(message_count), 0),
                   COALESCE(SUM(watch_time_seconds), 0),
                   COUNT(DISTINCT COALESCE(CAST(hub_user_id AS TEXT), platform_user_id))
            FROM activity_stats_daily
            WHERE community_id = $1
            GROUP BY stat_date
            ORDER BY stat_date ASC
            """,
            [community_id],
        )
        if stats_rows:
            chart = [
                ActivityChartPointDTO(
                    date=str(r[0]),
                    messages=int(r[1] or 0),
                    watchTimeMinutes=int(round(int(r[2] or 0) / 60.0)),
                    activeUsers=int(r[3] or 0),
                )
                for r in stats_rows
            ]
            chatters_rows = _safe_query(
                dal,
                """
                SELECT COUNT(DISTINCT COALESCE(CAST(hub_user_id AS TEXT), platform_user_id))
                FROM activity_stats_daily
                WHERE community_id = $1
                """,
                [community_id],
            )
            total_chatters = int(chatters_rows[0][0] or 0) if chatters_rows else 0
            total_messages = sum(p.messages for p in chart)
            total_stream_minutes = sum(p.watchTimeMinutes for p in chart)
        elif hourly_rows:
            chart = [
                ActivityChartPointDTO(
                    date=str(r[0]),
                    messages=int(r[1] or 0),
                    watchTimeMinutes=0,
                    activeUsers=0,
                )
                for r in hourly_rows
            ]
            total_chatters = 0
            total_messages = sum(p.messages for p in chart)
            total_stream_minutes = 0
        else:
            chart = []
            total_chatters = 0
            total_messages = 0
            total_stream_minutes = 0

    avg_messages = round(total_messages / total_chatters, 2) if total_chatters > 0 else 0.0
    return BasicAnalyticsDTO(
        totalChatters=total_chatters,
        totalStreamTime=total_stream_minutes,
        totalMessages=total_messages,
        avgMessagesPerUser=avg_messages,
        totalMembers=total_members,
        activeMembers=active_members,
        activityChart=chart,
    )


async def get_basic_analytics(dal: Any, *, community_id: int) -> BasicAnalyticsDTO:
    """Compute basic engagement metrics and daily chart series from Postgres."""
    return await asyncio.to_thread(_basic_analytics_sync, dal, community_id)


def _health_score_sync(dal: Any, community_id: int) -> HealthScoreDTO:
    ensure_community_tables(dal)
    bind_bot_detection_tables(dal)
    total_members, active_members = _member_counts(dal, community_id)
    ratio = (active_members / total_members) if total_members > 0 else 0.0

    bot_score_row = dal(dal.analytics_bot_scores.community_id == community_id).select().first()
    if bot_score_row is not None:
        score = int(bot_score_row.score)
        status = (
            "Healthy"
            if score >= 80
            else "Good"
            if score >= 60
            else "Needs attention"
            if score >= 40
            else "At risk"
        )
        return HealthScoreDTO(
            score=score,
            status=status,
            grade=str(bot_score_row.grade),
            activeMemberRatio=round(ratio, 3),
            totalMembers=total_members,
            activeMembers=active_members,
        )

    if total_members == 0:
        return HealthScoreDTO(
            score=0,
            status="No activity data yet",
            grade=None,
            activeMemberRatio=0.0,
            totalMembers=0,
            activeMembers=0,
        )

    score = max(0, min(100, round(ratio * 100)))
    status = "Healthy" if score >= 80 else "Good" if score >= 50 else "Low active member ratio"
    return HealthScoreDTO(
        score=score,
        status=status,
        grade=None,
        activeMemberRatio=round(ratio, 3),
        totalMembers=total_members,
        activeMembers=active_members,
    )


async def get_health_score(dal: Any, *, community_id: int) -> HealthScoreDTO:
    """Return real community health score from `analytics_bot_scores` or member activity ratio."""
    return await asyncio.to_thread(_health_score_sync, dal, community_id)


def _bad_actors_sync(dal: Any, community_id: int, *, limit: int) -> list[BadActorDTO]:
    rows = _safe_query(
        dal,
        """
        SELECT user_uuid, signal_code, MAX(score) AS max_score
        FROM analytics_fp.member_signals_daily
        WHERE community_id = $1
        GROUP BY user_uuid, signal_code
        ORDER BY max_score DESC
        LIMIT $2
        """,
        [community_id, limit],
    )
    actors: list[BadActorDTO] = []
    for row in rows:
        score = int(row[2] or 0)
        signal_code = int(row[1] or 0)
        risk = "high" if score >= 75 else "medium" if score >= 45 else "low"
        actors.append(
            BadActorDTO(
                userId=str(row[0]),
                riskLevel=risk,
                score=score,
                signalCode=signal_code,
                reason=_SIGNAL_REASONS.get(signal_code, f"Behavioral signal #{signal_code}"),
            )
        )
    return actors


async def get_bad_actors(dal: Any, *, community_id: int, limit: int = 50) -> list[BadActorDTO]:
    """Return flagged member signal summaries from `analytics_fp.member_signals_daily`."""
    bounded = max(1, min(200, limit))
    return await asyncio.to_thread(_bad_actors_sync, dal, community_id, limit=bounded)


def _retention_sync(dal: Any, community_id: int) -> RetentionDTO:
    rows = _safe_query(
        dal,
        """
        SELECT cohort_week, week_offset, active_members, cohort_size
        FROM analytics_fp.cohort_weekly
        WHERE community_id = $1
        ORDER BY cohort_week DESC, week_offset ASC
        """,
        [community_id],
    )
    if not rows:
        return RetentionDTO(day1=0.0, day7=0.0, day30=0.0, cohorts=[])

    cohorts: list[CohortRetentionPointDTO] = []
    by_offset: dict[int, tuple[int, int]] = {}
    for row in rows:
        cohort_week = str(row[0])
        offset = int(row[1] or 0)
        active = int(row[2] or 0)
        size = int(row[3] or 0)
        pct = round((active / size) * 100.0, 1) if size > 0 else 0.0
        cohorts.append(
            CohortRetentionPointDTO(
                cohortWeek=cohort_week,
                weekOffset=offset,
                activeMembers=active,
                cohortSize=size,
                retentionPct=pct,
            )
        )
        prev_active, prev_size = by_offset.get(offset, (0, 0))
        by_offset[offset] = (prev_active + active, prev_size + size)

    def _pct_for(offset: int) -> float:
        active, size = by_offset.get(offset, (0, 0))
        return round((active / size) * 100.0, 1) if size > 0 else 0.0

    return RetentionDTO(
        day1=_pct_for(0),
        day7=_pct_for(1),
        day30=_pct_for(4),
        cohorts=cohorts,
    )


async def get_retention(dal: Any, *, community_id: int) -> RetentionDTO:
    """Return retention percentages and cohort rows from `analytics_fp.cohort_weekly`."""
    return await asyncio.to_thread(_retention_sync, dal, community_id)
