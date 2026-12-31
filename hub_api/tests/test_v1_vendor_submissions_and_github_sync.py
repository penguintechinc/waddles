"""Vendor submissions list + vendor GitHub sync connections tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.github_sync import github_sync_vendor_bp
from blueprints.v1.marketplace_vendor import vendor_bp
from services.schema import bind_github_sync_tables, bind_marketplace_vendor_tables
from tests.conftest import TENANT_SLUG, make_user_token


@pytest.fixture
def vendor_db(auth_db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("GITHUB_SYNC_ENCRYPTION_KEY", "a" * 64)
    bind_marketplace_vendor_tables(auth_db.dal, migrate=True)
    bind_github_sync_tables(auth_db.dal, migrate=True)
    for t in auth_db.dal.tables:
        auth_db.dal(auth_db.dal[t]).count()
    return auth_db


@pytest.fixture
def app(vendor_db: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.register_blueprint(vendor_bp)
    quart_app.register_blueprint(github_sync_vendor_bp)
    quart_app.config["dal"] = vendor_db.dal
    quart_app.config["async_dal"] = vendor_db
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


def _seed_user(db: Any, *, username: str, email: str, email_verified: bool = True) -> int:
    uid = int(
        db.dal.hub_users.insert(
            username=username, email=email, email_verified=email_verified, is_active=True
        )
    )
    db.dal.commit()
    return uid


def _headers(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_user_token(user_id=user_id, tenant=TENANT_SLUG)}"}


class TestVendorSubmissions:
    async def test_lists_only_verified_caller_submissions_without_pii_or_secrets(
        self, client: Any, vendor_db: Any
    ) -> None:
        dal = vendor_db.dal
        tenant_id = dal(dal.tenants.slug == TENANT_SLUG).select().first().id
        other_tenant_id = int(
            dal.tenants.insert(slug="other", display_name="Other", is_active=True)
        )
        alice = _seed_user(
            vendor_db, username="alice", email="alice@vendor.test", email_verified=True
        )
        unverified = _seed_user(
            vendor_db, username="spoof", email="alice@vendor.test", email_verified=False
        )
        dal.vendor_submissions.insert(
            submission_id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            vendor_name="Alice",
            vendor_email="Alice@vendor.test",
            module_name="Alpha Mod",
            module_category="interactive",
            module_version="1.0.0",
            webhook_url="https://example.com/hook",
            webhook_secret="super-secret",
            scopes=[{"name": "read_chat"}],
            pricing_model="flat-rate",
            payment_method="stripe",
            payment_details={"account": "acct_secret"},
            status="pending",
            submitted_at=datetime(2026, 2, 1, tzinfo=UTC),
        )
        # Other tenant submission with same email must not leak.
        dal.vendor_submissions.insert(
            submission_id=str(uuid.uuid4()),
            tenant_id=other_tenant_id,
            vendor_name="Alice Other",
            vendor_email="alice@vendor.test",
            module_name="Foreign Mod",
            webhook_url="https://example.com/other",
            pricing_model="flat-rate",
            payment_method="stripe",
            status="approved",
            submitted_at=datetime(2026, 2, 2, tzinfo=UTC),
        )
        dal.commit()

        # Unverified account gets empty list.
        unv_resp = await client.get(
            "/api/v1/marketplace/vendor/submissions", headers=_headers(unverified)
        )
        assert unv_resp.status_code == 200
        assert (await unv_resp.get_json())["submissions"] == []

        resp = await client.get(
            "/api/v1/marketplace/vendor/submissions?status=pending", headers=_headers(alice)
        )
        assert resp.status_code == 200
        body = await resp.get_json()
        assert len(body["submissions"]) == 1
        item = body["submissions"][0]
        assert item["moduleName"] == "Alpha Mod"
        assert item["scopeCount"] == 1
        assert "super-secret" not in str(body)
        assert "acct_secret" not in str(body)
        assert "alice@vendor.test" not in str(body)

    async def test_rejects_invalid_status_filter(self, client: Any, vendor_db: Any) -> None:
        alice = _seed_user(vendor_db, username="alice", email="a@v.test", email_verified=True)
        resp = await client.get(
            "/api/v1/marketplace/vendor/submissions?status=bogus", headers=_headers(alice)
        )
        assert resp.status_code == 400


class TestVendorGithubSync:
    async def test_crud_encrypts_token_and_enforces_vendor_ownership(
        self, client: Any, vendor_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        alice = _seed_user(vendor_db, username="alice", email="a@v.test")
        bob = _seed_user(vendor_db, username="bob", email="b@v.test")

        # Seed a community-scoped row that vendor endpoints must never access.
        comm_conn_id = int(
            vendor_db.dal.github_repo_connections.insert(
                community_id=1,
                vendor_id=alice,
                repo_owner="org",
                repo_name="comm-repo",
                auth_type="pat",
                encrypted_token="sealed",
                webhook_secret="comm-secret",
                is_active=True,
            )
        )
        vendor_db.dal.commit()

        # Create
        create = await client.post(
            "/api/v1/marketplace/vendor/github-sync/connections",
            headers=_headers(alice),
            json={
                "repoOwner": "penguintechinc",
                "repoName": "waddles",
                "authType": "pat",
                "token": "ghp_supersecret1234",
                "syncMode": "tickets_only",
                "defaultLabels": ["bug"],
                "autoClose": True,
            },
        )
        assert create.status_code == 201
        created = (await create.get_json())["connection"]
        cid = created["id"]
        assert created["tokenMasked"] == "****1234"
        assert created["webhookSecret"]
        assert "ghp_supersecret1234" not in str(created)

        # Stored encrypted in DB
        row = vendor_db.dal.github_repo_connections[cid]
        assert "ghp_supersecret1234" not in row.encrypted_token

        # GET omits raw token and webhookSecret, omits community-scoped row
        listed = await client.get(
            "/api/v1/marketplace/vendor/github-sync/connections", headers=_headers(alice)
        )
        assert listed.status_code == 200
        conns = (await listed.get_json())["connections"]
        assert [c["id"] for c in conns] == [cid]
        assert conns[0]["webhookSecret"] is None
        assert conns[0]["webhookSecretSet"] is True

        # Cross-vendor IDOR protection & community row isolation
        assert (
            await client.put(
                f"/api/v1/marketplace/vendor/github-sync/connections/{cid}",
                headers=_headers(bob),
                json={"syncMode": "off"},
            )
        ).status_code == 404
        assert (
            await client.delete(
                f"/api/v1/marketplace/vendor/github-sync/connections/{cid}", headers=_headers(bob)
            )
        ).status_code == 404
        assert (
            await client.delete(
                f"/api/v1/marketplace/vendor/github-sync/connections/{comm_conn_id}",
                headers=_headers(alice),
            )
        ).status_code == 404

        # Update preserves token when omitted
        upd = await client.put(
            f"/api/v1/marketplace/vendor/github-sync/connections/{cid}",
            headers=_headers(alice),
            json={"syncMode": "tickets_and_discussions"},
        )
        assert upd.status_code == 200
        assert (await upd.get_json())["connection"]["syncMode"] == "tickets_and_discussions"
        assert vendor_db.dal.github_repo_connections[cid].encrypted_token == row.encrypted_token

        # Test hits api.github.com via mocked httpx transport
        def _handler(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "api.github.com"
            assert request.headers["Authorization"] == "Bearer ghp_supersecret1234"
            return httpx.Response(200, json={"full_name": "penguintechinc/waddles"})

        transport = httpx.MockTransport(_handler)
        orig_init = httpx.AsyncClient.__init__

        def _patched_init(self: httpx.AsyncClient, *args: object, **kwargs: object) -> None:
            kwargs["transport"] = transport
            orig_init(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched_init)
        test_resp = await client.post(
            f"/api/v1/marketplace/vendor/github-sync/connections/{cid}/test",
            headers=_headers(alice),
        )
        assert test_resp.status_code == 200
        assert (await test_resp.get_json())["ok"] is True

        # Delete
        deleted = await client.delete(
            f"/api/v1/marketplace/vendor/github-sync/connections/{cid}", headers=_headers(alice)
        )
        assert deleted.status_code == 200
