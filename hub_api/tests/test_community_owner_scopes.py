"""Regression tests: real community owners/members pass community-scoped routes with `*:read`.

Community-role scopes live in Postgres (`community_roles`), never on a user's JWT (which carries
only `*:read` and optionally `communities:create`). Every community-scoped write/admin route used
to run flat `@require_scope(...)` ahead of (or instead of) the per-community DB guard, rejecting
every non-tenant-admin owner with 403 `Insufficient scope`.

These tests run the REAL guards (NO `bypass_route_guards`, NO patched standing) against seeded
`community_members`/`community_roles` rows and realistic user JWTs:

* `owner_a` (active `community-owner` of A, `scope="*:read communities:create"`) reaches A's
  admin routes (never 403), gets 403 on B's admin routes (same tenant), and gets 404 on
  foreign-tenant C.
* `member_a` (plain `member` of A, `scope="*:read"`) gets 403 on A's admin routes and reaches A's
  member write routes (`community_interaction`, `calls`).
* `outsider` (same tenant, no membership, `scope="*:read"`) gets 403 on both admin and member
  write routes.
* A narrow JWT without `*:read` (`scope="something:else"`) gets 403 even for `owner_a` on A.
* A read-only CAT (`wdl_c_...` with only `community.connections:read`) gets 403 on write routes.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from flask_core.tenancy import CatPrincipal
from quart import Quart
from quart_schema import QuartSchema

import blueprints.v1.calls as calls_module
import blueprints.v1.community_announcements as announcements_module
import blueprints.v1.community_connections as connections_module
import blueprints.v1.community_interaction as interaction_module
import blueprints.v1.community_inventory as inventory_module
import blueprints.v1.event_discord_sync as event_sync_module
import blueprints.v1.guild_pairing as guild_pairing_module
import blueprints.v1.overlay as overlay_module
import blueprints.v1.provider_connections as provider_connections_module
from blueprints.v1.analytics import analytics_bp
from blueprints.v1.calls import BLUEPRINTS as CALLS_BLUEPRINTS
from blueprints.v1.community_activity import activity_admin_bp
from blueprints.v1.community_announcements import announcements_bp
from blueprints.v1.community_connections import connections_bp
from blueprints.v1.community_interaction import interaction_member_bp
from blueprints.v1.community_inventory import inventory_bp
from blueprints.v1.event_discord_sync import event_discord_sync_admin_bp
from blueprints.v1.guild_pairing import guild_pairing_bp
from blueprints.v1.overlay import overlay_bp
from blueprints.v1.provider_connections import provider_connections_bp
from services.community_common import ensure_community_tables
from services.community_interaction import create_hub_channel
from services.global_identity import ensure_tables as ensure_global_tables
from tests.community_ids import cpath, install_community_ids, public_id
from tests.conftest import make_user_token, seed_membership

OWNER_A = 901
MEMBER_A = 902
OUTSIDER = 903
USER_TOKEN_SCOPE = "*:read communities:create"
MEMBER_TOKEN_SCOPE = "*:read"
UNKNOWN_UUID = "00000000-0000-4000-8000-00000000dead"

BLUEPRINTS = (
    connections_bp,
    guild_pairing_bp,
    activity_admin_bp,
    overlay_bp,
    announcements_bp,
    event_discord_sync_admin_bp,
    inventory_bp,
    analytics_bp,
    interaction_member_bp,
    provider_connections_bp,
    *CALLS_BLUEPRINTS,
)

ADMIN_CASES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("POST", "/api/v1/communities/{community_id}/connections/twitch/authorize", {}),
    ("POST", "/api/v1/communities/{community_id}/connections/kick/authorize", {}),
    (
        "POST",
        "/api/v1/communities/{community_id}/discord/server-install/authorize",
        {"sync_enabled": False},
    ),
    ("GET", "/api/v1/admin/{community_id}/leaderboard-config", None),
    ("PUT", "/api/v1/admin/{community_id}/leaderboard-config", {"display_limit": 10}),
    ("GET", "/api/v1/admin/{community_id}/overlay", None),
    (
        "POST",
        "/api/v1/admin/{community_id}/announcements",
        {"title": "hi", "content": "world"},
    ),
    ("PUT", "/api/v1/communities/{community_id}/calendar/event-sync", {"enabled": True}),
    ("POST", "/api/v1/admin/{community_id}/inventory/items", {"name": "widget"}),
    ("GET", "/api/v1/analytics/community/{community_id}/members/" + UNKNOWN_UUID + "/stats", None),
    ("GET", "/api/v1/communities/{community_id}/provider-connections", None),
]

MEMBER_WRITE_CASES: list[tuple[str, str, dict[str, Any] | None]] = [
    (
        "POST",
        "/api/v1/community/{community_id}/interact/forum/{forum_channel_id}/posts",
        {"title": "hello", "body": "world"},
    ),
    ("POST", "/api/v1/community/{community_id}/interact/voice/rooms", {"room_name": "hangout"}),
]


def _hdr(uid: int, scope: str) -> dict[str, str]:
    token = make_user_token(user_id=uid, scope=scope)
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


async def _req(
    client: Any,
    dal: Any,
    method: str,
    path_tpl: str,
    cid: int,
    headers: dict[str, str],
    body: dict[str, Any] | None,
    *,
    forum_channel_id: str = UNKNOWN_UUID,
) -> Any:
    if "{community_id}" in path_tpl:
        url = cpath(dal, path_tpl, cid, forum_channel_id=forum_channel_id)
    else:
        url = path_tpl
    kwargs: dict[str, Any] = {}
    if body is not None:
        kwargs["data"] = json.dumps(body)
    return await client.open(url, method=method, headers=headers, **kwargs)


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable feature flags so authorized callers pass straight past the guard."""
    for mod in (
        connections_module,
        guild_pairing_module,
        announcements_module,
        event_sync_module,
        inventory_module,
        interaction_module,
        calls_module,
        overlay_module,
        provider_connections_module,
    ):
        if hasattr(mod, "feature_enabled"):
            monkeypatch.setattr(mod, "feature_enabled", AsyncMock(return_value=True))


@pytest.fixture
def world(community_db: Any) -> SimpleNamespace:
    dal, a = community_db
    ensure_global_tables(dal, migrate=True)
    ensure_community_tables(dal, migrate=True)
    tenant = dal(dal.tenants.slug == "acme-corp").select().first()
    b = int(dal.communities.insert(tenant_id=tenant.id))
    other_tenant = dal.tenants.insert(slug="other-corp-owners", is_active=True)
    foreign = int(dal.communities.insert(tenant_id=other_tenant))
    dal.commit()

    db = SimpleNamespace(dal=dal)
    seed_membership(db, community_id=a, user_id=OWNER_A, role="community-owner")
    seed_membership(db, community_id=a, user_id=MEMBER_A, role="member")

    app = Quart(__name__)
    QuartSchema(app)
    app.config["dal"] = dal
    install_community_ids(app, dal)
    for bp in BLUEPRINTS:
        app.register_blueprint(bp)
    for cid in (a, b, foreign):
        public_id(dal, cid)
    forum_dto, forum_err = create_hub_channel(
        dal, a, {"name": "general", "channel_type": "forum"}, OWNER_A
    )
    assert forum_err is None and forum_dto is not None

    return SimpleNamespace(
        app=app,
        client=app.test_client(),
        dal=dal,
        a=a,
        b=b,
        foreign=foreign,
        forum_channel_id=str(forum_dto["id"]),
    )


@pytest.mark.parametrize(("method", "path_tpl", "body"), ADMIN_CASES)
async def test_owner_a_reaches_own_admin_routes_with_viewer_jwt(
    world: SimpleNamespace, method: str, path_tpl: str, body: dict[str, Any] | None
) -> None:
    resp = await _req(
        world.client, world.dal, method, path_tpl, world.a, _hdr(OWNER_A, USER_TOKEN_SCOPE), body
    )
    # Reaches handler past authz (may return 200/201/400/404-child/500-unconfigured-provider,
    # never 403).
    assert resp.status_code != 403, f"{method} {path_tpl} returned 403 for owner_a"


@pytest.mark.parametrize(("method", "path_tpl", "body"), ADMIN_CASES)
async def test_owner_a_denied_on_community_b_same_tenant(
    world: SimpleNamespace, method: str, path_tpl: str, body: dict[str, Any] | None
) -> None:
    resp = await _req(
        world.client, world.dal, method, path_tpl, world.b, _hdr(OWNER_A, USER_TOKEN_SCOPE), body
    )
    assert resp.status_code == 403, f"{method} {path_tpl} -> {resp.status_code} (expected 403)"


@pytest.mark.parametrize(("method", "path_tpl", "body"), ADMIN_CASES)
async def test_owner_a_gets_404_on_foreign_tenant_community_c(
    world: SimpleNamespace, method: str, path_tpl: str, body: dict[str, Any] | None
) -> None:
    resp = await _req(
        world.client,
        world.dal,
        method,
        path_tpl,
        world.foreign,
        _hdr(OWNER_A, USER_TOKEN_SCOPE),
        body,
    )
    assert resp.status_code == 404, f"{method} {path_tpl} -> {resp.status_code} (expected 404)"


@pytest.mark.parametrize(("method", "path_tpl", "body"), ADMIN_CASES)
async def test_member_a_denied_on_admin_routes(
    world: SimpleNamespace, method: str, path_tpl: str, body: dict[str, Any] | None
) -> None:
    resp = await _req(
        world.client,
        world.dal,
        method,
        path_tpl,
        world.a,
        _hdr(MEMBER_A, MEMBER_TOKEN_SCOPE),
        body,
    )
    assert resp.status_code == 403, f"{method} {path_tpl} -> {resp.status_code} (expected 403)"


@pytest.mark.parametrize(("method", "path_tpl", "body"), MEMBER_WRITE_CASES)
async def test_member_a_reaches_member_write_routes(
    world: SimpleNamespace, method: str, path_tpl: str, body: dict[str, Any] | None
) -> None:
    resp = await _req(
        world.client,
        world.dal,
        method,
        path_tpl,
        world.a,
        _hdr(MEMBER_A, MEMBER_TOKEN_SCOPE),
        body,
        forum_channel_id=world.forum_channel_id,
    )
    assert resp.status_code != 403, f"{method} {path_tpl} returned 403 for member_a"


@pytest.mark.parametrize(("method", "path_tpl", "body"), [*ADMIN_CASES, *MEMBER_WRITE_CASES])
async def test_outsider_denied_on_admin_and_member_routes(
    world: SimpleNamespace, method: str, path_tpl: str, body: dict[str, Any] | None
) -> None:
    resp = await _req(
        world.client,
        world.dal,
        method,
        path_tpl,
        world.a,
        _hdr(OUTSIDER, USER_TOKEN_SCOPE),
        body,
        forum_channel_id=world.forum_channel_id,
    )
    assert resp.status_code == 403, f"{method} {path_tpl} -> {resp.status_code} (expected 403)"


@pytest.mark.parametrize(("method", "path_tpl", "body"), ADMIN_CASES)
async def test_narrow_jwt_without_viewer_read_denied_even_for_owner_a(
    world: SimpleNamespace, method: str, path_tpl: str, body: dict[str, Any] | None
) -> None:
    resp = await _req(
        world.client,
        world.dal,
        method,
        path_tpl,
        world.a,
        _hdr(OWNER_A, "something:else"),
        body,
    )
    assert resp.status_code == 403, f"{method} {path_tpl} -> {resp.status_code} (expected 403)"


async def test_connection_providers_allows_owner_a_denies_member_and_outsider(
    world: SimpleNamespace,
) -> None:
    owner_resp = await world.client.get(
        "/api/v1/connection-providers", headers=_hdr(OWNER_A, USER_TOKEN_SCOPE)
    )
    assert owner_resp.status_code != 403

    member_resp = await world.client.get(
        "/api/v1/connection-providers", headers=_hdr(MEMBER_A, MEMBER_TOKEN_SCOPE)
    )
    assert member_resp.status_code == 403

    outsider_resp = await world.client.get(
        "/api/v1/connection-providers", headers=_hdr(OUTSIDER, USER_TOKEN_SCOPE)
    )
    assert outsider_resp.status_code == 403


async def test_readonly_cat_denied_on_write_route(world: SimpleNamespace) -> None:
    from services.route_guards import community_admin_scope

    # Simulate tenant_middleware having validated a read-only CAT bound to community A.
    @world.app.before_request  # type: ignore[untyped-decorator]
    async def _attach_cat() -> None:
        from quart import request as req

        if req.headers.get("Authorization") == "Bearer wdl_c_readonly_test":
            req.cat_principal = CatPrincipal(  # type: ignore[attr-defined]
                token_id=1,
                community_id=world.a,
                scopes=frozenset({"community.connections:read"}),
                tenant_id=1,
                tenant_slug="acme-corp",
                is_default=False,
            )

    @world.app.route("/_test_cat_guard/<int:community_id>", methods=["POST"])  # type: ignore[untyped-decorator]
    @community_admin_scope("community.connections:write")
    async def _cat_probe(community_id: int) -> tuple[dict[str, bool], int]:
        return {"ok": True}, 200

    # Non-opted-in real route fails closed at tenant_middleware with 401 (route_not_opted_in).
    url = cpath(
        world.dal, "/api/v1/communities/{community_id}/connections/twitch/authorize", world.a
    )
    resp = await world.client.post(
        url, headers={"Authorization": "Bearer wdl_c_readonly_test"}, data=json.dumps({})
    )
    assert resp.status_code == 401

    # Even when tenant_middleware passes a read-only CAT through, community_admin_scope returns 403.
    guard_resp = await world.client.post(
        f"/_test_cat_guard/{world.a}",
        headers={"Authorization": "Bearer wdl_c_readonly_test"},
        data=json.dumps({}),
    )
    assert guard_resp.status_code == 403
