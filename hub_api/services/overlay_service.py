"""Overlay business logic -- ported from `overlayController.js` (Streaming module, M7).

Manages the per-community browser-source overlay token
`community_overlay_tokens` renders against (svc-presentation reads
`overlay_key` to resolve which community's `full_screen`/`media`/
`crawler` sections to serve -- see `docs/plans/2026-08-31-svc-streaming-
design.md`). Every function here assumes its caller (`blueprints/v1/
overlay.py`) has already run `services.community_access.
require_community_admin()` -- this module has no authz of its own, same
division of responsibility `auth_service.py`
already establishes (blueprint owns auth + HTTP shape, service owns the
query).

Write-through to `overlay_view_credentials`: svc-presentation does NOT read
`community_overlay_tokens` -- it validates a presented `?key=` as
`SHA-256(key) == overlay_view_credentials.key_hash` (`core/overlay_auth`). Every
create/rotate/disable here therefore writes BOTH tables inside one executor job
(`_run_atomic`) so they never diverge, storing only the hash in the new table and
never logging a raw key. `communities.overlay_code` (alembic 0057) is ensured via
raw SQL on mint/rotate and tolerated-absent on a pre-0057 database.

Overlay key generation: `secrets.token_hex(32)` (64 hex chars) is the
direct Python equivalent of Node's `crypto.randomBytes(32).toString
('hex')` -- both cryptographically-random, unguessable, same length.
Never derived from `community_id` or any other predictable input
(security.md: URLs/tokens must be unguessable, not merely unlisted).

Write paths (`get_or_create_overlay`'s create branch, `update_overlay`,
`rotate_overlay_key`) deliberately build their return value from the
field values already known in Python rather than re-`select_async`-ing
immediately after an `insert_async`/`update_async` -- `hub_api/PORTING.md`
Gotcha #2/#3's uncommitted-write-visibility class of bug, sidestepped the
same way `auth_service.register()` already does (see that function's own
comment), not re-discovered here.

Timestamps are serialized to ISO-8601 strings (`_iso()`) at the DTO
boundary, not left as raw `datetime` objects: `blueprints/v1/overlay.py`
routes all use `services/dto_response.py::jsonify_dto()` (Gotcha #3, a
real `insert_async`/`update_async` + nested-dataclass response), which
bypasses quart-schema's pydantic `TypeAdapter` -- the ONE thing that
would otherwise give `datetime` fields consistent ISO formatting for
free. Left as raw `datetime`, Quart's own default JSON provider formats
dates as an RFC 822 string instead, which parses fine via JS `new
Date(...)` (`AdminStreamOverlays.jsx`) but isn't the ISO 8601 string
Node's `pg` driver + `JSON.stringify` produce today -- `_iso()` matches
that shape instead of leaving it to whichever serializer happens to run.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from config import HubAPIConfig
from services.errors import ApiError, not_found
from services.schema import bind_overlay_tables, bind_streaming_tables

logger = logging.getLogger(__name__)

_DEFAULT_ENABLED_SOURCES: tuple[str, ...] = ("alerts", "chat", "goals", "ticker")

#: Shape pinned by `alembic/versions/0057_communities_overlay_code.py`'s CHECK constraint.
_OVERLAY_CODE_RE = re.compile(r"[0-9a-f]{16}")


def _bind(dal: Any) -> None:
    """Bind every table this module touches (idempotent, per-DAL-instance)."""
    bind_streaming_tables(dal)
    bind_overlay_tables(dal)


def _hash_key(overlay_key: str) -> str:
    """SHA-256 hex of an overlay key -- byte-for-byte `overlay_auth::token::hash_token`.

    svc-presentation validates a presented `?key=` by hashing it with this exact function and
    comparing to `overlay_view_credentials.key_hash`, so the two MUST NOT diverge.
    """
    return hashlib.sha256(overlay_key.encode("utf-8")).hexdigest()


def _iso(value: datetime | None) -> str | None:
    """Format a `datetime` as an ISO-8601 UTC string (`...Z`), matching JS's `toISOString()`."""
    if value is None:
        return None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(slots=True, frozen=True)
class OverlayRecord:
    """Row-shaped view of `community_overlay_tokens` -- mirrors Node's spread-plus-`overlayUrl`.

    Field names are DELIBERATELY mixed-case: every DB-column field stays
    snake_case (Node spreads the raw pg row verbatim), only `overlayUrl`
    is camelCase (Node's own added field) -- `AdminStreamOverlays.jsx`
    reads both conventions from the same object (`overlay.is_active`,
    `overlay.overlay_key`, `overlay.overlayUrl`), so this DTO matches
    the pinned wire contract byte-for-byte rather than "fixing" the
    casing on one side. See `hub_api/PORTING.md`'s DTO casing note.
    Timestamp fields are pre-formatted ISO strings -- see module
    docstring's `_iso()` note.
    """

    id: int
    community_id: int
    overlay_key: str
    previous_key: str | None
    is_active: bool
    theme_config: dict[str, Any]
    enabled_sources: list[str]
    last_accessed: str | None
    access_count: int
    created_at: str | None
    updated_at: str | None
    rotated_at: str | None
    overlayUrl: str | None


@dataclass(slots=True, frozen=True)
class OverlayDailyStat:
    """One row of `overlay_access_log`'s per-day aggregation."""

    date: str
    access_count: int
    unique_ips: int


@dataclass(slots=True, frozen=True)
class OverlayStats:
    """Response shape for `getOverlayStats` -- `{total: {...}, daily: [...]}`."""

    total_access_count: int
    last_accessed: str | None
    daily: list[OverlayDailyStat] = field(default_factory=list)


#: Surface the all-in-one `overlayUrl` points at: the alert overlay, the primary beta surface.
#: The Rust svc-presentation router has no `/{key}` route -- it serves only
#: `/{overlay_code}/{surface}?key=` -- so the legacy bare-key form would 404.
OVERLAY_URL_SURFACE = "alert_box"


def _browser_source_url(cfg: HubAPIConfig, code: str, surface: str, overlay_key: str) -> str:
    """Build `{base}/{overlay_code}/{surface}?key={key}` (the only form svc-presentation serves).

    Single builder shared by the all-in-one `overlayUrl` (alert_box surface) and the
    browser-sources listing (one URL per `BROWSER_SOURCE_SURFACES` entry).
    """
    return f"{cfg.overlay_base_url}/{code}/{surface}?key={overlay_key}"


def _overlay_url(cfg: HubAPIConfig, code: str | None, overlay_key: str) -> str | None:
    """`overlayUrl` for the all-in-one record; the overlay code is resolved server-side.

    `None` (never a URL the Rust router cannot serve) when the code is unavailable -- only a
    pre-0057 database, already logged at WARNING by `_ensure_overlay_code_sync`. Key minting and
    rotation stay usable there; the dedicated browser-source listing fails loud (503) instead.
    """
    if code is None:
        return None
    return _browser_source_url(cfg, code, OVERLAY_URL_SURFACE, overlay_key)


def _to_record(row: Any, cfg: HubAPIConfig, code: str | None) -> OverlayRecord:
    """Build an `OverlayRecord` from a freshly-selected `community_overlay_tokens` row."""
    return OverlayRecord(
        id=row.id,
        community_id=row.community_id,
        overlay_key=row.overlay_key,
        previous_key=row.previous_key,
        is_active=bool(row.is_active),
        theme_config=row.theme_config or {},
        enabled_sources=row.enabled_sources or list(_DEFAULT_ENABLED_SOURCES),
        last_accessed=_iso(row.last_accessed),
        access_count=row.access_count or 0,
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
        rotated_at=_iso(row.rotated_at),
        overlayUrl=_overlay_url(cfg, code, row.overlay_key),
    )


async def _run_atomic[T](async_dal: Any, dal: Any, fn: Callable[[], T]) -> T:
    """Run `fn` as ONE executor job, committing on success and rolling back on failure.

    Both overlay tables must change together or not at all. `AsyncDAL`'s per-call
    `insert_async`/`update_async` each commit in their own job and `transaction_async()` gives no
    cross-call atomicity (see its docstring), so the multi-table write is bundled into a single
    synchronous function on one executor thread -- the same pattern
    `services/token_billing_service.py` documents.
    """

    def _job() -> T:
        try:
            result = fn()
            dal.commit()
            return result
        except Exception:
            dal.rollback()
            raise

    return await asyncio.get_running_loop().run_in_executor(async_dal.executor, _job)


_RETURNING_RE = re.compile(r"\s*RETURNING\s+[^;]*?\s*;?\s*$", re.IGNORECASE)


def _strip_returning(insert_sql: str) -> str:
    """Drop pydal's trailing `RETURNING "id"` (and `;`) so `ON CONFLICT` can follow the VALUES.

    The Postgres adapter's `Table._insert` appends `RETURNING "id"`; appending `ON CONFLICT`
    after it is a syntax error (the alpha browser-sources / overlay 500).
    """
    return _RETURNING_RE.sub("", insert_sql).rstrip("; \n")


def _upsert_credentials(
    dal: Any,
    *,
    community_id: int,
    key_hash: str,
    previous_key_hash: str | None,
    is_active: bool,
    rotated_at: datetime | None,
    now: datetime,
    overwrite: bool = True,
) -> None:
    """Atomically `INSERT ... ON CONFLICT (community_id) DO UPDATE` the credentials row.

    `overwrite=False` (used by `_heal_credentials`) turns the conflict action into DO NOTHING so
    a heal that loses a race to a concurrent mint/rotate never clobbers the newer row.

    Stores only hashes (never the plaintext key). A single-statement upsert (not
    check-then-insert) so two concurrent first GETs converge on one row instead of one raising
    `IntegrityError` on `community_id`'s UNIQUE constraint. Must run inside `_run_atomic`
    alongside the `community_overlay_tokens` write so the two tables commit/roll back together
    -- no savepoint or mid-transaction rollback is used. The INSERT text comes from pydal's own
    value escaping (`Table._insert`); `created_at` is deliberately absent from the update set so
    a rotate never rewrites it.
    """
    table = dal.overlay_view_credentials
    insert_sql = table._insert(  # noqa: SLF001 -- pydal's SQL builder, values escaped by pydal
        community_id=community_id,
        key_hash=key_hash,
        previous_key_hash=previous_key_hash,
        is_active=is_active,
        rotated_at=rotated_at,
        created_at=now,
        updated_at=now,
    )
    insert_sql = _strip_returning(insert_sql)
    if not overwrite:
        dal.executesql(f'{insert_sql} ON CONFLICT ("community_id") DO NOTHING')  # noqa: S608
        return
    update_cols = ("key_hash", "previous_key_hash", "is_active", "rotated_at", "updated_at")
    set_clause = ", ".join(f'"{col}" = excluded."{col}"' for col in update_cols)
    dal.executesql(
        f'{insert_sql} ON CONFLICT ("community_id") DO UPDATE SET {set_clause}'  # noqa: S608
    )


def _heal_credentials(dal: Any, *, community_id: int, token_row: Any, is_active: bool) -> None:
    """Insert the hashed credential row if a legacy token row has none (never overwrites one).

    Covers tokens minted before write-through existed whose one-time migration backfill never
    saw them. The legacy row still holds the plaintext key, so the hash is derivable.
    """
    exists = dal(dal.overlay_view_credentials.community_id == community_id).count()
    if exists:
        return
    now = datetime.now(UTC)
    previous = token_row.previous_key
    _upsert_credentials(
        dal,
        community_id=community_id,
        key_hash=_hash_key(token_row.overlay_key),
        previous_key_hash=_hash_key(previous) if previous else None,
        is_active=is_active,
        rotated_at=token_row.rotated_at,
        now=now,
        overwrite=False,
    )


def _overlay_code_column_exists(dal: Any) -> bool:
    """Return whether `communities.overlay_code` exists (alembic 0057 applied).

    Probes the catalog (`information_schema.columns`; SQLite's `PRAGMA table_info` for the
    file-backed test DB, which has no `information_schema`) instead of attempting the column
    read, so "column absent" is told apart from every other failure. Probe errors propagate.
    """
    try:
        if getattr(dal, "_dbname", "") == "sqlite":
            rows = dal.executesql("PRAGMA table_info(communities)")
            present = any(row[1] == "overlay_code" for row in rows or [])
        else:
            rows = dal.executesql(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'communities' AND column_name = 'overlay_code'"
            )
            present = bool(rows)
    except Exception:
        dal.rollback()
        raise
    dal.commit()
    return present


def _ensure_overlay_code_sync(dal: Any, community_id: int) -> str | None:
    """Make sure `communities.overlay_code` is set; return it (`None` if the column is absent).

    The column (alembic 0057) is `NOT NULL DEFAULT encode(gen_random_bytes(8), 'hex')` so a
    post-0057 row always has one; this only generates a code if it is somehow null/empty. It
    uses raw SQL because the column is deliberately NOT mapped on the shared `communities`
    pydal table (mapping it would break every community query on a pre-0057 database).

    Fails loud: ONLY a verified-absent column (pre-0057 database) degrades -- a warning and
    `None`, the mint still succeeds. Any other database error is rolled back and re-raised,
    never swallowed. Commits/rolls back its own work.
    """
    cid = int(community_id)
    if not _overlay_code_column_exists(dal):
        logger.warning(
            "communities.overlay_code unavailable (alembic 0057 not applied?); "
            "skipping overlay_code backfill",
            extra={"community_id": cid},
        )
        return None
    try:
        rows = dal.executesql(f"SELECT overlay_code FROM communities WHERE id = {cid}")  # noqa: S608 -- int-cast id
    except Exception:
        dal.rollback()
        raise
    dal.commit()
    if not rows:
        return None
    current = rows[0][0]
    if current:
        return str(current)

    for _ in range(5):
        code = secrets.token_hex(8)
        if not _OVERLAY_CODE_RE.fullmatch(code):  # defensive: the value is inlined below
            raise RuntimeError("generated overlay_code has an unexpected shape")
        try:
            # int-cast id + regex-validated hex literal -- nothing user-controlled is inlined
            dal.executesql(
                f"UPDATE communities SET overlay_code = '{code}' "  # noqa: S608
                f"WHERE id = {cid} AND (overlay_code IS NULL OR overlay_code = '')"
            )
            dal.commit()
        except Exception:  # noqa: BLE001 -- UNIQUE collision: re-draw
            dal.rollback()
            continue
        rows = dal.executesql(f"SELECT overlay_code FROM communities WHERE id = {cid}")  # noqa: S608
        dal.commit()
        return str(rows[0][0]) if rows and rows[0][0] else None
    logger.error(
        "could not assign communities.overlay_code after retries", extra={"community_id": cid}
    )
    return None


async def _ensure_overlay_code(async_dal: Any, dal: Any, community_id: int) -> str | None:
    """Async wrapper: run `_ensure_overlay_code_sync` on one executor job."""
    return await asyncio.get_running_loop().run_in_executor(
        async_dal.executor, _ensure_overlay_code_sync, dal, community_id
    )


async def get_or_create_overlay(
    async_dal: Any, dal: Any, cfg: HubAPIConfig, *, community_id: int
) -> OverlayRecord:
    """Get the overlay token for `community_id`, atomically creating one on first access.

    Uses `INSERT ... ON CONFLICT ("community_id") DO NOTHING` followed by a re-SELECT inside one
    atomic job so parallel first visits (`GET /overlay` alongside `GET /browser-sources`) converge
    on the single winning row instead of raising `UniqueViolation` / `IntegrityError`.
    """
    _bind(dal)
    code = await _ensure_overlay_code(async_dal, dal, community_id)
    overlay_key = secrets.token_hex(32)
    now = datetime.now(UTC)

    def _get_or_insert() -> Any:
        rows = dal(dal.community_overlay_tokens.community_id == community_id).select()
        if rows:
            existing = rows.first()
            _heal_credentials(
                dal,
                community_id=community_id,
                token_row=existing,
                is_active=bool(existing.is_active),
            )
            return existing

        table = dal.community_overlay_tokens
        insert_sql = table._insert(  # noqa: SLF001 -- pydal SQL builder, values escaped by pydal
            community_id=community_id,
            overlay_key=overlay_key,
            previous_key=None,
            is_active=True,
            theme_config={},
            enabled_sources=list(_DEFAULT_ENABLED_SOURCES),
            access_count=0,
            created_at=now,
            updated_at=now,
        )
        insert_sql = _strip_returning(insert_sql)
        dal.executesql(f'{insert_sql} ON CONFLICT ("community_id") DO NOTHING')  # noqa: S608
        winner = dal(table.community_id == community_id).select().first()
        if winner is None:
            raise RuntimeError("community_overlay_tokens upsert returned no row")
        _upsert_credentials(
            dal,
            community_id=community_id,
            key_hash=_hash_key(winner.overlay_key),
            previous_key_hash=_hash_key(winner.previous_key) if winner.previous_key else None,
            is_active=bool(winner.is_active),
            rotated_at=winner.rotated_at,
            now=now,
            overwrite=False,
        )
        return winner

    row = await _run_atomic(async_dal, dal, _get_or_insert)
    return _to_record(row, cfg, code)


async def update_overlay(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    *,
    community_id: int,
    is_active: bool | None,
    theme_config: dict[str, Any] | None,
    enabled_sources: list[str] | None,
) -> OverlayRecord:
    """Update overlay settings. Port of `updateOverlay` (`PUT /:communityId/overlay`)."""
    _bind(dal)
    code = await _ensure_overlay_code(async_dal, dal, community_id)
    rows = await async_dal.select_async(
        dal(dal.community_overlay_tokens.community_id == community_id)
    )
    if not rows:
        raise not_found("Overlay not found")
    existing = rows.first()

    updates: dict[str, Any] = {"updated_at": datetime.now(UTC)}
    if is_active is not None:
        updates["is_active"] = is_active
    if theme_config is not None:
        updates["theme_config"] = theme_config
    if enabled_sources is not None:
        updates["enabled_sources"] = enabled_sources

    def _apply() -> None:
        dal(dal.community_overlay_tokens.community_id == community_id).update(**updates)
        _heal_credentials(
            dal,
            community_id=community_id,
            token_row=existing,
            is_active=bool(updates.get("is_active", existing.is_active)),
        )
        if is_active is not None:
            # svc-presentation rejects an inactive credential, so the flag must follow.
            dal(dal.overlay_view_credentials.community_id == community_id).update(
                is_active=is_active, updated_at=updates["updated_at"]
            )

    await _run_atomic(async_dal, dal, _apply)

    return OverlayRecord(
        id=existing.id,
        community_id=community_id,
        overlay_key=existing.overlay_key,
        previous_key=existing.previous_key,
        is_active=bool(updates.get("is_active", existing.is_active)),
        theme_config=updates.get("theme_config", existing.theme_config or {}),
        enabled_sources=updates.get(
            "enabled_sources", existing.enabled_sources or list(_DEFAULT_ENABLED_SOURCES)
        ),
        last_accessed=_iso(existing.last_accessed),
        access_count=existing.access_count or 0,
        created_at=_iso(existing.created_at),
        updated_at=_iso(updates["updated_at"]),
        rotated_at=_iso(existing.rotated_at),
        overlayUrl=_overlay_url(cfg, code, existing.overlay_key),
    )


async def rotate_overlay_key(
    async_dal: Any, dal: Any, cfg: HubAPIConfig, *, community_id: int
) -> OverlayRecord:
    """Rotate the overlay key, keeping the old one as `previous_key` for a grace period.

    Port of `rotateKey` (`POST /:communityId/overlay/rotate`) -- Node's
    comment ("Previous key valid for 5 more minutes") describes
    svc-presentation's own grace-period enforcement when resolving an
    overlay_key against BOTH `overlay_key` and `previous_key` within
    `rotated_at + 5m`; out of scope for hub-api's own write path (this
    function's job is only to rotate the columns).

    Writes through to `overlay_view_credentials` in the SAME transaction (current hash ->
    `previous_key_hash`, new hash -> `key_hash`, `rotated_at` = now) so svc-presentation, which
    only validates against that table, accepts the new key and honours the grace window.
    """
    _bind(dal)
    code = await _ensure_overlay_code(async_dal, dal, community_id)
    rows = await async_dal.select_async(
        dal(dal.community_overlay_tokens.community_id == community_id)
    )
    if not rows:
        raise not_found("Overlay not found")
    existing = rows.first()

    new_key = secrets.token_hex(32)
    now = datetime.now(UTC)

    def _rotate() -> None:
        dal(dal.community_overlay_tokens.community_id == community_id).update(
            previous_key=existing.overlay_key,
            overlay_key=new_key,
            rotated_at=now,
            updated_at=now,
        )
        current = dal(dal.overlay_view_credentials.community_id == community_id).select().first()
        # Demote whatever svc-presentation currently accepts; fall back to hashing the legacy
        # plaintext when no credential row exists yet.
        previous_hash = current.key_hash if current is not None else _hash_key(existing.overlay_key)
        _upsert_credentials(
            dal,
            community_id=community_id,
            key_hash=_hash_key(new_key),
            previous_key_hash=previous_hash,
            is_active=bool(existing.is_active),
            rotated_at=now,
            now=now,
        )

    await _run_atomic(async_dal, dal, _rotate)

    return OverlayRecord(
        id=existing.id,
        community_id=community_id,
        overlay_key=new_key,
        previous_key=existing.overlay_key,
        is_active=bool(existing.is_active),
        theme_config=existing.theme_config or {},
        enabled_sources=existing.enabled_sources or list(_DEFAULT_ENABLED_SOURCES),
        last_accessed=_iso(existing.last_accessed),
        access_count=existing.access_count or 0,
        created_at=_iso(existing.created_at),
        updated_at=_iso(now),
        rotated_at=_iso(now),
        overlayUrl=_overlay_url(cfg, code, new_key),
    )


#: Webui source type -> svc-presentation surface (`docs/guides/overlay-browser-source.md`).
BROWSER_SOURCE_SURFACES: dict[str, str] = {
    "ticker": "ticker",
    "media": "media",
    "general": "full_screen",
    "scene": "scene",
}


@dataclass(slots=True, frozen=True)
class BrowserSourceRecord:
    """One OBS browser source -- `{sourceType, url, isActive, createdAt}`, camelCase.

    `url` embeds the VIEW key (`?key=`), so this DTO is only ever built for a
    community admin and the key is never logged.
    """

    sourceType: str
    url: str
    isActive: bool
    createdAt: str | None


async def get_browser_sources(
    async_dal: Any, dal: Any, cfg: HubAPIConfig, *, community_id: int
) -> list[BrowserSourceRecord]:
    """List the community's browser-source URLs, minting the view credential on first use.

    Backed by the single overlay VIEW key + `communities.overlay_code`; fails loud (503) when the
    overlay code is unavailable (alembic 0057 unapplied) rather than emitting a dead URL.
    """
    record = await get_or_create_overlay(async_dal, dal, cfg, community_id=community_id)
    code = await _ensure_overlay_code(async_dal, dal, community_id)
    if code is None:
        raise ApiError(
            "Overlay code unavailable; browser sources cannot be built",
            status_code=503,
            code="SERVICE_UNAVAILABLE",
        )
    return [
        BrowserSourceRecord(
            sourceType=source_type,
            url=_browser_source_url(cfg, code, surface, record.overlay_key),
            isActive=record.is_active,
            createdAt=record.created_at,
        )
        for source_type, surface in BROWSER_SOURCE_SURFACES.items()
    ]


async def get_overlay_stats(
    async_dal: Any, dal: Any, *, community_id: int, days: int
) -> OverlayStats:
    """Get overlay access statistics. Port of `getOverlayStats` (`GET .../overlay/stats`)."""
    _bind(dal)
    cutoff = datetime.now(UTC) - timedelta(days=days)

    log_rows = await async_dal.select_async(
        dal(
            (dal.overlay_access_log.community_id == community_id)
            & (dal.overlay_access_log.accessed_at > cutoff)
        )
    )
    daily: dict[str, dict[str, Any]] = {}
    for row in log_rows:
        accessed_at = row.accessed_at
        day_key = accessed_at.date().isoformat() if accessed_at else "unknown"
        bucket = daily.setdefault(day_key, {"access_count": 0, "ips": set()})
        bucket["access_count"] += 1
        if row.ip_address:
            bucket["ips"].add(row.ip_address)

    daily_stats = [
        OverlayDailyStat(date=day, access_count=data["access_count"], unique_ips=len(data["ips"]))
        for day, data in sorted(daily.items(), reverse=True)
    ]

    total_rows = await async_dal.select_async(
        dal(dal.community_overlay_tokens.community_id == community_id)
    )
    total = total_rows.first() if total_rows else None

    return OverlayStats(
        total_access_count=(total.access_count or 0) if total is not None else 0,
        last_accessed=_iso(total.last_accessed) if total is not None else None,
        daily=daily_stats,
    )
