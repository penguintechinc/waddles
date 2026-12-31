"""v1 `community_domains` blueprint -- custom domain CRUD and DNS TXT verification."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from flask_core.tenancy import tenant_middleware
from quart import Blueprint, current_app, request
from quart_schema import validate_request, validate_response

from services import community_domains as svc
from services.community_common import api_error
from services.community_public_id import lookup_public_id
from services.errors import ApiError
from services.route_guards import community_admin_guard

logger = logging.getLogger(__name__)

domains_bp = Blueprint("v1_community_domains", __name__, url_prefix="/api/v1/admin")


def _err(exc: ApiError) -> tuple[dict[str, Any], int]:
    return api_error(exc.message, status_code=exc.status_code, code=exc.code)


@dataclass(slots=True, frozen=True)
class AddDomainRequest:
    """Request DTO for `POST /api/v1/admin/<cuuid>/domains`."""

    domain: str


@dataclass(slots=True, frozen=True)
class DomainsListResponse:
    """Response DTO for `GET /api/v1/admin/<cuuid>/domains`."""

    success: bool
    domains: list[svc.CommunityDomainDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class DomainResponse:
    """Response DTO for `POST /api/v1/admin/<cuuid>/domains`."""

    success: bool
    domain: svc.CommunityDomainDTO


@dataclass(slots=True, frozen=True)
class DomainVerifyResponse:
    """Response DTO for `POST .../domains/<domain_id>/verify`."""

    success: bool
    verified: bool
    message: str
    domain: svc.CommunityDomainDTO


@dataclass(slots=True, frozen=True)
class DomainMessageResponse:
    """Response DTO for `DELETE .../domains/<domain_id>`."""

    success: bool
    message: str


@domains_bp.route("/<cuuid:community_id>/domains", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(DomainsListResponse)
async def list_community_domains(
    community_id: int,
) -> DomainsListResponse | tuple[dict[str, Any], int]:
    """List custom domains configured for a community."""
    try:
        public_id = await lookup_public_id(community_id)
        domains = await svc.list_domains(
            current_app.config["dal"],
            community_id=community_id,
            public_community_id=public_id,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return DomainsListResponse(success=True, domains=domains)


@domains_bp.route("/<cuuid:community_id>/domains", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_request(AddDomainRequest)
@validate_response(DomainResponse, 201)
async def add_community_domain(
    data: AddDomainRequest, community_id: int
) -> tuple[DomainResponse, int] | tuple[dict[str, Any], int]:
    """Register a custom domain and generate its `_waddles-verify.<domain>` TXT token."""
    try:
        public_id = await lookup_public_id(community_id)
        domain = await svc.add_domain(
            current_app.config["dal"],
            community_id=community_id,
            public_community_id=public_id,
            raw_domain=data.domain,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return DomainResponse(success=True, domain=domain), 201


@domains_bp.route("/<cuuid:community_id>/domains/<int:domain_id>/verify", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(DomainVerifyResponse)
async def verify_community_domain(
    community_id: int, domain_id: int
) -> DomainVerifyResponse | tuple[dict[str, Any], int]:
    """Verify domain ownership via real DNS TXT lookup (never fakes verified=True)."""
    resolver: svc.TxtResolver | None = current_app.config.get("DOMAIN_TXT_RESOLVER")
    try:
        public_id = await lookup_public_id(community_id)
        result = await svc.verify_domain(
            current_app.config["dal"],
            community_id=community_id,
            public_community_id=public_id,
            domain_id=domain_id,
            resolver=resolver,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return DomainVerifyResponse(
        success=result.verified,
        verified=result.verified,
        message=result.message,
        domain=result.domain,
    )


@domains_bp.route("/<cuuid:community_id>/domains/<int:domain_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(DomainMessageResponse)
async def delete_community_domain(
    community_id: int, domain_id: int
) -> DomainMessageResponse | tuple[dict[str, Any], int]:
    """Remove a custom domain from a community."""
    try:
        await svc.delete_domain(
            current_app.config["dal"],
            community_id=community_id,
            domain_id=domain_id,
        )
    except ApiError as exc:
        logger.debug("handled %s in %s: %s", type(exc).__name__, request.path, exc.message)
        return _err(exc)
    return DomainMessageResponse(success=True, message="Domain removed")


BLUEPRINTS: list[Blueprint] = [domains_bp]
