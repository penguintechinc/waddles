"""v1 `community.loyalty` group -- MVP core-currency loyalty (gh-317).

Admin blueprint (`loyalty_bp`) keeps this group's pre-existing URL prefix
(`/api/v1/admin/<community_id>/loyalty/...`) and scope chain
(`tenant_middleware` -> `require_scope`), now re-pointed at
`services.community_loyalty`'s local implementation instead of a
reverse-proxy to the separate `loyalty-interaction` deployment. Only the
routes with a direct MVP-schema equivalent survive the swap (config,
leaderboard, balance adjustment, wipe, stats) -- the old giveaways/games/
gear-shop routes proxied a feature set that deployment owned outright and
this MVP's schema (`services.schema.bind_loyalty_tables()`) has no tables
for; see `services/community_loyalty.py`'s own module docstring.

`loyalty_internal_bp` is new: a chat command (`!points`/`!redeem`/mod
commands, no user JWT) needs a service-to-service path, same
`X-Service-Key` pattern as `community_music_queue.py`'s `music_internal_bp`
(see that module's own docstring for the rationale) -- registered here,
in this same file's `BLUEPRINTS` list, rather than a second edit site.

Both blueprints return the `{status, data, meta}` envelope on success
(`_envelope()`) and `flask_core.api_utils.error_response`'s `{success,
error: {code, message}}` shape on failure (`_err()`) -- the latter matches
every other ApiError-raising blueprint in this port (see
`services/errors.py`'s own docstring), so callers reading
`err.response?.data?.error?.message` are unaffected by this rewrite.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any, cast
from uuid import UUID

from flask_core.api_utils import error_response
from flask_core.auth import DEFAULT_TENANT_SLUG
from flask_core.authz import require_scope
from flask_core.feature_flags import feature_enabled
from flask_core.tenancy import get_tenant_context, tenant_middleware
from quart import Blueprint, current_app, request
from quart_schema import validate_response

from services import community_loyalty as loyalty_svc
from services.community_common import community_in_tenant, is_valid_service_key
from services.community_public_id import lookup_public_id
from services.current_user import get_current_user_id
from services.db_routing import get_read_dals, reads_from_replica
from services.errors import ApiError, bad_request, feature_disabled, not_found
from services.pagination import parse_limit
from services.route_guards import community_admin_guard, community_admin_scope

logger = logging.getLogger(__name__)

loyalty_bp = Blueprint("v1_community_loyalty", __name__, url_prefix="/api/v1/admin")

#: Service-to-service only -- see module docstring.
loyalty_internal_bp = Blueprint(
    "v1_community_loyalty_internal", __name__, url_prefix="/api/v1/internal"
)

#: Two-gate Feature flag -- gates the internal blueprint's WRITE routes
#: (earn/adjust/redeem) only; the admin blueprint's own `get_config` route
#: enforces the same flag for the dashboard surface. `default=True` in
#: alpha -- see gh-317's rollout plan; not yet validated in beta/prod.
FEATURE_COMMUNITY_LOYALTY = "waddles.community.loyalty"


def _dal() -> tuple[Any, Any]:
    """Return `(async_dal, dal)` from app config -- tables bound lazily by the service layer."""
    return current_app.config["async_dal"], current_app.config["dal"]


def _tenant_ok(community_id: int) -> bool:
    ctx = get_tenant_context(request)
    assert ctx is not None  # nosec B101
    return community_in_tenant(current_app.config["dal"], community_id, ctx)


def _community_exists(dal: Any, community_id: int) -> bool:
    return dal(dal.communities.id == community_id).select(dal.communities.id).first() is not None


def _tenant_slug_for_community(dal: Any, community_id: int) -> str:
    """Best-effort tenant slug lookup for a service-key route's `feature_enabled()` check.

    No JWT/`TenantContext` on the internal blueprint (see module
    docstring) -- looked up straight from the community's own
    `tenant_id`, "default" fallback only for the practically-unreachable
    dangling-FK case. Mirrors `community_music_queue.py`'s
    `internal_enqueue_song_request()` exactly.
    """
    community_row = (
        dal(dal.communities.id == community_id)
        .select(dal.communities.id, dal.communities.tenant_id)
        .first()
    )
    if community_row is None:
        return DEFAULT_TENANT_SLUG
    tenant_row = (
        dal(dal.tenants.id == int(community_row.tenant_id)).select(dal.tenants.slug).first()
    )
    return tenant_row.slug if tenant_row is not None else DEFAULT_TENANT_SLUG


def _parse_int(raw: str | None) -> int | None:
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _err(exc: ApiError) -> tuple[dict[str, object], int]:
    return cast(
        tuple[dict[str, object], int], error_response(exc.message, exc.status_code, exc.code)
    )


async def _public_dict(dto: Any, community_id: int) -> dict[str, Any]:
    """`asdict(dto)` with `community_id` swapped for the community's PUBLIC UUID."""
    body = asdict(dto)
    body["community_id"] = await lookup_public_id(community_id)
    return body


def _envelope(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    return {"status": "success", "data": data, "meta": {"version": 1}}, 200


# ===== Admin: config =====


@loyalty_bp.route("/<cuuid:community_id>/loyalty/config", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("community.loyalty:read")  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
async def get_config(community_id: int) -> tuple[dict[str, Any], int]:
    """`GET /api/v1/admin/<id>/loyalty/config`."""
    ctx = get_tenant_context(request)
    assert ctx is not None  # nosec B101
    if not await feature_enabled(FEATURE_COMMUNITY_LOYALTY, tenant=ctx.tenant_slug):
        return _err(feature_disabled("Community loyalty is not enabled for this environment"))
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))

    async_dal, dal = _dal()
    try:
        config = await loyalty_svc.get_config(async_dal, dal, community_id=community_id)
    except ApiError as exc:
        return _err(exc)
    return _envelope(await _public_dict(config, community_id))


@loyalty_bp.route("/<cuuid:community_id>/loyalty/config", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@community_admin_scope("community.loyalty:write")  # type: ignore[misc]
async def update_config(community_id: int) -> tuple[dict[str, Any], int]:
    """`PUT /api/v1/admin/<id>/loyalty/config` -- partial update, unset fields left unchanged."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))

    body = await request.get_json(force=True, silent=True) or {}
    async_dal, dal = _dal()
    try:
        config = await loyalty_svc.set_config(
            async_dal,
            dal,
            community_id=community_id,
            currency_name=body.get("currency_name"),
            currency_symbol=body.get("currency_symbol"),
            earn_chat_points=body.get("earn_chat_points"),
            earn_chat_cooldown_s=body.get("earn_chat_cooldown_s"),
            earn_watch_points_per_min=body.get("earn_watch_points_per_min"),
            earn_watch_enabled=body.get("earn_watch_enabled"),
            max_balance=body.get("max_balance"),
            enabled=body.get("enabled"),
        )
    except ApiError as exc:
        return _err(exc)
    return _envelope(await _public_dict(config, community_id))


# ===== Admin: leaderboard =====


@loyalty_bp.route("/<cuuid:community_id>/loyalty/leaderboard", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("community.loyalty:read")  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@reads_from_replica("community_loyalty.get_leaderboard")
async def get_leaderboard(community_id: int) -> tuple[dict[str, Any], int]:
    """`GET /api/v1/admin/<id>/loyalty/leaderboard?limit=`."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))

    limit = parse_limit(request.args.get("limit"), default=10)
    # `get_config` may lazily INSERT the default row, so it runs on the primary; the leaderboard
    # itself is a pure aggregate read and tolerates replica lag.
    async_dal, dal = _dal()
    config = await loyalty_svc.get_config(async_dal, dal, community_id=community_id)
    read_async_dal, read_dal = get_read_dals()
    entries = await loyalty_svc.leaderboard(
        read_async_dal, read_dal, community_id=community_id, limit=limit
    )
    return _envelope(
        {
            "entries": [asdict(entry) for entry in entries],
            "currency_name": config.currency_name,
            "currency_symbol": config.currency_symbol,
        }
    )


# ===== Admin: balance adjustment =====


@loyalty_bp.route("/<cuuid:community_id>/loyalty/user/<uuid:user_uuid>/balance", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@community_admin_scope("community.loyalty:admin")  # type: ignore[misc]
async def adjust_balance(community_id: int, user_uuid: UUID) -> tuple[dict[str, Any], int]:
    """`PUT /api/v1/admin/<id>/loyalty/user/<memberUuid>/balance` -- admin add/remove points.

    The path carries the member's PUBLIC UUID (`community_members.user_uuid`), never a raw
    platform handle. It is resolved server-side to the `(platform, platform_user_id)` row WITHIN
    this community: `loyalty_balances` is keyed by `(community_id, platform, platform_user_id)`.
    `platform` is required in the body (one UUID can span linked platform accounts); an unknown
    or foreign member (or one without that platform) is a 404. `delta` may be negative.
    """
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))

    body = await request.get_json(force=True, silent=True) or {}
    platform = body.get("platform")
    delta = body.get("delta")
    note = body.get("note")
    allow_negative = body.get("allow_negative", False)
    if not isinstance(platform, str) or not platform or not isinstance(delta, int):
        return _err(bad_request("platform (string) and delta (int) are required"))

    async_dal, dal = _dal()
    platform_user_id = loyalty_svc.resolve_member_identity(
        dal, community_id=community_id, user_uuid=str(user_uuid), platform=platform
    )
    if platform_user_id is None:
        return _err(not_found("Member not found"))
    try:
        actor_id = get_current_user_id(request)
        balance = await loyalty_svc.adjust(
            async_dal,
            dal,
            community_id=community_id,
            platform=platform,
            platform_user_id=platform_user_id,
            delta=delta,
            actor=str(actor_id),
            note=note if isinstance(note, str) else None,
            allow_negative=bool(allow_negative),
        )
    except ApiError as exc:
        return _err(exc)
    return _envelope(await _public_dict(balance, community_id))


# ===== Admin: wipe / stats =====


@loyalty_bp.route("/<cuuid:community_id>/loyalty/wipe", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@community_admin_scope("community.loyalty:admin")  # type: ignore[misc]
async def wipe_currency(community_id: int) -> tuple[dict[str, Any], int]:
    """`POST /api/v1/admin/<id>/loyalty/wipe` -- zero every balance in the community."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))

    async_dal, dal = _dal()
    affected = await loyalty_svc.wipe(async_dal, dal, community_id=community_id)
    return _envelope({"affected": affected})


@loyalty_bp.route("/<cuuid:community_id>/loyalty/stats", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("community.loyalty:read")  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@reads_from_replica("community_loyalty.get_stats")
async def get_stats(community_id: int) -> tuple[dict[str, Any], int]:
    """`GET /api/v1/admin/<id>/loyalty/stats`."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))

    async_dal, dal = get_read_dals()
    stats = await loyalty_svc.get_stats(async_dal, dal, community_id=community_id)
    return _envelope(await _public_dict(stats, community_id))


# ===== Admin: shop items & redemptions (gear shop) =====


@dataclass(slots=True, frozen=True)
class ShopItemPublicDTO:
    """One loyalty shop item (community id exposed as UUID string)."""

    id: int
    community_id: str
    sku: str
    name: str
    description: str | None
    cost: int
    stock: int | None
    enabled: bool
    requires_mod_approval: bool


@dataclass(slots=True, frozen=True)
class ShopItemListResponse:
    """Response DTO for `GET .../loyalty/shop/items`."""

    success: bool
    items: list[ShopItemPublicDTO]


@dataclass(slots=True, frozen=True)
class ShopItemResponse:
    """Response DTO for `POST/PUT .../loyalty/shop/items`."""

    success: bool
    item: ShopItemPublicDTO


@dataclass(slots=True, frozen=True)
class ShopDeleteResponse:
    """Response DTO for `DELETE .../loyalty/shop/items/<item_id>`."""

    success: bool
    deleted_id: int


@dataclass(slots=True, frozen=True)
class ShopRedemptionPublicDTO:
    """Admin view of one redemption (tokenized `user_uuid`, never raw platform id)."""

    id: int
    community_id: str
    item_id: int
    item_name: str
    platform: str
    user_uuid: str | None
    cost: int
    status: str
    note: str | None
    currency_name: str
    currency_symbol: str
    created_at: str | None
    fulfilled_at: str | None


@dataclass(slots=True, frozen=True)
class ShopRedemptionsResponse:
    """Response DTO for `GET .../loyalty/shop/redemptions`."""

    success: bool
    redemptions: list[ShopRedemptionPublicDTO]


def _shop_item_dto(item: loyalty_svc.ShopItemDTO, community_public_id: str) -> ShopItemPublicDTO:
    return ShopItemPublicDTO(
        id=item.id,
        community_id=community_public_id,
        sku=item.sku,
        name=item.name,
        description=item.description,
        cost=item.cost,
        stock=item.stock,
        enabled=item.enabled,
        requires_mod_approval=item.requires_mod_approval,
    )


def _parse_optional_int(value: Any, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise bad_request(f"{field} must be an integer or null")
    return value


@loyalty_bp.route("/<cuuid:community_id>/loyalty/shop/items", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@reads_from_replica("community_loyalty.list_shop_items")
@validate_response(ShopItemListResponse)
async def list_shop_items(
    community_id: int,
) -> ShopItemListResponse | tuple[dict[str, object], int]:
    """`GET /api/v1/admin/<id>/loyalty/shop/items` -- list all shop items for admins."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))
    read_async_dal, read_dal = get_read_dals()
    items = await loyalty_svc.list_items(
        read_async_dal, read_dal, community_id=community_id, enabled_only=False
    )
    public_id = await lookup_public_id(community_id)
    return ShopItemListResponse(
        success=True,
        items=[_shop_item_dto(item, public_id) for item in items],
    )


@loyalty_bp.route("/<cuuid:community_id>/loyalty/shop/items", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(ShopItemResponse, 201)
async def create_shop_item(
    community_id: int,
) -> tuple[ShopItemResponse, int] | tuple[dict[str, object], int]:
    """`POST /api/v1/admin/<id>/loyalty/shop/items` -- create or upsert a shop item by SKU."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))
    body = await request.get_json(force=True, silent=True) or {}
    sku = body.get("sku")
    name = body.get("name")
    cost = body.get("cost")
    if not isinstance(sku, str) or not isinstance(name, str):
        return _err(bad_request("sku and name (strings) are required"))
    if isinstance(cost, bool) or not isinstance(cost, int):
        return _err(bad_request("cost (integer) is required"))
    description = body.get("description")
    if description is not None and not isinstance(description, str):
        return _err(bad_request("description must be a string or null"))
    try:
        stock = _parse_optional_int(body.get("stock"), field="stock")
        async_dal, dal = _dal()
        item = await loyalty_svc.upsert_item(
            async_dal,
            dal,
            community_id=community_id,
            sku=sku.strip(),
            name=name.strip(),
            description=description,
            cost=cost,
            stock=stock,
            enabled=bool(body.get("enabled", True)),
            requires_mod_approval=bool(body.get("requires_mod_approval", False)),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    public_id = await lookup_public_id(community_id)
    return ShopItemResponse(success=True, item=_shop_item_dto(item, public_id)), 201


@loyalty_bp.route("/<cuuid:community_id>/loyalty/shop/items/<int:item_id>", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(ShopItemResponse)
async def update_shop_item(
    community_id: int, item_id: int
) -> ShopItemResponse | tuple[dict[str, object], int]:
    """`PUT /api/v1/admin/<id>/loyalty/shop/items/<item_id>` -- update an existing shop item."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))
    body = await request.get_json(force=True, silent=True) or {}
    try:
        sku = body.get("sku")
        if sku is not None and not isinstance(sku, str):
            raise bad_request("sku must be a string")
        name = body.get("name")
        if name is not None and not isinstance(name, str):
            raise bad_request("name must be a string")
        clear_description = "description" in body and body["description"] is None
        description = body.get("description")
        if description is not None and not isinstance(description, str):
            raise bad_request("description must be a string or null")
        cost = _parse_optional_int(body.get("cost"), field="cost")
        clear_stock = "stock" in body and body["stock"] is None
        stock = _parse_optional_int(body.get("stock"), field="stock")
        enabled = body.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise bad_request("enabled must be a boolean")
        requires_mod_approval = body.get("requires_mod_approval")
        if requires_mod_approval is not None and not isinstance(requires_mod_approval, bool):
            raise bad_request("requires_mod_approval must be a boolean")
        async_dal, dal = _dal()
        item = await loyalty_svc.update_item(
            async_dal,
            dal,
            community_id=community_id,
            item_id=item_id,
            sku=sku,
            name=name,
            description=description,
            clear_description=clear_description,
            cost=cost,
            stock=stock,
            clear_stock=clear_stock,
            enabled=enabled,
            requires_mod_approval=requires_mod_approval,
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    public_id = await lookup_public_id(community_id)
    return ShopItemResponse(success=True, item=_shop_item_dto(item, public_id))


@loyalty_bp.route("/<cuuid:community_id>/loyalty/shop/items/<int:item_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(ShopDeleteResponse)
async def delete_shop_item(
    community_id: int, item_id: int
) -> ShopDeleteResponse | tuple[dict[str, object], int]:
    """`DELETE /api/v1/admin/<id>/loyalty/shop/items/<item_id>` -- delete an unredeemed item."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))
    async_dal, dal = _dal()
    try:
        await loyalty_svc.delete_item(async_dal, dal, community_id=community_id, item_id=item_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return ShopDeleteResponse(success=True, deleted_id=item_id)


@loyalty_bp.route("/<cuuid:community_id>/loyalty/shop/redemptions", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@community_admin_guard  # type: ignore[misc]
@validate_response(ShopRedemptionsResponse)
async def list_shop_redemptions(
    community_id: int,
) -> ShopRedemptionsResponse | tuple[dict[str, object], int]:
    """`GET /api/v1/admin/<id>/loyalty/shop/redemptions?status=&limit=` -- recent redemptions."""
    if not _tenant_ok(community_id):
        return _err(not_found("Community not found"))
    status_param = request.args.get("status")
    status = status_param.strip() if status_param else None
    limit = parse_limit(request.args.get("limit"), default=50)
    async_dal, dal = _dal()
    try:
        redemptions = await loyalty_svc.list_redemptions(
            async_dal, dal, community_id=community_id, status=status, limit=limit
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    public_id = await lookup_public_id(community_id)
    return ShopRedemptionsResponse(
        success=True,
        redemptions=[
            ShopRedemptionPublicDTO(
                id=r.id,
                community_id=public_id,
                item_id=r.item_id,
                item_name=r.item_name,
                platform=r.platform,
                user_uuid=r.user_uuid,
                cost=r.cost,
                status=r.status,
                note=r.note,
                currency_name=r.currency_name,
                currency_symbol=r.currency_symbol,
                created_at=r.created_at,
                fulfilled_at=r.fulfilled_at,
            )
            for r in redemptions
        ],
    )


# ===== Internal (service-to-service, X-Service-Key) =====


@loyalty_internal_bp.route("/loyalty/balance", methods=["GET"])
async def internal_get_balance() -> tuple[dict[str, Any], int]:
    """`GET /api/v1/internal/loyalty/balance?community_id=&platform=&platform_user_id=`."""
    if not is_valid_service_key(request):
        return {"success": False, "error": "Invalid service key"}, 401

    community_id = _parse_int(request.args.get("community_id"))
    platform = request.args.get("platform")
    platform_user_id = request.args.get("platform_user_id")
    if community_id is None or not platform or not platform_user_id:
        return _err(bad_request("community_id, platform, and platform_user_id are required"))

    async_dal, dal = _dal()
    if not _community_exists(dal, community_id):
        return _err(not_found("Community not found"))

    balance = await loyalty_svc.get_balance(
        async_dal,
        dal,
        community_id=community_id,
        platform=platform,
        platform_user_id=platform_user_id,
    )
    return _envelope(asdict(balance))


@loyalty_internal_bp.route("/loyalty/leaderboard", methods=["GET"])
@reads_from_replica("community_loyalty.internal_leaderboard")
async def internal_leaderboard() -> tuple[dict[str, Any], int]:
    """`GET /api/v1/internal/loyalty/leaderboard?community_id=&limit=`."""
    if not is_valid_service_key(request):
        return {"success": False, "error": "Invalid service key"}, 401

    community_id = _parse_int(request.args.get("community_id"))
    if community_id is None:
        return _err(bad_request("community_id is required"))

    async_dal, dal = _dal()
    if not _community_exists(dal, community_id):
        return _err(not_found("Community not found"))

    limit = parse_limit(request.args.get("limit"), default=10)
    # `get_config` may lazily INSERT the default row (primary); the leaderboard read is replica.
    config = await loyalty_svc.get_config(async_dal, dal, community_id=community_id)
    read_async_dal, read_dal = get_read_dals()
    entries = await loyalty_svc.leaderboard(
        read_async_dal, read_dal, community_id=community_id, limit=limit
    )
    return _envelope(
        {
            "entries": [asdict(entry) for entry in entries],
            "currency_name": config.currency_name,
            "currency_symbol": config.currency_symbol,
        }
    )


@loyalty_internal_bp.route("/loyalty/items", methods=["GET"])
@reads_from_replica("community_loyalty.internal_list_items")
async def internal_list_items() -> tuple[dict[str, Any], int]:
    """`GET /api/v1/internal/loyalty/items?community_id=` -- enabled items only (shop display)."""
    if not is_valid_service_key(request):
        return {"success": False, "error": "Invalid service key"}, 401

    community_id = _parse_int(request.args.get("community_id"))
    if community_id is None:
        return _err(bad_request("community_id is required"))

    async_dal, dal = _dal()
    if not _community_exists(dal, community_id):
        return _err(not_found("Community not found"))

    read_async_dal, read_dal = get_read_dals()  # existence gate above stays primary
    items = await loyalty_svc.list_items(
        read_async_dal, read_dal, community_id=community_id, enabled_only=True
    )
    return _envelope({"items": [asdict(item) for item in items]})


async def _require_internal_write_enabled(dal: Any, community_id: int) -> ApiError | None:
    """Shared feature-flag gate for the internal blueprint's earn/adjust/redeem routes."""
    tenant_slug = _tenant_slug_for_community(dal, community_id)
    enabled = await feature_enabled(
        FEATURE_COMMUNITY_LOYALTY, tenant=tenant_slug, community=community_id, default=True
    )
    if not enabled:
        return feature_disabled("Community loyalty is not enabled for this environment")
    return None


@loyalty_internal_bp.route("/loyalty/earn", methods=["POST"])
async def internal_earn() -> tuple[dict[str, Any], int]:
    """`POST /api/v1/internal/loyalty/earn` -- credit chat/watch points on a viewer's behalf."""
    if not is_valid_service_key(request):
        return {"success": False, "error": "Invalid service key"}, 401

    body = await request.get_json(force=True, silent=True) or {}
    community_id = body.get("community_id")
    platform = body.get("platform")
    platform_user_id = body.get("platform_user_id")
    kind = body.get("kind")
    points = body.get("points")
    ref = body.get("ref")
    if (
        not isinstance(community_id, int)
        or not isinstance(platform, str)
        or not isinstance(platform_user_id, str)
        or not isinstance(kind, str)
        or not isinstance(points, int)
    ):
        return _err(
            bad_request("community_id, platform, platform_user_id, kind, and points are required")
        )

    async_dal, dal = _dal()
    if not _community_exists(dal, community_id):
        return _err(not_found("Community not found"))
    gate_error = await _require_internal_write_enabled(dal, community_id)
    if gate_error is not None:
        return _err(gate_error)

    try:
        result = await loyalty_svc.earn(
            async_dal,
            dal,
            community_id=community_id,
            platform=platform,
            platform_user_id=platform_user_id,
            kind=kind,
            points=points,
            ref=ref if isinstance(ref, str) else None,
        )
    except ApiError as exc:
        return _err(exc)
    return _envelope({"balance": asdict(result.balance), "applied_delta": result.applied_delta})


@loyalty_internal_bp.route("/loyalty/adjust", methods=["POST"])
async def internal_adjust() -> tuple[dict[str, Any], int]:
    """`POST /api/v1/internal/loyalty/adjust` -- mod command add/remove points."""
    if not is_valid_service_key(request):
        return {"success": False, "error": "Invalid service key"}, 401

    body = await request.get_json(force=True, silent=True) or {}
    community_id = body.get("community_id")
    platform = body.get("platform")
    platform_user_id = body.get("platform_user_id")
    delta = body.get("delta")
    actor_platform_user_id = body.get("actor_platform_user_id")
    note = body.get("note")
    if (
        not isinstance(community_id, int)
        or not isinstance(platform, str)
        or not isinstance(platform_user_id, str)
        or not isinstance(delta, int)
    ):
        return _err(bad_request("community_id, platform, platform_user_id, and delta are required"))

    async_dal, dal = _dal()
    if not _community_exists(dal, community_id):
        return _err(not_found("Community not found"))
    gate_error = await _require_internal_write_enabled(dal, community_id)
    if gate_error is not None:
        return _err(gate_error)

    try:
        balance = await loyalty_svc.adjust(
            async_dal,
            dal,
            community_id=community_id,
            platform=platform,
            platform_user_id=platform_user_id,
            delta=delta,
            actor=actor_platform_user_id if isinstance(actor_platform_user_id, str) else None,
            note=note if isinstance(note, str) else None,
        )
    except ApiError as exc:
        return _err(exc)
    return _envelope(asdict(balance))


@loyalty_internal_bp.route("/loyalty/redeem", methods=["POST"])
async def internal_redeem() -> tuple[dict[str, Any], int]:
    """`POST /api/v1/internal/loyalty/redeem` -- chat-command shop redemption.

    409 `error.message` on rejection is one of: `not enough points (have X,
    need Y)`, `item out of stock`, `unknown item 'sku'`, `loyalty is
    disabled here` -- these strings reach chat verbatim (see
    `services.community_loyalty._sync_redeem()`'s own docstring).
    """
    if not is_valid_service_key(request):
        return {"success": False, "error": "Invalid service key"}, 401

    body = await request.get_json(force=True, silent=True) or {}
    community_id = body.get("community_id")
    platform = body.get("platform")
    platform_user_id = body.get("platform_user_id")
    sku = body.get("sku")
    if (
        not isinstance(community_id, int)
        or not isinstance(platform, str)
        or not isinstance(platform_user_id, str)
        or not isinstance(sku, str)
    ):
        return _err(bad_request("community_id, platform, platform_user_id, and sku are required"))

    async_dal, dal = _dal()
    if not _community_exists(dal, community_id):
        return _err(not_found("Community not found"))
    gate_error = await _require_internal_write_enabled(dal, community_id)
    if gate_error is not None:
        return _err(gate_error)

    try:
        redemption = await loyalty_svc.redeem(
            async_dal,
            dal,
            community_id=community_id,
            platform=platform,
            platform_user_id=platform_user_id,
            sku=sku,
        )
    except ApiError as exc:
        return _err(exc)
    return _envelope(asdict(redemption))


BLUEPRINTS: list[Blueprint] = [loyalty_bp, loyalty_internal_bp]
