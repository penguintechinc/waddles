# ruff: noqa: N815  # camelCase wire DTOs: the /api/v1 JSON contract
"""v1 `tenant_token_pool` group -- tenant-admin view of the weekly token pool + community caps.

Mount: `/api/v1/tenant/<tenant_slug>/tokens/...`. Every route is `tenant_middleware`
(outermost), then `require_scope("tenant:admin", <per-action scope>)`, then the URL slug must
equal the JWT's tenant, then the `waddles.tenant-token-pool` rollout flag (OFF = uniform 404).

- `GET  /tokens/pool` (`tokens:pool.read`) -- this week's pool: size, granted (resets weekly,
  no carryover), purchased (never resets), source code, next reset, and the Free/Premium caps.
- `GET  /tokens/caps` (`tokens:pool.read`) -- the effective Free/Premium weekly caps.
- `PUT  /tokens/caps/<tier>` (`tokens:caps.manage`) -- set one community tier's weekly cap:
  `{"weeklyCap": <int>=0 | null}` (null = unlimited) or `{"useDefault": true}`.

Enum fields are int codes (`tier` 1 Free / 2 Premium; `source` 1 free_fixed, 2 license_server,
3 license_cached, 4 fallback_default). Only the pool's `public_id` UUID crosses the boundary.
Every response is an explicit DTO.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, cast

from flask_core.api_utils import error_response
from flask_core.auth import SCOPE_TOKENS_CAPS_MANAGE, SCOPE_TOKENS_POOL_READ
from flask_core.authz import require_scope
from flask_core.feature_flags import feature_enabled
from flask_core.tenancy import get_tenant_context, tenant_middleware
from pydantic import ConfigDict, Field
from quart import Blueprint, current_app, request
from quart_schema import RequestSchemaValidationError, validate_request, validate_response

from services import token_pool_service as svc
from services.current_user import get_current_user_id
from services.errors import ApiError, bad_request, not_found
from services.tenant_service import require_matching_tenant
from services.token_pool_config import COMMUNITY_TIERS

logger = logging.getLogger(__name__)

tenant_token_pool_bp = Blueprint("v1_tenant_token_pool", __name__, url_prefix="/api/v1/tenant")

#: PostHog flag (default OFF) gating this tenant-admin API.
FEATURE_TENANT_TOKEN_POOL: Final[str] = "waddles.tenant-token-pool"  # noqa: S105  # nosec B105


@dataclass(slots=True, frozen=True)
class CapDTO:
    """One community tier's weekly cap. `weeklyCap` null = unlimited."""

    tier: int
    weeklyCap: int | None
    isDefault: bool


@dataclass(slots=True, frozen=True)
class PoolStatusResponse:
    """Response DTO for `GET /tokens/pool`."""

    success: bool
    poolId: str
    weekId: int
    poolSize: int
    grantedBalance: int
    purchasedBalance: int
    totalBalance: int
    source: int
    nextResetAt: str
    caps: list[CapDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class CapsResponse:
    """Response DTO for `GET /tokens/caps`."""

    success: bool
    caps: list[CapDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class SetCapRequest:
    """Request DTO for `PUT /tokens/caps/<tier>`: a cap (null = unlimited) or `useDefault`."""

    __pydantic_config__ = ConfigDict(extra="forbid")

    weeklyCap: Annotated[int | None, Field(strict=True, ge=0)] = None
    useDefault: Annotated[bool, Field(strict=True)] = False


@dataclass(slots=True, frozen=True)
class SetCapResponse:
    """Response DTO for `PUT /tokens/caps/<tier>` (flat)."""

    success: bool
    tier: int
    weeklyCap: int | None
    isDefault: bool


def _err(exc: ApiError) -> tuple[dict[str, object], int]:
    return cast(
        tuple[dict[str, object], int],
        error_response(exc.message, exc.status_code, exc.code, exc.details),
    )


def _dal() -> tuple[Any, Any]:
    return current_app.config["async_dal"], current_app.config["dal"]


@tenant_token_pool_bp.errorhandler(RequestSchemaValidationError)  # type: ignore[misc]
async def _request_validation_error(exc: RequestSchemaValidationError) -> Any:
    """JSON error envelope naming each invalid field (never a bare empty 400)."""
    pydantic_err = getattr(exc, "validation_error", None)
    issues = pydantic_err.errors() if pydantic_err is not None else []
    parts = [
        f"{'.'.join(str(p) for p in i.get('loc', ())) or 'body'}: {i.get('msg', 'invalid')}"
        for i in issues
    ]
    message = "Invalid request: " + "; ".join(parts) if parts else "Invalid request body"
    body, status = error_response(message, 400, "VALIDATION_ERROR")
    return body, status


async def _tenant(tenant_slug: str) -> int:
    """Slug-match -> rollout flag. Returns the numeric tenant id; flag OFF is a 404."""
    ctx = get_tenant_context(request)
    assert ctx is not None  # noqa: S101  # nosec B101 - tenant_middleware postcondition
    require_matching_tenant(tenant_slug, ctx.tenant_slug)
    if not await feature_enabled(FEATURE_TENANT_TOKEN_POOL, tenant=ctx.tenant_slug):
        raise not_found("Not found")
    return int(ctx.tenant_id)


def _caps(views: list[svc.CapView]) -> list[CapDTO]:
    return [CapDTO(tier=v.tier_code, weeklyCap=v.weekly_cap, isDefault=v.is_default) for v in views]


@tenant_token_pool_bp.route("/<tenant_slug>/tokens/pool", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("tenant:admin", SCOPE_TOKENS_POOL_READ)  # type: ignore[misc]
@validate_response(PoolStatusResponse)
async def get_pool(tenant_slug: str) -> PoolStatusResponse | tuple[dict[str, object], int]:
    """This week's tenant token pool (lazily reset into the current week) plus the caps."""
    async_dal, dal = _dal()
    try:
        tenant_id = await _tenant(tenant_slug)
        status = await svc.get_pool_status(
            async_dal, dal, tenant_id, fetcher=svc.get_token_pool_fetcher(current_app)
        )
    except ApiError as exc:
        logger.debug("tenant_token_pool.rejected code=%s status=%s", exc.code, exc.status_code)
        return _err(exc)
    return PoolStatusResponse(
        success=True,
        poolId=status.public_id,
        weekId=status.week_id,
        poolSize=status.pool_size,
        grantedBalance=status.granted_balance,
        purchasedBalance=status.purchased_balance,
        totalBalance=status.granted_balance + status.purchased_balance,
        source=status.source_code,
        nextResetAt=status.next_reset_at.isoformat(),
        caps=_caps(status.caps),
    )


@tenant_token_pool_bp.route("/<tenant_slug>/tokens/caps", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("tenant:admin", SCOPE_TOKENS_POOL_READ)  # type: ignore[misc]
@validate_response(CapsResponse)
async def get_caps(tenant_slug: str) -> CapsResponse | tuple[dict[str, object], int]:
    """Effective Free/Premium weekly community spend caps (override or default)."""
    async_dal, dal = _dal()
    try:
        tenant_id = await _tenant(tenant_slug)
        views = await svc.get_caps(async_dal, dal, tenant_id)
    except ApiError as exc:
        logger.debug("tenant_token_pool.rejected code=%s status=%s", exc.code, exc.status_code)
        return _err(exc)
    return CapsResponse(success=True, caps=_caps(views))


# `string:` is explicit so the OpenAPI exporter cannot merge the two converters into one.
@tenant_token_pool_bp.route("/<string:tenant_slug>/tokens/caps/<int:tier>", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@require_scope("tenant:admin", SCOPE_TOKENS_CAPS_MANAGE)  # type: ignore[misc]
@validate_request(SetCapRequest)
@validate_response(SetCapResponse)
async def set_cap(
    tenant_slug: str, tier: int, data: SetCapRequest
) -> SetCapResponse | tuple[dict[str, object], int]:
    """Set one community tier's weekly cap (null = unlimited) or restore the default."""
    async_dal, dal = _dal()
    try:
        tenant_id = await _tenant(tenant_slug)
        if tier not in COMMUNITY_TIERS:
            raise bad_request(f"tier must be one of {sorted(COMMUNITY_TIERS)}")
        if data.useDefault and data.weeklyCap is not None:
            raise bad_request("send either weeklyCap or useDefault, not both")
        view = await svc.set_cap(
            async_dal,
            dal,
            tenant_id,
            tier,
            weekly_cap=data.weeklyCap,
            use_default=data.useDefault,
            actor_user_id=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("tenant_token_pool.rejected code=%s status=%s", exc.code, exc.status_code)
        return _err(exc)
    return SetCapResponse(
        success=True, tier=view.tier_code, weeklyCap=view.weekly_cap, isDefault=view.is_default
    )


BLUEPRINTS: list[Blueprint] = [tenant_token_pool_bp]
