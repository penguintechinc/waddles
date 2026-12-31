"""Self-create (`POST /api/v1/communities`) and activity (`GET .../activity`) route tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from quart import Quart
from quart_schema import QuartSchema

import blueprints.v1.community_self as mod
from services import community_self_service as svc
from services import free_tier_caps
from services import tenant_access_policy as tap
from services.scope_registry import KIND_ADMIN
from tests.community_ids import cpath, install_community_ids
from tests.conftest import (
    TENANT_SLUG,
    make_user_token,
    seed_community,
    seed_membership,
)

CALLER = 7
CREATE_SCOPE = "communities:create"
ITEM_KEYS = {
    "kind",
    "at",
    "createdAt",
    "actorId",
    "actorName",
    "title",
    "excerpt",
    "isPinned",
    "announcementType",
    "channelId",
    "channelName",
    "postId",
    "replyCount",
}


@pytest.fixture
def flag(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Stub the opt-out kill-switch (default OFF = enabled) and free-tier cap lookup."""
    stub = AsyncMock(return_value=False)
    monkeypatch.setattr(mod, "feature_enabled", stub)
    monkeypatch.setattr(free_tier_caps, "_caps_apply", AsyncMock(return_value=False))
    return stub


@pytest.fixture
def app(automation_db: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.config["dal"] = automation_db.dal
    quart_app.config["async_dal"] = automation_db
    install_community_ids(quart_app, automation_db.dal)
    quart_app.register_blueprint(mod.community_self_bp)
    return quart_app


def _hdr(
    user_id: int = CALLER, scope: str = CREATE_SCOPE, tenant: str = TENANT_SLUG
) -> dict[str, str]:
    tok = make_user_token(user_id=user_id, scope=scope, tenant=tenant)
    return {"Authorization": f"Bearer {tok}"}


def _seed_user(db: Any, user_id: int = CALLER, *, email_verified: bool = True) -> int:
    dal = db.dal
    row = dal(dal.hub_users.id == user_id).select().first()
    if row is not None:
        dal(dal.hub_users.id == user_id).update(is_active=True, email_verified=email_verified)
        dal.commit()
        return user_id
    # Ensure a row exists with explicit id on sqlite when tests reference CALLER.
    created = dal.hub_users.insert(
        id=user_id,
        username=f"user{user_id}",
        email=f"user{user_id}@example.com",
        is_active=True,
        email_verified=email_verified,
    )
    dal.commit()
    return int(created)


def _users(db: Any, n: int = 3) -> None:
    for i in range(n):
        db.dal.hub_users.insert(username=f"user{i + 1}")
    db.dal.commit()


class TestSelfCreate:
    async def test_kill_switch_on_is_403(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=True)
        flag.return_value = True  # waddles.disable-community-self-create ON
        resp = await app.test_client().post(
            "/api/v1/communities", json={"name": "x"}, headers=_hdr()
        )
        assert resp.status_code == 403
        assert "feature_disabled" in (await resp.get_data(as_text=True))
        assert flag.await_args.args[0] == svc.FLAG_DISABLE_COMMUNITY_SELF_CREATE

    async def test_default_enabled_creates_with_admin_role_in_caller_tenant(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=True)
        dal = automation_db.dal
        tenant = dal(dal.tenants.slug == TENANT_SLUG).select().first()
        resp = await app.test_client().post(
            "/api/v1/communities",
            json={"name": "My Place", "tenant": "evil", "tenantId": 999},
            headers=_hdr(),
        )
        assert resp.status_code == 201
        body = await resp.get_json()
        assert set(body["community"]) == {"id", "name", "displayName"}
        row = dal(dal.communities.name == "my-place").select().first()
        assert int(row.tenant_id) == int(tenant.id)
        member = dal(dal.community_members.community_id == row.id).select().first()
        assert member.user_id == str(CALLER) and member.is_active
        role = dal(dal.community_roles.id == member.community_role_id).select().first()
        assert role.role_kind == KIND_ADMIN
        flag.assert_awaited()
        assert flag.await_args.kwargs["tenant"] == TENANT_SLUG

    async def test_unverified_user_is_403(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=False)
        resp = await app.test_client().post(
            "/api/v1/communities", json={"name": "Unverified Place"}, headers=_hdr()
        )
        assert resp.status_code == 403
        body = await resp.get_json()
        assert body["error"]["code"] == tap.ERR_USER_VERIFICATION_REQUIRED

    async def test_oauth_linked_user_is_verified(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=False)
        automation_db.dal.hub_user_identities.insert(
            hub_user_id=CALLER,
            platform="twitch",
            platform_user_id="tw-1",
            platform_username="streamer",
        )
        automation_db.dal.commit()
        resp = await app.test_client().post(
            "/api/v1/communities", json={"name": "OAuth Club"}, headers=_hdr()
        )
        assert resp.status_code == 201

    async def test_sso_linked_user_is_verified(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=False)

        class _FakeSelect:
            def __init__(self, rows: list[Any]) -> None:
                self._rows = rows

            async def select(self) -> list[Any]:
                return self._rows

        class _FakeInstallDal:
            sso_identities = SimpleNamespace(hub_user_id="hub_user_id")

            def __call__(self, _q: Any) -> _FakeSelect:
                return _FakeSelect([SimpleNamespace(hub_user_id=CALLER)])

        app.config["install_dal"] = _FakeInstallDal()
        resp = await app.test_client().post(
            "/api/v1/communities", json={"name": "SSO Club"}, headers=_hdr()
        )
        assert resp.status_code == 201

    async def test_tenant_toggle_off_blocks_member_but_allows_admin(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=True)
        dal = automation_db.dal
        tenant = dal(dal.tenants.slug == TENANT_SLUG).select().first()
        await tap.update_tenant_access_policy(
            automation_db,
            dal,
            tenant_id=int(tenant.id),
            allow_verified_community_creation=False,
        )

        member_resp = await app.test_client().post(
            "/api/v1/communities", json={"name": "Blocked Club"}, headers=_hdr()
        )
        assert member_resp.status_code == 403
        assert (await member_resp.get_json())["error"]["code"] == tap.ERR_SELF_CREATE_DISABLED

        admin_resp = await app.test_client().post(
            "/api/v1/communities",
            json={"name": "Admin Club"},
            headers=_hdr(scope="communities:create tenant:admin"),
        )
        assert admin_resp.status_code == 201

    async def test_tenant_toggle_isolated_across_tenants(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=True)
        dal = automation_db.dal
        other_id = int(
            dal.tenants.insert(slug="other-tenant", display_name="Other", is_active=True)
        )
        dal.commit()
        await tap.update_tenant_access_policy(
            automation_db,
            dal,
            tenant_id=other_id,
            allow_verified_community_creation=False,
        )
        # Caller's tenant still defaults ON; other-tenant is OFF.
        ok = await app.test_client().post(
            "/api/v1/communities", json={"name": "Acme Club"}, headers=_hdr(tenant=TENANT_SLUG)
        )
        assert ok.status_code == 201
        blocked = await app.test_client().post(
            "/api/v1/communities", json={"name": "Other Club"}, headers=_hdr(tenant="other-tenant")
        )
        assert blocked.status_code == 403

    async def test_free_tier_cap_blocks_second_community_with_402(
        self, app: Quart, automation_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=True)
        monkeypatch.setattr(mod, "feature_enabled", AsyncMock(return_value=False))
        monkeypatch.setattr(free_tier_caps, "_caps_apply", AsyncMock(return_value=True))
        client = app.test_client()
        first = await client.post("/api/v1/communities", json={"name": "First One"}, headers=_hdr())
        assert first.status_code == 201
        second = await client.post(
            "/api/v1/communities", json={"name": "Second One"}, headers=_hdr()
        )
        assert second.status_code == 402
        assert (await second.get_json())["error"]["code"] == free_tier_caps.CAP_ERROR_CODE

    async def test_platform_server_id_in_body_is_not_bound(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=True)
        resp = await app.test_client().post(
            "/api/v1/communities",
            json={"name": "Guild Grab", "platformServerId": "123456789"},
            headers=_hdr(),
        )
        assert resp.status_code == 201
        dal = automation_db.dal
        row = dal(dal.communities.name == "guild-grab").select().first()
        assert row.platform_server_id is None

    async def test_without_scope_is_403_and_creates_nothing(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        dal = automation_db.dal
        before = dal(dal.communities).count()
        for scope in ("", "tenant:read community:read"):
            resp = await app.test_client().post(
                "/api/v1/communities", json={"name": "Nope"}, headers=_hdr(scope=scope)
            )
            assert resp.status_code == 403
        assert dal(dal.communities).count() == before
        flag.assert_not_awaited()  # rejected before flag / cap / slot logic

    async def test_name_taken_in_other_tenant_is_generic_409(
        self, app: Quart, automation_db: Any, flag: AsyncMock
    ) -> None:
        _seed_user(automation_db, CALLER, email_verified=True)
        dal = automation_db.dal
        other = dal.tenants.insert(slug="other", display_name="Other", is_active=True)
        dal.communities.insert(name="taken", display_name="t", tenant_id=other, is_active=True)
        dal.commit()
        client = app.test_client()
        dup = await client.post("/api/v1/communities", json={"name": "Taken"}, headers=_hdr())
        assert dup.status_code == 409
        body = await dup.get_json()
        assert "other" not in str(body).lower()
        assert dal(dal.communities.name == "taken").count() == 1

    async def test_missing_name_is_400(self, app: Quart, flag: AsyncMock) -> None:
        resp = await app.test_client().post("/api/v1/communities", json={}, headers=_hdr())
        assert resp.status_code == 400

    async def test_invalid_community_type_is_400(self, app: Quart, flag: AsyncMock) -> None:
        resp = await app.test_client().post(
            "/api/v1/communities",
            json={"name": "Bad Type", "communityType": "not-a-type"},
            headers=_hdr(),
        )
        assert resp.status_code == 400


class TestActivity:
    @pytest.fixture
    def seeded(self, app: Quart, automation_db: Any) -> int:
        _users(automation_db)
        cid = seed_community(automation_db)
        seed_membership(automation_db, community_id=cid, user_id=1, role="member")
        dal = automation_db.dal
        now = datetime.now(UTC).replace(tzinfo=None)
        dal(dal.community_members.user_id == "1").update(joined_at=now - timedelta(days=3))
        seed_membership(automation_db, community_id=cid, user_id=2, role="member")
        dal(dal.community_members.user_id == "2").update(joined_at=now - timedelta(days=1))
        seed_membership(automation_db, community_id=cid, user_id=3, role="member")
        dal(dal.community_members.user_id == "3").update(
            joined_at=now, membership_state=2
        )  # banned: excluded
        from services.community_common import ensure_community_tables

        ensure_community_tables(dal, migrate=True)
        dal.announcements.insert(
            community_id=cid,
            title="Hello",
            content="Welcome to our brand new community announcement!",
            announcement_type="important",
            is_pinned=True,
            status="published",
            created_by=1,
            created_at=now - timedelta(days=2),
            published_at=now - timedelta(days=2),
        )
        dal.announcements.insert(
            community_id=cid, title="Draft", content="c", status="draft", created_at=now
        )
        ch_id = dal.hub_channels.insert(
            community_id=cid,
            name="general-chat",
            channel_type="forum",
            is_active=True,
        )
        dal.hub_forum_posts.insert(
            hub_channel_id=ch_id,
            community_id=cid,
            title="Best loadout?",
            body="Share your favorite starter setup for Friday raid night.",
            author_hub_user_id=2,
            author_username="user2",
            reply_count=4,
            created_at=now - timedelta(hours=12),
        )
        dal.commit()
        return cid

    async def test_ordering_fields_and_exclusions(
        self, app: Quart, automation_db: Any, seeded: int
    ) -> None:
        url = cpath(automation_db, "/api/v1/communities/{community_id}/activity", seeded)
        resp = await app.test_client().get(url, headers=_hdr(user_id=1))
        assert resp.status_code == 200
        items = (await resp.get_json())["items"]
        assert [i["kind"] for i in items] == [3, 1, 2, 1]
        assert all(set(i) == ITEM_KEYS for i in items)
        # Forum post entry (kind=3)
        forum_item = items[0]
        assert forum_item["title"] == "Best loadout?"
        assert forum_item["channelName"] == "general-chat"
        assert forum_item["replyCount"] == 4
        assert forum_item["excerpt"] == "Share your favorite starter setup for Friday raid night."
        assert len(forum_item["channelId"]) == 36
        assert len(forum_item["postId"]) == 36
        assert forum_item["createdAt"] == forum_item["at"]
        # Announcement entry (kind=2)
        ann_item = items[2]
        assert ann_item["title"] == "Hello"
        assert ann_item["excerpt"] == "Welcome to our brand new community announcement!"
        assert ann_item["isPinned"] is True
        assert ann_item["announcementType"] == "important"
        assert ann_item["createdAt"]
        # Member joined entry (kind=1)
        assert items[1]["title"] is None
        assert [i["at"] for i in items] == sorted((i["at"] for i in items), reverse=True)
        assert all(i["actorId"] is None or len(i["actorId"]) == 36 for i in items)

    async def test_limit_bounds(self, app: Quart, automation_db: Any, seeded: int) -> None:
        url = cpath(automation_db, "/api/v1/communities/{community_id}/activity", seeded)
        client = app.test_client()
        one = await (await client.get(url + "?limit=1", headers=_hdr(user_id=1))).get_json()
        assert len(one["items"]) == 1
        zero = await (await client.get(url + "?limit=0", headers=_hdr(user_id=1))).get_json()
        assert len(zero["items"]) == 1  # clamped up to 1
        over = await (await client.get(url + "?limit=999", headers=_hdr(user_id=1))).get_json()
        assert len(over["items"]) == 4

    async def test_non_member_is_403(self, app: Quart, automation_db: Any, seeded: int) -> None:
        url = cpath(automation_db, "/api/v1/communities/{community_id}/activity", seeded)
        resp = await app.test_client().get(url, headers=_hdr(user_id=99))
        assert resp.status_code == 403

    async def test_other_tenant_community_is_404(
        self, app: Quart, automation_db: Any, seeded: int
    ) -> None:
        dal = automation_db.dal
        other = dal.tenants.insert(slug="other", display_name="Other", is_active=True)
        cid = int(
            dal.communities.insert(
                name="foreign", display_name="Foreign", tenant_id=other, is_active=True
            )
        )
        dal.commit()
        url = cpath(automation_db, "/api/v1/communities/{community_id}/activity", cid)
        resp = await app.test_client().get(url, headers=_hdr(user_id=1))
        assert resp.status_code == 404
