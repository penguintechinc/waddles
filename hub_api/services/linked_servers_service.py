"""Linked servers & server-link request workflows (`000`/`046`/`052`/`063`).

Strict tenant + community scoping on admin routes and strict caller + tenant scoping on member
self-service routes. Respects the PII boundary: requester info exposes display name/username and
public UUID (`hub_users.uuid`), never raw email or phone.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from services.errors import bad_request, conflict, not_found
from services.schema import bind_auth_tables, bind_server_link_tables

_VALID_PLATFORMS = frozenset(
    {"discord", "slack", "twitch", "kick", "youtube", "mattermost", "teams"}
)
_VALID_LINK_TYPES = frozenset({"standard", "read_only", "announcement_only"})
_VALID_REQUEST_STATUSES = frozenset({"pending", "approved", "rejected"})
_VALID_SERVER_STATUSES = frozenset({"pending", "active", "inactive"})


def _iso(value: Any) -> str | None:
    return value.isoformat() if value else None


async def _user_display_map(
    async_dal: Any, dal: Any, user_ids: set[int]
) -> dict[int, tuple[str, str | None]]:
    if not user_ids:
        return {}
    rows = await async_dal.select_async(
        dal(dal.hub_users.id.belongs(list(user_ids))),
        dal.hub_users.id,
        dal.hub_users.uuid,
        dal.hub_users.display_name,
        dal.hub_users.username,
    )
    return {int(r.id): (str(r.uuid), r.display_name or r.username) for r in rows}


def _serialize_server(row: Any, users: dict[int, tuple[str, str | None]]) -> dict[str, Any]:
    added = users.get(int(row.added_by)) if row.added_by is not None else None
    return {
        "id": int(row.id),
        "platform": row.platform,
        "platformServerId": row.platform_server_id,
        "platformServerName": row.platform_server_name or row.name or row.platform_server_id,
        "linkType": row.link_type or "standard",
        "status": row.status or "active",
        "isPrimary": bool(row.is_primary),
        "addedBy": added[1] if added else None,
        "addedByUserId": added[0] if added else None,
        "verifiedAt": _iso(row.verified_at),
        "createdAt": _iso(row.created_at),
    }


def _serialize_request(
    row: Any,
    users: dict[int, tuple[str, str | None]],
    community: Any | None = None,
) -> dict[str, Any]:
    req_user = users.get(int(row.requested_by)) if row.requested_by is not None else None
    return {
        "id": int(row.id),
        "communityId": str(community.public_id) if community is not None else None,
        "communityName": (community.display_name or community.name)
        if community is not None
        else None,
        "communitySlug": community.name if community is not None else None,
        "platform": row.platform,
        "platformServerId": row.platform_server_id,
        "platformServerName": row.platform_server_name,
        "linkType": row.link_type or "standard",
        "status": row.status or "pending",
        "initiatedBy": row.initiated_by or "community",
        "reviewNote": row.review_note,
        "requestedBy": req_user[1] if req_user else None,
        "requestedByUserId": req_user[0] if req_user else None,
        "createdAt": _iso(row.created_at),
        "reviewedAt": _iso(row.reviewed_at),
    }


# ---------------------------------------------------------------------------
# Community admin operations
# ---------------------------------------------------------------------------


async def list_community_servers(
    async_dal: Any, dal: Any, *, community_id: int
) -> list[dict[str, Any]]:
    """List servers linked to `community_id`."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    rows = await async_dal.select_async(
        dal(dal.community_servers.community_id == community_id),
        orderby=~dal.community_servers.is_primary | dal.community_servers.platform,
    )
    user_ids = {int(r.added_by) for r in rows if r.added_by is not None}
    users = await _user_display_map(async_dal, dal, user_ids)
    return [_serialize_server(r, users) for r in rows]


async def update_community_server(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    server_id: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Update a linked server owned by `community_id` (enforces single primary server)."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.community_servers.id == server_id)
            & (dal.community_servers.community_id == community_id)
        )
    )
    if not rows:
        raise not_found("Server not found")

    updates: dict[str, Any] = {}
    if "isPrimary" in payload:
        is_primary = bool(payload["isPrimary"])
        if is_primary:
            await async_dal.update_async(
                dal.community_servers.community_id == community_id, is_primary=False
            )
        updates["is_primary"] = is_primary
    if "platformServerName" in payload:
        name = str(payload["platformServerName"] or "").strip() or None
        updates["platform_server_name"] = name
        updates["name"] = name
    if "linkType" in payload:
        link_type = str(payload["linkType"]).strip().lower()
        if link_type not in _VALID_LINK_TYPES:
            raise bad_request("Invalid linkType")
        updates["link_type"] = link_type
    if "status" in payload:
        status = str(payload["status"]).strip().lower()
        if status not in _VALID_SERVER_STATUSES:
            raise bad_request("Invalid status")
        updates["status"] = status

    if updates:
        await async_dal.update_async(dal.community_servers.id == server_id, **updates)

    refreshed = await async_dal.select_async(dal(dal.community_servers.id == server_id))
    row = refreshed.first()
    users = await _user_display_map(
        async_dal, dal, {int(row.added_by)} if row.added_by is not None else set()
    )
    return _serialize_server(row, users)


async def delete_community_server(
    async_dal: Any, dal: Any, *, community_id: int, server_id: int
) -> None:
    """Unlink a server owned by `community_id`."""
    bind_server_link_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.community_servers.id == server_id)
            & (dal.community_servers.community_id == community_id)
        )
    )
    if not rows:
        raise not_found("Server not found")
    await async_dal.delete_async(dal.community_servers.id == server_id)


async def list_community_link_requests(
    async_dal: Any, dal: Any, *, community_id: int, status: str | None = None
) -> list[dict[str, Any]]:
    """List server link requests for `community_id`."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    query = dal.server_link_requests.community_id == community_id
    if status and status != "all":
        if status not in _VALID_REQUEST_STATUSES:
            raise bad_request("Invalid status filter")
        query &= dal.server_link_requests.status == status
    rows = await async_dal.select_async(dal(query), orderby=~dal.server_link_requests.created_at)
    user_ids = {int(r.requested_by) for r in rows if r.requested_by is not None}
    users = await _user_display_map(async_dal, dal, user_ids)
    return [_serialize_request(r, users) for r in rows]


async def create_community_link_request(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    requested_by: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Create a community-initiated server link request."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    platform = str(payload.get("platform") or "").strip().lower()
    if platform not in _VALID_PLATFORMS:
        raise bad_request("Unsupported platform")
    server_id = str(payload.get("platformServerId") or "").strip()
    if not server_id:
        raise bad_request("platformServerId is required")
    server_name = str(payload.get("platformServerName") or "").strip() or None
    link_type = str(payload.get("linkType") or "standard").strip().lower()
    if link_type not in _VALID_LINK_TYPES:
        raise bad_request("Invalid linkType")

    dup = await async_dal.select_async(
        dal(
            (dal.server_link_requests.community_id == community_id)
            & (dal.server_link_requests.platform == platform)
            & (dal.server_link_requests.platform_server_id == server_id)
            & (dal.server_link_requests.status == "pending")
        )
    )
    if dup:
        raise conflict("A pending link request for this server already exists")

    now = datetime.now(UTC)
    new_id = await async_dal.insert_async(
        dal.server_link_requests,
        community_id=community_id,
        platform=platform,
        platform_server_id=server_id[:255],
        platform_server_name=server_name[:255] if server_name else None,
        requested_by=requested_by,
        status="pending",
        initiated_by="community",
        link_type=link_type,
        created_at=now,
    )
    rows = await async_dal.select_async(dal(dal.server_link_requests.id == new_id))
    row = rows.first()
    users = await _user_display_map(async_dal, dal, {requested_by})
    return _serialize_request(row, users)


async def approve_link_request(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    request_id: int,
    reviewer_id: int,
    note: str | None = None,
) -> dict[str, Any]:
    """Approve a pending link request and create/activate its `community_servers` row."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.server_link_requests.id == request_id)
            & (dal.server_link_requests.community_id == community_id)
        )
    )
    req_row = rows.first() if rows else None
    if req_row is None:
        raise not_found("Server link request not found")
    if req_row.status != "pending":
        raise bad_request(f"Request is already {req_row.status}")

    now = datetime.now(UTC)
    await async_dal.update_async(
        dal.server_link_requests.id == request_id,
        status="approved",
        reviewed_by=reviewer_id,
        review_note=(note or "").strip() or None,
        reviewed_at=now,
    )

    existing = await async_dal.select_async(
        dal(
            (dal.community_servers.community_id == community_id)
            & (dal.community_servers.platform == req_row.platform)
            & (dal.community_servers.platform_server_id == req_row.platform_server_id)
        )
    )
    if existing:
        await async_dal.update_async(
            dal.community_servers.id == existing.first().id,
            status="active",
            approved_by=reviewer_id,
            verified_at=now,
            platform_server_name=req_row.platform_server_name
            or existing.first().platform_server_name,
            link_type=req_row.link_type or "standard",
        )
    else:
        await async_dal.insert_async(
            dal.community_servers,
            community_id=community_id,
            platform=req_row.platform,
            platform_server_id=req_row.platform_server_id,
            platform_server_name=req_row.platform_server_name,
            name=req_row.platform_server_name,
            link_type=req_row.link_type or "standard",
            status="active",
            is_primary=False,
            config={},
            added_by=req_row.requested_by,
            approved_by=reviewer_id,
            verified_at=now,
            created_at=now,
        )

    refreshed = await async_dal.select_async(dal(dal.server_link_requests.id == request_id))
    row = refreshed.first()
    users = await _user_display_map(
        async_dal, dal, {int(row.requested_by)} if row.requested_by is not None else set()
    )
    return _serialize_request(row, users)


async def reject_link_request(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    request_id: int,
    reviewer_id: int,
    note: str | None = None,
) -> dict[str, Any]:
    """Reject a pending link request belonging to `community_id`."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.server_link_requests.id == request_id)
            & (dal.server_link_requests.community_id == community_id)
        )
    )
    req_row = rows.first() if rows else None
    if req_row is None:
        raise not_found("Server link request not found")
    if req_row.status != "pending":
        raise bad_request(f"Request is already {req_row.status}")

    now = datetime.now(UTC)
    await async_dal.update_async(
        dal.server_link_requests.id == request_id,
        status="rejected",
        reviewed_by=reviewer_id,
        review_note=(note or "").strip() or None,
        reviewed_at=now,
    )
    refreshed = await async_dal.select_async(dal(dal.server_link_requests.id == request_id))
    row = refreshed.first()
    users = await _user_display_map(
        async_dal, dal, {int(row.requested_by)} if row.requested_by is not None else set()
    )
    return _serialize_request(row, users)


# ---------------------------------------------------------------------------
# Member self-service server link requests
# ---------------------------------------------------------------------------


async def list_my_link_requests(
    async_dal: Any, dal: Any, *, user_id: int, tenant_id: int
) -> list[dict[str, Any]]:
    """List link requests initiated by `user_id` within `tenant_id`."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.server_link_requests.requested_by == user_id)
            & (dal.communities.tenant_id == tenant_id)
        ),
        dal.server_link_requests.ALL,
        dal.communities.ALL,
        left=dal.communities.on(dal.server_link_requests.community_id == dal.communities.id),
        orderby=~dal.server_link_requests.created_at,
    )
    users = await _user_display_map(async_dal, dal, {user_id})
    return [_serialize_request(r.server_link_requests, users, r.communities) for r in rows]


async def create_my_link_request(
    async_dal: Any,
    dal: Any,
    *,
    user_id: int,
    tenant_id: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Create a member-initiated link request scoped strictly to `tenant_id`."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    platform = str(payload.get("platform") or "").strip().lower()
    if platform not in _VALID_PLATFORMS:
        raise bad_request("Unsupported platform")

    slug = str(payload.get("communitySlug") or "").strip()
    comm_uuid = str(payload.get("communityId") or "").strip()
    if not slug and not comm_uuid:
        raise bad_request("communitySlug or communityId is required")

    if comm_uuid:
        comm_rows = await async_dal.select_async(
            dal(
                (dal.communities.public_id == comm_uuid)
                & (dal.communities.tenant_id == tenant_id)
                & (dal.communities.is_active == True)  # noqa: E712
            )
        )
    else:
        comm_rows = await async_dal.select_async(
            dal(
                (dal.communities.name == slug)
                & (dal.communities.tenant_id == tenant_id)
                & (dal.communities.is_active == True)  # noqa: E712
            )
        )
    community = comm_rows.first() if comm_rows else None
    if community is None:
        raise not_found("Community not found")

    raw_server_id = str(payload.get("platformServerId") or "").strip()
    raw_server_name = str(payload.get("platformServerName") or "").strip() or None
    if not raw_server_id:
        ident_rows = await async_dal.select_async(
            dal(
                (dal.hub_user_identities.hub_user_id == user_id)
                & (dal.hub_user_identities.platform == platform)
            )
        )
        ident = ident_rows.first() if ident_rows else None
        if ident is None:
            raise bad_request(f"Link your {platform} account before requesting a community link")
        raw_server_id = str(ident.platform_user_id)
        if not raw_server_name:
            raw_server_name = ident.platform_username

    dup = await async_dal.select_async(
        dal(
            (dal.server_link_requests.community_id == int(community.id))
            & (dal.server_link_requests.platform == platform)
            & (dal.server_link_requests.platform_server_id == raw_server_id)
            & (dal.server_link_requests.status == "pending")
        )
    )
    if dup:
        raise conflict("A pending link request for this community and platform already exists")

    now = datetime.now(UTC)
    new_id = await async_dal.insert_async(
        dal.server_link_requests,
        community_id=int(community.id),
        platform=platform,
        platform_server_id=raw_server_id[:255],
        platform_server_name=raw_server_name[:255] if raw_server_name else None,
        requested_by=user_id,
        status="pending",
        initiated_by="platform",
        link_type="standard",
        created_at=now,
    )
    rows = await async_dal.select_async(dal(dal.server_link_requests.id == new_id))
    users = await _user_display_map(async_dal, dal, {user_id})
    return _serialize_request(rows.first(), users, community)


async def cancel_my_link_request(
    async_dal: Any, dal: Any, *, user_id: int, tenant_id: int, request_id: int
) -> None:
    """Cancel a pending link request owned by `user_id` within `tenant_id`."""
    bind_auth_tables(dal)
    bind_server_link_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.server_link_requests.id == request_id)
            & (dal.server_link_requests.requested_by == user_id)
            & (dal.communities.tenant_id == tenant_id)
        ),
        dal.server_link_requests.ALL,
        dal.communities.tenant_id,
        left=dal.communities.on(dal.server_link_requests.community_id == dal.communities.id),
    )
    row = rows.first().server_link_requests if rows else None
    if row is None:
        raise not_found("Server link request not found")
    if row.status != "pending":
        raise bad_request("Only pending requests can be cancelled")
    await async_dal.delete_async(dal.server_link_requests.id == request_id)
