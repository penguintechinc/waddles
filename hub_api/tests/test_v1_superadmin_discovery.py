"""`blueprints/v1/superadmin_discovery.py` -- software repositories & service registry."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.superadmin_discovery import superadmin_discovery_bp
from services.schema import bind_discovery_tables
from tests.conftest import TENANT_SLUG, make_user_token


@pytest.fixture
def disc_db(admin_db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "b" * 64)
    bind_discovery_tables(admin_db.dal, migrate=True)
    for t in admin_db.dal.tables:
        admin_db.dal(admin_db.dal[t]).count()
    return admin_db


@pytest.fixture
def app(disc_db: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.register_blueprint(superadmin_discovery_bp)
    quart_app.config["dal"] = disc_db.dal
    quart_app.config["async_dal"] = disc_db
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


def _seed_global_admin(db: Any, user_id: int = 1) -> None:
    dal = db.dal
    if not dal(dal.hub_users.id == user_id).count():
        dal.hub_users.insert(
            id=user_id,
            username="superadmin",
            email="superadmin@system.local",
            is_active=True,
        )
    sys_row = dal(dal.tenants.slug == "system").select().first()
    sys_id = (
        int(sys_row.id)
        if sys_row
        else int(dal.tenants.insert(slug="system", display_name="System", is_active=True))
    )
    dal.tenant_admins.insert(tenant_id=sys_id, user_id=user_id, role="tenant-owner")
    dal.commit()


def _headers(*, user_id: int = 1, scope: str = "*:admin") -> dict[str, str]:
    token = make_user_token(user_id=user_id, scope=scope, tenant=TENANT_SLUG)
    return {"Authorization": f"Bearer {token}"}


def _patch_httpx(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    transport = httpx.MockTransport(handler)
    orig_init = httpx.AsyncClient.__init__

    def _patched_init(self: httpx.AsyncClient, *args: object, **kwargs: object) -> None:
        kwargs["transport"] = transport
        orig_init(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched_init)


class TestDiscoveryAuth:
    async def test_non_superadmin_is_403(self, client: Any) -> None:
        assert (await client.get("/api/v1/superadmin/software/repositories")).status_code == 401
        assert (
            await client.get(
                "/api/v1/superadmin/software/repositories",
                headers=_headers(user_id=50, scope="users:read"),
            )
        ).status_code == 403
        # Even with users:admin scope claim, non-global-admin in DB is denied.
        assert (
            await client.get(
                "/api/v1/superadmin/services", headers=_headers(user_id=50, scope="users:admin")
            )
        ).status_code == 403


class TestSoftwareDiscovery:
    async def test_crud_ssrf_encryption_and_github_scan(
        self, client: Any, disc_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_global_admin(disc_db, user_id=1)
        monkeypatch.setattr(
            "services.discovery_service.validate_url",
            lambda url: None if "example" not in url else (_ for _ in ()).throw(ValueError("bad")),
        )

        # Real SSRF rejection on loopback
        import services.url_guard as ug

        monkeypatch.setattr("services.discovery_service.validate_url", ug.validate_url)
        bad = await client.post(
            "/api/v1/superadmin/software/repositories",
            headers=_headers(),
            json={"provider": "github", "url": "http://127.0.0.1/internal/repo"},
        )
        assert bad.status_code == 400

        # Allow github.com DNS resolution in offline test environment
        monkeypatch.setattr("services.discovery_service.validate_url", lambda _url: None)

        created = await client.post(
            "/api/v1/superadmin/software/repositories",
            headers=_headers(),
            json={
                "provider": "github",
                "url": "https://github.com/penguintechinc/waddles",
                "name": "waddles",
                "auth": {"access_token": "ghp_repo_secret"},
            },
        )
        assert created.status_code == 201
        repo = (await created.get_json())["repository"]
        rid = repo["id"]
        assert repo["has_auth"] is True
        assert "ghp_repo_secret" not in str(repo)
        raw_row = disc_db.dal.software_repositories[rid]
        assert "ghp_repo_secret" not in raw_row.auth_encrypted

        # Missing encryption key fails closed with 503
        monkeypatch.delenv("CREDENTIAL_ENCRYPTION_KEY", raising=False)
        no_key = await client.post(
            "/api/v1/superadmin/software/repositories",
            headers=_headers(),
            json={
                "provider": "github",
                "url": "https://github.com/penguintechinc/other",
                "auth": {"access_token": "secret"},
            },
        )
        assert no_key.status_code == 503
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "b" * 64)

        # Mocked GitHub manifest scan
        pkg_json = json.dumps(
            {"dependencies": {"react": "^18.2.0"}, "devDependencies": {"vitest": "^2.0.0"}}
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/package.json"):
                return httpx.Response(
                    200,
                    json={"content": base64.b64encode(pkg_json.encode()).decode()},
                )
            return httpx.Response(404)

        _patch_httpx(monkeypatch, _handler)
        scanned = await client.post(
            f"/api/v1/superadmin/software/repositories/{rid}/scan", headers=_headers()
        )
        assert scanned.status_code == 200
        scan_repo = (await scanned.get_json())["repository"]
        assert scan_repo["status"] == "active"
        assert scan_repo["dependency_count"] == 2

        deps = await client.get(
            f"/api/v1/superadmin/software/repositories/{rid}/dependencies", headers=_headers()
        )
        assert deps.status_code == 200
        assert {d["name"] for d in (await deps.get_json())["dependencies"]} == {"react", "vitest"}

        assert (
            await client.delete(
                f"/api/v1/superadmin/software/repositories/{rid}", headers=_headers()
            )
        ).status_code == 200


class TestServiceDiscovery:
    async def test_crud_refresh_and_refresh_all(
        self, client: Any, disc_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_global_admin(disc_db, user_id=1)

        # Reject cloud metadata IP & embedded credentials
        assert (
            await client.post(
                "/api/v1/superadmin/services",
                headers=_headers(),
                json={"name": "bad-meta", "url": "http://169.254.169.254", "category": "core"},
            )
        ).status_code == 400
        assert (
            await client.post(
                "/api/v1/superadmin/services",
                headers=_headers(),
                json={"name": "bad-cred", "url": "http://u:p@hub-api:8204", "category": "core"},
            )
        ).status_code == 400

        created = await client.post(
            "/api/v1/superadmin/services",
            headers=_headers(),
            json={
                "name": "hub-api",
                "category": "admin",
                "url": "hub-api:8204",
                "port": 8204,
                "protocol": "http",
                "healthEndpoint": "/health",
            },
        )
        assert created.status_code == 201
        sid = (await created.get_json())["service"]["id"]

        _patch_httpx(monkeypatch, lambda _req: httpx.Response(200, json={"status": "ok"}))
        refreshed = await client.post(
            f"/api/v1/superadmin/services/{sid}/refresh", headers=_headers()
        )
        assert refreshed.status_code == 200
        svc_body = (await refreshed.get_json())["service"]
        assert svc_body["status"] == "healthy"
        assert len(svc_body["recentEvents"]) == 1
        assert disc_db.dal(disc_db.dal.service_events.service_id == sid).count() == 1

        all_res = await client.post("/api/v1/superadmin/services/refresh-all", headers=_headers())
        assert all_res.status_code == 200
        all_body = await all_res.get_json()
        assert all_body["refreshed"] == 1
        assert all_body["healthy"] == 1

        assert (
            await client.delete(f"/api/v1/superadmin/services/{sid}", headers=_headers())
        ).status_code == 200
