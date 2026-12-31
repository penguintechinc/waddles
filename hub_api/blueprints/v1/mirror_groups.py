"""v1 `mirror_groups` blueprint -- cross-server message mirroring CRUD."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from flask_core.tenancy import tenant_middleware
from quart import Blueprint, current_app, request
from quart_schema import validate_request, validate_response

from services import mirror_groups_service as svc
from services.community_common import api_error
from services.community_public_id import lookup_public_id
from services.current_user import get_optional_current_user_id
from services.errors import ApiError
from services.route_guards import community_admin_guard

logger = logging.getLogger(__name__)

mirror_groups_bp = Blueprint("v1_mirror_groups", __name__, url_prefix="/api/v1/admin")


def _err(exc: ApiError) -> tuple[dict[str, Any], int]:
    return api_error(exc.message, status_code=exc.status_code, code=exc.code)


@dataclass(slots=True, frozen=True)
class MirrorGroupsListResponse:
    """Response DTO for `GET .../mirror-groups`."""

    success: bool
    groups: list[svc.MirrorGroupSummaryDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class MirrorGroupResponse:
    """Response DTO for single mirror-group endpoints."""

    success: bool
    group: svc.MirrorGroupDetailDTO


@dataclass(slots=True, frozen=True)
class MirrorGroupMemberResponse:
    """Response DTO for mirror-group member create/update endpoints."""

    success: bool
    member: svc.MirrorGroupMemberDTO


@dataclass(slots=True, frozen=True)
class MirrorGroupMessageResponse:
    """Response DTO for delete endpoints."""

    success: bool
    message: str


@dataclass(slots=True, frozen=True)
class CreateMirrorGroupRequest:
    """Request DTO for `POST .../mirror-groups`."""

    name: str
    description: str = ""
    channelType: str = "chat"
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class UpdateMirrorGroupRequest:
    """Request DTO for `PUT .../mirror-groups/<group_id>`."""

    name: str | None = None
    description: str | None = None
    isActive: bool | None = None
    channelType: str | None = None
    config: dict[str, Any] | None = None


@dataclass(slots=True, frozen=True)
class AddMirrorGroupMemberRequest:
    """Request DTO for `POST .../mirror-groups/<group_id>/members`."""

    communityServerId: int
    direction: str = "bidirectional"
    communityServerChannelId: int | None = None


@dataclass(slots=True, frozen=True)
class UpdateMirrorGroupMemberRequest:
    """Request DTO for `PUT .../mirror-groups/<group_id>/members/<member_id>`."""

    direction: str | None = None
    isActive: bool | None = None
    communityServerChannelId: int | None = None


@mirror_groups_bp.route("/<cuuid:community_id>/mirror-groups", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(MirrorGroupsListResponse)
async def list_mirror_groups(
    community_id: int,
) -> MirrorGroupsListResponse | tuple[dict[str, Any], int]:
    """List mirror groups for a community."""
    public_id = await lookup_public_id(community_id)
    groups = await svc.list_groups(
        current_app.config["dal"], community_id=community_id, public_community_id=public_id
    )
    return MirrorGroupsListResponse(success=True, groups=groups)


@mirror_groups_bp.route("/<cuuid:community_id>/mirror-groups", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(CreateMirrorGroupRequest)
@validate_response(MirrorGroupResponse, 201)
async def create_mirror_group(
    data: CreateMirrorGroupRequest, community_id: int
) -> tuple[MirrorGroupResponse, int] | tuple[dict[str, Any], int]:
    """Create a mirror group in a community."""
    created_by = get_optional_current_user_id(request)
    try:
        public_id = await lookup_public_id(community_id)
        group = await svc.create_group(
            current_app.config["dal"],
            community_id=community_id,
            public_community_id=public_id,
            name=data.name,
            description=data.description,
            channel_type=data.channelType,
            config=data.config,
            created_by=created_by,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return MirrorGroupResponse(success=True, group=group), 201


@mirror_groups_bp.route("/<cuuid:community_id>/mirror-groups/<int:group_id>", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(MirrorGroupResponse)
async def get_mirror_group(
    community_id: int, group_id: int
) -> MirrorGroupResponse | tuple[dict[str, Any], int]:
    """Fetch one mirror group and its connected servers."""
    try:
        public_id = await lookup_public_id(community_id)
        group = await svc.get_group(
            current_app.config["dal"],
            community_id=community_id,
            public_community_id=public_id,
            group_id=group_id,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return MirrorGroupResponse(success=True, group=group)


@mirror_groups_bp.route("/<cuuid:community_id>/mirror-groups/<int:group_id>", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(UpdateMirrorGroupRequest)
@validate_response(MirrorGroupResponse)
async def update_mirror_group(
    data: UpdateMirrorGroupRequest, community_id: int, group_id: int
) -> MirrorGroupResponse | tuple[dict[str, Any], int]:
    """Update a mirror group."""
    try:
        public_id = await lookup_public_id(community_id)
        group = await svc.update_group(
            current_app.config["dal"],
            community_id=community_id,
            public_community_id=public_id,
            group_id=group_id,
            name=data.name,
            description=data.description,
            is_active=data.isActive,
            channel_type=data.channelType,
            config=data.config,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return MirrorGroupResponse(success=True, group=group)


@mirror_groups_bp.route("/<cuuid:community_id>/mirror-groups/<int:group_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(MirrorGroupMessageResponse)
async def delete_mirror_group(
    community_id: int, group_id: int
) -> MirrorGroupMessageResponse | tuple[dict[str, Any], int]:
    """Delete a mirror group and all its member bindings."""
    try:
        await svc.delete_group(
            current_app.config["dal"], community_id=community_id, group_id=group_id
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return MirrorGroupMessageResponse(success=True, message="Mirror group deleted")


@mirror_groups_bp.route(
    "/<cuuid:community_id>/mirror-groups/<int:group_id>/members", methods=["POST"]
)
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(AddMirrorGroupMemberRequest)
@validate_response(MirrorGroupMemberResponse, 201)
async def add_mirror_group_member(
    data: AddMirrorGroupMemberRequest, community_id: int, group_id: int
) -> tuple[MirrorGroupMemberResponse, int] | tuple[dict[str, Any], int]:
    """Attach a community server to a mirror group."""
    try:
        member = await svc.add_member(
            current_app.config["dal"],
            community_id=community_id,
            group_id=group_id,
            server_id=data.communityServerId,
            channel_id=data.communityServerChannelId,
            direction=data.direction,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return MirrorGroupMemberResponse(success=True, member=member), 201


@mirror_groups_bp.route(
    "/<cuuid:community_id>/mirror-groups/<int:group_id>/members/<int:member_id>", methods=["PUT"]
)
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(UpdateMirrorGroupMemberRequest)
@validate_response(MirrorGroupMemberResponse)
async def update_mirror_group_member(
    data: UpdateMirrorGroupMemberRequest,
    community_id: int,
    group_id: int,
    member_id: int,
) -> MirrorGroupMemberResponse | tuple[dict[str, Any], int]:
    """Update direction, active state, or channel link on a mirror-group member."""
    try:
        member = await svc.update_member(
            current_app.config["dal"],
            community_id=community_id,
            group_id=group_id,
            member_id=member_id,
            direction=data.direction,
            is_active=data.isActive,
            channel_id=data.communityServerChannelId,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return MirrorGroupMemberResponse(success=True, member=member)


@mirror_groups_bp.route(
    "/<cuuid:community_id>/mirror-groups/<int:group_id>/members/<int:member_id>", methods=["DELETE"]
)
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(MirrorGroupMessageResponse)
async def delete_mirror_group_member(
    community_id: int, group_id: int, member_id: int
) -> MirrorGroupMessageResponse | tuple[dict[str, Any], int]:
    """Remove a server from a mirror group."""
    try:
        await svc.remove_member(
            current_app.config["dal"],
            community_id=community_id,
            group_id=group_id,
            member_id=member_id,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return MirrorGroupMessageResponse(success=True, message="Member removed")


BLUEPRINTS: list[Blueprint] = [mirror_groups_bp]
