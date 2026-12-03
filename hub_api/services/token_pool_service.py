"""Tenant weekly token pool: the spend source behind the service debit path (alembic 0147).

Token model (owner 2026-12-03):

- ONE weekly pool per TENANT. `granted_balance` RESETS to the pool size every token week
  (Sunday 00:00 UTC by default, `token_pool_config.week_id`) -- NO carryover. Purchased tokens
  (`purchased_balance`) are separate and never reset. A debit spends grant first, then purchased.
- Pool size: Free tenant = fixed 10,000/week. Professional/Enterprise = the licensed amount from
  the license server; unreachable/no value -> last-known licensed value (persisted on the pool
  row), else 10,000. A license-server outage NEVER blocks a debit on its own.
- Communities spend FROM their tenant's pool, each limited by a weekly cap for its community
  tier (Free/Premium). Default caps = ONE base value x tier multiplier (100 x 1 / x 10); the
  tenant admin may override either tier, including NULL = unlimited.

Refusals are distinct, stable `blocked_reason` codes: `cap_reached` (the community hit its tier
cap; the tenant admin can raise it or upgrade the community) and `pool_empty` (the tenant pool
is spent; buy tokens or wait for the reset). When both bind, `pool_empty` wins: raising a cap
cannot help an empty pool.

Atomicity (same reasoning as `token_billing_service`): the whole debit -- idempotency replay
check, tenant lock, lazy weekly reset, cap check, pool check, guarded decrement, spend counter,
ledger INSERT, COMMIT -- is ONE synchronous executor job with no `await` inside. On Postgres the
job serializes per tenant on `pg_advisory_xact_lock(hashtext('token_pool:<tenant_id>'))` and
then row-locks the pool row (`SELECT ... FOR UPDATE`), so two concurrent debits at the edge can
never both pass. The guarded UPDATE (`granted_balance >= x AND purchased_balance >= y`) and the
CHECK (>= 0) constraints are DB-level backstops. Idempotency keeps alembic 0135's semantics: the
key is stored on the `token_transactions` ledger row (UNIQUE), scoped `<community>:<product>:<key>`.

Everything is keyed by numeric ids internally; only `public_id` UUIDs leave via the API layer.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Final

import httpx
from flask_core.feature_flags import get_tier
from flask_core.tier_catalog import TIER_FREE

from services import token_billing_service as billing
from services import token_pool_telemetry as telemetry
from services.community_tier_service import TIER_NAME_PREMIUM, resolve_effective_tier
from services.errors import bad_request
from services.free_tier_caps import _take_lock
from services.schema import bind_token_pool_tables
from services.token_pool_config import (
    COMMUNITY_TIER_FREE,
    COMMUNITY_TIER_PREMIUM,
    COMMUNITY_TIERS,
    DEFAULT_POOL_FALLBACK,
    FREE_TENANT_WEEKLY_POOL,
    default_cap,
    license_cache_max_age,
    next_reset_at,
    week_id,
)

logger = logging.getLogger(__name__)

#: Refusal codes (`TokenLedgerResult.blocked_reason`), surfaced as HTTP 402 upsell bodies.
REASON_CAP_REACHED: Final[str] = "cap_reached"
REASON_POOL_EMPTY: Final[str] = "pool_empty"

#: `tenant_token_pools.pool_source_code` int enum.
SOURCE_FREE_FIXED: Final[int] = 1
SOURCE_LICENSE_SERVER: Final[int] = 2
SOURCE_LICENSE_CACHED: Final[int] = 3
SOURCE_FALLBACK_DEFAULT: Final[int] = 4
SOURCE_NAMES: Final[dict[int, str]] = {
    SOURCE_FREE_FIXED: "free_fixed",
    SOURCE_LICENSE_SERVER: "license_server",
    SOURCE_LICENSE_CACHED: "license_cached",
    SOURCE_FALLBACK_DEFAULT: "fallback_default",
}

#: Ledger `ref`-free outcome sentinel for a successful debit (mirrors token_billing_service).
_OUTCOME_OK: Final[str] = "ok"

#: Async `tenant_id -> licensed weekly pool | None`. Contract:
#: - int: the licensed weekly pool (authoritative).
#: - None: no license key configured, or the server answered with no tokens axis -> Free pool.
#: - raises `LicenseUnreachable`: transport error / timeout / HTTP 5xx (or 429) -> last-known
#:   cached value if younger than `license_cache_max_age()`, else the Free pool.
#: - raises anything else (4xx refused/revoked/not entitled, malformed payload) -> Free pool.
TokenPoolFetcher = Callable[[int], Awaitable[int | None]]

#: App-config seam: tests (or an operator) inject a fetcher here.
FETCHER_CONFIG_KEY: Final[str] = "TOKEN_POOL_FETCHER"
_FETCHER_CACHE_KEY: Final[str] = "_token_pool_fetcher_cache"

#: ASSUMED license-server contract (same endpoint as the team-axis pool, `flask_core.license_pool`):
#: `POST /api/v2/entitlements` -> `{"tokens": {"weekly_pool": <int>}}`. Absent = no value.
TOKENS_AXIS_KEY: Final[str] = "tokens"
TOKENS_WEEKLY_POOL_KEY: Final[str] = "weekly_pool"


class TokenPoolUnavailable(Exception):  # noqa: N818 - domain name, caught internally
    """The license server answered authoritatively without a usable pool (4xx / bad payload)."""


class LicenseUnreachable(Exception):  # noqa: N818 - domain name, caught internally
    """The license server could not be reached (transport, timeout, 5xx): cache-eligible."""


@dataclass(slots=True, frozen=True)
class PoolResolution:
    """Weekly pool size for a tenant and where it came from.

    `licensed_value` is set only on a FRESH license-server read; it is persisted as the
    last-known value for later outages.
    """

    size: int
    source_code: int
    licensed_value: int | None = None
    #: An AUTHORITATIVE "no licensed pool" (4xx refusal, bad payload, no key, no tokens value):
    #: the cached licensed size is cleared so a later outage cannot resurrect it.
    invalidate_cache: bool = False


@dataclass(slots=True, frozen=True)
class CapView:
    """Effective weekly cap for one community tier. `weekly_cap` None = unlimited."""

    tier_code: int
    weekly_cap: int | None
    is_default: bool


@dataclass(slots=True, frozen=True)
class PoolStatus:
    """Tenant pool snapshot for the tenant-admin status route."""

    public_id: str
    week_id: int
    pool_size: int
    granted_balance: int
    purchased_balance: int
    source_code: int
    next_reset_at: datetime
    caps: list[CapView]


@dataclass(slots=True, frozen=True)
class ResetSummary:
    """Outcome of one weekly reset sweep over every tenant."""

    examined: int
    reset: int
    skipped: int
    failed: int


def _is_postgres(dal: Any) -> bool:
    return str(getattr(dal, "_dbname", "")).startswith("postgres")


def _run(async_dal: Any, fn: Callable[[], Any]) -> Awaitable[Any]:
    return asyncio.get_running_loop().run_in_executor(async_dal.executor, fn)


def _select_pool(dal: Any, tenant_id: int, *, lock: bool) -> Any | None:
    """The tenant's pool row; `lock` adds `FOR UPDATE` on Postgres (sqlite serializes writers)."""
    query = dal(dal.tenant_token_pools.tenant_id == tenant_id)
    if lock and _is_postgres(dal):
        return query.select(for_update=True).first()
    return query.select().first()


def _apply_week(
    dal: Any,
    row: Any | None,
    *,
    tenant_id: int,
    wk: int,
    resolution: PoolResolution | None,
    now: datetime,
) -> tuple[Any, bool]:
    """Create the pool row or reset it into week `wk` (caller holds the tenant lock).

    Returns `(fresh_row, did_reset)`. Weeks only move FORWARD: a row already in `wk` or a later
    week is left as is (idempotent; an older `wk` never re-grants); a row in an earlier week gets
    `granted_balance = pool_size` (NO carryover) and keeps `purchased_balance`.
    """
    t = dal.tenant_token_pools
    if row is not None and int(row.week_id) >= wk:
        if resolution is not None and resolution.licensed_value is not None:
            dal(t.id == row.id).update(
                licensed_pool_size=resolution.licensed_value, licensed_observed_at=now
            )
        elif resolution is not None and resolution.invalidate_cache:
            dal(t.id == row.id).update(licensed_pool_size=None, licensed_observed_at=now)
        return row, False
    if resolution is None:
        raise RuntimeError("token pool needs a reset but no pool size was resolved")
    fields: dict[str, Any] = {
        "week_id": wk,
        "pool_size": resolution.size,
        "granted_balance": resolution.size,
        "pool_source_code": resolution.source_code,
        "reset_at": now,
        "updated_at": now,
    }
    if resolution.licensed_value is not None:
        fields["licensed_pool_size"] = resolution.licensed_value
        fields["licensed_observed_at"] = now
    elif resolution.invalidate_cache:
        fields["licensed_pool_size"] = None
        fields["licensed_observed_at"] = now
    if row is None:
        t.insert(
            public_id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            purchased_balance=0,
            created_at=now,
            **fields,
        )
    else:
        dal(t.id == row.id).update(**fields)
    return _select_pool(dal, tenant_id, lock=False), True


def _effective_cap_sync(dal: Any, tenant_id: int, tier_code: int) -> int | None:
    """Weekly cap for `tier_code` in `tenant_id`: override row (NULL = unlimited) else default."""
    c = dal.tenant_token_caps
    row = dal((c.tenant_id == tenant_id) & (c.community_tier_code == tier_code)).select().first()
    if row is None:
        return default_cap(tier_code)
    return None if row.weekly_cap is None else int(row.weekly_cap)


async def _tenant_slug(async_dal: Any, dal: Any, tenant_id: int) -> str | None:
    """The tenant's slug -- used ONLY as the license-tier lookup key, never stored or logged."""

    def _job() -> str | None:
        try:
            row = dal(dal.tenants.id == tenant_id).select(dal.tenants.slug).first()
            return None if row is None else str(row.slug)
        finally:
            dal.commit()

    result: str | None = await _run(async_dal, _job)
    return result


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _free_fallback(reason: str, *, authoritative: bool = False) -> PoolResolution:
    """The Free pool (10,000) used whenever no licensed size may be trusted; always counted.

    `authoritative` (the server itself said "no") also clears the cached licensed size.
    """
    telemetry.license_fallbacks.add(1, {"reason": reason})
    return PoolResolution(
        DEFAULT_POOL_FALLBACK, SOURCE_FALLBACK_DEFAULT, invalidate_cache=authoritative
    )


async def resolve_pool_size(
    async_dal: Any,
    dal: Any,
    tenant_id: int,
    *,
    fetcher: TokenPoolFetcher,
    last_known: int | None,
    last_observed_at: datetime | None = None,
    now: datetime | None = None,
) -> PoolResolution:
    """Weekly pool size: Free tenant 10,000; licensed tiers from the license server.

    Never raises and never blocks on the license server. Only an UNREACHABLE server
    (`LicenseUnreachable`) earns the last-known licensed value, and only while it is younger than
    `license_cache_max_age()`; no key / no value / a refusal (4xx) / a stale cache all give the
    Free pool (10,000) -- the cache never outlives an authoritative "no".
    """
    now = now or datetime.now(UTC)
    slug = await _tenant_slug(async_dal, dal, tenant_id)
    tier = await get_tier(tenant=slug or "", tenant_id=tenant_id) if slug else TIER_FREE
    if tier == TIER_FREE:
        resolution = PoolResolution(FREE_TENANT_WEEKLY_POOL, SOURCE_FREE_FIXED)
    else:
        try:
            licensed = await fetcher(tenant_id)
        except LicenseUnreachable as exc:
            observed = _aware(last_observed_at)
            if last_known is None or observed is None:
                logger.warning("token_pool.license_unreachable_no_cache detail=%s", exc)
                resolution = _free_fallback("unreachable_no_cache")
            elif now - observed > license_cache_max_age():
                logger.warning("token_pool.license_cache_stale detail=%s", exc)
                resolution = _free_fallback("cache_stale")
            else:
                logger.warning("token_pool.license_unreachable_using_cache detail=%s", exc)
                telemetry.license_fallbacks.add(1, {"reason": "unreachable_cached"})
                resolution = PoolResolution(last_known, SOURCE_LICENSE_CACHED)
        except Exception as exc:  # noqa: BLE001 - authoritative refusal / bad payload -> Free
            logger.warning("token_pool.license_refused error_type=%s", type(exc).__name__)
            resolution = _free_fallback("refused", authoritative=True)
        else:
            if licensed is None:
                resolution = _free_fallback("no_value", authoritative=True)
            else:
                resolution = PoolResolution(
                    licensed, SOURCE_LICENSE_SERVER, licensed_value=licensed
                )
    telemetry.pool_size_resolutions.add(1, {"source": SOURCE_NAMES[resolution.source_code]})
    return resolution


@dataclass(slots=True, frozen=True)
class _Snapshot:
    """Pool-row fields the hot path needs before taking the lock."""

    week_id: int | None
    licensed: int | None
    observed_at: datetime | None


async def _pool_snapshot(async_dal: Any, dal: Any, tenant_id: int) -> _Snapshot:
    """Week id + last-known licensed size/observation of the pool row (all None when absent)."""

    def _job() -> _Snapshot:
        try:
            row = _select_pool(dal, tenant_id, lock=False)
            if row is None:
                return _Snapshot(None, None, None)
            licensed = None if row.licensed_pool_size is None else int(row.licensed_pool_size)
            return _Snapshot(int(row.week_id), licensed, row.licensed_observed_at)
        finally:
            dal.commit()

    snapshot: _Snapshot = await _run(async_dal, _job)
    return snapshot


async def _resolution_if_needed(
    async_dal: Any, dal: Any, tenant_id: int, wk: int, fetcher: TokenPoolFetcher, now: datetime
) -> PoolResolution | None:
    """Resolve the pool size only when the row is missing or in an OLDER week (cheap hot path)."""
    snap = await _pool_snapshot(async_dal, dal, tenant_id)
    if snap.week_id is not None and snap.week_id >= wk:
        return None
    return await resolve_pool_size(
        async_dal,
        dal,
        tenant_id,
        fetcher=fetcher,
        last_known=snap.licensed,
        last_observed_at=snap.observed_at,
        now=now,
    )


def _locked_week(wk: int) -> int:
    """Week to apply under the lock: never behind the wall clock, never behind `wk`."""
    return max(wk, week_id(datetime.now(UTC)))


async def ensure_current_pool(
    async_dal: Any,
    dal: Any,
    tenant_id: int,
    *,
    fetcher: TokenPoolFetcher,
    now: datetime | None = None,
) -> bool:
    """Bring the tenant's pool into the current token week; True when a reset happened.

    Idempotent per tenant per week: the decision is re-checked under the tenant lock, so a
    concurrent reset (CronJob vs a debit's lazy reset) applies exactly once.
    """
    bind_token_pool_tables(dal)
    now = now or datetime.now(UTC)
    wk = week_id(now)
    resolution = await _resolution_if_needed(async_dal, dal, tenant_id, wk, fetcher, now)
    if resolution is None:
        return False

    def _job() -> bool:
        try:
            _take_lock(dal, f"token_pool:{tenant_id}")
            row = _select_pool(dal, tenant_id, lock=True)
            _, did_reset = _apply_week(
                dal, row, tenant_id=tenant_id, wk=_locked_week(wk), resolution=resolution, now=now
            )
            dal.commit()
            return did_reset
        except Exception:
            dal.rollback()
            raise

    did_reset: bool = await _run(async_dal, _job)
    return did_reset


def _replay_sync(
    dal: Any, scoped_key: str, *, actor_user_id: int | None, amount: int
) -> tuple[str, int | None, int | None] | None:
    """Alembic 0135 replay semantics, tolerating a NULL (unlimited-cap) `balance_after`.

    Same rules as `token_billing_service._replay_sync`: replay only inside the window, for the
    same actor and amount; otherwise `idempotency_key_conflict` (never a free debit).
    """
    row = dal(dal.token_transactions.idempotency_key == scoped_key).select().first()
    dal.commit()
    if row is None:
        return None
    created = _aware(row.created_at)
    expired = created is None or datetime.now(UTC) - created > timedelta(
        seconds=billing.idempotency_ttl_seconds()
    )
    stored_actor = None if row.actor_user_id is None else int(row.actor_user_id)
    if expired or stored_actor != actor_user_id or -int(row.delta) != amount:
        return billing.REASON_IDEMPOTENCY_CONFLICT, None, None
    balance = None if row.balance_after is None else int(row.balance_after)
    return _OUTCOME_OK, balance, int(row.id)


def _debit_job(
    dal: Any,
    *,
    tenant_id: int,
    community_id: int,
    product_id: int,
    amount: int,
    reason: str,
    ref: str | None,
    scoped_key: str | None,
    actor_user_id: int | None,
    tier_code: int,
    wk: int,
    resolution: PoolResolution | None,
    now: datetime,
) -> tuple[str, int | None, int | None, int, int]:
    """The atomic pool debit -> `(outcome, balance_after, txn_id, from_grant, from_bought)`."""
    if scoped_key is not None:
        replayed = _replay_sync(dal, scoped_key, actor_user_id=actor_user_id, amount=amount)
        if replayed is not None:
            return replayed[0], replayed[1], replayed[2], 0, 0
    try:
        _take_lock(dal, f"token_pool:{tenant_id}")
        row, _ = _apply_week(
            dal,
            _select_pool(dal, tenant_id, lock=True),
            tenant_id=tenant_id,
            wk=_locked_week(wk),
            resolution=resolution,
            now=now,
        )
        granted, purchased = int(row.granted_balance), int(row.purchased_balance)
        row_week = int(row.week_id)

        s = dal.community_token_weekly_spend
        spend_q = (s.community_id == community_id) & (s.week_id == row_week)
        spend = (
            dal(spend_q).select(for_update=True).first()
            if _is_postgres(dal)
            else dal(spend_q).select().first()
        )
        spent = 0 if spend is None else int(spend.spent)
        cap = _effective_cap_sync(dal, tenant_id, tier_code)

        if granted + purchased < amount:
            dal.commit()  # persists a lazy reset; nothing debited
            return REASON_POOL_EMPTY, None, None, 0, 0
        if cap is not None and spent + amount > cap:
            dal.commit()
            return REASON_CAP_REACHED, None, None, 0, 0

        from_grant = min(granted, amount)
        from_bought = amount - from_grant
        t = dal.tenant_token_pools
        updated = dal(
            (t.id == row.id)
            & (t.granted_balance >= from_grant)
            & (t.purchased_balance >= from_bought)
        ).update(
            granted_balance=t.granted_balance - from_grant,
            purchased_balance=t.purchased_balance - from_bought,
            updated_at=now,
        )
        if not updated:  # impossible under the lock; refuse loudly rather than overspend
            raise RuntimeError("token pool guarded decrement matched no row")
        if spend is None:
            s.insert(
                public_id=str(uuid.uuid4()),
                tenant_id=tenant_id,
                community_id=community_id,
                week_id=row_week,
                spent=amount,
                updated_at=now,
            )
        else:
            dal(s.id == spend.id).update(spent=s.spent + amount, updated_at=now)
        # Community-scoped ledger row: the COMMUNITY's own remaining weekly allowance (cap minus
        # spent), NULL when its cap is unlimited -- never the tenant-wide pool balance, which is
        # tenant-scoped (`tenant_token_pools`, readable only with `tokens:pool.read`).
        balance_after = None if cap is None else cap - (spent + amount)
        txn_id = dal.token_transactions.insert(
            community_id=community_id,
            product_id=product_id,
            delta=-amount,
            reason=reason,
            ref=ref,
            balance_after=balance_after,
            idempotency_key=scoped_key,
            actor_user_id=actor_user_id,
            created_at=now,
        )
        dal.commit()
        return _OUTCOME_OK, balance_after, int(txn_id), from_grant, from_bought
    except Exception:
        dal.rollback()
        if scoped_key is not None:
            # A concurrent same-key debit committed first (UNIQUE idempotency_key): replay it.
            replayed = _replay_sync(dal, scoped_key, actor_user_id=actor_user_id, amount=amount)
            if replayed is not None:
                return replayed[0], replayed[1], replayed[2], 0, 0
        raise


async def _community_tenant(async_dal: Any, dal: Any, community_id: int) -> int:
    """Numeric tenant id owning `community_id` (raises when the community has none)."""

    def _job() -> int | None:
        try:
            row = dal(dal.communities.id == community_id).select(dal.communities.tenant_id).first()
            return None if row is None or row.tenant_id is None else int(row.tenant_id)
        finally:
            dal.commit()

    tenant_id: int | None = await _run(async_dal, _job)
    if tenant_id is None:
        raise RuntimeError("community has no tenant")
    return tenant_id


def _blocked(reason: str) -> billing.TokenLedgerResult:
    return billing.TokenLedgerResult(
        ok=False, balance_after=None, transaction_id=None, blocked_reason=reason
    )


async def debit_from_tenant_pool(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    product_key: str,
    amount: int,
    reason: str,
    fetcher: TokenPoolFetcher,
    ref: str | None = None,
    idempotency_key: str | None = None,
    actor_user_id: int | None = None,
    now: datetime | None = None,
) -> billing.TokenLedgerResult:
    """Spend `amount` tokens for `community_id` from its TENANT's weekly pool (variable amount).

    Same contract as `token_billing_service.debit_tokens`: caller-fixable input errors raise
    `ApiError` (400); every blocked spend returns `ok=False` with a stable `blocked_reason`
    (`cap_reached`, `pool_empty`, `unknown_product`, `idempotency_key_conflict`,
    `ledger_unavailable` -- the last fails CLOSED). Never raises for a blocked spend.
    """
    if amount <= 0:
        raise bad_request("Debit amount must be positive")
    if amount > billing.max_debit_amount():
        raise bad_request(f"Debit amount exceeds the maximum of {billing.max_debit_amount()}")
    if (
        idempotency_key is not None
        and not 0 < len(idempotency_key) <= billing.MAX_IDEMPOTENCY_KEY_LEN
    ):
        raise bad_request(f"idempotency_key must be 1-{billing.MAX_IDEMPOTENCY_KEY_LEN} characters")
    bind_token_pool_tables(dal)
    started = time.monotonic()
    now = now or datetime.now(UTC)
    wk = week_id(now)
    with telemetry.span("token_pool.debit") as current:

        def _finish(outcome: str) -> None:
            current.set_attribute("outcome", outcome)
            telemetry.debits.add(1, {"outcome": outcome})
            telemetry.debit_duration.record(time.monotonic() - started, {"outcome": outcome})

        try:
            product = await billing._get_active_product(async_dal, dal, product_key)
            if product is None:
                _finish(billing.REASON_UNKNOWN_PRODUCT)
                return _blocked(billing.REASON_UNKNOWN_PRODUCT)
            tenant_id = await _community_tenant(async_dal, dal, community_id)
            tier_name = await resolve_effective_tier(async_dal, dal, tenant_id, community_id)
            tier_code = (
                COMMUNITY_TIER_PREMIUM if tier_name == TIER_NAME_PREMIUM else COMMUNITY_TIER_FREE
            )
            resolution = await _resolution_if_needed(async_dal, dal, tenant_id, wk, fetcher, now)
            result = await _run(
                async_dal,
                partial(
                    _debit_job,
                    dal,
                    tenant_id=tenant_id,
                    community_id=community_id,
                    product_id=int(product.id),
                    amount=amount,
                    reason=reason,
                    ref=ref,
                    scoped_key=billing._scoped_idempotency_key(
                        community_id, int(product.id), idempotency_key
                    ),
                    actor_user_id=actor_user_id,
                    tier_code=tier_code,
                    wk=wk,
                    resolution=resolution,
                    now=now,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - ledger-unavailable boundary: fail CLOSED
            logger.error(
                "token_pool.debit_failed community_id=%s error_type=%s",
                community_id,
                type(exc).__name__,
            )
            _finish(billing.REASON_LEDGER_UNAVAILABLE)
            return _blocked(billing.REASON_LEDGER_UNAVAILABLE)

        status, balance_after, txn_id, from_grant, from_bought = result
        _finish(status)
        if status != _OUTCOME_OK:
            log = (
                logger.info if status in (REASON_CAP_REACHED, REASON_POOL_EMPTY) else logger.warning
            )
            log("token_pool.debit_refused community_id=%s reason=%s", community_id, status)
            return _blocked(status)
        if from_grant:
            telemetry.debited_tokens.add(from_grant, {"bucket": "granted"})
        if from_bought:
            telemetry.debited_tokens.add(from_bought, {"bucket": "purchased"})
        logger.info(
            "token_pool.debit_ok community_id=%s amount=%d tier=%s", community_id, amount, tier_name
        )
        return billing.TokenLedgerResult(
            ok=True, balance_after=balance_after, transaction_id=txn_id, blocked_reason=None
        )


async def credit_purchased(
    async_dal: Any,
    dal: Any,
    tenant_id: int,
    amount: int,
    *,
    fetcher: TokenPoolFetcher,
    now: datetime | None = None,
) -> int:
    """Add purchased (never-resetting) tokens to the tenant pool; returns the purchased balance."""
    if amount <= 0:
        raise bad_request("Credit amount must be positive")
    now = now or datetime.now(UTC)
    await ensure_current_pool(async_dal, dal, tenant_id, fetcher=fetcher, now=now)

    def _job() -> int:
        try:
            _take_lock(dal, f"token_pool:{tenant_id}")
            t = dal.tenant_token_pools
            dal(t.tenant_id == tenant_id).update(
                purchased_balance=t.purchased_balance + amount, updated_at=now
            )
            row = _select_pool(dal, tenant_id, lock=False)
            dal.commit()
            return int(row.purchased_balance)
        except Exception:
            dal.rollback()
            raise

    balance: int = await _run(async_dal, _job)
    return balance


async def get_caps(async_dal: Any, dal: Any, tenant_id: int) -> list[CapView]:
    """Effective Free/Premium weekly caps for the tenant (override or default)."""
    bind_token_pool_tables(dal)

    def _job() -> list[CapView]:
        try:
            c = dal.tenant_token_caps
            rows = {int(r.community_tier_code): r for r in dal(c.tenant_id == tenant_id).select()}
            out: list[CapView] = []
            for tier in sorted(COMMUNITY_TIERS):
                row = rows.get(tier)
                if row is None:
                    out.append(CapView(tier, default_cap(tier), True))
                else:
                    cap = None if row.weekly_cap is None else int(row.weekly_cap)
                    out.append(CapView(tier, cap, False))
            return out
        finally:
            dal.commit()

    caps: list[CapView] = await _run(async_dal, _job)
    return caps


async def set_cap(
    async_dal: Any,
    dal: Any,
    tenant_id: int,
    tier_code: int,
    *,
    weekly_cap: int | None,
    use_default: bool,
    actor_user_id: int | None,
) -> CapView:
    """Override (or reset to default) one community tier's weekly cap. `None` = unlimited."""
    if tier_code not in COMMUNITY_TIERS:
        raise bad_request(f"community tier must be one of {sorted(COMMUNITY_TIERS)}")
    if weekly_cap is not None and weekly_cap < 0:
        raise bad_request("weekly cap must be >= 0, or null for unlimited")
    bind_token_pool_tables(dal)
    now = datetime.now(UTC)

    def _job() -> None:
        try:
            _take_lock(dal, f"token_pool:{tenant_id}")
            c = dal.tenant_token_caps
            query = (c.tenant_id == tenant_id) & (c.community_tier_code == tier_code)
            if use_default:
                dal(query).delete()
            elif not dal(query).update(
                weekly_cap=weekly_cap, updated_by=actor_user_id, updated_at=now
            ):
                c.insert(
                    public_id=str(uuid.uuid4()),
                    tenant_id=tenant_id,
                    community_tier_code=tier_code,
                    weekly_cap=weekly_cap,
                    updated_by=actor_user_id,
                    created_at=now,
                    updated_at=now,
                )
            dal.commit()
        except Exception:
            dal.rollback()
            raise

    await _run(async_dal, _job)
    logger.info(
        "token_pool.cap_set tier=%d mode=%s",
        tier_code,
        "default" if use_default else ("unlimited" if weekly_cap is None else "custom"),
    )
    return next(v for v in await get_caps(async_dal, dal, tenant_id) if v.tier_code == tier_code)


async def get_pool_status(
    async_dal: Any,
    dal: Any,
    tenant_id: int,
    *,
    fetcher: TokenPoolFetcher,
    now: datetime | None = None,
) -> PoolStatus:
    """Current pool snapshot (lazily brought into the current week first) plus the caps."""
    now = now or datetime.now(UTC)
    await ensure_current_pool(async_dal, dal, tenant_id, fetcher=fetcher, now=now)

    def _job() -> Any:
        try:
            return _select_pool(dal, tenant_id, lock=False)
        finally:
            dal.commit()

    row = await _run(async_dal, _job)
    return PoolStatus(
        public_id=str(row.public_id),
        week_id=int(row.week_id),
        pool_size=int(row.pool_size),
        granted_balance=int(row.granted_balance),
        purchased_balance=int(row.purchased_balance),
        source_code=int(row.pool_source_code),
        next_reset_at=next_reset_at(now),
        caps=await get_caps(async_dal, dal, tenant_id),
    )


async def reset_all_pools(
    async_dal: Any,
    dal: Any,
    *,
    fetcher: TokenPoolFetcher,
    now: datetime | None = None,
) -> ResetSummary:
    """Weekly reset sweep: every tenant into the current token week (idempotent per week).

    One tenant's failure is logged and counted, never hidden; the caller fails the run when
    `failed > 0` or `examined == 0` (a sweep over nothing is a broken sweep, not a pass).
    """
    bind_token_pool_tables(dal)

    def _ids() -> list[int]:
        try:
            return [int(r.id) for r in dal(dal.tenants.id > 0).select(dal.tenants.id)]
        finally:
            dal.commit()

    tenant_ids: list[int] = await _run(async_dal, _ids)
    reset = skipped = failed = 0
    with telemetry.span("token_pool.reset_all", tenants=len(tenant_ids)) as current:
        for tenant_id in tenant_ids:
            try:
                # Clock re-read per tenant: a sweep spanning the reset boundary still lands
                # every tenant in the right week.
                did = await ensure_current_pool(
                    async_dal, dal, tenant_id, fetcher=fetcher, now=now or datetime.now(UTC)
                )
            except Exception as exc:  # noqa: BLE001 - counted + logged, run exits non-zero
                failed += 1
                telemetry.resets.add(1, {"outcome": "failed"})
                logger.error(
                    "token_pool.reset_failed tenant_id=%d error_type=%s",
                    tenant_id,
                    type(exc).__name__,
                )
                continue
            outcome = "reset" if did else "skipped"
            reset += did
            skipped += not did
            telemetry.resets.add(1, {"outcome": outcome})
        current.set_attribute("reset", reset)
        current.set_attribute("failed", failed)
    summary = ResetSummary(examined=len(tenant_ids), reset=reset, skipped=skipped, failed=failed)
    logger.info(
        "token_pool.reset_sweep examined=%d reset=%d skipped=%d failed=%d week=%d",
        summary.examined,
        summary.reset,
        summary.skipped,
        summary.failed,
        week_id(now or datetime.now(UTC)),
    )
    return summary


def parse_weekly_pool(payload: Any) -> int | None:
    """Read `tokens.weekly_pool` from an entitlements payload; absent = None, malformed = raise."""
    if not isinstance(payload, dict):
        raise TokenPoolUnavailable("entitlements payload is not an object")
    axis = payload.get(TOKENS_AXIS_KEY)
    if axis is None:
        return None
    if not isinstance(axis, dict):
        raise TokenPoolUnavailable("tokens axis is not an object")
    value = axis.get(TOKENS_WEEKLY_POOL_KEY)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TokenPoolUnavailable("tokens.weekly_pool is not a non-negative integer")
    return value


class LicenseServerTokenPoolFetcher:
    """Production `TokenPoolFetcher`: the tenant's licensed weekly pool from the license server.

    Uses the same base URL validation and tenant license-key resolver as the team-axis pool
    (`services/pool_provider.py`); the key travels in the POST body only, never a URL or log.
    """

    def __init__(self, async_dal: Any, dal: Any, *, timeout: float = 10.0) -> None:
        """Bind the DAL used to resolve the tenant's stored license key."""
        from services.pool_provider import (  # noqa: PLC0415 - avoid import cycle at module load
            _license_server_url,
            _make_key_resolver,
        )

        self._url = f"{_license_server_url()}/api/v2/entitlements"
        self._resolve_key = _make_key_resolver(async_dal, dal)
        self._timeout = timeout

    async def __call__(self, tenant_id: int) -> int | None:
        """POST the entitlements lookup; None when the tenant has no key or no tokens axis."""
        try:
            key = await self._resolve_key(tenant_id)
        except Exception as exc:  # stored key present but unreadable: local outage, not a "no"
            raise LicenseUnreachable(f"key_unreadable:{type(exc).__name__}") from None
        if not key:
            return None
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(self._url, json={"license_key": key, "product": "waddles"})
        except httpx.HTTPError as exc:  # transport errors + timeouts
            raise LicenseUnreachable(f"transport:{type(exc).__name__}") from None
        status = resp.status_code
        if status >= 500 or status == 429:  # 429: rate limited = transient, not a refusal
            raise LicenseUnreachable(f"http_{status}")
        if status != 200:  # 4xx: refused / revoked / not entitled -- authoritative
            raise TokenPoolUnavailable(f"http_{status}")
        try:
            payload = resp.json()
        except ValueError:
            raise TokenPoolUnavailable("invalid_json") from None
        return parse_weekly_pool(payload)


def get_token_pool_fetcher(app: Any) -> TokenPoolFetcher:
    """The app's fetcher: an injected `TOKEN_POOL_FETCHER`, else a cached production one."""
    injected = app.config.get(FETCHER_CONFIG_KEY)
    if injected is not None:
        return injected  # type: ignore[no-any-return]
    cached = app.config.get(_FETCHER_CACHE_KEY)
    if cached is None:
        cached = LicenseServerTokenPoolFetcher(app.config["async_dal"], app.config["dal"])
        app.config[_FETCHER_CACHE_KEY] = cached
    return cached  # type: ignore[no-any-return]
