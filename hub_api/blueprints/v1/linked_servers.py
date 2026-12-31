"""v1 `linked_servers` blueprints -- admin server linking + member link requests.

Admin routes (`/api/v1/admin/<cuuid:community_id>/...`) carry `@tenant_middleware` +
`@community_admin_guard`. Member self-service routes (`/api/v1/communities/server-link-requests`)
carry `@tenant_middleware` + `@auth_required` and scope strictly to the caller within their
validated tenant.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, cast

from flask_core.api_utils import auth_required, error_response
from flask_core.tenancy import get_tenant_context, tenant_middleware
from quart import Blueprint, Response, current_app, request
from quart_schema import validate_response

from services import linked_servers_service as svc
from services.current_user import get_current_user_id
from services.dto_response import jsonify_dto
from services.errors import ApiError, unauthorized
from services.route_guards import community_admin_guard

logger = logging.getLogger(__name__)

linked_servers_admin_bp = Blueprint("v1_linked_servers_admin", __name__, url_prefix="/api/v1/admin")
linked_servers_member_bp = Blueprint(
    "v1_linked_servers_member", __name__, url_prefix="/api/v1/communities"
)


def _dal() -> tuple[Any, Any]:
    return current_app.config["async_dal"], current_app.config["dal"]


def _err(exc: ApiError) -> tuple[dict[str, object], int]:
    return cast(
        tuple[dict[str, object], int], error_response(exc.message, exc.status_code, exc.code)
    )


def _tenant_id() -> int:
    ctx = get_tenant_context(request)
    if ctx is None:
        raise unauthorized("Authentication required")
    return int(ctx.tenant_id)


@dataclass(slots=True, frozen=True)
class LinkedServerDTO:
    """Linked community server DTO."""

    id: int
    platform: str
    platformServerId: str
    platformServerName: str | None
    linkType: str
    status: str
    isPrimary: bool
    addedBy: str | None
    addedByUserId: str | None
    verifiedAt: str | None
    createdAt: str | None


@dataclass(slots=True, frozen=True)
class LinkedServersResponse:
    """List linked servers response DTO."""

    success: bool
    servers: list[LinkedServerDTO]


@dataclass(slots=True, frozen=True)
class LinkedServerResponse:
    """Single linked server response DTO."""

    success: bool
    server: LinkedServerDTO


@dataclass(slots=True, frozen=True)
class ServerLinkRequestDTO:
    """Server link request DTO (PII-safe: display name + UUID only, no email)."""

    id: int
    communityId: str | None
    communityName: str | None
    communitySlug: str | None
    platform: str
    platformServerId: str
    platformServerName: str | None
    linkType: str
    status: str
    initiatedBy: str
    reviewNote: str | None
    requestedBy: str | None
    requestedByUserId: str | None
    createdAt: str | None
    reviewedAt: str | None


@dataclass(slots=True, frozen=True)
class ServerLinkRequestsResponse:
    """List server link requests response DTO."""

    success: bool
    requests: list[ServerLinkRequestDTO]


@dataclass(slots=True, frozen=True)
class ServerLinkRequestResponse:
    """Single server link request response DTO."""

    success: bool
    request: ServerLinkRequestDTO


@dataclass(slots=True, frozen=True)
class MessageResponse:
    """Simple success message response DTO."""

    success: bool
    message: str


# ---------------------------------------------------------------------------
# Admin routes
# ---------------------------------------------------------------------------


@linked_servers_admin_bp.route("/<cuuid:community_id>/servers", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard
@validate_response(LinkedServersResponse)
async def list_servers(
    community_id: int,
) -> LinkedServersResponse | tuple[dict[str, object], int]:
    """List servers linked to a community."""
    async_dal, dal = _dal()
    items = await svc.list_community_servers(async_dal, dal, community_id=community_id)
    return LinkedServersResponse(success=True, servers=[LinkedServerDTO(**s) for s in items])


@linked_servers_admin_bp.route("/<cuuid:community_id>/servers/<int:server_id>", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard
async def update_server(
    community_id: int, server_id: int
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Update a linked server (e.g. set primary)."""
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        item = await svc.update_community_server(
            async_dal, dal, community_id=community_id, server_id=server_id, payload=payload
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(LinkedServerResponse(success=True, server=LinkedServerDTO(**item)))


@linked_servers_admin_bp.route("/<cuuid:community_id>/servers/<int:server_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard
async def delete_server(
    community_id: int, server_id: int
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Remove a linked server."""
    async_dal, dal = _dal()
    try:
        await svc.delete_community_server(
            async_dal, dal, community_id=community_id, server_id=server_id
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(MessageResponse(success=True, message="Server removed"))


@linked_servers_admin_bp.route("/<cuuid:community_id>/server-link-requests", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard
@validate_response(ServerLinkRequestsResponse)
async def list_link_requests(
    community_id: int,
) -> ServerLinkRequestsResponse | tuple[dict[str, object], int]:
    """List server link requests for a community."""
    async_dal, dal = _dal()
    try:
        items = await svc.list_community_link_requests(
            async_dal, dal, community_id=community_id, status=request.args.get("status")
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return ServerLinkRequestsResponse(
        success=True, requests=[ServerLinkRequestDTO(**r) for r in items]
    )


@linked_servers_admin_bp.route("/<cuuid:community_id>/server-link-requests", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard
async def create_link_request(
    community_id: int,
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Create a community-initiated server link request."""
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        item = await svc.create_community_link_request(
            async_dal,
            dal,
            community_id=community_id,
            requested_by=get_current_user_id(request),
            payload=payload,
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(
        ServerLinkRequestResponse(success=True, request=ServerLinkRequestDTO(**item)), 201
    )


@linked_servers_admin_bp.route(
    "/<cuuid:community_id>/server-link-requests/<int:request_id>/approve", methods=["POST"]
)
@tenant_middleware  # type: ignore[misc]
@community_admin_guard
async def approve_link_request(
    community_id: int, request_id: int
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Approve a pending server link request."""
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        item = await svc.approve_link_request(
            async_dal,
            dal,
            community_id=community_id,
            request_id=request_id,
            reviewer_id=get_current_user_id(request),
            note=payload.get("note"),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(
        ServerLinkRequestResponse(success=True, request=ServerLinkRequestDTO(**item))
    )


@linked_servers_admin_bp.route(
    "/<cuuid:community_id>/server-link-requests/<int:request_id>/reject", methods=["POST"]
)
@tenant_middleware  # type: ignore[misc]
@community_admin_guard
async def reject_link_request(
    community_id: int, request_id: int
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Reject a pending server link request."""
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        item = await svc.reject_link_request(
            async_dal,
            dal,
            community_id=community_id,
            request_id=request_id,
            reviewer_id=get_current_user_id(request),
            note=payload.get("note"),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(
        ServerLinkRequestResponse(success=True, request=ServerLinkRequestDTO(**item))
    )


# ---------------------------------------------------------------------------
# Member self-service routes
# ---------------------------------------------------------------------------


@linked_servers_member_bp.route("/server-link-requests", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@auth_required  # type: ignore[misc]
@validate_response(ServerLinkRequestsResponse)
async def list_my_link_requests() -> ServerLinkRequestsResponse | tuple[dict[str, object], int]:
    """List the caller's own server link requests within their tenant."""
    async_dal, dal = _dal()
    try:
        items = await svc.list_my_link_requests(
            async_dal, dal, user_id=get_current_user_id(request), tenant_id=_tenant_id()
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return ServerLinkRequestsResponse(
        success=True, requests=[ServerLinkRequestDTO(**r) for r in items]
    )


@linked_servers_member_bp.route("/server-link-requests", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@auth_required  # type: ignore[misc]
async def create_my_link_request() -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Submit a member-initiated community link request."""
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        item = await svc.create_my_link_request(
            async_dal,
            dal,
            user_id=get_current_user_id(request),
            tenant_id=_tenant_id(),
            payload=payload,
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(
        ServerLinkRequestResponse(success=True, request=ServerLinkRequestDTO(**item)), 201
    )


@linked_servers_member_bp.route("/server-link-requests/<int:request_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
@auth_required  # type: ignore[misc]
async def cancel_my_link_request(
    request_id: int,
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Cancel one of the caller's own pending link requests."""
    async_dal, dal = _dal()
    try:
        await svc.cancel_my_link_request(
            async_dal,
            dal,
            user_id=get_current_user_id(request),
            tenant_id=_tenant_id(),
            request_id=request_id,
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(MessageResponse(success=True, message="Request cancelled"))


BLUEPRINTS: list[Blueprint] = [linked_servers_admin_bp, linked_servers_member_bp]
