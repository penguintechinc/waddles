"""Tenant weekly token pool on a REAL Postgres (alembic head incl. 0147).

Covers: Free tenant fixed 10k; weekly reset idempotent / no carryover / purchased untouched /
never backwards; tier caps incl. unlimited; grant-then-purchased spend; two concurrent debits at
the pool and cap edges cannot overspend; idempotent replay; license unreachable -> fresh cache,
stale cache / refusal / no key -> Free pool; the community-scoped ledger row never carries the
tenant-wide pool balance. Skipped (never failed) without docker.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg2
import pytest
from flask_core.database import AsyncDAL
from pydal import Field

_ALEMBIC_DIR = Path(__file__).resolve().parents[2] / "alembic"
if str(_ALEMBIC_DIR / "tests") not in sys.path:
    sys.path.insert(0, str(_ALEMBIC_DIR / "tests"))

from pg_docker import (  # noqa: E402  # type: ignore[import-not-found]
    DOCKER_AVAILABLE,
    PgTestDatabase,
    migrated_postgres,
)

from services import token_pool_service as pool  # noqa: E402
from services.schema import (  # noqa: E402
    bind_community_tier_tables,
    bind_token_billing_tables,
    bind_token_pool_tables,
)
from services.token_pool_config import week_id  # noqa: E402

pytestmark = pytest.mark.skipif(
    not DOCKER_AVAILABLE, reason="docker CLI not available in this environment"
)

_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS token_products (
    id SERIAL PRIMARY KEY, key VARCHAR(100) NOT NULL UNIQUE, name VARCHAR(255) NOT NULL,
    unit VARCHAR(50) NOT NULL DEFAULT 'token', price_cents INTEGER NOT NULL,
    tokens_granted INTEGER NOT NULL, active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW());
CREATE TABLE IF NOT EXISTS community_token_balances (
    id SERIAL PRIMARY KEY, community_id INTEGER NOT NULL REFERENCES communities(id),
    product_id INTEGER NOT NULL REFERENCES token_products(id),
    balance INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    updated_at TIMESTAMPTZ DEFAULT NOW(), UNIQUE (community_id, product_id));
CREATE TABLE IF NOT EXISTS token_transactions (
    id SERIAL PRIMARY KEY, community_id INTEGER NOT NULL REFERENCES communities(id),
    product_id INTEGER NOT NULL REFERENCES token_products(id), delta INTEGER NOT NULL,
    reason VARCHAR(255) NOT NULL, ref VARCHAR(255),
    balance_after INTEGER NOT NULL CHECK (balance_after >= 0),
    created_at TIMESTAMPTZ DEFAULT NOW());
"""

PRODUCT = "relay_tokens"


def _load(name: str) -> Any:
    path = _ALEMBIC_DIR / "versions" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mig_{name[:4]}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pg() -> Iterator[PgTestDatabase]:
    """Head-migrated Postgres + the 076 ledger, then 0135 and 0147's shipped SQL re-applied.

    The minimal bootstrap has no ledger, so 0135/0147's ledger steps were no-ops at head; they
    are idempotent and re-run here over the 076 tables so the shipped DDL is what is tested.
    """
    with migrated_postgres(f"token-pool-{os.getpid()}") as db:
        conn = psycopg2.connect(db.dsn)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(_LEDGER_DDL)
                for stmt in _load("0135_token_debit_idempotency").UPGRADE_SQL:
                    cur.execute(stmt)
                for stmt in _load("0147_token_tenant_pool").UPGRADE_SQL:
                    cur.execute(stmt)
                cur.execute(
                    "INSERT INTO token_products (key, name, price_cents, tokens_granted) "
                    "VALUES (%s, 'Relay', 1, 1) ON CONFLICT (key) DO NOTHING",
                    (PRODUCT,),
                )
        finally:
            conn.close()
        yield db


@pytest.fixture
def adal(pg: PgTestDatabase) -> Iterator[AsyncDAL]:
    """A pooled AsyncDAL (4 connections) so concurrent debits run on separate connections."""
    async_dal = AsyncDAL(pg.dsn.replace("postgresql://", "postgres://", 1), pool_size=4)
    dal = async_dal.dal
    dal.define_table("tenants", Field("slug", "string"), migrate=False)
    dal.define_table("communities", Field("tenant_id", "integer"), migrate=False)
    bind_token_billing_tables(dal, migrate=False)
    bind_token_pool_tables(dal, migrate=False)
    bind_community_tier_tables(dal, migrate=False)
    try:
        yield async_dal
    finally:
        try:
            dal.close()
        finally:
            async_dal.executor.shutdown(wait=True)


@pytest.fixture
def tiers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Controllable tenant license tier keyed by slug (default free)."""
    table: dict[str, str] = {}

    async def _get_tier(*, tenant: str, **_: Any) -> str:
        return table.get(tenant, "free")

    monkeypatch.setattr(pool, "get_tier", _get_tier)
    return table


def _sql(pg: PgTestDatabase, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    conn = psycopg2.connect(pg.dsn)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(query, params)
            return list(cur.fetchall()) if cur.description else []
    finally:
        conn.close()


def _seed(pg: PgTestDatabase, *, premium: bool = False) -> tuple[int, int, str]:
    """A fresh tenant + one community in it; returns `(tenant_id, community_id, slug)`."""
    slug = f"t-{os.urandom(4).hex()}"
    tenant_id = int(_sql(pg, "INSERT INTO tenants (slug) VALUES (%s) RETURNING id", (slug,))[0][0])
    community_id = int(
        _sql(
            pg,
            "INSERT INTO communities (name, tenant_id) VALUES (%s, %s) RETURNING id",
            (f"c-{slug}", tenant_id),
        )[0][0]
    )
    if premium:
        _sql(
            pg,
            "INSERT INTO community_tier_allocations (tenant_id, community_id, tier_code, "
            "source_code) VALUES (%s, %s, 2, 1)",
            (tenant_id, community_id),
        )
    return tenant_id, community_id, slug


def _add_community(pg: PgTestDatabase, tenant_id: int) -> int:
    return int(
        _sql(
            pg,
            "INSERT INTO communities (name, tenant_id) VALUES ('x', %s) RETURNING id",
            (tenant_id,),
        )[0][0]
    )


def _pool_row(pg: PgTestDatabase, tenant_id: int) -> dict[str, Any]:
    rows = _sql(
        pg,
        "SELECT week_id, pool_size, granted_balance, purchased_balance, pool_source_code, "
        "licensed_pool_size FROM tenant_token_pools WHERE tenant_id = %s",
        (tenant_id,),
    )
    keys = ("week_id", "pool_size", "granted", "purchased", "source", "licensed")
    return dict(zip(keys, rows[0], strict=True))


def _fixed(value: int | None) -> pool.TokenPoolFetcher:
    async def _f(_tenant_id: int) -> int | None:
        return value

    return _f


def _raising(exc: Exception) -> pool.TokenPoolFetcher:
    async def _f(_tenant_id: int) -> int | None:
        raise exc

    return _f


async def _debit(
    adal: AsyncDAL,
    community_id: int,
    amount: int,
    *,
    fetcher: pool.TokenPoolFetcher | None = None,
    key: str | None = None,
    now: datetime | None = None,
) -> Any:
    return await pool.debit_from_tenant_pool(
        adal,
        adal.dal,
        community_id=community_id,
        product_key=PRODUCT,
        amount=amount,
        reason="relay",
        fetcher=fetcher or _fixed(None),
        idempotency_key=key,
        actor_user_id=7,
        now=now,
    )


async def _set_cap(adal: AsyncDAL, tenant_id: int, tier: int, cap: int | None) -> None:
    await pool.set_cap(
        adal, adal.dal, tenant_id, tier, weekly_cap=cap, use_default=False, actor_user_id=None
    )


def _stale_week(pg: PgTestDatabase, tenant_id: int, *, licensed: int | None, age_days: int) -> None:
    """Push the pool row into an old week; last-known licensed value seen `age_days` ago."""
    _sql(
        pg,
        "UPDATE tenant_token_pools SET week_id = 200001, licensed_pool_size = %s, "
        "licensed_observed_at = NOW() - make_interval(days => %s) WHERE tenant_id = %s",
        (licensed, age_days, tenant_id),
    )


async def test_free_tenant_fixed_10k(pg: PgTestDatabase, adal: AsyncDAL, tiers: Any) -> None:
    """A Free tenant gets exactly 10,000 tokens/week; the license server is never consulted."""
    tenant_id, _, _ = _seed(pg)
    called: list[int] = []

    async def _spy(tid: int) -> int | None:
        called.append(tid)
        return 99

    assert await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=_spy) is True
    row = _pool_row(pg, tenant_id)
    assert (row["pool_size"], row["granted"], row["source"]) == (10_000, 10_000, 1)
    assert row["week_id"] == week_id()
    assert called == []


async def test_reset_idempotent_no_carryover_purchased_untouched(
    pg: PgTestDatabase, adal: AsyncDAL, tiers: Any
) -> None:
    """Next week: grant back to pool size (no carryover), purchased kept; re-run is a no-op."""
    tenant_id, community_id, _ = _seed(pg)
    await _set_cap(adal, tenant_id, 1, None)
    assert (await _debit(adal, community_id, 300)).ok
    assert await pool.credit_purchased(adal, adal.dal, tenant_id, 50, fetcher=_fixed(None)) == 50
    assert _pool_row(pg, tenant_id)["granted"] == 9_700

    next_week = datetime.now(UTC) + timedelta(days=7)
    assert await pool.ensure_current_pool(
        adal, adal.dal, tenant_id, fetcher=_fixed(None), now=next_week
    )
    row = _pool_row(pg, tenant_id)
    assert (row["granted"], row["purchased"], row["week_id"]) == (10_000, 50, week_id(next_week))
    assert not await pool.ensure_current_pool(
        adal, adal.dal, tenant_id, fetcher=_fixed(None), now=next_week
    )
    assert _pool_row(pg, tenant_id)["granted"] == 10_000


async def test_older_week_never_regrants(pg: PgTestDatabase, adal: AsyncDAL, tiers: Any) -> None:
    """Reset/debit with an older clock never moves the week back or re-grants spent tokens."""
    tenant_id, community_id, _ = _seed(pg)
    assert (await _debit(adal, community_id, 40)).ok
    before = _pool_row(pg, tenant_id)
    past = datetime.now(UTC) - timedelta(days=21)
    assert not await pool.ensure_current_pool(
        adal, adal.dal, tenant_id, fetcher=_fixed(None), now=past
    )
    assert (await _debit(adal, community_id, 10, now=past)).ok
    after = _pool_row(pg, tenant_id)
    assert after["week_id"] == before["week_id"]
    assert after["granted"] == before["granted"] - 10
    spend = _sql(
        pg,
        "SELECT week_id, spent FROM community_token_weekly_spend WHERE community_id = %s",
        (community_id,),
    )
    assert spend == [(before["week_id"], 50)]


async def test_reset_all_twice_in_one_week_is_noop(
    pg: PgTestDatabase, adal: AsyncDAL, tiers: Any
) -> None:
    """The CronJob sweep resets every stale tenant once; a second run that week resets nothing."""
    tenant_id, _, _ = _seed(pg)
    await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=_fixed(None))
    _stale_week(pg, tenant_id, licensed=None, age_days=0)
    first = await pool.reset_all_pools(adal, adal.dal, fetcher=_fixed(None))
    second = await pool.reset_all_pools(adal, adal.dal, fetcher=_fixed(None))
    assert first.examined >= 1 and first.failed == 0 and first.reset >= 1
    assert second.examined == first.examined and second.reset == 0 and second.failed == 0
    assert _pool_row(pg, tenant_id)["week_id"] == week_id()


async def test_free_cap_default_then_unlimited(
    pg: PgTestDatabase, adal: AsyncDAL, tiers: Any
) -> None:
    """Free default cap 100 -> cap_reached; tenant admin sets unlimited -> spend continues."""
    tenant_id, community_id, _ = _seed(pg)
    ok = await _debit(adal, community_id, 60)
    assert ok.ok and ok.balance_after == 40  # community's own remaining allowance, not the pool
    refused = await _debit(adal, community_id, 50)
    assert (refused.ok, refused.blocked_reason) == (False, pool.REASON_CAP_REACHED)
    await _set_cap(adal, tenant_id, 1, None)
    unlimited = await _debit(adal, community_id, 500)
    assert unlimited.ok and unlimited.balance_after is None
    assert _pool_row(pg, tenant_id)["granted"] == 10_000 - 560


async def test_premium_default_cap_1000(pg: PgTestDatabase, adal: AsyncDAL, tiers: Any) -> None:
    """Premium community default cap = base 100 x 10."""
    _, community_id, _ = _seed(pg, premium=True)
    assert (await _debit(adal, community_id, 1_000)).ok
    refused = await _debit(adal, community_id, 1)
    assert refused.blocked_reason == pool.REASON_CAP_REACHED


async def test_pool_empty_then_purchased_spent_after_grant(
    pg: PgTestDatabase, adal: AsyncDAL, tiers: dict[str, str]
) -> None:
    """Licensed 120: grant drains first, then pool_empty; purchased tokens cover the rest."""
    tenant_id, community_id, slug = _seed(pg)
    tiers[slug] = "professional"
    lic = _fixed(120)
    await _set_cap(adal, tenant_id, 1, None)
    assert (await _debit(adal, community_id, 100, fetcher=lic)).ok
    empty = await _debit(adal, community_id, 30, fetcher=lic)
    assert (empty.ok, empty.blocked_reason) == (False, pool.REASON_POOL_EMPTY)
    await pool.credit_purchased(adal, adal.dal, tenant_id, 50, fetcher=lic)
    assert (await _debit(adal, community_id, 30, fetcher=lic)).ok
    row = _pool_row(pg, tenant_id)
    assert (row["granted"], row["purchased"], row["source"]) == (0, 40, 2)


async def test_pool_empty_wins_over_cap(pg: PgTestDatabase, adal: AsyncDAL, tiers: Any) -> None:
    """Both bind -> pool_empty (raising the cap cannot help an empty pool)."""
    tenant_id, community_id, slug = _seed(pg)
    tiers[slug] = "enterprise"
    other = _add_community(pg, tenant_id)
    await _set_cap(adal, tenant_id, 1, 100)
    lic = _fixed(100)
    assert (await _debit(adal, other, 100, fetcher=lic)).ok
    assert (await _debit(adal, community_id, 100, fetcher=lic)).ok is False
    refused = await _debit(adal, community_id, 100, fetcher=lic)
    assert refused.blocked_reason == pool.REASON_POOL_EMPTY


async def test_concurrent_debits_at_pool_edge_never_overspend(
    pg: PgTestDatabase, adal: AsyncDAL, tiers: dict[str, str]
) -> None:
    """12 racing debits of 15 against a 100-token pool: exactly 6 succeed, granted ends at 10."""
    tenant_id, community_id, slug = _seed(pg)
    tiers[slug] = "professional"
    lic = _fixed(100)
    await _set_cap(adal, tenant_id, 1, None)
    await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=lic)
    results = await asyncio.gather(
        *[_debit(adal, community_id, 15, fetcher=lic) for _ in range(12)]
    )
    assert sum(r.ok for r in results) == 6
    assert {r.blocked_reason for r in results if not r.ok} == {pool.REASON_POOL_EMPTY}
    assert _pool_row(pg, tenant_id)["granted"] == 10


async def test_concurrent_debits_at_cap_edge_never_overspend(
    pg: PgTestDatabase, adal: AsyncDAL, tiers: Any
) -> None:
    """Two racing debits of 60 against a Free cap of 100: exactly one succeeds."""
    tenant_id, community_id, _ = _seed(pg)
    await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=_fixed(None))
    results = await asyncio.gather(_debit(adal, community_id, 60), _debit(adal, community_id, 60))
    assert sorted(r.ok for r in results) == [False, True]
    spend = _sql(
        pg,
        "SELECT spent FROM community_token_weekly_spend WHERE community_id = %s",
        (community_id,),
    )
    assert spend == [(60,)]


async def test_idempotent_replay_debits_once(
    pg: PgTestDatabase, adal: AsyncDAL, tiers: Any
) -> None:
    """Same key: one charge, same txn id (incl. racing); another amount on the key: conflict."""
    tenant_id, community_id, _ = _seed(pg)
    results = await asyncio.gather(*[_debit(adal, community_id, 5, key="s:1") for _ in range(6)])
    assert all(r.ok for r in results)
    assert len({r.transaction_id for r in results}) == 1
    assert _pool_row(pg, tenant_id)["granted"] == 10_000 - 5
    conflict = await _debit(adal, community_id, 6, key="s:1")
    assert conflict.blocked_reason == "idempotency_key_conflict"
    rows = _sql(
        pg, "SELECT count(*) FROM token_transactions WHERE community_id = %s", (community_id,)
    )
    assert rows == [(1,)]


async def test_ledger_row_carries_community_position_not_pool(
    pg: PgTestDatabase, adal: AsyncDAL, tiers: Any
) -> None:
    """Community-scoped ledger rows store cap - spent (NULL when unlimited), never pool numbers."""
    tenant_id, community_id, _ = _seed(pg)
    assert (await _debit(adal, community_id, 30)).ok
    await _set_cap(adal, tenant_id, 1, None)
    assert (await _debit(adal, community_id, 20)).ok
    rows = _sql(
        pg,
        "SELECT balance_after FROM token_transactions WHERE community_id = %s ORDER BY id",
        (community_id,),
    )
    assert rows == [(70,), (None,)]
    assert 9_970 not in {r[0] for r in rows} and 9_950 not in {r[0] for r in rows}


@pytest.mark.parametrize(
    ("fetcher", "licensed", "age_days", "expected", "source"),
    [
        (_fixed(5_000), None, 0, 5_000, pool.SOURCE_LICENSE_SERVER),
        (
            _raising(pool.LicenseUnreachable("http_503")),
            7_000,
            3,
            7_000,
            pool.SOURCE_LICENSE_CACHED,
        ),
        (
            _raising(pool.LicenseUnreachable("timeout")),
            7_000,
            20,
            10_000,
            pool.SOURCE_FALLBACK_DEFAULT,
        ),
        (
            _raising(pool.LicenseUnreachable("transport")),
            None,
            0,
            10_000,
            pool.SOURCE_FALLBACK_DEFAULT,
        ),
        (
            _raising(pool.TokenPoolUnavailable("http_403")),
            7_000,
            1,
            10_000,
            pool.SOURCE_FALLBACK_DEFAULT,
        ),
        (_fixed(None), 7_000, 1, 10_000, pool.SOURCE_FALLBACK_DEFAULT),
    ],
    ids=[
        "fresh",
        "unreachable-cached",
        "unreachable-stale",
        "unreachable-nocache",
        "refused",
        "no-key",
    ],
)
async def test_license_resolution_branches(
    pg: PgTestDatabase,
    adal: AsyncDAL,
    tiers: dict[str, str],
    fetcher: pool.TokenPoolFetcher,
    licensed: int | None,
    age_days: int,
    expected: int,
    source: int,
) -> None:
    """Only an unreachable server earns the cache, only while <= 14 days old; else 10,000."""
    tenant_id, _, slug = _seed(pg)
    tiers[slug] = "professional"
    await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=_fixed(1))
    _stale_week(pg, tenant_id, licensed=licensed, age_days=age_days)
    assert await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=fetcher)
    row = _pool_row(pg, tenant_id)
    assert (row["pool_size"], row["granted"], row["source"]) == (expected, expected, source)
    if source == pool.SOURCE_LICENSE_SERVER:
        assert row["licensed"] == expected  # fresh value persisted as the next last-known


@pytest.mark.parametrize(
    "authoritative_no",
    [_raising(pool.TokenPoolUnavailable("http_403")), _fixed(None)],
    ids=["refused-4xx", "no-key-or-value"],
)
async def test_authoritative_no_clears_cache_so_outage_stays_free(
    pg: PgTestDatabase,
    adal: AsyncDAL,
    tiers: dict[str, str],
    authoritative_no: pool.TokenPoolFetcher,
) -> None:
    """Cached 50k -> server says no -> Free + cache cleared -> later outage stays 10k, not 50k."""
    tenant_id, _, slug = _seed(pg)
    tiers[slug] = "professional"
    await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=_fixed(50_000))
    assert _pool_row(pg, tenant_id)["licensed"] == 50_000

    _stale_week(pg, tenant_id, licensed=50_000, age_days=1)
    assert await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=authoritative_no)
    row = _pool_row(pg, tenant_id)
    assert (row["pool_size"], row["licensed"]) == (10_000, None)

    _sql(pg, "UPDATE tenant_token_pools SET week_id = 200001 WHERE tenant_id = %s", (tenant_id,))
    outage = _raising(pool.LicenseUnreachable("http_503"))
    assert await pool.ensure_current_pool(adal, adal.dal, tenant_id, fetcher=outage)
    row = _pool_row(pg, tenant_id)
    assert (row["pool_size"], row["source"], row["licensed"]) == (
        10_000,
        pool.SOURCE_FALLBACK_DEFAULT,
        None,
    )
