"""penguind CAT opt-ins: the `/admin/{community}/...` routes a Community Access Token may call.

#1546 made CATs (`wdl_c_`) fail closed. This suite pins the penguind (`waddlebot-client`) surface
that is opted back in, one per-action scope per route, and the surface that stays user-only:

* every opted-in route works with a CAT holding exactly its scope, and is 403 without that scope
  or for another community;
* every excluded route (token admin, per-user balance) is 401 for a CAT, even one holding every
  grantable scope;
* handlers never need a user id -- "created_by"-style fields are NULL for a CAT actor and the
  audit event is attributed to the CAT (`actor_type=cat`, `cat_id`), never its creator;
* CAT minting is capped at the creator's own scopes in that community, and to grantable scopes.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from flask_core.database import AsyncDAL
from pydal import Field
from quart import Quart
from quart_schema import QuartSchema

import blueprints.v1.community_announcements as announcements_module
import blueprints.v1.community_loyalty as loyalty_module
import blueprints.v1.music as music_module
import blueprints.v1.overlay as overlay_module
import blueprints.v1.workflow as workflow_module
from blueprints.v1.access_token import community_tokens_bp
from blueprints.v1.community_announcements import announcements_bp
from blueprints.v1.community_loyalty import loyalty_bp
from blueprints.v1.music import music_bp
from blueprints.v1.overlay import overlay_bp
from blueprints.v1.workflow import workflow_bp
from services import access_token_service, music_service, overlay_service
from services import community_tier_service as tier_svc
from services.audit_events import ActorKind
from services.audit_http import AUDIT_SERVICE_CONFIG_KEY, install_audit_hooks
from services.audit_service import AuditService
from services.cat_scopes import (
    CAT_GRANTABLE_SCOPES,
    CAT_SCOPE_DESCRIPTIONS,
    check_cat_grant,
)
from services.community_common import ensure_community_tables
from services.community_public_id import install_community_public_ids, lookup_public_id
from services.errors import ApiError
from services.schema import (
    bind_auth_tables,
    bind_community_authz_tables,
    bind_loyalty_tables,
    bind_overlay_tables,
    bind_streaming_tables,
    bind_support_token_tables,
)
from services.scope_registry import all_scopes
from services.workflow_service import ProxyResult
from tests.ai_routing_helpers import grant_tier, patch_tenant_tier
from tests.conftest import TENANT_SLUG, make_user_token
from tests.test_v1_overlay_blueprint import _test_config

OTHER_TENANT = "other-corp"
CREATOR_ID = 7001


@pytest.fixture
def cat_db(tmp_path: Any) -> Any:
    """One file-backed DAL with every table the opted-in penguind routes touch."""
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'cat_optins.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("public_id", "string", length=36, default=lambda: str(uuid.uuid4())),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_support_token_tables(dal, migrate=True)
    bind_overlay_tables(dal, migrate=True)
    bind_streaming_tables(dal, migrate=True)
    bind_community_authz_tables(dal, migrate=True)
    bind_loyalty_tables(dal, migrate=True)
    ensure_community_tables(dal, migrate=True)
    access_token_service._bind(dal)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.tenants.insert(slug=OTHER_TENANT, display_name="Other Corp", is_active=True)
    for key, desc in CAT_SCOPE_DESCRIPTIONS.items():
        dal.permission_scopes.insert(scope_key=key, display_name=desc, category="cat")
    dal.permission_scopes.insert(
        scope_key="community.tokens:admin", display_name="tokens", category="admin"
    )
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@dataclass
class FakeWorkflowCore:
    """Records every proxied call; answers like `workflow-core` for one community's workflows."""

    community_id: int = 0
    calls: list[tuple[str, str, dict[str, Any] | None]] = field(default_factory=list)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> ProxyResult:
        self.calls.append((method, path, json_body))
        if method == "GET" and path == "/workflows":
            return ProxyResult(True, 200, {"workflows": []})
        if path.startswith("/workflows/") and method == "GET":
            return ProxyResult(True, 200, {"id": "wf-1", "communityId": self.community_id})
        if method == "POST":
            return ProxyResult(True, 201, {"id": "wf-1", "communityId": self.community_id})
        return ProxyResult(True, 200, {"id": "wf-1", "communityId": self.community_id})


@pytest.fixture
def fake_core(monkeypatch: pytest.MonkeyPatch) -> FakeWorkflowCore:
    fake = FakeWorkflowCore()
    monkeypatch.setattr(workflow_module, "_client", fake)
    return fake


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan flags are not under test here: on for every opted-in module."""
    for module in (overlay_module, music_module, announcements_module, loyalty_module):
        monkeypatch.setattr(module, "feature_enabled", AsyncMock(return_value=True))
    patch_tenant_tier(monkeypatch, "free")
    monkeypatch.setattr(overlay_service, "get_browser_sources", AsyncMock(return_value=[]))
    monkeypatch.setattr(overlay_service, "get_or_create_overlay", AsyncMock(return_value=None))
    monkeypatch.setattr(overlay_service, "rotate_overlay_key", AsyncMock(return_value=None))
    monkeypatch.setattr(music_service, "validate_outbound_url", AsyncMock(return_value=None))


@pytest.fixture
def app(cat_db: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.config["dal"] = cat_db.dal
    quart_app.config["async_dal"] = cat_db
    quart_app.config["HUB_API_CONFIG"] = _test_config()
    install_community_public_ids(quart_app)
    for bp in (
        overlay_bp,
        music_bp,
        announcements_bp,
        workflow_bp,
        loyalty_bp,
        community_tokens_bp,
    ):
        quart_app.register_blueprint(bp)
    return quart_app


def _community(db: Any, *, tenant: str = TENANT_SLUG, name: str = "streamers") -> int:
    dal = db.dal
    tenant_id = dal(dal.tenants.slug == tenant).select().first().id
    cid = int(dal.communities.insert(name=name, display_name=name, tenant_id=tenant_id))
    dal.commit()
    grant_tier(dal, cid, tier_svc.TIER_CODE_PREMIUM)  # workflows need Premium
    dal.community_music_settings.insert(
        community_id=cid,
        default_provider="spotify",
        autoplay_enabled=True,
        volume_limit=80,
        allowed_genres=["pop"],
        blocked_artists=[],
        require_dj_approval=False,
        is_active=True,
    )
    dal.community_music_providers.insert(
        community_id=cid,
        provider_name="spotify",
        is_connected=True,
        is_active=True,
        config='{"playlistId": "abc"}',
    )
    dal.commit()
    return cid


def _mint(db: Any, community_id: int, scopes: list[str]) -> str:
    """Mint a CAT directly (the mint endpoint itself is covered by `TestCatMintCeiling`)."""
    return access_token_service.create_cat(
        db.dal,
        community_id,
        created_by_user_id=CREATOR_ID,
        name="penguind",
        scopes=scopes,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )


def _cat_id(db: Any, token_name: str = "penguind") -> int:
    dal = db.dal
    row = (
        dal(dal.community_access_tokens.name == token_name)
        .select(orderby=~dal.community_access_tokens.id)
        .first()
    )
    return int(row.id)


def _announcement(db: Any, community_id: int) -> str:
    dal = db.dal
    aid = dal.announcements.insert(
        community_id=community_id,
        title="t",
        content="c",
        announcement_type="general",
        status="draft",
        is_pinned=False,
        created_at=datetime.now(UTC),
    )
    dal.commit()
    return str(dal.announcements[aid].public_id)


def _station(db: Any, community_id: int) -> str:
    dal = db.dal
    sid = dal.community_radio_stations.insert(
        community_id=community_id, name="r", url="https://radio.example.com/s", is_active=True
    )
    dal.commit()
    return str(dal.community_radio_stations[sid].public_id)


@dataclass(frozen=True)
class Route:
    """One opted-in route: method, path template, its CAT scope, body, and extra path args."""

    method: str
    template: str
    scope: str
    body: dict[str, Any] | None = None
    extra: Callable[[Any, int], dict[str, str]] = lambda db, cid: {}
    ok: tuple[int, ...] = (200,)


OPTED_IN: dict[str, Route] = {
    "browser_sources.list": Route(
        "GET", "/api/v1/admin/{c}/browser-sources", "overlay:browser_sources.read"
    ),
    "browser_sources.regenerate": Route(
        "POST",
        "/api/v1/admin/{c}/browser-sources/regenerate",
        "overlay:browser_sources.rotate",
        body={},
    ),
    "music.settings.get": Route("GET", "/api/v1/admin/{c}/music/settings", "music:settings.read"),
    "music.settings.put": Route(
        "PUT", "/api/v1/admin/{c}/music/settings", "music:station.manage", body={"volumeLimit": 40}
    ),
    "music.providers.list": Route(
        "GET", "/api/v1/admin/{c}/music/providers", "music:providers.read"
    ),
    "music.providers.disconnect": Route(
        "DELETE", "/api/v1/admin/{c}/music/providers/spotify", "music:providers.disconnect"
    ),
    "music.radio.list": Route("GET", "/api/v1/admin/{c}/music/radio-stations", "music:radio.read"),
    "music.radio.add": Route(
        "POST",
        "/api/v1/admin/{c}/music/radio-stations",
        "music:radio.add",
        body={"name": "Lofi", "url": "https://radio.example.com/lofi"},
        ok=(201,),
    ),
    "music.radio.remove": Route(
        "DELETE",
        "/api/v1/admin/{c}/music/radio-stations/{station}",
        "music:radio.remove",
        extra=lambda db, cid: {"station": _station(db, cid)},
    ),
    "announcements.list": Route(
        "GET", "/api/v1/admin/{c}/announcements", "community.announcements:read"
    ),
    "announcements.get": Route(
        "GET",
        "/api/v1/admin/{c}/announcements/{ann}",
        "community.announcements:read",
        extra=lambda db, cid: {"ann": _announcement(db, cid)},
    ),
    "announcements.create": Route(
        "POST",
        "/api/v1/admin/{c}/announcements",
        "community.announcements:create",
        body={"title": "Live", "content": "We are live"},
        ok=(201,),
    ),
    "announcements.publish": Route(
        "POST",
        "/api/v1/admin/{c}/announcements/{ann}/publish",
        "community.announcements:publish",
        extra=lambda db, cid: {"ann": _announcement(db, cid)},
    ),
    "workflows.list": Route("GET", "/api/v1/admin/{c}/workflows", "workflow:read"),
    "workflows.get": Route("GET", "/api/v1/admin/{c}/workflows/wf-1", "workflow:read"),
    "workflows.create": Route(
        "POST",
        "/api/v1/admin/{c}/workflows",
        "workflow:create",
        body={"name": "W", "definition": {"steps": []}},
        ok=(201,),
    ),
    "workflows.update": Route(
        "PUT", "/api/v1/admin/{c}/workflows/wf-1", "workflow:update", body={"name": "W2"}
    ),
    "workflows.delete": Route("DELETE", "/api/v1/admin/{c}/workflows/wf-1", "workflow:delete"),
    "loyalty.config.get": Route(
        "GET", "/api/v1/admin/{c}/loyalty/config", "community.loyalty:read"
    ),
    "loyalty.config.put": Route(
        "PUT",
        "/api/v1/admin/{c}/loyalty/config",
        "community.loyalty:write",
        body={"currency_name": "Fish"},
    ),
}

#: (method, path template, reason) -- penguind calls these, but a machine credential must not.
EXCLUDED: dict[str, tuple[str, str]] = {
    "tokens.scopes": ("GET", "/api/v1/admin/{c}/tokens/scopes"),
    "tokens.cats.list": ("GET", "/api/v1/admin/{c}/tokens/cats"),
    "tokens.cats.create": ("POST", "/api/v1/admin/{c}/tokens/cats"),
    "tokens.cats.revoke": ("DELETE", "/api/v1/admin/{c}/tokens/cats/" + str(uuid.uuid4())),
    "loyalty.balance.adjust": (
        "PUT",
        "/api/v1/admin/{c}/loyalty/user/" + str(uuid.uuid4()) + "/balance",
    ),
}


async def _call(
    app: Quart, route: Route, db: Any, community_id: int, token: str, *, path_cid: int | None = None
) -> Any:
    target = community_id if path_cid is None else path_cid
    async with app.app_context():
        cuuid = await lookup_public_id(target)
    path = route.template.format(c=cuuid, **route.extra(db, target))  # noqa: S610
    client = app.test_client()
    return await client.open(
        path,
        method=route.method,
        json=route.body,
        headers={"Authorization": f"Bearer {token}"},
    )


class TestOptedInRoutes:
    @pytest.mark.parametrize("name", sorted(OPTED_IN))
    async def test_scoped_cat_succeeds(
        self, name: str, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        route = OPTED_IN[name]
        cid = _community(cat_db)
        fake_core.community_id = cid
        token = _mint(cat_db, cid, [route.scope])
        resp = await _call(app, route, cat_db, cid, token)
        assert resp.status_code in route.ok, (name, resp.status_code, await resp.get_data())

    @pytest.mark.parametrize("name", sorted(OPTED_IN))
    async def test_cat_without_route_scope_is_403(
        self, name: str, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        route = OPTED_IN[name]
        cid = _community(cat_db)
        fake_core.community_id = cid
        others = sorted(CAT_GRANTABLE_SCOPES - {route.scope})
        token = _mint(cat_db, cid, others)
        resp = await _call(app, route, cat_db, cid, token)
        assert resp.status_code == 403, (name, resp.status_code)

    @pytest.mark.parametrize("name", sorted(OPTED_IN))
    async def test_cat_for_another_community_is_403(
        self, name: str, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        route = OPTED_IN[name]
        bound = _community(cat_db, name="bound")
        target = _community(cat_db, name="target")
        fake_core.community_id = target
        token = _mint(cat_db, bound, sorted(CAT_GRANTABLE_SCOPES))
        resp = await _call(app, route, cat_db, bound, token, path_cid=target)
        assert resp.status_code == 403, (name, resp.status_code)

    async def test_cat_for_foreign_tenant_community_is_403(
        self, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        route = OPTED_IN["music.settings.get"]
        bound = _community(cat_db, name="bound")
        foreign = _community(cat_db, tenant=OTHER_TENANT, name="foreign")
        token = _mint(cat_db, bound, sorted(CAT_GRANTABLE_SCOPES))
        resp = await _call(app, route, cat_db, bound, token, path_cid=foreign)
        assert resp.status_code == 403


class TestExcludedRoutes:
    @pytest.mark.parametrize("name", sorted(EXCLUDED))
    async def test_cat_is_401(self, name: str, app: Quart, cat_db: Any) -> None:
        method, template = EXCLUDED[name]
        cid = _community(cat_db)
        token = _mint(cat_db, cid, sorted(CAT_GRANTABLE_SCOPES))
        async with app.app_context():
            cuuid = await lookup_public_id(cid)
        resp = await app.test_client().open(
            template.format(c=cuuid),
            method=method,
            json={"name": "x", "scopes": ["workflow:read"], "amount": 5},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 401, (name, resp.status_code)


class TestCatActorNeverTheCreator:
    async def test_announcement_created_by_is_null(
        self, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        cid = _community(cat_db)
        token = _mint(cat_db, cid, ["community.announcements:create"])
        resp = await _call(app, OPTED_IN["announcements.create"], cat_db, cid, token)
        assert resp.status_code == 201
        dal = cat_db.dal
        row = dal(dal.announcements.community_id == cid).select().first()
        assert row.created_by is None
        assert row.created_by != CREATOR_ID

    async def test_announcement_publish_updated_by_is_null(
        self, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        cid = _community(cat_db)
        token = _mint(cat_db, cid, ["community.announcements:publish"])
        resp = await _call(app, OPTED_IN["announcements.publish"], cat_db, cid, token)
        assert resp.status_code == 200
        dal = cat_db.dal
        row = dal(dal.announcements.community_id == cid).select().first()
        assert row.status == "published"
        assert row.updated_by is None

    async def test_radio_station_created_by_is_null(
        self, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        cid = _community(cat_db)
        token = _mint(cat_db, cid, ["music:radio.add"])
        resp = await _call(app, OPTED_IN["music.radio.add"], cat_db, cid, token)
        assert resp.status_code == 201
        dal = cat_db.dal
        row = dal(dal.community_radio_stations.community_id == cid).select().first()
        assert row.created_by is None

    @pytest.mark.parametrize(
        ("name", "field_name"),
        [
            ("workflows.create", "createdBy"),
            ("workflows.update", "updatedBy"),
            ("workflows.delete", "deletedBy"),
        ],
    )
    async def test_workflow_actor_fields_are_null(
        self, name: str, field_name: str, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        cid = _community(cat_db)
        fake_core.community_id = cid
        token = _mint(cat_db, cid, [OPTED_IN[name].scope])
        resp = await _call(app, OPTED_IN[name], cat_db, cid, token)
        assert resp.status_code in OPTED_IN[name].ok
        bodies = [b for _m, _p, b in fake_core.calls if b and field_name in b]
        assert bodies and all(b[field_name] is None for b in bodies)

    async def test_audit_event_is_attributed_to_the_cat(
        self, app: Quart, cat_db: Any, fake_core: FakeWorkflowCore
    ) -> None:
        recorded: list[Any] = []
        service = MagicMock(spec=AuditService)
        service.record = AsyncMock(side_effect=lambda event: recorded.append(event))
        service.find_tenant = AsyncMock(return_value=None)
        app.config[AUDIT_SERVICE_CONFIG_KEY] = service
        install_audit_hooks(app)
        cid = _community(cat_db)
        token = _mint(cat_db, cid, ["community.loyalty:write"])
        cat_id = _cat_id(cat_db)
        resp = await _call(app, OPTED_IN["loyalty.config.put"], cat_db, cid, token)
        assert resp.status_code == 200
        assert len(recorded) == 1
        event = recorded[0]
        assert event.actor_kind is ActorKind.SERVICE
        assert event.actor_user_id is None and event.actor_uuid is None
        assert event.details["actor_type"] == "cat"
        assert event.details["cat_id"] == cat_id
        assert event.details["cat_community_id"] == cid


def _seed_admin(db: Any, community_id: int, *, user_id: int, scopes: list[str] | None) -> None:
    """Admin-kind member (`scopes=None`) or a custom admin-capable role holding only `scopes`."""
    dal = db.dal
    role_id = dal.community_roles.insert(
        community_id=community_id,
        name="admin" if scopes is None else "custom-admin",
        is_system=scopes is None,
        role_kind=1 if scopes is None else 0,
        base_claims={"scopes": ["community:manage_members", *(scopes or [])]},
    )
    dal.community_members.insert(
        community_id=community_id,
        user_id=str(user_id),
        role="admin" if scopes is None else "custom-admin",
        is_active=True,
        community_role_id=role_id,
    )
    dal.commit()


class TestCatMintCeiling:
    async def _mint_via_api(self, app: Quart, cid: int, user_id: int, scopes: list[str]) -> Any:
        async with app.app_context():
            cuuid = await lookup_public_id(cid)
        token = make_user_token(user_id=user_id, scope="community.tokens:admin")
        return await app.test_client().post(
            f"/api/v1/admin/{cuuid}/tokens/cats",
            json={"name": "penguind", "scopes": scopes},
            headers={"Authorization": f"Bearer {token}"},
        )

    async def test_admin_kind_creator_can_mint_every_cat_scope(
        self, app: Quart, cat_db: Any
    ) -> None:
        cid = _community(cat_db)
        _seed_admin(cat_db, cid, user_id=CREATOR_ID, scopes=None)
        resp = await self._mint_via_api(app, cid, CREATOR_ID, sorted(CAT_GRANTABLE_SCOPES))
        assert resp.status_code == 201
        body = await resp.get_json()
        assert body["token"].startswith("wdl_c_")

    async def test_creator_cannot_exceed_own_scopes(self, app: Quart, cat_db: Any) -> None:
        cid = _community(cat_db)
        _seed_admin(cat_db, cid, user_id=CREATOR_ID, scopes=["music:radio.read"])
        ok = await self._mint_via_api(app, cid, CREATOR_ID, ["music:radio.read"])
        assert ok.status_code == 201
        over = await self._mint_via_api(
            app, cid, CREATOR_ID, ["music:radio.read", "music:radio.add"]
        )
        assert over.status_code == 403
        dal = cat_db.dal
        assert dal(dal.community_access_tokens.community_id == cid).count() == 1

    async def test_creator_scopes_in_another_community_do_not_count(
        self, app: Quart, cat_db: Any
    ) -> None:
        cid = _community(cat_db, name="mine")
        other = _community(cat_db, name="elsewhere")
        _seed_admin(cat_db, cid, user_id=CREATOR_ID, scopes=[])
        _seed_admin(cat_db, other, user_id=CREATOR_ID, scopes=None)
        resp = await self._mint_via_api(app, cid, CREATOR_ID, ["workflow:read"])
        assert resp.status_code == 403

    async def test_non_grantable_scope_is_400(self, app: Quart, cat_db: Any) -> None:
        cid = _community(cat_db)
        _seed_admin(cat_db, cid, user_id=CREATOR_ID, scopes=None)
        resp = await self._mint_via_api(app, cid, CREATOR_ID, ["community.tokens:admin"])
        assert resp.status_code == 400

    def test_check_cat_grant_unit(self) -> None:
        check_cat_grant(["workflow:read"], frozenset({"workflow:read"}))
        with pytest.raises(ApiError) as exc:
            check_cat_grant(["workflow:create"], frozenset({"workflow:read"}))
        assert exc.value.status_code == 403
        with pytest.raises(ApiError) as exc:
            check_cat_grant(["members:remove"], all_scopes())
        assert exc.value.status_code == 400


class TestScopeCatalogParity:
    def test_every_cat_scope_is_registered_for_admin_kind(self) -> None:
        assert CAT_GRANTABLE_SCOPES <= all_scopes()

    def test_migration_seeds_exactly_the_grantable_scopes(self) -> None:
        import importlib.util
        from pathlib import Path

        path = Path(__file__).resolve().parents[2] / "alembic/versions/0149_cat_admin_scopes.py"
        spec = importlib.util.spec_from_file_location("m0147", path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert {k for k, *_ in mod.CAT_SCOPES} == set(CAT_GRANTABLE_SCOPES)

    def test_every_opted_in_route_is_exercised(self) -> None:
        from tests.test_cat_fail_closed import CAT_ROUTE_ALLOWLIST

        declared = {(m, p): s for (m, p), s in CAT_ROUTE_ALLOWLIST.items() if isinstance(s, tuple)}
        assert len(declared) == len(OPTED_IN)
        assert {r.scope for r in OPTED_IN.values()} == {s[0] for s in declared.values()}
