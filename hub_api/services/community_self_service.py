"""Member-facing community self-create and recent-activity feed.

Self-create CALLS `superadmin_service.create_community` (name validation, free-tier cap, role
seeding and the creator's link to the seeded owner/admin role all live there). Authority is always
the role's scopes, never a role name.

The activity feed merges `community_members.joined_at` (active, non-banned members),
published announcements, and recent forum posts, newest first, exposing hub user/entity
public UUIDs only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from services import superadmin_service
from services import tenant_access_policy as tap
from services.community_common import ensure_community_tables
from services.errors import ApiError
from services.membership_state import MembershipState

#: Opt-out kill-switch for community self-create (unseen/OFF = enabled; ON = emergency disable).
FLAG_DISABLE_COMMUNITY_SELF_CREATE: Final = "waddles.disable-community-self-create"

KIND_MEMBER_JOINED: Final = 1
KIND_ANNOUNCEMENT: Final = 2
KIND_FORUM_POST: Final = 3

_EXCERPT_MAX_LEN: Final = 220


@dataclass(slots=True, frozen=True)
class ActivityItem:
    """One feed entry; `kind` is the int enum above, ids are public UUIDs (never numeric)."""

    kind: int
    at: str
    createdAt: str  # noqa: N815 - wire contract is camelCase
    actorId: str | None  # noqa: N815
    actorName: str | None  # noqa: N815
    title: str | None
    excerpt: str | None = None
    isPinned: bool = False  # noqa: N815
    announcementType: str | None = None  # noqa: N815
    channelId: str | None = None  # noqa: N815
    channelName: str | None = None  # noqa: N815
    postId: str | None = None  # noqa: N815
    replyCount: int | None = None  # noqa: N815


async def create_own_community(
    async_dal: Any,
    dal: Any,
    *,
    caller_id: int,
    tenant_slug: str,
    tenant_id: int,
    name: str,
    display_name: str | None,
    description: str | None,
    platform: str,
    community_type: str | None,
    caller_is_admin: bool = False,
    install_dal: Any = None,
) -> Any:
    """Create a community in the caller's tenant and make the caller its admin-role holder."""
    if not caller_is_admin:
        if not await tap.is_community_self_create_enabled(async_dal, dal, tenant_id=tenant_id):
            raise ApiError(
                "Community creation by members is disabled for this tenant",
                403,
                tap.ERR_SELF_CREATE_DISABLED,
            )
        if not await tap.is_user_verified(
            async_dal, dal, user_id=caller_id, install_dal=install_dal
        ):
            raise ApiError(
                "Verify your email address or link an OAuth account before creating a community",
                403,
                tap.ERR_USER_VERIFICATION_REQUIRED,
            )
    community = await superadmin_service.create_community(
        async_dal,
        dal,
        name=name,
        display_name=display_name,
        description=description,
        platform=platform,
        platform_server_id=None,  # server binding only via the verified pairing/bot-install flow
        is_public=None,
        community_type=community_type,
        caller_id=caller_id,
        tenant_slug=tenant_slug,
        tenant_id=tenant_id,
    )
    return community


def _iso(value: Any) -> str:
    """ISO8601 for a datetime (sqlite may hand back a str)."""
    return str(value.isoformat() if hasattr(value, "isoformat") else value)


def _excerpt(value: Any, max_len: int = _EXCERPT_MAX_LEN) -> str | None:
    """Collapse whitespace and bound a body preview string."""
    if not isinstance(value, str):
        return None
    collapsed = " ".join(value.split())
    if not collapsed:
        return None
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 1].rstrip() + "…"


def list_activity(dal: Any, *, community_id: int, limit: int) -> list[ActivityItem]:
    """Newest-first merge of member joins, published announcements, and forum posts."""
    ensure_community_tables(dal)
    members = dal.community_members
    not_banned = (members.membership_state == None) | (  # noqa: E711
        members.membership_state != int(MembershipState.BANNED)
    )
    joins = dal(
        (members.community_id == community_id)
        & (members.is_active == True)  # noqa: E712
        & (members.joined_at != None)  # noqa: E711
        & not_banned
    ).select(orderby=~members.joined_at, limitby=(0, limit))
    ann = dal.announcements
    posts = dal((ann.community_id == community_id) & (ann.status == "published")).select(
        orderby=~ann.published_at, limitby=(0, limit)
    )
    fp = dal.hub_forum_posts
    forum_posts = dal(fp.community_id == community_id).select(
        orderby=~fp.created_at, limitby=(0, limit)
    )

    channel_ids = {int(p.hub_channel_id) for p in forum_posts if p.hub_channel_id is not None}
    channels: dict[int, tuple[str | None, str | None]] = {}
    if channel_ids:
        hc = dal.hub_channels
        for row in dal(
            (hc.id.belongs(sorted(channel_ids))) & (hc.community_id == community_id)
        ).select(hc.id, hc.public_id, hc.name):
            channels[int(row.id)] = (str(row.public_id) if row.public_id else None, row.name)

    user_ids = {int(m.user_id) for m in joins if str(m.user_id).isdigit()}
    user_ids |= {int(a.created_by) for a in posts if a.created_by is not None}
    user_ids |= {int(p.author_hub_user_id) for p in forum_posts if p.author_hub_user_id is not None}
    users: dict[int, tuple[str | None, str | None]] = {}
    if user_ids:
        hu = dal.hub_users
        has_display_name = "display_name" in hu.fields
        cols = (
            (hu.id, hu.uuid, hu.username, hu.display_name)
            if has_display_name
            else (
                hu.id,
                hu.uuid,
                hu.username,
            )
        )
        for row in dal(hu.id.belongs(sorted(user_ids))).select(*cols):
            display = getattr(row, "display_name", None) if has_display_name else None
            users[int(row.id)] = (
                str(row.uuid) if row.uuid else None,
                str(display) if display else row.username,
            )

    def actor(raw: Any) -> tuple[str | None, str | None]:
        if raw is None or not str(raw).isdigit():
            return None, None
        return users.get(int(raw), (None, None))

    entries: list[ActivityItem] = []
    for m in joins:
        at = _iso(m.joined_at)
        uid, uname = actor(m.user_id)
        entries.append(
            ActivityItem(
                kind=KIND_MEMBER_JOINED,
                at=at,
                createdAt=at,
                actorId=uid,
                actorName=uname or m.display_name,
                title=None,
            )
        )
    for a in posts:
        when = a.published_at or a.created_at
        if when is None:
            continue
        at = _iso(when)
        created = _iso(a.created_at or when)
        uid, uname = actor(a.created_by)
        entries.append(
            ActivityItem(
                kind=KIND_ANNOUNCEMENT,
                at=at,
                createdAt=created,
                actorId=uid,
                actorName=uname or a.created_by_name,
                title=a.title,
                excerpt=_excerpt(a.content),
                isPinned=bool(a.is_pinned),
                announcementType=str(a.announcement_type) if a.announcement_type else "general",
            )
        )
    for p in forum_posts:
        when = p.created_at
        if when is None:
            continue
        at = _iso(when)
        uid, uname = actor(p.author_hub_user_id)
        ch_pid, ch_name = channels.get(int(p.hub_channel_id), (None, None))
        entries.append(
            ActivityItem(
                kind=KIND_FORUM_POST,
                at=at,
                createdAt=at,
                actorId=uid,
                actorName=uname or p.author_username,
                title=p.title,
                excerpt=_excerpt(p.body),
                isPinned=bool(p.is_pinned),
                channelId=ch_pid,
                channelName=ch_name,
                postId=str(p.public_id) if p.public_id else None,
                replyCount=int(p.reply_count or 0),
            )
        )
    entries.sort(key=lambda e: e.at, reverse=True)
    return entries[:limit]
