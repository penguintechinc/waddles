"""`blueprints/v1/linked_servers.py` -- admin server linking & member link requests."""

from __future__ import annotations

from typing import Any

import pytest
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.linked_servers import linked_servers_admin_bp, linked_servers_member_bp
from services.schema import bind_community_authz_tables, bind_server_link_tables
from tests.community_ids import cpath, install_community_ids
from tests.conftest import TENANT_SLUG, make_user_token


@pytest.fixture
def sl_db(auth_db: Any) -> Any:
    bind_community_authz_tables(auth_db.dal, migrate=True)
    bind_server_link_tables(auth_db.dal, migrate=True)
    for t in auth_db.dal.tables:
        auth_db.dal(auth_db.dal[t]).count()
    return auth_db


@pytest.fixture
def app(sl_db: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    install_community_ids(quart_app, sl_db.dal)
    quart_app.register_blueprint(linked_servers_admin_bp)
    quart_app.register_blueprint(linked_servers_member_bp)
    quart_app.config["dal"] = sl_db.dal
    quart_app.config["async_dal"] = sl_db
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


def _seed_user(db: Any, *, username: str, email: str) -> int:
    uid = int(
        db.dal.hub_users.insert(
            username=username, email=email, display_name=f"{username} Name", is_active=True
        )
    )
    db.dal.commit()
    return uid


def _seed_community(db: Any, *, slug: str, admin_id: int) -> int:
    dal = db.dal
    tenant_id = dal(dal.tenants.slug == TENANT_SLUG).select().first().id
    cid = int(dal.communities.insert(tenant_id=tenant_id, name=slug, display_name=slug.title()))
    role_id = dal.community_roles.insert(
        community_id=cid,
        name="admin",
        is_system=True,
        role_kind=1,
        base_claims={"scopes": ["community:manage_members"]},
    )
    dal.community_members.insert(
        community_id=cid, user_id=str(admin_id), is_active=True, community_role_id=role_id
    )
    dal.commit()
    return cid


def _headers(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_user_token(user_id=user_id, tenant=TENANT_SLUG)}"}


class TestLinkedServersWorkflow:
    async def test_admin_and_member_link_lifecycle_and_pii_boundary(
        self, client: Any, sl_db: Any
    ) -> None:
        admin_id = _seed_user(sl_db, username="admin", email="admin@secret.test")
        member_id = _seed_user(sl_db, username="member", email="member@secret.test")
        other_member = _seed_user(sl_db, username="other", email="other@secret.test")
        cid = _seed_community(sl_db, slug="alpha-guild", admin_id=admin_id)
        sl_db.dal.hub_user_identities.insert(
            hub_user_id=member_id,
            platform="discord",
            platform_user_id="1234567890",
            platform_username="member_disc",
        )
        sl_db.dal.commit()

        # Non-admin denied on admin routes
        admin_base = cpath(sl_db, "/api/v1/admin/{community_id}", cid)
        assert (
            await client.get(f"{admin_base}/servers", headers=_headers(member_id))
        ).status_code == 403

        # Member creates link request via communitySlug using linked identity
        req_resp = await client.post(
            "/api/v1/communities/server-link-requests",
            headers=_headers(member_id),
            json={"communitySlug": "alpha-guild", "platform": "discord"},
        )
        assert req_resp.status_code == 201
        req_id = (await req_resp.get_json())["request"]["id"]

        # Member lists own requests
        my_list = await client.get(
            "/api/v1/communities/server-link-requests", headers=_headers(member_id)
        )
        assert my_list.status_code == 200
        assert [r["id"] for r in (await my_list.get_json())["requests"]] == [req_id]

        # Other user cannot cancel someone else's request
        assert (
            await client.delete(
                f"/api/v1/communities/server-link-requests/{req_id}",
                headers=_headers(other_member),
            )
        ).status_code == 404

        # Admin lists pending requests without leaking email
        admin_reqs = await client.get(
            f"{admin_base}/server-link-requests?status=pending", headers=_headers(admin_id)
        )
        assert admin_reqs.status_code == 200
        body = await admin_reqs.get_json()
        assert len(body["requests"]) == 1
        assert "member@secret.test" not in str(body)
        assert "requestedByEmail" not in body["requests"][0]

        # Approve creates linked server
        approved = await client.post(
            f"{admin_base}/server-link-requests/{req_id}/approve",
            headers=_headers(admin_id),
            json={"note": "Welcome"},
        )
        assert approved.status_code == 200
        assert (await approved.get_json())["request"]["status"] == "approved"

        servers = await client.get(f"{admin_base}/servers", headers=_headers(admin_id))
        assert servers.status_code == 200
        server_id = (await servers.get_json())["servers"][0]["id"]

        # Create second request, approve, set primary clears first
        req2 = await client.post(
            f"{admin_base}/server-link-requests",
            headers=_headers(admin_id),
            json={
                "platform": "twitch",
                "platformServerId": "ch-99",
                "platformServerName": "AlphaTV",
            },
        )
        assert req2.status_code == 201
        req2_id = (await req2.get_json())["request"]["id"]
        assert (
            await client.post(
                f"{admin_base}/server-link-requests/{req2_id}/approve", headers=_headers(admin_id)
            )
        ).status_code == 200

        listed = (
            await (await client.get(f"{admin_base}/servers", headers=_headers(admin_id))).get_json()
        )["servers"]
        s2_id = next(s["id"] for s in listed if s["id"] != server_id)
        assert (
            await client.put(
                f"{admin_base}/servers/{s2_id}",
                headers=_headers(admin_id),
                json={"isPrimary": True},
            )
        ).status_code == 200

        after_primary = (
            await (await client.get(f"{admin_base}/servers", headers=_headers(admin_id))).get_json()
        )["servers"]
        primary_ids = [s["id"] for s in after_primary if s["isPrimary"]]
        assert primary_ids == [s2_id]

        # Member can cancel own pending request
        req3 = await client.post(
            "/api/v1/communities/server-link-requests",
            headers=_headers(member_id),
            json={
                "communitySlug": "alpha-guild",
                "platform": "twitch",
                "platformServerId": "mem-twitch",
            },
        )
        assert req3.status_code == 201
        req3_id = (await req3.get_json())["request"]["id"]
        assert (
            await client.delete(
                f"/api/v1/communities/server-link-requests/{req3_id}", headers=_headers(member_id)
            )
        ).status_code == 200

        # Delete server
        assert (
            await client.delete(f"{admin_base}/servers/{server_id}", headers=_headers(admin_id))
        ).status_code == 200

    async def test_reject_request(self, client: Any, sl_db: Any) -> None:
        admin_id = _seed_user(sl_db, username="adm2", email="adm2@test.com")
        cid = _seed_community(sl_db, slug="beta-guild", admin_id=admin_id)
        admin_base = cpath(sl_db, "/api/v1/admin/{community_id}", cid)
        created = await client.post(
            f"{admin_base}/server-link-requests",
            headers=_headers(admin_id),
            json={"platform": "slack", "platformServerId": "T123"},
        )
        req_id = (await created.get_json())["request"]["id"]
        rej = await client.post(
            f"{admin_base}/server-link-requests/{req_id}/reject",
            headers=_headers(admin_id),
            json={"note": "Not verified"},
        )
        assert rej.status_code == 200
        assert (await rej.get_json())["request"]["status"] == "rejected"
