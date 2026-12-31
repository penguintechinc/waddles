"""Mirror-group CRUD backed by `mirror_groups` and `mirror_group_members`.

Migrations: `046_add_remaining_admin_tables.sql` & `057_community_interaction.sql`.
Every operation verifies community ownership (preventing cross-community server IDOR).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from services.community_common import ensure_community_tables
from services.errors import bad_request, conflict, not_found
from services.schema import bind_mirror_group_tables

logger = logging.getLogger(__name__)

VALID_DIRECTIONS: Final = frozenset(
    {"bidirectional", "send_only", "receive_only", "both", "to_hub", "from_hub"}
)
VALID_CHANNEL_TYPES: Final = frozenset({"chat", "forum"})


@dataclass(slots=True, frozen=True)
class MirrorServerDTO:
    """Minimal server summary nested inside a mirror-group member."""

    id: int
    platform: str
    platformServerId: str
    platformServerName: str


@dataclass(slots=True, frozen=True)
class MirrorGroupMemberDTO:
    """Wire DTO for one `mirror_group_members` row joined to `community_servers`."""

    id: int
    mirrorGroupId: int
    communityServerId: int
    communityServerChannelId: int | None
    direction: str
    isActive: bool
    server: MirrorServerDTO
    createdAt: str | None = None
    updatedAt: str | None = None


@dataclass(slots=True, frozen=True)
class MirrorGroupSummaryDTO:
    """List-view DTO for a mirror group (includes member count)."""

    id: int
    communityId: str
    name: str
    description: str
    isActive: bool
    channelType: str
    config: dict[str, Any] = field(default_factory=dict)
    memberCount: int = 0
    createdAt: str | None = None
    updatedAt: str | None = None


@dataclass(slots=True, frozen=True)
class MirrorGroupDetailDTO:
    """Detail-view DTO for a mirror group including connected server members."""

    id: int
    communityId: str
    name: str
    description: str
    isActive: bool
    channelType: str
    config: dict[str, Any] = field(default_factory=dict)
    memberCount: int = 0
    members: list[MirrorGroupMemberDTO] = field(default_factory=list)
    createdAt: str | None = None
    updatedAt: str | None = None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _member_dtos(dal: Any, group_id: int) -> list[MirrorGroupMemberDTO]:
    mgm = dal.mirror_group_members
    cs = dal.community_servers
    rows = dal(mgm.mirror_group_id == group_id).select(orderby=mgm.id)
    if not rows:
        return []
    server_ids = sorted({int(r.community_server_id) for r in rows})
    server_rows = dal(cs.id.belongs(server_ids)).select()
    servers = {int(s.id): s for s in server_rows}
    out: list[MirrorGroupMemberDTO] = []
    for row in rows:
        srv = servers.get(int(row.community_server_id))
        if srv is None:
            continue
        out.append(
            MirrorGroupMemberDTO(
                id=int(row.id),
                mirrorGroupId=int(row.mirror_group_id),
                communityServerId=int(row.community_server_id),
                communityServerChannelId=(
                    None
                    if row.community_server_channel_id is None
                    else int(row.community_server_channel_id)
                ),
                direction=str(row.direction or "bidirectional"),
                isActive=bool(row.is_active),
                server=MirrorServerDTO(
                    id=int(srv.id),
                    platform=str(srv.platform),
                    platformServerId=str(srv.platform_server_id),
                    platformServerName=str(srv.platform_server_name or srv.platform_server_id),
                ),
                createdAt=_iso(row.created_at),
                updatedAt=_iso(row.updated_at),
            )
        )
    return out


def _list_groups_sync(
    dal: Any, community_id: int, public_community_id: str
) -> list[MirrorGroupSummaryDTO]:
    ensure_community_tables(dal)
    bind_mirror_group_tables(dal)
    mg = dal.mirror_groups
    mgm = dal.mirror_group_members
    rows = list(dal(mg.community_id == community_id).select(orderby=mg.created_at | mg.id))
    if not rows:
        return []
    group_ids = [int(r.id) for r in rows]
    member_rows = list(dal(mgm.mirror_group_id.belongs(group_ids)).select(mgm.mirror_group_id))
    counts: dict[int, int] = {}
    for m in member_rows:
        gid = int(m.mirror_group_id)
        counts[gid] = counts.get(gid, 0) + 1
    return [
        MirrorGroupSummaryDTO(
            id=int(r.id),
            communityId=public_community_id,
            name=str(r.name),
            description=str(r.description or ""),
            isActive=bool(r.is_active),
            channelType=str(r.channel_type or "chat"),
            config=r.config if isinstance(r.config, dict) else {},
            memberCount=counts.get(int(r.id), 0),
            createdAt=_iso(r.created_at),
            updatedAt=_iso(r.updated_at),
        )
        for r in rows
    ]


async def list_groups(
    dal: Any, *, community_id: int, public_community_id: str
) -> list[MirrorGroupSummaryDTO]:
    """List mirror groups for `community_id` with member counts."""
    return await asyncio.to_thread(_list_groups_sync, dal, community_id, public_community_id)


def _get_group_sync(
    dal: Any, community_id: int, public_community_id: str, group_id: int
) -> MirrorGroupDetailDTO:
    ensure_community_tables(dal)
    bind_mirror_group_tables(dal)
    mg = dal.mirror_groups
    row = dal((mg.id == group_id) & (mg.community_id == community_id)).select().first()
    if row is None:
        raise not_found("Mirror group not found")
    members = _member_dtos(dal, group_id)
    return MirrorGroupDetailDTO(
        id=int(row.id),
        communityId=public_community_id,
        name=str(row.name),
        description=str(row.description or ""),
        isActive=bool(row.is_active),
        channelType=str(row.channel_type or "chat"),
        config=row.config if isinstance(row.config, dict) else {},
        memberCount=len(members),
        members=members,
        createdAt=_iso(row.created_at),
        updatedAt=_iso(row.updated_at),
    )


async def get_group(
    dal: Any, *, community_id: int, public_community_id: str, group_id: int
) -> MirrorGroupDetailDTO:
    """Return one mirror group and its members (404 if missing or foreign)."""
    return await asyncio.to_thread(
        _get_group_sync, dal, community_id, public_community_id, group_id
    )


def _create_group_sync(
    dal: Any,
    community_id: int,
    public_community_id: str,
    *,
    name: str,
    description: str,
    channel_type: str,
    config: dict[str, Any],
    created_by: int | None,
) -> MirrorGroupDetailDTO:
    ensure_community_tables(dal)
    bind_mirror_group_tables(dal)
    now = datetime.now(UTC)
    group_id = int(
        dal.mirror_groups.insert(
            community_id=community_id,
            name=name,
            description=description,
            is_active=True,
            config=config,
            channel_type=channel_type,
            created_by=created_by if created_by and created_by > 0 else None,
            created_at=now,
            updated_at=now,
        )
    )
    dal.commit()
    return _get_group_sync(dal, community_id, public_community_id, group_id)


async def create_group(
    dal: Any,
    *,
    community_id: int,
    public_community_id: str,
    name: str,
    description: str = "",
    channel_type: str = "chat",
    config: dict[str, Any] | None = None,
    created_by: int | None = None,
) -> MirrorGroupDetailDTO:
    """Create a mirror group in `community_id`."""
    clean_name = (name or "").strip()
    if not clean_name:
        raise bad_request("Mirror group name is required")
    if len(clean_name) > 100:
        raise bad_request("Mirror group name must be 100 characters or fewer")
    clean_channel = (channel_type or "chat").strip().lower()
    if clean_channel not in VALID_CHANNEL_TYPES:
        raise bad_request("channelType must be 'chat' or 'forum'")
    return await asyncio.to_thread(
        _create_group_sync,
        dal,
        community_id,
        public_community_id,
        name=clean_name,
        description=(description or "").strip(),
        channel_type=clean_channel,
        config=config if isinstance(config, dict) else {},
        created_by=created_by,
    )


def _update_group_sync(
    dal: Any,
    community_id: int,
    public_community_id: str,
    group_id: int,
    updates: dict[str, Any],
) -> MirrorGroupDetailDTO:
    ensure_community_tables(dal)
    bind_mirror_group_tables(dal)
    mg = dal.mirror_groups
    row = dal((mg.id == group_id) & (mg.community_id == community_id)).select().first()
    if row is None:
        raise not_found("Mirror group not found")
    updates["updated_at"] = datetime.now(UTC)
    dal((mg.id == group_id) & (mg.community_id == community_id)).update(**updates)
    dal.commit()
    return _get_group_sync(dal, community_id, public_community_id, group_id)


async def update_group(
    dal: Any,
    *,
    community_id: int,
    public_community_id: str,
    group_id: int,
    name: str | None = None,
    description: str | None = None,
    is_active: bool | None = None,
    channel_type: str | None = None,
    config: dict[str, Any] | None = None,
) -> MirrorGroupDetailDTO:
    """Update a mirror group's metadata or active state."""
    updates: dict[str, Any] = {}
    if name is not None:
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 100:
            raise bad_request("Mirror group name must be 1..100 characters")
        updates["name"] = clean_name
    if description is not None:
        updates["description"] = description.strip()
    if is_active is not None:
        updates["is_active"] = bool(is_active)
    if channel_type is not None:
        clean_channel = channel_type.strip().lower()
        if clean_channel not in VALID_CHANNEL_TYPES:
            raise bad_request("channelType must be 'chat' or 'forum'")
        updates["channel_type"] = clean_channel
    if config is not None:
        updates["config"] = config
    if not updates:
        raise bad_request("No updates provided")
    return await asyncio.to_thread(
        _update_group_sync, dal, community_id, public_community_id, group_id, updates
    )


def _delete_group_sync(dal: Any, community_id: int, group_id: int) -> bool:
    ensure_community_tables(dal)
    bind_mirror_group_tables(dal)
    mg = dal.mirror_groups
    row = dal((mg.id == group_id) & (mg.community_id == community_id)).select().first()
    if row is None:
        return False
    dal(dal.mirror_group_members.mirror_group_id == group_id).delete()
    dal((mg.id == group_id) & (mg.community_id == community_id)).delete()
    dal.commit()
    return True


async def delete_group(dal: Any, *, community_id: int, group_id: int) -> None:
    """Delete a mirror group and its members (404 when absent or foreign)."""
    deleted = await asyncio.to_thread(_delete_group_sync, dal, community_id, group_id)
    if not deleted:
        raise not_found("Mirror group not found")


def _add_member_sync(
    dal: Any,
    community_id: int,
    group_id: int,
    *,
    server_id: int,
    channel_id: int | None,
    direction: str,
) -> MirrorGroupMemberDTO:
    ensure_community_tables(dal)
    bind_mirror_group_tables(dal)
    mg = dal.mirror_groups
    cs = dal.community_servers
    mgm = dal.mirror_group_members
    if dal((mg.id == group_id) & (mg.community_id == community_id)).select().first() is None:
        raise not_found("Mirror group not found")
    server = dal((cs.id == server_id) & (cs.community_id == community_id)).select().first()
    if server is None:
        raise not_found("Server not found in this community")
    dup = (
        dal((mgm.mirror_group_id == group_id) & (mgm.community_server_id == server_id))
        .select()
        .first()
    )
    if dup is not None:
        raise conflict("Server is already a member of this mirror group")
    now = datetime.now(UTC)
    member_id = int(
        mgm.insert(
            mirror_group_id=group_id,
            community_server_id=server_id,
            community_server_channel_id=channel_id,
            direction=direction,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
    )
    dal.commit()
    members = _member_dtos(dal, group_id)
    return next(m for m in members if m.id == member_id)


async def add_member(
    dal: Any,
    *,
    community_id: int,
    group_id: int,
    server_id: int,
    channel_id: int | None = None,
    direction: str = "bidirectional",
) -> MirrorGroupMemberDTO:
    """Attach a server belonging to `community_id` to a mirror group."""
    clean_dir = (direction or "bidirectional").strip().lower()
    if clean_dir not in VALID_DIRECTIONS:
        raise bad_request(f"direction must be one of: {', '.join(sorted(VALID_DIRECTIONS))}")
    return await asyncio.to_thread(
        _add_member_sync,
        dal,
        community_id,
        group_id,
        server_id=server_id,
        channel_id=channel_id,
        direction=clean_dir,
    )


def _update_member_sync(
    dal: Any,
    community_id: int,
    group_id: int,
    member_id: int,
    updates: dict[str, Any],
) -> MirrorGroupMemberDTO:
    ensure_community_tables(dal)
    bind_mirror_group_tables(dal)
    mg = dal.mirror_groups
    mgm = dal.mirror_group_members
    if dal((mg.id == group_id) & (mg.community_id == community_id)).select().first() is None:
        raise not_found("Mirror group not found")
    row = dal((mgm.id == member_id) & (mgm.mirror_group_id == group_id)).select().first()
    if row is None:
        raise not_found("Mirror group member not found")
    updates["updated_at"] = datetime.now(UTC)
    dal((mgm.id == member_id) & (mgm.mirror_group_id == group_id)).update(**updates)
    dal.commit()
    members = _member_dtos(dal, group_id)
    return next(m for m in members if m.id == member_id)


async def update_member(
    dal: Any,
    *,
    community_id: int,
    group_id: int,
    member_id: int,
    direction: str | None = None,
    is_active: bool | None = None,
    channel_id: int | None = None,
) -> MirrorGroupMemberDTO:
    """Update a mirror-group member's direction, active flag, or channel link."""
    updates: dict[str, Any] = {}
    if direction is not None:
        clean_dir = direction.strip().lower()
        if clean_dir not in VALID_DIRECTIONS:
            raise bad_request(f"direction must be one of: {', '.join(sorted(VALID_DIRECTIONS))}")
        updates["direction"] = clean_dir
    if is_active is not None:
        updates["is_active"] = bool(is_active)
    if channel_id is not None:
        updates["community_server_channel_id"] = channel_id
    if not updates:
        raise bad_request("No updates provided")
    return await asyncio.to_thread(
        _update_member_sync, dal, community_id, group_id, member_id, updates
    )


def _remove_member_sync(dal: Any, community_id: int, group_id: int, member_id: int) -> bool:
    ensure_community_tables(dal)
    bind_mirror_group_tables(dal)
    mg = dal.mirror_groups
    mgm = dal.mirror_group_members
    if dal((mg.id == group_id) & (mg.community_id == community_id)).select().first() is None:
        return False
    deleted = int(dal((mgm.id == member_id) & (mgm.mirror_group_id == group_id)).delete())
    dal.commit()
    return deleted > 0


async def remove_member(dal: Any, *, community_id: int, group_id: int, member_id: int) -> None:
    """Detach a member from a mirror group (404 when absent or foreign)."""
    deleted = await asyncio.to_thread(_remove_member_sync, dal, community_id, group_id, member_id)
    if not deleted:
        raise not_found("Mirror group member not found")
