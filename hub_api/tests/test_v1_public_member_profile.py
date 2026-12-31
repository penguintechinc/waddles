"""Public user profile & community member profile routes (strict PII boundary)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.profile import community_member_profile_bp, public_profile_bp
from services.schema import bind_community_authz_tables
from services.user_public_id import install_user_public_ids
from tests.community_ids import cpath, install_community_ids
from tests.conftest import TENANT_SLUG, make_user_token

ALLOWED_FIELDS = {"userId", "username", "displayName", "avatarUrl", "bio", "createdAt"}
pytestmark = pytest.mark.real_user_ids


@pytest.fixture
def profile_db(auth_db: Any) -> Any:
    bind_community_authz_tables(auth_db.dal, migrate=True)
    for t in auth_db.dal.tables:
        auth_db.dal(auth_db.dal[t]).count()
    return auth_db


@pytest.fixture
def app(profile_db: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    install_community_ids(quart_app, profile_db.dal)
    install_user_public_ids(quart_app)
    quart_app.register_blueprint(public_profile_bp)
    quart_app.register_blueprint(community_member_profile_bp)
    quart_app.config["dal"] = profile_db.dal
    quart_app.config["async_dal"] = profile_db
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


def _seed_user(
    db: Any, *, username: str, email: str, visibility: str = "public"
) -> tuple[int, str]:
    dal = db.dal
    uid = int(
        dal.hub_users.insert(
            username=username,
            email=email,
            display_name=f"{username} display",
            avatar_url=f"https://cdn.example/{username}.png",
            is_active=True,
            created_at=datetime(2026, 1, 15, tzinfo=UTC),
        )
    )
    dal.hub_user_profiles.insert(
        hub_user_id=uid,
        display_name=f"{username} Profile",
        bio="Hello world",
        location="Secret City",
        visibility=visibility,
    )
    dal.commit()
    user_uuid = str(dal.hub_users[uid].uuid)
    return uid, user_uuid


def _seed_community(db: Any, *, member_ids: list[int], admin_ids: list[int] | None = None) -> int:
    dal = db.dal
    tenant_id = dal(dal.tenants.slug == TENANT_SLUG).select().first().id
    cid = int(
        dal.communities.insert(tenant_id=tenant_id, name="guild-one", display_name="Guild One")
    )
    role_id = dal.community_roles.insert(
        community_id=cid, name="member", is_system=True, role_kind=0, base_claims={"scopes": []}
    )
    admin_role_id = dal.community_roles.insert(
        community_id=cid,
        name="admin",
        is_system=True,
        role_kind=2,
        base_claims={"scopes": ["community:manage_members"]},
    )
    admins = set(admin_ids or [])
    for uid in member_ids:
        dal.community_members.insert(
            community_id=cid,
            user_id=str(uid),
            is_active=True,
            community_role_id=admin_role_id if uid in admins else role_id,
        )
    dal.commit()
    return cid


def _headers(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_user_token(user_id=user_id, tenant=TENANT_SLUG)}"}


class TestPublicUserProfile:
    async def test_public_profile_returns_exact_pii_safe_field_set(
        self, client: Any, profile_db: Any
    ) -> None:
        _, target_uuid = _seed_user(profile_db, username="alice", email="alice-secret@example.com")
        resp = await client.get(f"/api/v1/public/users/{target_uuid}/profile")
        assert resp.status_code == 200
        body = await resp.get_json()
        assert body["success"] is True
        profile = body["profile"]
        assert set(profile.keys()) == ALLOWED_FIELDS
        assert profile["userId"] == target_uuid
        assert profile["username"] == "alice"
        assert profile["displayName"] == "alice Profile"
        assert profile["bio"] == "Hello world"
        assert "alice-secret@example.com" not in str(body)
        assert "Secret City" not in str(body)

    async def test_non_public_profiles_reject_anonymous_callers(
        self, client: Any, profile_db: Any
    ) -> None:
        for vis in ("registered", "shared_communities", "community_leaders"):
            _, target_uuid = _seed_user(
                profile_db, username=f"u_{vis}", email=f"{vis}@example.com", visibility=vis
            )
            resp = await client.get(f"/api/v1/public/users/{target_uuid}/profile")
            assert resp.status_code == 403

    async def test_registered_profile_visible_to_authenticated_user(
        self, client: Any, profile_db: Any
    ) -> None:
        viewer_id, _ = _seed_user(profile_db, username="viewer", email="v@example.com")
        _, target_uuid = _seed_user(
            profile_db, username="reg", email="r@example.com", visibility="registered"
        )
        resp = await client.get(
            f"/api/v1/public/users/{target_uuid}/profile", headers=_headers(viewer_id)
        )
        assert resp.status_code == 200

    async def test_unknown_uuid_is_404(self, client: Any) -> None:
        resp = await client.get("/api/v1/public/users/00000000-0000-4000-8000-000000000099/profile")
        assert resp.status_code == 404


class TestCommunityMemberProfile:
    async def test_member_can_view_shared_community_member_profile_without_pii(
        self, client: Any, profile_db: Any
    ) -> None:
        viewer_id, _ = _seed_user(profile_db, username="viewer", email="v@example.com")
        target_id, target_uuid = _seed_user(
            profile_db,
            username="target",
            email="private@example.com",
            visibility="shared_communities",
        )
        cid = _seed_community(profile_db, member_ids=[viewer_id, target_id])
        url = cpath(
            profile_db,
            "/api/v1/communities/{community_id}/members/{uid}/profile",
            cid,
            uid=target_uuid,
        )
        resp = await client.get(url, headers=_headers(viewer_id))
        assert resp.status_code == 200
        profile = (await resp.get_json())["profile"]
        assert set(profile.keys()) == ALLOWED_FIELDS
        assert "private@example.com" not in str(profile)

    async def test_non_member_is_403(self, client: Any, profile_db: Any) -> None:
        outsider_id, _ = _seed_user(profile_db, username="out", email="o@example.com")
        target_id, target_uuid = _seed_user(
            profile_db, username="target", email="t@example.com", visibility="public"
        )
        cid = _seed_community(profile_db, member_ids=[target_id])
        url = cpath(
            profile_db,
            "/api/v1/communities/{community_id}/members/{uid}/profile",
            cid,
            uid=target_uuid,
        )
        resp = await client.get(url, headers=_headers(outsider_id))
        assert resp.status_code == 403

    async def test_community_leaders_visibility_allows_admin_and_denies_member(
        self, client: Any, profile_db: Any
    ) -> None:
        leader_id, _ = _seed_user(profile_db, username="leader", email="l@example.com")
        peer_id, _ = _seed_user(profile_db, username="peer", email="p@example.com")
        target_id, target_uuid = _seed_user(
            profile_db,
            username="guarded",
            email="guarded-secret@example.com",
            visibility="community_leaders",
        )
        _seed_community(
            profile_db,
            member_ids=[leader_id, peer_id, target_id],
            admin_ids=[leader_id],
        )
        peer_resp = await client.get(
            f"/api/v1/public/users/{target_uuid}/profile", headers=_headers(peer_id)
        )
        assert peer_resp.status_code == 403
        leader_resp = await client.get(
            f"/api/v1/public/users/{target_uuid}/profile", headers=_headers(leader_id)
        )
        assert leader_resp.status_code == 200
        profile = (await leader_resp.get_json())["profile"]
        assert set(profile.keys()) == ALLOWED_FIELDS
        assert "guarded-secret@example.com" not in str(profile)
