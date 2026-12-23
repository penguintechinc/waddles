"""Service-to-service token debit (`POST /api/v1/internal/communities/<id>/tokens/debit`).

svc-streaming authenticates as ITSELF (community-bound machine JWT, scope `token.billing:debit`)
and names the acting member; hub-api verifies that member's active membership. Real ES256
issuer/verifier and the real `authorize_community` / membership DB -- no mocked guards.

Since alembic 0147 the debit draws from the community's TENANT weekly pool (Free tenant 10,000)
capped per community tier (Free default 100); the license tier and fetcher are the only seams.
The legacy per-community balance path is reachable only via the opt-out kill-switch.
"""

from __future__ import annotations

from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from flask_core.service_jwt import (
    SCOPE_TOKEN_DEBIT,
    ServiceIdentity,
    ServiceJwtIssuer,
    SigningKey,
    spiffe_id,
)
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.token_billing import tokens_bp, tokens_internal_bp
from services import token_pool_service
from services.schema import bind_community_tier_tables, bind_token_pool_tables
from tests.community_ids import UNKNOWN_PUBLIC_ID, cpath, install_community_ids, public_id
from tests.conftest import make_user_token
from tests.test_v1_token_billing_blueprint import (
    _admin_headers,
    _member_headers,
    _seed_balance,
    _seed_community,
    _seed_member,
    _seed_product,
    _test_config,
)

STREAMING = spiffe_id("alpha", "svc-streaming")
OTHER_SVC = spiffe_id("alpha", "svc-other")
DEBIT_PATH = "/api/v1/internal/communities/{cid}/tokens/debit"


@pytest.fixture
def issuer() -> ServiceJwtIssuer:
    priv = ec.generate_private_key(ec.SECP256R1())
    scopes = frozenset({SCOPE_TOKEN_DEBIT})
    ids = {
        STREAMING: ServiceIdentity(STREAMING, "waddlebot", "svc-streaming", scopes, "system"),
        OTHER_SVC: ServiceIdentity(OTHER_SVC, "waddlebot", "svc-other", scopes, "system"),
    }
    return ServiceJwtIssuer(
        keys={"k1": SigningKey("k1", priv, priv.public_key())}, active_kid="k1", identities=ids
    )


@pytest.fixture
def kill_switch(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """The `waddles.disable-tenant-token-pool` opt-out (default OFF = tenant pool ON)."""
    state = {"on": False}

    async def _enabled(key: str, **_: Any) -> bool:
        assert key == "waddles.disable-tenant-token-pool"
        return state["on"]

    monkeypatch.setattr("blueprints.v1.token_billing.feature_enabled", _enabled)
    return state


@pytest.fixture
def licensed_pool(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Tenant tier (default free) and the licensed weekly pool the fetcher returns."""
    state: dict[str, Any] = {"tier": "free", "pool": None}

    async def _get_tier(**_: Any) -> str:
        return str(state["tier"])

    monkeypatch.setattr(token_pool_service, "get_tier", _get_tier)
    return state


@pytest.fixture
def app(
    token_billing_db: Any,
    issuer: ServiceJwtIssuer,
    kill_switch: dict[str, bool],
    licensed_pool: dict[str, Any],
) -> Quart:
    dal = token_billing_db.dal
    bind_community_tier_tables(dal, migrate=True)
    bind_token_pool_tables(dal, migrate=True)
    dal.commit()

    async def _fetch(_tenant_id: int) -> int | None:
        return licensed_pool["pool"]  # type: ignore[no-any-return]

    quart_app = Quart(__name__)
    quart_app.config[token_pool_service.FETCHER_CONFIG_KEY] = _fetch
    QuartSchema(quart_app)
    install_community_ids(quart_app, token_billing_db.dal)
    quart_app.register_blueprint(tokens_bp)
    quart_app.register_blueprint(tokens_internal_bp)
    quart_app.config["dal"] = token_billing_db.dal
    quart_app.config["async_dal"] = token_billing_db
    quart_app.config["HUB_API_CONFIG"] = _test_config()
    quart_app.config["SERVICE_JWT_ISSUER"] = issuer
    quart_app.config["SERVICE_JWT_VERIFIER"] = issuer.as_verifier()
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


def _debit_url(db: Any, community_id: int) -> str:
    """Internal debit URL addressed by the community's public UUID (never the numeric id)."""
    return DEBIT_PATH.format(cid=public_id(db, community_id))


def _svc(issuer: ServiceJwtIssuer, community_id: int, service: str = STREAMING) -> dict[str, str]:
    tok, _ = issuer.issue_with_claims(
        service, SCOPE_TOKEN_DEBIT, ttl_seconds=300, extra_claims={"community": community_id}
    )
    return {"Authorization": f"Bearer {tok}"}


def _body(actor: int, amount: int = 3) -> dict[str, Any]:
    return {
        "product_key": "ai_call",
        "amount": amount,
        "reason": "transcode",
        "actor_user_id": actor,
    }


def _balance(db: Any, community_id: int) -> int:
    row = db.dal(db.dal.community_token_balances.community_id == community_id).select().first()
    return int(row.balance)


def _pool_granted(db: Any, community_id: int) -> int | None:
    """The community's tenant pool `granted_balance` (None = no pool row yet)."""
    tenant_id = db.dal.communities[community_id].tenant_id
    row = db.dal(db.dal.tenant_token_pools.tenant_id == tenant_id).select().first()
    db.dal.commit()
    return None if row is None else int(row.granted_balance)


def _seeded(db: Any) -> int:
    product_id = _seed_product(db)
    community_id = _seed_community(db)
    _seed_balance(db, community_id=community_id, product_id=product_id, balance=10)
    return community_id


async def test_service_debit_for_active_member_succeeds(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid), json=_body(2)
    )
    assert resp.status_code == 200
    # Community-scoped position: Free cap 100 - 3 spent -- never the tenant pool (9,997).
    assert (await resp.get_json())["balance_after"] == 97
    assert _pool_granted(token_billing_db, cid) == 10_000 - 3
    assert _balance(token_billing_db, cid) == 10  # legacy per-community balance untouched


async def test_service_debit_for_non_member_is_403_and_does_not_mutate(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    cid = _seeded(token_billing_db)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid), json=_body(99)
    )
    assert resp.status_code == 403
    assert _balance(token_billing_db, cid) == 10


async def test_service_debit_for_other_tenants_member_is_refused(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    """A member of ANOTHER tenant's community is not a member of this one."""
    cid = _seeded(token_billing_db)
    other_tenant = token_billing_db.dal.tenants.insert(slug="other-tenant", is_active=True)
    token_billing_db.dal.commit()
    foreign = _seed_community(token_billing_db, tenant_id=other_tenant)
    _seed_member(token_billing_db, community_id=foreign, user_id=5)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid), json=_body(5)
    )
    assert resp.status_code == 403
    assert _balance(token_billing_db, cid) == 10


async def test_service_debit_token_bound_to_other_community_is_403(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid + 1), json=_body(2)
    )
    assert resp.status_code == 403
    assert _balance(token_billing_db, cid) == 10


async def test_service_debit_other_allow_listed_service_is_403(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    """Holding the scope is not enough: only svc-streaming may debit on a member's behalf."""
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid, OTHER_SVC), json=_body(2)
    )
    assert resp.status_code == 403
    assert _balance(token_billing_db, cid) == 10


async def test_service_debit_unauthenticated_is_401(client: Any, token_billing_db: Any) -> None:
    cid = _seeded(token_billing_db)
    resp = await client.post(_debit_url(token_billing_db, cid), json=_body(2))
    assert resp.status_code == 401


async def test_service_debit_rejects_a_member_user_jwt(client: Any, token_billing_db: Any) -> None:
    """A user JWT (even a member's own) is not a service credential."""
    cid = _seeded(token_billing_db)
    headers = _member_headers(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(_debit_url(token_billing_db, cid), headers=headers, json=_body(2))
    assert resp.status_code == 401
    assert _balance(token_billing_db, cid) == 10


async def test_service_debit_over_community_cap_is_402_cap_reached(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    """Free community default cap 100: a 150 debit is a 402 CAP_REACHED upsell, nothing spent."""
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid), json=_body(2, amount=150)
    )
    assert resp.status_code == 402
    body = await resp.get_json()
    assert body["blocked_reason"] == "cap_reached" and body["code"] == "CAP_REACHED"
    assert body["upsell"] is True and "tokens/caps" in body["upgrade_path"]
    assert _pool_granted(token_billing_db, cid) == 10_000


async def test_service_debit_empty_tenant_pool_is_402_pool_empty(
    client: Any,
    token_billing_db: Any,
    issuer: ServiceJwtIssuer,
    licensed_pool: dict[str, Any],
) -> None:
    """Licensed tenant pool of 5: a 6-token debit is a 402 POOL_EMPTY upsell (buy tokens)."""
    licensed_pool.update(tier="professional", pool=5)
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid), json=_body(2, amount=6)
    )
    assert resp.status_code == 402
    body = await resp.get_json()
    assert body["blocked_reason"] == "pool_empty" and body["code"] == "POOL_EMPTY"
    assert body["upgrade_path"] == "/api/v1/marketplace/token-products"
    assert _pool_granted(token_billing_db, cid) == 5


async def test_service_debit_response_exposes_no_tenant_pool_numbers(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    """Regression: the community-scoped response has EXACTLY these fields, no pool numbers."""
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid), json=_body(2, amount=1)
    )
    body = await resp.get_json()
    assert set(body) == {"success", "balance_after", "transaction_id"}
    assert body["balance_after"] == 99


async def test_service_debit_kill_switch_uses_legacy_balance(
    client: Any,
    token_billing_db: Any,
    issuer: ServiceJwtIssuer,
    kill_switch: dict[str, bool],
) -> None:
    """Opt-out ON: the legacy per-community balance is debited; no tenant pool row is created."""
    kill_switch["on"] = True
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid), json=_body(2)
    )
    assert resp.status_code == 200
    assert (await resp.get_json())["balance_after"] == 7
    assert _pool_granted(token_billing_db, cid) is None


# ---- the user-facing route keeps its stricter contract -------------------------------------


async def test_member_direct_debit_is_403(client: Any, token_billing_db: Any) -> None:
    cid = _seeded(token_billing_db)
    headers = _member_headers(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        cpath(token_billing_db, "/api/v1/marketplace/communities/{community_id}/tokens/debit", cid),
        headers=headers,
        json={"product_key": "ai_call", "amount": 1, "reason": "x"},
    )
    assert resp.status_code == 403
    assert _balance(token_billing_db, cid) == 10


async def test_admin_without_token_billing_scope_cannot_debit(
    client: Any, token_billing_db: Any
) -> None:
    """A `community:manage_channels` role without `token.billing:manage` is refused."""
    cid = _seeded(token_billing_db)
    _seed_member(
        token_billing_db,
        community_id=cid,
        user_id=3,
        role="moderator",
        scopes=["community:manage_channels"],
    )
    headers = {"Authorization": f"Bearer {make_user_token(user_id=3)}"}
    resp = await client.post(
        cpath(token_billing_db, "/api/v1/marketplace/communities/{community_id}/tokens/debit", cid),
        headers=headers,
        json={"product_key": "ai_call", "amount": 1, "reason": "x"},
    )
    assert resp.status_code == 403
    assert _balance(token_billing_db, cid) == 10


async def test_admin_with_scope_can_still_debit(client: Any, token_billing_db: Any) -> None:
    cid = _seeded(token_billing_db)
    headers = _admin_headers(token_billing_db, community_id=cid)
    resp = await client.post(
        cpath(token_billing_db, "/api/v1/marketplace/communities/{community_id}/tokens/debit", cid),
        headers=headers,
        json={"product_key": "ai_call", "amount": 1, "reason": "x"},
    )
    assert resp.status_code == 200


async def test_service_debit_numeric_or_malformed_path_is_404(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    for segment in (str(cid), "not-a-uuid", f"{public_id(token_billing_db, cid)}x"):
        resp = await client.post(
            DEBIT_PATH.format(cid=segment), headers=_svc(issuer, cid), json=_body(2)
        )
        assert resp.status_code == 404, segment
    assert _balance(token_billing_db, cid) == 10


async def test_service_debit_unknown_uuid_never_debits(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    """A UUID no community owns resolves to the sentinel id: the community binding refuses it."""
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        DEBIT_PATH.format(cid=UNKNOWN_PUBLIC_ID), headers=_svc(issuer, cid), json=_body(2)
    )
    assert resp.status_code == 403
    assert _balance(token_billing_db, cid) == 10


async def test_service_debit_uuid_resolves_end_to_end(
    client: Any, token_billing_db: Any, issuer: ServiceJwtIssuer
) -> None:
    """The UUID in the path debits exactly the community whose numeric id the token is bound to."""
    cid = _seeded(token_billing_db)
    _seed_member(token_billing_db, community_id=cid, user_id=2)
    resp = await client.post(
        _debit_url(token_billing_db, cid), headers=_svc(issuer, cid), json=_body(2, amount=4)
    )
    assert resp.status_code == 200
    assert (await resp.get_json())["balance_after"] == 96
    spend = token_billing_db.dal(
        token_billing_db.dal.community_token_weekly_spend.community_id == cid
    ).select()
    assert [int(r.spent) for r in spend] == [4]
