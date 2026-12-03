"""v1 `marketplace` token billing group -- the metered-token-billing subsystem.

Full-feature build (not a Node port -- net-new, no `api.js` pinned
contract, so DTO fields are plain snake_case per PEP8, not the camelCase
convention M1..M9's byte-faithful ports use). Mounted alongside the other
`v1_marketplace_*` groups (`marketplace_catalog`, `marketplace_billing`,
...): `token_products_bp` at `/api/v1/marketplace/token-products` (global
catalog), `tokens_bp` at `/api/v1/marketplace/communities/<community_id>/
tokens/*` (per-community balance/credit/debit/history).

Auth pattern (`hub_api/PORTING.md`'s "Admin/elevated action" row, DB-
backed variant): every community-scoped route is `@tenant_middleware`
plus an explicit `services.community_authz.authorize_community()` call
inside the handler -- the SAME pattern `blueprints/v1/music.py`/
`streaming.py` use, not a flat `@require_scope("community:admin")`
(`community_authz.py`'s own module docstring explains why a flat scope
claim can't answer "admin of *which* community", and would be exactly
the IDOR class this port already documents elsewhere). `authorize_community
(..., admin=True)` for admin/financial actions (credit, transaction
history); `admin=False` (active member) for balance reads and
consumption (debit) -- a community member spending their own community's
tokens on a premium feature is a normal member action, not an admin one.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from flask_core.api_utils import error_response
from flask_core.feature_flags import feature_enabled
from flask_core.service_jwt import SCOPE_TOKEN_DEBIT
from flask_core.tenancy import tenant_middleware
from quart import Blueprint, current_app, g, request
from quart_schema import validate_request, validate_response

from services import token_billing_service as svc
from services import token_pool_service as pool_svc
from services.community_authz import authorize_community, get_caller_community_role
from services.community_public_id import lookup_public_id
from services.errors import ApiError, bad_request, forbidden
from services.machine_auth import machine_authenticated
from services.scope_registry import SCOPE_TOKEN_BILLING

logger = logging.getLogger(__name__)

token_products_bp = Blueprint(
    "v1_marketplace_token_products", __name__, url_prefix="/api/v1/marketplace/token-products"
)
tokens_bp = Blueprint(
    "v1_marketplace_tokens", __name__, url_prefix="/api/v1/marketplace/communities"
)

#: Service-to-service debit (svc-streaming acting for a member) -- machine JWT, never a user JWT.
tokens_internal_bp = Blueprint(
    "v1_marketplace_tokens_internal", __name__, url_prefix="/api/v1/internal/communities"
)

BLUEPRINTS = [token_products_bp, tokens_bp, tokens_internal_bp]

#: Opt-out kill-switch for the tenant token pool debit (core mechanism, see critical-rules).
FLAG_DISABLE_TENANT_TOKEN_POOL = "waddles.disable-tenant-token-pool"  # noqa: S105  # nosec B105
_SYSTEM_TENANT = "system"

#: The only service identity allowed to debit on a member's behalf (SPIFFE id, any environment).

_DEBIT_CALLER_RE = re.compile(r"spiffe://penguintech\.io/[a-z0-9-]+/svc-streaming")


def _dal() -> tuple[Any, Any]:
    """Return `(async_dal, dal)` from app config -- same helper every other group defines."""
    return current_app.config["async_dal"], current_app.config["dal"]


def _err(exc: ApiError) -> tuple[dict[str, object], int]:
    """Convert an `ApiError` into the shared `{success, error}` JSON envelope."""
    return cast(
        tuple[dict[str, object], int], error_response(exc.message, exc.status_code, exc.code)
    )


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class TokenProductDTO:
    """One catalog entry -- wire shape for `token_billing_service.TokenProductDTO`."""

    id: int
    key: str
    name: str
    unit: str
    price_cents: int
    tokens_granted: int
    active: bool


@dataclass(slots=True, frozen=True)
class TokenProductsResponse:
    """Response DTO for the token-products catalog."""

    success: bool
    products: list[TokenProductDTO]


@dataclass(slots=True, frozen=True)
class TokenBalanceDTO:
    """One product's balance for the requested community."""

    product_id: int
    product_key: str
    product_name: str
    unit: str
    balance: int
    updated_at: str | None


@dataclass(slots=True, frozen=True)
class TokenBalancesResponse:
    """Response DTO for a community's token balances."""

    success: bool
    community_id: str
    balances: list[TokenBalanceDTO]


@dataclass(slots=True, frozen=True)
class CreditTokensRequest:
    """Request DTO for granting tokens (admin action or purchase-flow grant)."""

    product_key: str
    amount: int
    reason: str
    ref: str | None = None


@dataclass(slots=True, frozen=True)
class ServiceDebitRequest:
    """Request DTO for the service-to-service debit: the debit plus the acting member's id."""

    product_key: str
    amount: int
    reason: str
    actor_user_id: int
    ref: str | None = None
    idempotency_key: str | None = None


@dataclass(slots=True, frozen=True)
class DebitTokensRequest:
    """Request DTO for spending tokens (a metered feature's own consumption call)."""

    product_key: str
    amount: int
    reason: str
    ref: str | None = None


@dataclass(slots=True, frozen=True)
class TokenLedgerResponse:
    """Response DTO for a successful credit/debit -- deliberately flat.

    Flat (no nested dataclass field) so `@validate_response` is safe even
    though the underlying service call awaits `insert_async()`
    (`hub_api/PORTING.md` Gotcha #3 -- the crash class is specific to a
    NESTED dataclass response field, and "flat responses... were
    empirically confirmed safe with normal @validate_response" per that
    gotcha's own writeup).
    """

    success: bool
    #: Community-scoped position after the call. Tenant-pool debits report the community's own
    #: remaining weekly allowance (null = unlimited cap), never the tenant-wide pool balance.
    balance_after: int | None
    transaction_id: int


@dataclass(slots=True, frozen=True)
class TokenTransactionDTO:
    """One ledger row."""

    id: int
    community_id: str
    product_id: int
    product_key: str
    delta: int
    reason: str
    ref: str | None
    balance_after: int | None
    created_at: str | None


@dataclass(slots=True, frozen=True)
class TokenTransactionsResponse:
    """Response DTO for paginated ledger history."""

    success: bool
    transactions: list[TokenTransactionDTO]
    total: int
    limit: int
    offset: int


#: `TokenLedgerResult.blocked_reason` -> (HTTP status, human message). 503 for
#: `REASON_LEDGER_UNAVAILABLE` (never a hard crash of the calling route --
#: see `token_billing_service`'s own module docstring on BLOCK-WITH-FALLBACK).
_BLOCKED_STATUS: dict[str, int] = {
    svc.REASON_UNKNOWN_PRODUCT: 404,
    svc.REASON_INSUFFICIENT_BALANCE: 402,
    svc.REASON_NO_BALANCE: 402,
    svc.REASON_LEDGER_UNAVAILABLE: 503,
    svc.REASON_IDEMPOTENCY_CONFLICT: 409,
    pool_svc.REASON_CAP_REACHED: 402,
    pool_svc.REASON_POOL_EMPTY: 402,
}
_BLOCKED_MESSAGES: dict[str, str] = {
    svc.REASON_UNKNOWN_PRODUCT: "Unknown or inactive token product.",
    svc.REASON_INSUFFICIENT_BALANCE: "Insufficient token balance for this action.",
    svc.REASON_NO_BALANCE: "This community has no balance for this token product yet.",
    svc.REASON_LEDGER_UNAVAILABLE: (
        "Token ledger is temporarily unavailable -- please try again shortly."
    ),
    svc.REASON_IDEMPOTENCY_CONFLICT: (
        "Idempotency key already used by another request or its replay window has closed."
    ),
    pool_svc.REASON_CAP_REACHED: (
        "This community has reached its weekly token cap. A tenant admin can raise the cap "
        "or upgrade the community to Premium."
    ),
    pool_svc.REASON_POOL_EMPTY: (
        "Your organization's weekly token pool is used up. Buy more tokens or wait for the "
        "weekly reset."
    ),
}

#: Upsell targets (402 bodies, never an error page) and their stable upper-case codes.
_POOL_REFUSALS: dict[str, tuple[str, str]] = {
    pool_svc.REASON_CAP_REACHED: ("CAP_REACHED", "/api/v1/tenant/{tenant}/tokens/caps"),
    pool_svc.REASON_POOL_EMPTY: ("POOL_EMPTY", "/api/v1/marketplace/token-products"),
}


def _blocked_response(result: svc.TokenLedgerResult) -> tuple[dict[str, object], int]:
    """Render a blocked `TokenLedgerResult` as the HTTP response -- never a raw 500.

    BLOCK-WITH-FALLBACK: insufficient/no balance is 402 with an
    `upgrade_path` pointing the caller at the token catalog (refill
    path); ledger-unavailable is 503, distinguishable from a genuine
    "you're out of tokens" so a UI can retry rather than upsell.
    """
    reason = result.blocked_reason or svc.REASON_LEDGER_UNAVAILABLE
    status = _BLOCKED_STATUS.get(reason, 503)
    body: dict[str, object] = {
        "success": False,
        "blocked_reason": reason,
        "message": _BLOCKED_MESSAGES.get(reason, "Token spend blocked."),
    }
    if reason in (svc.REASON_INSUFFICIENT_BALANCE, svc.REASON_NO_BALANCE):
        body["upgrade_path"] = "/api/v1/marketplace/token-products"
    if reason in _POOL_REFUSALS:
        code, path = _POOL_REFUSALS[reason]
        body["code"] = code
        body["upgrade_path"] = path
        body["upsell"] = True
    return body, status


def _parse_iso(raw: str | None, *, field: str) -> datetime | None:
    """Parse an optional `?start=`/`?end=` ISO-8601 query param; 400 on malformed input."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise bad_request(f"Invalid {field} -- expected ISO-8601") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Routes -- token-products catalog
# ---------------------------------------------------------------------------


@token_products_bp.route("", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(TokenProductsResponse)
async def list_token_products() -> TokenProductsResponse:
    """The active token-product catalog -- any authenticated tenant caller."""
    async_dal, dal = _dal()
    products = await svc.list_products(async_dal, dal)
    return TokenProductsResponse(
        success=True,
        products=[
            TokenProductDTO(
                id=p.id,
                key=p.key,
                name=p.name,
                unit=p.unit,
                price_cents=p.price_cents,
                tokens_granted=p.tokens_granted,
                active=p.active,
            )
            for p in products
        ],
    )


# ---------------------------------------------------------------------------
# Routes -- per-community balance / credit / debit / history
# ---------------------------------------------------------------------------


@tokens_bp.route("/<cuuid:community_id>/tokens/balances", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(TokenBalancesResponse)
async def get_balances(
    community_id: int,
) -> TokenBalancesResponse | tuple[dict[str, object], int]:
    """A community's balance for every active token product -- any active member."""
    async_dal, dal = _dal()
    try:
        await authorize_community(request, async_dal, dal, community_id=community_id, admin=False)
        balances = await svc.list_balances(async_dal, dal, community_id=community_id)
    except ApiError as exc:
        return _err(exc)
    return TokenBalancesResponse(
        success=True,
        community_id=await lookup_public_id(community_id),
        balances=[
            TokenBalanceDTO(
                product_id=b.product_id,
                product_key=b.product_key,
                product_name=b.product_name,
                unit=b.unit,
                balance=b.balance,
                updated_at=b.updated_at,
            )
            for b in balances
        ],
    )


@tokens_bp.route("/<cuuid:community_id>/tokens/credit", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@validate_request(CreditTokensRequest)
@validate_response(TokenLedgerResponse)
async def credit_tokens(
    data: CreditTokensRequest, community_id: int
) -> TokenLedgerResponse | tuple[dict[str, object], int]:
    """Grant tokens to a community -- community-admin action (manual grant or purchase credit)."""
    async_dal, dal = _dal()
    try:
        await authorize_community(
            request,
            async_dal,
            dal,
            community_id=community_id,
            admin=True,
            scope=SCOPE_TOKEN_BILLING,
        )
        result = await svc.credit_tokens(
            async_dal,
            dal,
            community_id=community_id,
            product_key=data.product_key,
            amount=data.amount,
            reason=data.reason,
            ref=data.ref,
        )
    except ApiError as exc:
        logger.debug("handled %s in token_billing: %s", type(exc).__name__, exc)
        return _err(exc)
    if not result.ok:
        return _blocked_response(result)
    assert result.balance_after is not None and result.transaction_id is not None  # noqa: S101
    return TokenLedgerResponse(
        success=True, balance_after=result.balance_after, transaction_id=result.transaction_id
    )


@tokens_bp.route("/<cuuid:community_id>/tokens/debit", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@validate_request(DebitTokensRequest)
@validate_response(TokenLedgerResponse)
async def debit_tokens(
    data: DebitTokensRequest, community_id: int
) -> TokenLedgerResponse | tuple[dict[str, object], int]:
    """Spend tokens from a community's balance -- the HTTP face of a metered feature's own spend.

    Community-admin action (`admin=True` + `token.billing:manage`): a debit mutates the
    community's money-equivalent ledger, so a plain member must never be able to drain it.
    Services that meter on a member's behalf (svc-streaming) use `service_debit_tokens`
    below with a machine identity; they never forward the member's JWT here.
    """
    async_dal, dal = _dal()
    try:
        await authorize_community(
            request,
            async_dal,
            dal,
            community_id=community_id,
            admin=True,
            scope=SCOPE_TOKEN_BILLING,
        )
        result = await svc.debit_tokens(
            async_dal,
            dal,
            community_id=community_id,
            product_key=data.product_key,
            amount=data.amount,
            reason=data.reason,
            ref=data.ref,
        )
    except ApiError as exc:
        logger.debug("handled %s in token_billing: %s", type(exc).__name__, exc.code)
        return _err(exc)
    if not result.ok:
        return _blocked_response(result)
    assert result.balance_after is not None and result.transaction_id is not None  # noqa: S101
    return TokenLedgerResponse(
        success=True, balance_after=result.balance_after, transaction_id=result.transaction_id
    )


_service_debit_auth = machine_authenticated(
    SCOPE_TOKEN_DEBIT,
    bind_community=True,
    unconfigured_event="token_billing.service_auth_unconfigured",
    rejected_event="token_billing.service_auth_rejected",
    wrong_tenant_event="token_billing.service_auth_wrong_tenant",
)


@tokens_internal_bp.route("/<cuuid:community_id>/tokens/debit", methods=["POST"])
@_service_debit_auth
@validate_request(ServiceDebitRequest)
@validate_response(TokenLedgerResponse)
async def service_debit_tokens(
    data: ServiceDebitRequest, community_id: int
) -> TokenLedgerResponse | tuple[dict[str, object], int]:
    """Debit the community's TENANT token pool on behalf of an ACTIVE member -- machine only.

    Draws grant then purchased tokens from the tenant's weekly pool, capped by the community's
    weekly tier cap (`token_pool_service`). Refusals: 402 `CAP_REACHED` / `POOL_EMPTY` (upsell
    bodies), 409 idempotency conflict, 503 ledger unavailable.

    Auth: community-bound machine JWT (`token.billing:debit`, `system` tenant, `community`
    claim == the numeric id of the community whose public UUID is `<id>`; see
    `machine_authenticated`) from the allow-listed `svc-streaming`
    identity. The acting member (`actor_user_id`) must hold an active membership row in this
    very community, so a service can never spend a community's tokens for an outsider or a
    member of another tenant's community. 403 otherwise; no ledger mutation.
    """
    if _DEBIT_CALLER_RE.fullmatch(getattr(g, "machine_subject", "")) is None:
        logger.warning("token_billing.service_debit_caller_not_allow_listed")
        return _err(forbidden("service not permitted to debit"))
    async_dal, dal = _dal()
    role = await get_caller_community_role(
        async_dal, dal, community_id=community_id, user_id=data.actor_user_id
    )
    if role is None:
        logger.warning(
            "token_billing.service_debit_actor_not_member", extra={"community_id": community_id}
        )
        return _err(forbidden("actor is not an active member of this community"))
    try:
        # Token model (alembic 0147): spend from the community's TENANT weekly pool, limited by
        # the community's tier cap -- `cap_reached` / `pool_empty` are distinct 402 upsells.
        # Core-mechanism opt-out kill-switch (unseen/OFF = tenant pool ON; ON = legacy
        # per-community balance debit).
        if await feature_enabled(FLAG_DISABLE_TENANT_TOKEN_POOL, tenant=_SYSTEM_TENANT):
            result = await svc.debit_tokens(
                async_dal,
                dal,
                community_id=community_id,
                product_key=data.product_key,
                amount=data.amount,
                reason=data.reason,
                ref=data.ref,
                idempotency_key=data.idempotency_key,
                actor_user_id=data.actor_user_id,
            )
        else:
            result = await pool_svc.debit_from_tenant_pool(
                async_dal,
                dal,
                community_id=community_id,
                product_key=data.product_key,
                amount=data.amount,
                reason=data.reason,
                ref=data.ref,
                idempotency_key=data.idempotency_key,
                actor_user_id=data.actor_user_id,
                fetcher=pool_svc.get_token_pool_fetcher(current_app),
            )
    except ApiError as exc:
        logger.debug("handled %s in token_billing: %s", type(exc).__name__, exc.code)
        return _err(exc)
    if not result.ok:
        return _blocked_response(result)
    assert result.transaction_id is not None  # noqa: S101
    return TokenLedgerResponse(
        success=True, balance_after=result.balance_after, transaction_id=result.transaction_id
    )


@tokens_bp.route("/<cuuid:community_id>/tokens/transactions", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(TokenTransactionsResponse)
async def get_transactions(
    community_id: int,
) -> TokenTransactionsResponse | tuple[dict[str, object], int]:
    """Paginated, filtered ledger history -- community-admin action (financial audit trail)."""
    async_dal, dal = _dal()
    product_key = request.args.get("product_key") or None

    try:
        # Authz before any query-param validation -- an unauthorized
        # caller gets the same 403 regardless of whether their query
        # string happens to be malformed, never a 400 that would confirm
        # "you reached the validation logic" ahead of the authz check.
        await authorize_community(
            request,
            async_dal,
            dal,
            community_id=community_id,
            admin=True,
            scope=SCOPE_TOKEN_BILLING,
        )

        try:
            limit = int(request.args.get("limit", "50"))
            offset = int(request.args.get("offset", "0"))
        except ValueError as exc:
            raise bad_request("limit/offset must be integers") from exc
        if limit <= 0 or limit > 200:
            raise bad_request("limit must be between 1 and 200")
        if offset < 0:
            raise bad_request("offset must be >= 0")
        start = _parse_iso(request.args.get("start"), field="start")
        end = _parse_iso(request.args.get("end"), field="end")

        rows, total = await svc.list_transactions(
            async_dal,
            dal,
            community_id=community_id,
            product_key=product_key,
            start=start,
            end=end,
            limit=limit,
            offset=offset,
        )
    except ApiError as exc:
        logger.debug("handled %s in token_billing: %s", type(exc).__name__, exc)
        return _err(exc)
    public_community_id = await lookup_public_id(community_id)
    return TokenTransactionsResponse(
        success=True,
        transactions=[
            TokenTransactionDTO(
                id=r.id,
                community_id=public_community_id,
                product_id=r.product_id,
                product_key=r.product_key,
                delta=r.delta,
                reason=r.reason,
                ref=r.ref,
                balance_after=r.balance_after,
                created_at=r.created_at,
            )
            for r in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )
