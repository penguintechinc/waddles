"""`blueprints/v1/tenant_token_pool.py` -- tenant-admin token pool status + community caps.

Real pieces everywhere except the license tier (patched) and the PostHog rollout flag: a
file-backed DAL with the real 0147 tables, the real `token_pool_service`, real scope checks on
real JWTs.
"""

from __future__ import annotations

from typing import Any

import pytest
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.tenant_token_pool import tenant_token_pool_bp
from services import token_pool_service
from services.schema import bind_token_pool_tables
from tests.conftest import TENANT_SLUG, make_user_token

BASE = f"/api/v1/tenant/{TENANT_SLUG}/tokens"
READ = "tenant:admin tokens:pool.read"
MANAGE = "tenant:admin tokens:caps.manage"


@pytest.fixture
def flag(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    state = {"on": True}

    async def _enabled(key: str, **_: Any) -> bool:
        assert key == "waddles.tenant-token-pool"
        return state["on"]

    monkeypatch.setattr("blueprints.v1.tenant_token_pool.feature_enabled", _enabled)
    return state


@pytest.fixture
def client(admin_db: Any, flag: dict[str, bool], monkeypatch: pytest.MonkeyPatch) -> Any:
    dal = admin_db.dal
    bind_token_pool_tables(dal, migrate=True)
    dal.commit()

    async def _free(**_: Any) -> str:
        return "free"

    monkeypatch.setattr(token_pool_service, "get_tier", _free)

    async def _no_license(_tid: int) -> int | None:
        return None

    app = Quart(__name__)
    QuartSchema(app)
    app.register_blueprint(tenant_token_pool_bp)
    app.config["dal"] = dal
    app.config["async_dal"] = admin_db
    app.config[token_pool_service.FETCHER_CONFIG_KEY] = _no_license
    return app.test_client()


def _h(scope: str, tenant: str = TENANT_SLUG) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_user_token(user_id=1, scope=scope, tenant=tenant)}"}


async def test_pool_status_free_tenant(client: Any) -> None:
    """Free tenant: 10,000 granted, 0 purchased, default caps 100/1000; exact field set."""
    resp = await client.get(f"{BASE}/pool", headers=_h(READ))
    assert resp.status_code == 200
    body = await resp.get_json()
    assert set(body) == {
        "success",
        "poolId",
        "weekId",
        "poolSize",
        "grantedBalance",
        "purchasedBalance",
        "totalBalance",
        "source",
        "nextResetAt",
        "caps",
    }
    assert (body["poolSize"], body["grantedBalance"], body["purchasedBalance"]) == (
        10_000,
        10_000,
        0,
    )
    assert body["source"] == token_pool_service.SOURCE_FREE_FIXED
    assert body["caps"] == [
        {"tier": 1, "weeklyCap": 100, "isDefault": True},
        {"tier": 2, "weeklyCap": 1000, "isDefault": True},
    ]
    assert len(body["poolId"]) == 36


async def test_set_caps_custom_unlimited_and_default(client: Any) -> None:
    resp = await client.put(f"{BASE}/caps/2", headers=_h(MANAGE), json={"weeklyCap": 5000})
    assert resp.status_code == 200
    assert await resp.get_json() == {
        "success": True,
        "tier": 2,
        "weeklyCap": 5000,
        "isDefault": False,
    }
    resp = await client.put(f"{BASE}/caps/1", headers=_h(MANAGE), json={"weeklyCap": None})
    assert (await resp.get_json())["weeklyCap"] is None  # unlimited
    caps = (await (await client.get(f"{BASE}/caps", headers=_h(READ))).get_json())["caps"]
    assert caps == [
        {"tier": 1, "weeklyCap": None, "isDefault": False},
        {"tier": 2, "weeklyCap": 5000, "isDefault": False},
    ]
    resp = await client.put(f"{BASE}/caps/2", headers=_h(MANAGE), json={"useDefault": True})
    assert await resp.get_json() == {
        "success": True,
        "tier": 2,
        "weeklyCap": 1000,
        "isDefault": True,
    }


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("caps/3", {"weeklyCap": 5}),
        ("caps/1", {"weeklyCap": -1}),
        ("caps/1", {"weeklyCap": 5, "useDefault": True}),
        ("caps/1", {"weeklyCap": "10"}),
        ("caps/1", {"bogus": 1}),
    ],
)
async def test_set_cap_invalid_is_400(client: Any, path: str, body: dict[str, Any]) -> None:
    resp = await client.put(f"{BASE}/{path}", headers=_h(MANAGE), json=body)
    assert resp.status_code == 400


async def test_scopes_enforced(client: Any) -> None:
    """Read scope cannot manage caps; caps scope alone cannot read; no tenant:admin = 403."""
    assert (
        await client.put(f"{BASE}/caps/1", headers=_h(READ), json={"weeklyCap": 1})
    ).status_code == 403
    assert (await client.get(f"{BASE}/pool", headers=_h(MANAGE))).status_code == 403
    assert (await client.get(f"{BASE}/pool", headers=_h("tokens:pool.read"))).status_code == 403


async def test_other_tenant_slug_refused(client: Any) -> None:
    resp = await client.get("/api/v1/tenant/other-corp/tokens/pool", headers=_h(READ))
    assert resp.status_code in (403, 404)


async def test_flag_off_is_404(client: Any, flag: dict[str, bool]) -> None:
    flag["on"] = False
    assert (await client.get(f"{BASE}/pool", headers=_h(READ))).status_code == 404
