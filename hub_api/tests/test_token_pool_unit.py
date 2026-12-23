"""Pure unit tests for the token model (no database).

Config (week clock, caps, rate card), license fetcher error classification, and the
community-scoped DTO field sets (no tenant pool numbers).
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from blueprints.v1.tenant_token_pool import PoolStatusResponse
from blueprints.v1.token_billing import TokenLedgerResponse, TokenTransactionDTO
from services import token_pool_config as cfg
from services import token_pool_service as pool


def test_week_rolls_over_sunday_midnight_utc() -> None:
    """Default reset Sunday 00:00 UTC: Saturday 23:59 and Sunday 00:00 are different weeks."""
    sat = datetime(2026, 12, 5, 23, 59, tzinfo=UTC)
    sun = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
    mon = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    assert cfg.week_id(sun) == cfg.week_id(sat) + 1
    assert cfg.week_id(mon) == cfg.week_id(sun)
    assert cfg.next_reset_at(sat) == sun
    assert cfg.next_reset_at(sun) == datetime(2026, 12, 13, tzinfo=UTC)


def test_week_id_monotonic_across_year_end() -> None:
    assert cfg.week_id(datetime(2027, 1, 3, tzinfo=UTC)) > cfg.week_id(
        datetime(2026, 12, 31, tzinfo=UTC)
    )


def test_reset_schedule_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Weekday 0 (Monday) 06:00 UTC: Monday 05:59 and 06:00 straddle the boundary."""
    monkeypatch.setenv("TOKEN_POOL_RESET_WEEKDAY", "0")
    monkeypatch.setenv("TOKEN_POOL_RESET_HOUR_UTC", "6")
    before = datetime(2026, 12, 7, 5, 59, tzinfo=UTC)
    after = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)
    assert cfg.week_id(after) == cfg.week_id(before) + 1
    assert cfg.next_reset_at(before) == after


def test_default_caps_are_one_base_times_multiplier(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (cfg.default_cap(1), cfg.default_cap(2)) == (100, 1000)
    monkeypatch.setenv("TOKEN_CAP_FREE_DEFAULT", "50")
    assert (cfg.default_cap(1), cfg.default_cap(2)) == (50, 500)
    monkeypatch.setenv("TOKEN_CAP_FREE_DEFAULT", "garbage")
    assert cfg.default_cap(1) == 100  # bad env keeps the safe default (logged)


def test_rate_card_defaults_and_round_up() -> None:
    card = cfg.rate_card()
    assert (card.net_per_gb, card.cpu_per_vcpu_hour, card.gpu_per_session_hour) == (2, 2, 10)
    assert card.tokens_for(egress_gb=243, vcpu_hours=3, gpu_session_hours=0) == 492
    assert card.tokens_for(egress_gb=0.1, vcpu_hours=0, gpu_session_hours=0) == 1


def test_license_cache_max_age_default_two_weeks() -> None:
    assert cfg.license_cache_max_age().days == 14


@pytest.mark.parametrize(
    ("payload", "expected"),
    [({"tokens": {"weekly_pool": 25_000}}, 25_000), ({}, None), ({"tokens": {}}, None)],
)
def test_parse_weekly_pool(payload: Any, expected: int | None) -> None:
    assert pool.parse_weekly_pool(payload) == expected


@pytest.mark.parametrize("payload", [[], {"tokens": 5}, {"tokens": {"weekly_pool": -1}}])
def test_parse_weekly_pool_malformed_raises(payload: Any) -> None:
    with pytest.raises(pool.TokenPoolUnavailable):
        pool.parse_weekly_pool(payload)


def _fetcher(monkeypatch: pytest.MonkeyPatch, handler: Any, key: str | None = "lic") -> Any:
    """A real `LicenseServerTokenPoolFetcher` over an httpx MockTransport (no network)."""
    f = object.__new__(pool.LicenseServerTokenPoolFetcher)
    f._url = "https://license.example/api/v2/entitlements"  # noqa: SLF001
    f._timeout = 1.0  # noqa: SLF001

    async def _key(_tid: int) -> str | None:
        return key

    f._resolve_key = _key  # noqa: SLF001
    real = httpx.AsyncClient
    monkeypatch.setattr(
        pool.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )
    return f


async def test_fetcher_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    f = _fetcher(monkeypatch, lambda r: httpx.Response(200, json={"tokens": {"weekly_pool": 7}}))
    assert await f(1) == 7


async def test_fetcher_no_key_is_none_without_calling(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_r: httpx.Request) -> httpx.Response:
        raise AssertionError("must not call the license server without a key")

    assert await _fetcher(monkeypatch, _boom, key=None)(1) is None


@pytest.mark.parametrize("status", [500, 502, 503, 429])
async def test_fetcher_5xx_is_unreachable(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    f = _fetcher(monkeypatch, lambda r: httpx.Response(status))
    with pytest.raises(pool.LicenseUnreachable):
        await f(1)


async def test_fetcher_transport_error_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=r)

    with pytest.raises(pool.LicenseUnreachable):
        await _fetcher(monkeypatch, _down)(1)


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_fetcher_4xx_is_authoritative(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    f = _fetcher(monkeypatch, lambda r: httpx.Response(status))
    with pytest.raises(pool.TokenPoolUnavailable):
        await f(1)


def test_community_scoped_dtos_have_no_tenant_pool_fields() -> None:
    """Regression: exact field sets of every DTO a community-scoped caller can receive."""
    ledger = {f.name for f in dataclasses.fields(TokenLedgerResponse)}
    txn = {f.name for f in dataclasses.fields(TokenTransactionDTO)}
    assert ledger == {"success", "balance_after", "transaction_id"}
    assert txn == {
        "id",
        "community_id",
        "product_id",
        "product_key",
        "delta",
        "reason",
        "ref",
        "balance_after",
        "created_at",
    }
    pool_only = {f.name for f in dataclasses.fields(PoolStatusResponse)} - {"success"}
    assert not (ledger | txn) & pool_only
