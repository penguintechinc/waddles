"""Tests for member module gateway, admin schemas, core manifests, and loyalty gear shop CRUD."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from flask_core.database import AsyncDAL
from pydal import Field
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.bundle_admin_gateway import BLUEPRINTS as GATEWAY_BPS
from blueprints.v1.community_loyalty import loyalty_bp
from services import bundle_tool_transport as tt
from services.bundle_approval_service import _reparse_trusted
from services.bundle_install_dal import raw_sql_write
from services.bundle_manifest_v2 import (
    ManifestV2Error,
    parse_bundle_manifest_v2,
    parse_config_schema,
)
from services.schema import bind_auth_tables, bind_loyalty_tables
from tests.community_ids import install_community_ids, public_id
from tests.conftest import TENANT_SLUG, make_user_token, make_user_token_with_roles

REPO = Path(__file__).resolve().parents[2]
SVC_APP = "penguintechinc.waddles.demo-svc"
CORE_BUNDLE_DIRS = [
    "bundles/python/giveaway",
    "bundles/python/keywordgiveaway",
    "bundles/python/raffle",
    "bundles/python/slots",
    "bundles/python/coinflip",
    "bundles/python/roulette",
    "bundles/python/gamble",
    "bundles/python/blackjack",
    "bundles/python/dice",
    "bundles/python/duel",
    "bundles/python/heist",
    "bundles/python/jackpot",
    "bundles/python/lottery",
    "bundles/python/wheel",
    "bundles/python/loyalty",
    "bundles/python/music",
    "bundles/python/chatguard",
    "bundles/rust/economy",
    "bundles/rust/music-requests",
]

_MEMBER_MANIFEST: dict[str, Any] = {
    "schema_version": 2,
    "app_id": SVC_APP,
    "author": "github:penguintechinc",
    "name": "Demo Member Service",
    "version": "1.0.0",
    "feature": "demo",
    "module": "core",
    "provider": "builtin",
    "language": "rust",
    "artifact": "prebuilt",
    "kind": "service",
    "stages": {"action": {"entry": "waddle:bundle/tool-provider#call"}},
    "exported_tools": [
        {
            "name": "items.list",
            "access": "read",
            "risk": "normal",
            "required_scope": "community:member",
            "input_schema": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}},
                "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"entries": {"type": "array"}},
                "required": ["entries"],
            },
        },
        {
            "name": "items.add",
            "access": "write",
            "risk": "normal",
            "required_scope": "community:member",
            "input_schema": {
                "type": "object",
                "properties": {"title": {"type": "string", "minLength": 1}},
                "required": ["title"],
                "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
            },
        },
        {
            "name": "items.purge",
            "access": "write",
            "risk": "dangerous",
            "required_scope": "community:admin",
            "input_schema": {"type": "object", "properties": {}},
            "output_schema": {"type": "object"},
        },
    ],
    "community_config_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "public_label": {"type": "string", "default": "Community", "x-public": True},
            "secret_mode": {"type": "boolean", "default": True},
        },
    },
    "admin_tools": [
        {"name": "list", "tool": "items.list", "kind": "read", "scope": "community:moderate"},
        {"name": "purge", "tool": "items.purge", "kind": "action", "scope": "community:admin"},
    ],
    "user_tools": [
        {"name": "list", "tool": "items.list", "kind": "read", "description": "Browse items."},
        {"name": "add", "tool": "items.add", "kind": "action", "description": "Submit an item."},
    ],
    "user_page": {
        "title": "Demo Module",
        "description": "Member-facing demo page.",
        "icon": "trophy",
        "category": "community",
    },
}


def _parse(raw: dict[str, Any]) -> Any:
    return parse_bundle_manifest_v2(
        raw,
        known_custom_platforms=frozenset(),
        allow_wildcard_consumes=False,
        allow_prebuilt=True,
        trusted_source=True,
    )


class TestUserToolsManifest:
    def test_parses_and_reparse_roundtrips(self) -> None:
        m = _parse(_MEMBER_MANIFEST)
        assert len(m.user_tools) == 2
        assert m.user_page is not None and m.user_page.title == "Demo Module"
        reparsed = _reparse_trusted(_MEMBER_MANIFEST)
        assert reparsed.user_tools == m.user_tools
        assert reparsed.user_page == m.user_page

    @pytest.mark.parametrize(
        ("overrides", "expected_reason"),
        [
            (
                {"user_tools": [{"name": "purge", "tool": "items.purge", "kind": "action"}]},
                "user_tool_not_member_safe",
            ),
            (
                {"user_tools": [{"name": "ghost", "tool": "missing.tool", "kind": "read"}]},
                "user_tool_undeclared",
            ),
            (
                {"user_tools": [{"name": "bad", "tool": "items.add", "kind": "read"}]},
                "user_tool_not_read",
            ),
            (
                {"user_page": {"title": "OK", "extra": "nope"}},
                "invalid_user_page",
            ),
            (
                {"user_page": {"title": "OK", "icon": "INVALID ICON!"}},
                "invalid_user_page",
            ),
        ],
    )
    def test_rejects_invalid_user_tools_and_page(
        self, overrides: dict[str, Any], expected_reason: str
    ) -> None:
        with pytest.raises(ManifestV2Error) as exc:
            _parse({**_MEMBER_MANIFEST, **overrides})
        assert exc.value.reason == expected_reason


@pytest.mark.parametrize("bundle_dir", CORE_BUNDLE_DIRS)
def test_core_bundle_manifests_valid_and_in_sync(bundle_dir: str) -> None:
    root = REPO / bundle_dir
    hub = yaml.safe_load((root / "hub-manifest.yaml").read_text(encoding="utf-8"))
    comp = yaml.safe_load((root / "bundle.yaml").read_text(encoding="utf-8"))
    parsed = _parse(hub)
    schema = parsed.community_config_schema
    assert schema is not None and schema["type"] == "object" and schema["properties"]
    for prop_name, prop_schema in schema["properties"].items():
        assert "default" in prop_schema, f"{bundle_dir}: property {prop_name!r} lacks default"
    assert parse_config_schema(comp["community_config_schema"]) == schema
    assert comp.get("admin_tools") == hub.get("admin_tools")
    assert comp.get("user_tools") == hub.get("user_tools")
    assert comp.get("user_page") == hub.get("user_page")


class _FakeTransport:
    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = reply
        self.calls: list[tt.ToolCall] = []

    async def invoke(self, call: tt.ToolCall) -> dict[str, Any]:
        self.calls.append(call)
        return self.reply


class _FakeLimiter:
    async def check_rate_limit(self, identifier: str, limit: int, window: int) -> bool:
        return True


def _seed_auth(dal: Any) -> dict[str, Any]:
    if "tenants" not in dal.tables:
        dal.define_table(
            "tenants",
            Field("slug", unique=True),
            Field("display_name"),
            Field("logo_url"),
            Field("is_global", "boolean", default=False),
            Field("is_active", "boolean", default=True),
            Field("config", "json"),
        )
    if "communities" not in dal.tables:
        bind_auth_tables(dal, migrate=True)
    tid = dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme", is_active=True)
    cid = dal.communities.insert(name="main", tenant_id=tid, is_active=True)
    admin_role = dal.community_roles.insert(
        community_id=cid,
        name="admin",
        role_kind=1,
        base_claims={"scopes": ["community:manage_members", "bundles.admin:admin"]},
    )
    member_role = dal.community_roles.insert(
        community_id=cid,
        name="member",
        role_kind=3,
        base_claims={"scopes": ["community:read"]},
    )
    dal.community_members.insert(
        community_id=cid,
        user_id="10",
        platform="hub",
        platform_user_id="10",
        community_role_id=admin_role,
        is_active=True,
    )
    dal.community_members.insert(
        community_id=cid,
        user_id="12",
        platform="hub",
        platform_user_id="12",
        community_role_id=member_role,
        is_active=True,
        user_uuid="11111111-1111-4111-8111-111111111111",
    )
    dal.commit()
    return {"tenant_id": tid, "community_id": cid}


@pytest.fixture
async def member_env(bundle_install_db: Any, install_dal: Any) -> dict[str, Any]:
    dal = bundle_install_db.dal
    if "community_roles" not in dal.tables:
        dal.define_table(
            "community_roles",
            Field("community_id", "integer"),
            Field("name"),
            Field("role_kind", "integer", default=0),
            Field("base_claims", "json"),
            migrate=True,
        )
    if "community_members" not in dal.tables:
        dal.define_table(
            "community_members",
            Field("community_id", "integer"),
            Field("user_id"),
            Field("platform"),
            Field("platform_user_id"),
            Field("is_active", "boolean", default=True),
            Field("claims_cache", "json"),
            Field("role"),
            Field("community_role_id", "integer"),
            Field("user_uuid"),
            migrate=True,
        )
    if "tenant_admins" not in dal.tables:
        dal.define_table(
            "tenant_admins",
            Field("user_id", "integer"),
            Field("tenant_id", "integer"),
            migrate=True,
        )
    if "communities" not in dal.tables:
        dal.define_table("communities", Field("tenant_id", "integer"), Field("name"), migrate=False)
    dal(dal.community_members.id == 0).count()
    dal.commit()

    cid = int(await install_dal.communities.async_insert(tenant_id=1, name="acme"))
    for uid, role_name, scopes, kind, uuid_val in [
        ("10", "admin", ["community:manage_members", "bundles.admin:admin"], 1, None),
        ("12", "member", ["community:read"], 3, "11111111-1111-4111-8111-111111111111"),
    ]:
        rid = dal.community_roles.insert(
            community_id=cid, name=role_name, role_kind=kind, base_claims={"scopes": scopes}
        )
        dal.community_members.insert(
            community_id=cid,
            user_id=uid,
            platform="hub",
            platform_user_id=uid,
            community_role_id=rid,
            is_active=True,
            claims_cache={"scopes": scopes},
            user_uuid=uuid_val,
        )
    dal.commit()

    now = datetime.now(UTC)
    vid = await install_dal.app_versions.async_insert(
        app_id=SVC_APP,
        version="1.0.0",
        artifact_digest="sha256:" + "a" * 64,
        language="rust",
        artifact_kind="prebuilt",
        scan_status="scanned",
    )
    await install_dal.app_version_uploads.async_insert(
        app_id=SVC_APP,
        version="1.0.0",
        tenant_id=1,
        artifact_kind="prebuilt",
        language="rust",
        status="PUBLISHED",
        manifest_json=_MEMBER_MANIFEST,
        app_version_id=vid,
        created_at=now,
        updated_at=now,
    )
    await raw_sql_write(
        install_dal,
        "INSERT INTO app_active_versions"
        " (app_id, tenant_id, community_id, version_id, activated_at)"
        " VALUES (:a, 1, :c, :v, :t)",
        {"a": SVC_APP, "c": cid, "v": vid, "t": now},
    )

    transport = _FakeTransport({"entries": [{"id": 1}]})
    app = Quart(__name__)
    QuartSchema(app)
    install_community_ids(app, dal)
    app.config["async_dal"] = bundle_install_db
    app.config["dal"] = dal
    app.config["install_dal"] = install_dal
    app.config["bundle_tool_transport"] = transport
    app.config["rate_limiter"] = _FakeLimiter()
    for bp in GATEWAY_BPS:
        app.register_blueprint(bp)
    return {"app": app, "cid": cid, "pid": public_id(dal, cid), "transport": transport}


def _bearer(uid: int, roles: list[str] | None = None) -> dict[str, str]:
    tok = (
        make_user_token_with_roles(str(uid), roles=roles, tenant=TENANT_SLUG)
        if roles is not None
        else make_user_token(user_id=str(uid), tenant=TENANT_SLUG)
    )
    return {"Authorization": f"Bearer {tok}"}


class TestMemberModulesGateway:
    async def test_admin_descriptor_includes_tool_schemas(self, member_env: dict[str, Any]) -> None:
        c = member_env["app"].test_client()
        r = await c.get(
            f"/api/v1/apps/community/{member_env['pid']}/bundles/{SVC_APP}/admin",
            headers=_bearer(10),
        )
        assert r.status_code == 200
        tools = {t["name"]: t for t in (await r.get_json())["tools"]}
        assert tools["list"]["inputSchema"]["properties"]["limit"]["type"] == "integer"
        assert tools["purge"]["outputSchema"]["type"] == "object"

    async def test_member_modules_list_and_non_member_denied(
        self, member_env: dict[str, Any]
    ) -> None:
        c = member_env["app"].test_client()
        denied = await c.get(
            f"/api/v1/apps/community/{member_env['pid']}/member-modules",
            headers=_bearer(999),
        )
        assert denied.status_code == 403
        ok = await c.get(
            f"/api/v1/apps/community/{member_env['pid']}/member-modules",
            headers=_bearer(12),
        )
        assert ok.status_code == 200
        modules = (await ok.get_json())["modules"]
        assert len(modules) == 1
        assert modules[0]["appId"] == SVC_APP
        assert modules[0]["title"] == "Demo Module"
        assert modules[0]["toolCount"] == 2

    async def test_member_descriptor_filters_public_config(
        self, member_env: dict[str, Any]
    ) -> None:
        c = member_env["app"].test_client()
        r = await c.get(
            f"/api/v1/apps/community/{member_env['pid']}/bundles/{SVC_APP}/member",
            headers=_bearer(12),
        )
        assert r.status_code == 200
        body = await r.get_json()
        assert body["publicConfig"] == {"public_label": "Community"}
        assert "secret_mode" not in body["publicConfig"]
        assert [t["name"] for t in body["tools"]] == ["list", "add"]

    async def test_member_data_and_action_dispatch_with_member_scope(
        self, member_env: dict[str, Any]
    ) -> None:
        c = member_env["app"].test_client()
        data_res = await c.get(
            f"/api/v1/apps/community/{member_env['pid']}/bundles/{SVC_APP}/member/data/list?limit=10",
            headers=_bearer(12),
        )
        assert data_res.status_code == 200
        assert member_env["transport"].calls[-1].actor_scope == "community:member"

        member_env["transport"].reply = {"ok": True}
        act_res = await c.post(
            f"/api/v1/apps/community/{member_env['pid']}/bundles/{SVC_APP}/member/actions/add",
            headers={**_bearer(12), "Content-Type": "application/json"},
            json={"args": {"title": "Song"}},
        )
        assert act_res.status_code == 200
        assert member_env["transport"].calls[-1].actor_scope == "community:member"

        blocked = await c.post(
            f"/api/v1/apps/community/{member_env['pid']}/bundles/{SVC_APP}/member/actions/purge",
            headers={**_bearer(12), "Content-Type": "application/json"},
            json={"args": {}},
        )
        assert blocked.status_code == 404


@pytest.fixture
def shop_env(tmp_path: Path) -> dict[str, Any]:
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'loyalty_shop.db'}", pool_size=1)
    dal = async_dal.dal
    ids = _seed_auth(dal)
    bind_loyalty_tables(dal, migrate=True)
    cid = int(ids["community_id"])
    other_cid = dal.communities.insert(name="other", tenant_id=ids["tenant_id"], is_active=True)
    dal.commit()
    app = Quart(__name__)
    QuartSchema(app)
    install_community_ids(app, dal)
    app.register_blueprint(loyalty_bp)
    app.config["dal"] = dal
    app.config["async_dal"] = async_dal
    return {
        "app": app,
        "dal": dal,
        "cid": cid,
        "other_cid": int(other_cid),
        "pid": public_id(dal, cid),
        "other_pid": public_id(dal, int(other_cid)),
    }


class TestLoyaltyShopCrud:
    async def test_owner_without_flat_jwt_scope_can_manage_shop(
        self, shop_env: dict[str, Any]
    ) -> None:
        c = shop_env["app"].test_client()
        pid = shop_env["pid"]
        # Member (12) is denied.
        denied = await c.get(f"/api/v1/admin/{pid}/loyalty/shop/items", headers=_bearer(12))
        assert denied.status_code == 403

        # Community admin (10) holds NO flat `community.loyalty:*` JWT scope.
        created = await c.post(
            f"/api/v1/admin/{pid}/loyalty/shop/items",
            headers={**_bearer(10), "Content-Type": "application/json"},
            json={
                "sku": "mug-01",
                "name": "Waddles Mug",
                "description": "Ceramic mug",
                "cost": 250,
                "stock": 5,
                "enabled": True,
                "requires_mod_approval": True,
            },
        )
        assert created.status_code == 201
        item = (await created.get_json())["item"]
        assert item["community_id"] == pid
        assert item["sku"] == "mug-01"

        listed = await c.get(f"/api/v1/admin/{pid}/loyalty/shop/items", headers=_bearer(10))
        assert listed.status_code == 200
        assert [i["sku"] for i in (await listed.get_json())["items"]] == ["mug-01"]

        updated = await c.put(
            f"/api/v1/admin/{pid}/loyalty/shop/items/{item['id']}",
            headers={**_bearer(10), "Content-Type": "application/json"},
            json={"cost": 300, "stock": None},
        )
        assert updated.status_code == 200
        u_item = (await updated.get_json())["item"]
        assert u_item["cost"] == 300 and u_item["stock"] is None

        # Cross-community update returns 404.
        foreign = await c.put(
            f"/api/v1/admin/{shop_env['other_pid']}/loyalty/shop/items/{item['id']}",
            headers={**_bearer(10), "Content-Type": "application/json"},
            json={"cost": 1},
        )
        assert foreign.status_code in (403, 404)

        # Delete unredeemed item works.
        deleted = await c.delete(
            f"/api/v1/admin/{pid}/loyalty/shop/items/{item['id']}",
            headers=_bearer(10),
        )
        assert deleted.status_code == 200
        assert (await deleted.get_json())["deleted_id"] == item["id"]

    async def test_delete_conflict_and_redemptions_pii_boundary(
        self, shop_env: dict[str, Any]
    ) -> None:
        c = shop_env["app"].test_client()
        dal = shop_env["dal"]
        pid = shop_env["pid"]
        created = await c.post(
            f"/api/v1/admin/{pid}/loyalty/shop/items",
            headers={**_bearer(10), "Content-Type": "application/json"},
            json={"sku": "hat", "name": "Hat", "cost": 100},
        )
        item_id = (await created.get_json())["item"]["id"]
        dal.loyalty_redemptions.insert(
            community_id=shop_env["cid"],
            item_id=item_id,
            platform="hub",
            platform_user_id="12",
            cost=100,
            status="pending",
            created_at=datetime.now(UTC),
        )
        dal.commit()

        conflict_res = await c.delete(
            f"/api/v1/admin/{pid}/loyalty/shop/items/{item_id}",
            headers=_bearer(10),
        )
        assert conflict_res.status_code == 409

        redemptions = await c.get(
            f"/api/v1/admin/{pid}/loyalty/shop/redemptions?status=pending",
            headers=_bearer(10),
        )
        assert redemptions.status_code == 200
        rows = (await redemptions.get_json())["redemptions"]
        assert len(rows) == 1
        assert rows[0]["user_uuid"] == "11111111-1111-4111-8111-111111111111"
        assert rows[0]["item_name"] == "Hat"
        assert "platform_user_id" not in rows[0]

        bad_status = await c.get(
            f"/api/v1/admin/{pid}/loyalty/shop/redemptions?status=bogus",
            headers=_bearer(10),
        )
        assert bad_status.status_code == 400
