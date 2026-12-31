"""`blueprints/v1/auth.py` -- the M1 auth group, replacing the old login-only stub.

Standalone Quart app registering only `auth_bp` (mirrors
`test_platform_blueprint.py`'s own pattern) against the `auth_db`
fixture (`tests/conftest.py`) -- real JWTs via `flask_core.auth.
create_jwt_token`, real pydal queries against an in-memory schema, no
mocking of the auth chain itself.

Fail-first proof (executed, not narrated): temporarily removed
`get_current_user_id(request)`'s bearer-token check in `services/
current_user.py` (made it always return `1` regardless of the header) --
`test_set_password_without_token_is_401` went red (200 instead of 401,
an auth bypass); reverted, green again. Separately, temporarily swapped
`RequiresVerificationError` handling in `login()` to fall through to the
generic `except ApiError` branch -- `test_login_unverified_email_is_403_
requires_verification` went red (401 generic "Invalid credentials"
instead of 403 with `requiresVerification: true`, which `AuthContext.jsx`
depends on to route the user to the verification-resend flow); reverted,
green again.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import bcrypt
import pytest
from flask_core.tenancy import DEFAULT_TENANT_SLUG
from quart import Quart
from quart_schema import QuartSchema

from app import bridge_session_cookie_to_bearer
from blueprints.v1.auth import auth_bp
from config import HubAPIConfig
from services import email_verification, oauth_service
from services.global_identity import grant_global_admin_sync
from services.install_state_binding import bound_state
from tests.community_ids import public_id
from tests.conftest import TENANT_SLUG, make_user_token


def _hash(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()


def _test_config() -> HubAPIConfig:
    return HubAPIConfig(
        module_name="hub-api-test",
        module_version="0.0.0-test",
        module_port=8204,
        grpc_port=50204,
        database_url="sqlite:memory",
        database_read_replica_url=None,
        db_pool_size=1,
        db_max_retries=1,
        db_retry_delay=1,
        secret_key="change-me-in-production",
        default_tenant_slug=DEFAULT_TENANT_SLUG,
        posthog_api_key=None,
        posthog_host="https://license.penguintech.io",
        license_server_url="https://license.penguintech.io",
        identity_callback_base_url="http://localhost:8204",
        frontend_origin="http://localhost:5173",
        log_level="INFO",
    )


@pytest.fixture
def app(auth_db: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.register_blueprint(auth_bp)
    quart_app.config["dal"] = auth_db.dal
    quart_app.config["async_dal"] = auth_db
    quart_app.config["HUB_API_CONFIG"] = _test_config()
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


@pytest.fixture
def bridged_app(auth_db: Any) -> Quart:
    """Same as `app` above, plus `app.py`'s cookie->bearer bridge hook.

    Isolated into its own fixture rather than added to `app` directly --
    every other test class in this file authenticates purely via an
    explicit `Authorization` header and should keep proving that path
    works with nothing else in play; only `TestSessionCookieBridgeEndToEnd`
    below needs the hook registered.
    """
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.register_blueprint(auth_bp)
    quart_app.config["dal"] = auth_db.dal
    quart_app.config["async_dal"] = auth_db
    quart_app.config["HUB_API_CONFIG"] = _test_config()
    quart_app.before_request(bridge_session_cookie_to_bearer)
    return quart_app


@pytest.fixture
def bridged_client(bridged_app: Quart) -> Any:
    return bridged_app.test_client()


def _seed_settings(auth_db: Any, **settings: str) -> None:
    for key, value in settings.items():
        auth_db.dal.hub_settings.insert(setting_key=key, setting_value=value)
    auth_db.dal.commit()


def _seed_user(
    auth_db: Any,
    *,
    email: str = "alice@example.com",
    username: str = "alice",
    password: str = "hunter22",
    is_active: bool = True,
    email_verified: bool = True,
    is_super_admin: bool = False,
    is_analytics_consumer: bool = False,
) -> int:
    user_id: int = auth_db.dal.hub_users.insert(
        email=email,
        username=username,
        password_hash=_hash(password),
        is_active=is_active,
        email_verified=email_verified,
        is_analytics_consumer=is_analytics_consumer,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    if is_super_admin:
        grant_global_admin_sync(auth_db.dal, user_id)
    auth_db.dal.commit()
    return user_id


class TestRegister:
    async def test_register_disabled_by_default_is_403(self, client: Any) -> None:
        """No hub_settings rows -- signup_enabled defaults to "not true" -- forbidden."""
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": "new@example.com", "password": "hunter22"},
        )
        assert response.status_code == 403

    async def test_register_success_returns_token_and_user(
        self, client: Any, auth_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Legacy immediate-session signup: only with `waddles.disable-email-verification` ON.

        The enforced (default) path is covered end to end in test_email_verification.py.
        """
        from services import email_verification

        async def kill_switch_on(*_a: Any, **_k: Any) -> bool:
            return False

        monkeypatch.setattr(email_verification, "enforced", kill_switch_on)
        _seed_settings(auth_db, signup_enabled="true", email_configured="true")
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": "new@example.com", "password": "hunter22", "username": "newuser"},
        )
        assert response.status_code == 200
        body = await response.get_json()
        assert body["success"] is True
        assert body["token"]
        assert body["user"]["email"] == "new@example.com"
        assert body["user"]["isSuperAdmin"] is False

    async def test_register_duplicate_email_is_indistinguishable_202(
        self, client: Any, auth_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Existing address: the same 202 a new signup gets (no enumeration), nothing created."""
        monkeypatch.setattr(email_verification, "require_configured", lambda: None)
        sent: list[str] = []

        async def notice(_cfg: Any, *, to_email: str) -> None:
            sent.append(to_email)

        monkeypatch.setattr(email_verification, "send_existing_account_notice", notice)
        _seed_settings(auth_db, signup_enabled="true", email_configured="true")
        _seed_user(auth_db, email="taken@example.com")
        response = await client.post(
            "/api/v1/auth/register",
            json={"email": "taken@example.com", "password": "hunter22"},
        )
        await email_verification.drain_pending_sends(grace_seconds=15)
        assert response.status_code == 202
        assert (await response.get_json())["requiresVerification"] is True
        assert sent == ["taken@example.com"]  # the owner is told; no second account
        assert auth_db.dal(auth_db.dal.hub_users.email == "taken@example.com").count() == 1

    async def test_register_missing_fields_is_400(self, client: Any) -> None:
        """quart-schema @validate_request rejects a body missing required fields."""
        response = await client.post("/api/v1/auth/register", json={"email": "a@b.com"})
        assert response.status_code == 400


class TestLogin:
    async def test_login_success_returns_token(self, client: Any, auth_db: Any) -> None:
        _seed_user(auth_db, email="bob@example.com", password="correcthorse")
        response = await client.post(
            "/api/v1/auth/login", json={"email": "bob@example.com", "password": "correcthorse"}
        )
        assert response.status_code == 200
        body = await response.get_json()
        assert body["token"]
        assert body["user"]["email"] == "bob@example.com"

    async def test_login_wrong_password_is_401(self, client: Any, auth_db: Any) -> None:
        _seed_user(auth_db, email="bob@example.com", password="correcthorse")
        response = await client.post(
            "/api/v1/auth/login", json={"email": "bob@example.com", "password": "wrong"}
        )
        assert response.status_code == 401

    async def test_login_unknown_email_is_401(self, client: Any) -> None:
        """Never reveals whether the account exists -- same 401 as a wrong password."""
        response = await client.post(
            "/api/v1/auth/login", json={"email": "nobody@example.com", "password": "x"}
        )
        assert response.status_code == 401

    async def test_login_inactive_account_is_401(self, client: Any, auth_db: Any) -> None:
        _seed_user(auth_db, email="gone@example.com", password="hunter22", is_active=False)
        response = await client.post(
            "/api/v1/auth/login", json={"email": "gone@example.com", "password": "hunter22"}
        )
        assert response.status_code == 401

    async def test_login_unverified_email_is_403_requires_verification(
        self, client: Any, auth_db: Any
    ) -> None:
        _seed_user(auth_db, email="new@example.com", password="hunter22", email_verified=False)
        response = await client.post(
            "/api/v1/auth/login", json={"email": "new@example.com", "password": "hunter22"}
        )
        assert response.status_code == 403
        body = await response.get_json()
        assert body["requiresVerification"] is True

    async def test_login_analytics_consumer_grants_analytics_read_scope(
        self, client: Any, auth_db: Any
    ) -> None:
        """Analytics module port (M9) -- see `services/auth_service.py::create_session_token`.

        Without this scope grant, no `is_analytics_consumer` user could
        ever satisfy `blueprints/v1/analytics.py`'s platform-overview
        `require_scope("analytics:read")` gate.
        """
        from flask_core.auth import verify_jwt_token

        _seed_user(
            auth_db,
            email="carol@example.com",
            password="hunter22",
            is_analytics_consumer=True,
        )
        response = await client.post(
            "/api/v1/auth/login", json={"email": "carol@example.com", "password": "hunter22"}
        )
        assert response.status_code == 200
        body = await response.get_json()
        payload = verify_jwt_token(body["token"])
        assert payload is not None
        assert "analytics:read" in payload["scope"].split()

    async def test_login_non_consumer_has_no_analytics_read_scope(
        self, client: Any, auth_db: Any
    ) -> None:
        from flask_core.auth import verify_jwt_token

        _seed_user(auth_db, email="dave@example.com", password="hunter22")
        response = await client.post(
            "/api/v1/auth/login", json={"email": "dave@example.com", "password": "hunter22"}
        )
        assert response.status_code == 200
        body = await response.get_json()
        payload = verify_jwt_token(body["token"])
        assert payload is not None
        assert "analytics:read" not in payload["scope"].split()


class TestMe:
    async def test_me_bearer_wins_over_cookie_identity_never_merged(
        self, bridged_client: Any, auth_db: Any
    ) -> None:
        """Adversarial review: cookie for A + bearer for B must yield B's profile AND B's tenant."""
        auth_db.dal.tenants.insert(slug="tenant-a", display_name="A", is_active=True)
        auth_db.dal.commit()
        user_a = _seed_user(auth_db, email="a@example.com", username="usera")
        user_b = _seed_user(auth_db, email="b@example.com", username="userb")
        cookie_a = make_user_token(user_id=user_a, scope="tenant:admin", tenant="tenant-a")
        bearer_b = make_user_token(user_id=user_b, scope="community:read", tenant=TENANT_SLUG)

        response = await bridged_client.get(
            "/api/v1/auth/me",
            headers={"Cookie": f"wb_session={cookie_a}", "Authorization": f"Bearer {bearer_b}"},
        )

        user = (await response.get_json())["user"]
        assert user["email"] == "b@example.com"
        assert user["tenantSlug"] == TENANT_SLUG
        assert user["scopes"] == ["community:read"]

    async def test_me_invalid_bearer_never_borrows_cookie_scopes_for_another_user(
        self, bridged_client: Any, auth_db: Any
    ) -> None:
        user_a = _seed_user(auth_db, email="a2@example.com", username="usera2")
        cookie_a = make_user_token(user_id=user_a, scope="tenant:admin", tenant=TENANT_SLUG)

        response = await bridged_client.get(
            "/api/v1/auth/me",
            headers={"Cookie": f"wb_session={cookie_a}", "Authorization": "Bearer garbage"},
        )

        # Bearer wins the bridge and is invalid: logged out, no identity mixing at all.
        assert (await response.get_json())["user"] is None

    async def test_me_without_token_returns_null_user(self, client: Any) -> None:
        """Matches Node's optionalAuth -- absent token is "logged out", not an error."""
        response = await client.get("/api/v1/auth/me")
        assert response.status_code == 200
        body = await response.get_json()
        assert body == {"success": True, "user": None}

    async def test_me_with_valid_token_returns_user(self, client: Any, auth_db: Any) -> None:
        user_id = _seed_user(auth_db, email="carol@example.com")
        token = make_user_token(user_id=user_id, tenant=TENANT_SLUG)
        response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        body = await response.get_json()
        assert body["user"]["email"] == "carol@example.com"
        assert body["user"]["hasPassword"] is True

    async def test_me_plain_user_scopes_and_tenant_slug(self, client: Any, auth_db: Any) -> None:
        user_id = _seed_user(auth_db, email="plain@example.com")
        token = make_user_token(user_id=user_id, scope="community:read", tenant=TENANT_SLUG)
        response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        user = (await response.get_json())["user"]
        assert user["scopes"] == ["community:read"]
        assert user["tenantSlug"] == TENANT_SLUG

    async def test_me_tenant_admin_has_scope_and_slug(self, client: Any, auth_db: Any) -> None:
        user_id = _seed_user(auth_db, email="ta@example.com")
        token = make_user_token(
            user_id=user_id, scope="tenant:admin community:read", tenant=TENANT_SLUG
        )
        response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        user = (await response.get_json())["user"]
        assert user["scopes"] == ["community:read", "tenant:admin"]
        assert user["tenantSlug"] == TENANT_SLUG

    async def test_me_token_without_scope_claim_gets_empty_scopes(
        self, client: Any, auth_db: Any
    ) -> None:
        user_id = _seed_user(auth_db, email="noscope@example.com")
        token = make_user_token(user_id=user_id, tenant=TENANT_SLUG)
        response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert (await response.get_json())["user"]["scopes"] == []

    async def test_me_unresolvable_tenant_is_null_not_error(
        self, client: Any, auth_db: Any
    ) -> None:
        user_id = _seed_user(auth_db, email="ghost@example.com")
        token = make_user_token(user_id=user_id, scope="tenant:admin", tenant="no-such-tenant")
        response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        user = (await response.get_json())["user"]
        assert user["tenantSlug"] is None
        assert user["scopes"] == ["tenant:admin"]

    async def test_me_inactive_tenant_slug_not_disclosed(self, client: Any, auth_db: Any) -> None:
        auth_db.dal.tenants.insert(slug="dormant-corp", display_name="Dormant", is_active=False)
        auth_db.dal.commit()
        user_id = _seed_user(auth_db, email="dormant@example.com")
        token = make_user_token(user_id=user_id, scope="tenant:admin", tenant="dormant-corp")
        response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert (await response.get_json())["user"]["tenantSlug"] is None

    async def test_me_exact_user_field_set(self, client: Any, auth_db: Any) -> None:
        """Regression: any extra/missing field on the /auth/me user object fails loudly."""
        user_id = _seed_user(auth_db, email="shape@example.com")
        token = make_user_token(user_id=user_id, scope="tenant:admin", tenant=TENANT_SLUG)
        response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        body = await response.get_json()
        assert set(body) == {"success", "user"}
        assert set(body["user"]) == {
            "id",
            "email",
            "username",
            "avatarUrl",
            "isSuperAdmin",
            "isVendor",
            "isAnalyticsConsumer",
            "hasPassword",
            "linkedPlatforms",
            "roles",
            "communities",
            "scopes",
            "tenantSlug",
            "isVerified",
            "canCreateCommunity",
        }


def _seed_member_community(
    auth_db: Any, user_id: int, name: str, *, tier: int | None = None, released: bool = False
) -> int:
    """Seed a community with `user_id` as an active member; optionally an allocation row."""
    from services.schema import bind_community_tier_tables

    dal = auth_db.dal
    bind_community_tier_tables(dal, migrate=True)
    tenant = dal(dal.tenants.slug == TENANT_SLUG).select().first()
    cid: int = dal.communities.insert(
        name=name,
        display_name=name,
        tenant_id=tenant.id,
        is_active=True,
        public_id=str(uuid.uuid4()),
    )
    dal.community_members.insert(community_id=cid, user_id=str(user_id), is_active=True)
    if tier is not None:
        now = datetime.now(UTC)
        dal.community_tier_allocations.insert(
            public_id=f"00000000-0000-0000-0000-{cid:012d}",
            tenant_id=tenant.id,
            community_id=cid,
            tier_code=tier,
            source_code=1,
            allocated_at=now,
            released_at=now if released else None,
            last_active_at=now,
            created_at=now,
            updated_at=now,
        )
    dal.commit()
    return cid


async def _me_communities(client: Any, user_id: int) -> dict[str, Any]:
    token = make_user_token(user_id=user_id, scope="tenant:admin", tenant=TENANT_SLUG)
    response = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    body = await response.get_json()
    return {c["name"]: c for c in body["user"]["communities"]}


class TestMeCommunityLicenseTier:
    async def test_tiers_free_premium_unknown_released_and_exact_fields(
        self, client: Any, auth_db: Any
    ) -> None:
        uid = _seed_user(auth_db, email="t1@example.com", username="t1")
        _seed_member_community(auth_db, uid, "free-c")
        _seed_member_community(auth_db, uid, "pro-c", tier=2)
        # An unknown stored code (the old 3 / Enterprise, or garbage) displays as Free (1).
        _seed_member_community(auth_db, uid, "legacy3-c", tier=3)
        _seed_member_community(auth_db, uid, "garbage-c", tier=99)
        _seed_member_community(auth_db, uid, "released-c", tier=2, released=True)
        comms = await _me_communities(client, uid)
        assert {k: v["licenseTier"] for k, v in comms.items()} == {
            "free-c": 1,
            "pro-c": 2,
            "legacy3-c": 1,
            "garbage-c": 1,
            "released-c": 1,
        }
        assert set(comms["pro-c"]) == {
            "id",
            "name",
            "displayName",
            "role",
            "roleId",
            "scopes",
            "licenseTier",
        }

    async def test_me_community_id_is_the_public_uuid(self, client: Any, auth_db: Any) -> None:
        """`user.communities[].id` is `communities.public_id` (UUID), never the numeric id."""
        uid = _seed_user(auth_db, email="u1@example.com", username="u1")
        cid = _seed_member_community(auth_db, uid, "uuid-c")
        comms = await _me_communities(client, uid)
        exposed = comms["uuid-c"]["id"]
        assert isinstance(exposed, str)
        assert exposed == public_id(auth_db, cid)
        assert str(uuid.UUID(exposed)) == exposed
        assert exposed != str(cid)

    async def test_tiers_do_not_leak_between_users(self, client: Any, auth_db: Any) -> None:
        a = _seed_user(auth_db, email="a@example.com", username="a")
        b = _seed_user(auth_db, email="b@example.com", username="b")
        _seed_member_community(auth_db, a, "a-pro", tier=2)
        _seed_member_community(auth_db, b, "b-free")
        assert set(await _me_communities(client, a)) == {"a-pro"}
        comms_b = await _me_communities(client, b)
        assert set(comms_b) == {"b-free"}
        assert comms_b["b-free"]["licenseTier"] == 1

    async def test_tier_lookup_is_one_batched_query(self, client: Any, auth_db: Any) -> None:
        uid = _seed_user(auth_db, email="q@example.com", username="q")
        for i in range(5):
            _seed_member_community(auth_db, uid, f"c{i}", tier=2)
        calls: list[str] = []
        original = auth_db.select_async

        async def spy(query: Any, *fields: Any, **kw: Any) -> Any:
            if any(getattr(f, "tablename", "") == "community_tier_allocations" for f in fields):
                calls.append("alloc")
            return await original(query, *fields, **kw)

        auth_db.select_async = spy
        try:
            comms = await _me_communities(client, uid)
        finally:
            del auth_db.select_async
        assert len(comms) == 5
        assert calls == ["alloc"]

    async def test_lookup_error_fails_safe_to_free(
        self, client: Any, auth_db: Any, monkeypatch: Any
    ) -> None:
        uid = _seed_user(auth_db, email="e@example.com", username="e")
        _seed_member_community(auth_db, uid, "pro-c", tier=2)

        def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("db down")

        monkeypatch.setattr("services.schema.bind_community_tier_tables", boom)
        comms = await _me_communities(client, uid)
        assert comms["pro-c"]["licenseTier"] == 1

    async def test_lookup_error_increments_failure_counter(
        self, client: Any, auth_db: Any, monkeypatch: Any
    ) -> None:
        uid = _seed_user(auth_db, email="m@example.com", username="m")
        _seed_member_community(auth_db, uid, "pro-c", tier=2)
        added: list[tuple[int, dict[str, str]]] = []

        class Recorder:
            def add(self, n: int, attrs: dict[str, str]) -> None:
                added.append((n, attrs))

        def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("db down")

        monkeypatch.setattr("services.schema.bind_community_tier_tables", boom)
        monkeypatch.setattr("services.auth_service._TIER_LOOKUP_FAILED", Recorder())
        await _me_communities(client, uid)
        assert added == [(1, {"error_type": "RuntimeError"})]

    async def test_allocation_from_another_tenant_is_ignored(
        self, client: Any, auth_db: Any
    ) -> None:
        """An allocation row whose tenant differs from the community's own tenant never shows."""
        uid = _seed_user(auth_db, email="x@example.com", username="x")
        _seed_member_community(auth_db, uid, "pro-c", tier=2)
        dal = auth_db.dal
        dal(dal.community_tier_allocations.id > 0).update(tenant_id=987654)
        dal.commit()
        assert (await _me_communities(client, uid))["pro-c"]["licenseTier"] == 1

    async def test_large_id_list_is_chunked(self, auth_db: Any, monkeypatch: Any) -> None:
        from services import auth_service
        from services.schema import bind_community_tier_tables

        bind_community_tier_tables(auth_db.dal, migrate=True)
        auth_db.dal(auth_db.dal.community_tier_allocations).count()
        monkeypatch.setattr(auth_service, "_TIER_LOOKUP_CHUNK", 2)
        queries = 0
        original = auth_db.select_async

        async def spy(query: Any, *fields: Any, **kw: Any) -> Any:
            nonlocal queries
            queries += 1
            return await original(query, *fields, **kw)

        monkeypatch.setattr(auth_db, "select_async", spy, raising=False)
        out = await auth_service._community_tier_codes(auth_db, auth_db.dal, [1, 2, 3, 4, 5])
        assert out == {} and queries == 3

    @staticmethod
    def _community(auth_db: Any, name: str, *, tenant: bool = True) -> int:
        dal = auth_db.dal
        tenant_row = dal(dal.tenants.slug == TENANT_SLUG).select().first()
        cid: int = dal.communities.insert(
            name=name,
            display_name=name,
            platform="discord",
            is_active=True,
            tenant_id=tenant_row.id if tenant else None,
            public_id=str(uuid.uuid4()),
        )
        dal.commit()
        return cid

    @staticmethod
    def _role(auth_db: Any, cid: int, name: str, kind: int, scopes: list[str]) -> Any:
        dal = auth_db.dal
        rid = dal.community_roles.insert(
            community_id=cid, name=name, role_kind=kind, base_claims={"scopes": scopes}
        )
        dal.commit()
        return dal.community_roles[rid]

    @staticmethod
    def _join(auth_db: Any, cid: int, user_id: int, role: Any = None, **extra: Any) -> None:
        auth_db.dal.community_members.insert(
            community_id=cid,
            user_id=str(user_id),
            is_active=True,
            community_role_id=role.id if role is not None else None,
            **extra,
        )
        auth_db.dal.commit()

    async def test_me_role_and_scopes_come_from_the_role_row(
        self, client: Any, auth_db: Any
    ) -> None:
        """role/roleId/scopes derive from community_roles, never from community_members.role."""
        from services.scope_registry import all_scopes

        uid = _seed_user(auth_db, email="r@example.com", username="r1")
        admin_c = self._community(auth_db, "admin-c")
        custom_c = self._community(auth_db, "custom-c")
        bare_c = self._community(auth_db, "bare-c")
        admin_role = self._role(auth_db, admin_c, "boss", 1, [])
        custom_role = self._role(auth_db, custom_c, "vip", 0, ["community:read", "a:b"])
        self._join(auth_db, admin_c, uid, admin_role)
        self._join(auth_db, custom_c, uid, custom_role)
        self._join(auth_db, bare_c, uid)  # no role row: stored string must not grant anything
        comms = await _me_communities(client, uid)
        assert comms["admin-c"]["role"] == "boss"
        assert comms["admin-c"]["roleId"] == str(admin_role.public_id)
        assert comms["admin-c"]["scopes"] == sorted(all_scopes())
        assert comms["custom-c"]["role"] == "vip"
        assert comms["custom-c"]["scopes"] == ["a:b", "community:read"]
        assert comms["bare-c"]["role"] == "member"
        assert comms["bare-c"]["roleId"] is None
        assert comms["bare-c"]["scopes"] == []

    async def test_me_excludes_banned_memberships(self, client: Any, auth_db: Any) -> None:
        from services.membership_state import MembershipState

        uid = _seed_user(auth_db, email="b@example.com", username="b1")
        ok_c = self._community(auth_db, "ok-c")
        banned_c = self._community(auth_db, "banned-c")
        self._join(auth_db, ok_c, uid)
        self._join(auth_db, banned_c, uid, membership_state=MembershipState.BANNED)
        assert set(await _me_communities(client, uid)) == {"ok-c"}

    async def test_me_tenant_admin_and_global_admin_hold_the_full_registry(
        self, client: Any, auth_db: Any
    ) -> None:
        from services.scope_registry import all_scopes

        dal = auth_db.dal
        tenant_id = dal(dal.tenants.slug == TENANT_SLUG).select().first().id
        tadmin = _seed_user(auth_db, email="ta@example.com", username="ta")
        dal.tenant_admins.insert(tenant_id=tenant_id, user_id=tadmin, role="admin")
        dal.commit()
        cid = self._community(auth_db, "t-c")
        self._join(auth_db, cid, tadmin)  # plain member without a role row
        assert (await _me_communities(client, tadmin))["t-c"]["scopes"] == sorted(all_scopes())
        gadmin = _seed_user(auth_db, email="ga@example.com", username="ga")
        grant_global_admin_sync(dal, gadmin)
        self._join(auth_db, cid, gadmin)
        assert (await _me_communities(client, gadmin))["t-c"]["scopes"] == sorted(all_scopes())
        plain = _seed_user(auth_db, email="pl@example.com", username="pl")
        self._join(auth_db, cid, plain)
        assert (await _me_communities(client, plain))["t-c"]["scopes"] == []


class TestSetPassword:
    async def test_set_password_without_token_is_401(self, client: Any) -> None:
        """The representative auth-bypass check: no bearer token, no access."""
        response = await client.post(
            "/api/v1/auth/password", json={"newPassword": "newpassword123"}
        )
        assert response.status_code == 401

    async def test_set_password_wrong_current_password_is_401(
        self, client: Any, auth_db: Any
    ) -> None:
        user_id = _seed_user(auth_db, password="original1")
        token = make_user_token(user_id=user_id, tenant=TENANT_SLUG)
        response = await client.post(
            "/api/v1/auth/password",
            headers={"Authorization": f"Bearer {token}"},
            json={"currentPassword": "wrongpass", "newPassword": "newpassword123"},
        )
        assert response.status_code == 401

    async def test_set_password_success(self, client: Any, auth_db: Any) -> None:
        user_id = _seed_user(auth_db, password="original1")
        token = make_user_token(user_id=user_id, tenant=TENANT_SLUG)
        response = await client.post(
            "/api/v1/auth/password",
            headers={"Authorization": f"Bearer {token}"},
            json={"currentPassword": "original1", "newPassword": "newpassword123"},
        )
        assert response.status_code == 200


class TestLogout:
    async def test_logout_always_returns_success(self, client: Any) -> None:
        """No token present -- matches Node's logout(), a no-op success, never an error."""
        response = await client.post("/api/v1/auth/logout")
        assert response.status_code == 200
        body = await response.get_json()
        assert body == {"success": True}


class TestRefresh:
    async def test_refresh_without_token_is_400(self, client: Any) -> None:
        response = await client.post("/api/v1/auth/refresh")
        assert response.status_code == 400

    async def test_refresh_valid_session_returns_new_token(self, client: Any, auth_db: Any) -> None:
        """The refresh cookie `login` set rides in the client's jar; no Authorization header."""
        _seed_user(auth_db, email="rita@example.com", password="correcthorse")
        login = await client.post(
            "/api/v1/auth/login", json={"email": "rita@example.com", "password": "correcthorse"}
        )
        token = (await login.get_json())["token"]
        response = await client.post("/api/v1/auth/refresh")
        assert response.status_code == 200
        body = await response.get_json()
        assert body["token"] and body["token"] != token

    async def test_an_access_token_is_not_a_refresh_credential(
        self, client: Any, auth_db: Any
    ) -> None:
        """The old contract refreshed from the (long-lived) access token; that door is closed."""
        user_id = _seed_user(auth_db)
        token = make_user_token(user_id=user_id, tenant=TENANT_SLUG)
        response = await client.post(
            "/api/v1/auth/refresh", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 400  # no refresh cookie -> "Refresh token required"


class TestSessionCookie:
    """security.md C4 fix -- the session JWT is no longer localStorage-only.

    Every token-issuing route also sets the `wb_session` HttpOnly cookie
    (`services/session_cookie.py`); `logout` clears it. The cookie-as-
    bearer-token bridge (`app.py`'s `before_request` hook) is NOT exercised
    here -- this file's `app` fixture registers only `auth_bp`, not the
    full `create_app()` -- see `tests/test_app_factory.py::
    TestSessionCookieBridgesToBearerAuth` for that end-to-end path.
    """

    @staticmethod
    def _cookie_attrs(response: Any, name: str = "wb_session") -> str:
        for raw in response.headers.getlist("Set-Cookie"):
            if raw.startswith(f"{name}="):
                return raw
        raise AssertionError(f"{name} cookie not set")

    async def test_login_sets_httponly_secure_samesite_lax_cookie(
        self, client: Any, auth_db: Any
    ) -> None:
        _seed_user(auth_db, email="dana@example.com", password="correcthorse")
        response = await client.post(
            "/api/v1/auth/login",
            json={"email": "dana@example.com", "password": "correcthorse"},
        )
        assert response.status_code == 200
        cookie = self._cookie_attrs(response)
        assert "HttpOnly" in cookie
        assert "Secure" in cookie
        assert "SameSite=Lax" in cookie
        assert "Path=/" in cookie
        body = await response.get_json()
        # Cookie value carries the same session JWT the body still returns
        # (see services/session_cookie.py's docstring for why the body
        # field is kept rather than ripped out of the wire contract).
        assert body["token"] in cookie

    async def test_refresh_rotates_both_cookies(self, client: Any, auth_db: Any) -> None:
        _seed_user(auth_db, email="ria@example.com", password="correcthorse")
        login = await client.post(
            "/api/v1/auth/login", json={"email": "ria@example.com", "password": "correcthorse"}
        )
        old_access = (await login.get_json())["token"]
        old_refresh = self._cookie_attrs(login, "wb_refresh")
        response = await client.post("/api/v1/auth/refresh")
        assert response.status_code == 200
        body = await response.get_json()
        cookie = self._cookie_attrs(response)
        assert body["token"] in cookie
        assert old_access not in cookie
        assert self._cookie_attrs(response, "wb_refresh") != old_refresh

    async def test_logout_clears_the_cookie(self, client: Any) -> None:
        response = await client.post("/api/v1/auth/logout")
        assert response.status_code == 200
        cookie = self._cookie_attrs(response)
        # delete_cookie() -- empty value, immediately-expired Max-Age.
        assert cookie.startswith("wb_session=;") or "wb_session=" in cookie.split(";")[0]
        assert "Max-Age=0" in cookie or "expires=" in cookie.lower()


class TestTenantLoginInfo:
    async def test_unknown_tenant_is_404(self, client: Any) -> None:
        response = await client.get("/api/v1/auth/tenant/no-such-tenant")
        assert response.status_code == 404

    async def test_known_tenant_returns_info(self, client: Any) -> None:
        response = await client.get(f"/api/v1/auth/tenant/{TENANT_SLUG}")
        assert response.status_code == 200
        body = await response.get_json()
        assert body["tenant"]["slug"] == TENANT_SLUG


class TestLegacyLinkOAuth:
    async def test_legacy_link_oauth_is_501(self, client: Any) -> None:
        """Dead code under the unified session model -- see blueprints/v1/auth.py docstring."""
        response = await client.post("/api/v1/auth/link-oauth")
        assert response.status_code == 501


def _patch_oauth_callback(monkeypatch: Any, token: str) -> None:
    """Stub `oauth_service.oauth_callback` -- avoids real network calls to Discord."""

    async def fake_oauth_callback(
        async_dal: Any,
        dal: Any,
        cfg: Any,
        *,
        platform: str,
        code: str,
        state: str,
        callback_base_url: str,
        binding_nonce: str | None = None,
    ) -> str:
        return token

    monkeypatch.setattr(oauth_service, "oauth_callback", fake_oauth_callback)


class TestOAuthExchangeCodeHandoff:
    """Security hotfix: `oauth_callback` must never put the session JWT in a redirect URL.

    Query strings leak into proxy/access logs, browser history, and the
    `Referer` header of any outbound request the callback landing page
    happens to make -- see `blueprints/v1/auth.py::oauth_callback`'s
    docstring and `hub_api/PORTING.md` Gotcha #8.

    Fail-first proof (executed, not narrated): temporarily reverted
    `oauth_callback`'s final line to its original
    `redirect(f"{frontend_origin}/auth/callback?token={token}")` shape --
    `test_callback_redirect_never_contains_the_jwt` went red (the raw JWT
    appeared verbatim in the redirect's `Location` header); reverted,
    green again.
    """

    async def test_provider_error_redirects_without_calling_the_service(
        self, client: Any, monkeypatch: Any
    ) -> None:
        called = False

        async def fail_if_called(*args: Any, **kwargs: Any) -> str:
            nonlocal called
            called = True
            return "unreachable"

        monkeypatch.setattr(oauth_service, "oauth_callback", fail_if_called)
        response = await client.get(
            "/api/v1/auth/oauth/discord/callback",
            query_string={"error": "access_denied"},
        )
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/login?error=oauth_denied")
        assert not called

    async def test_missing_code_or_state_redirects_to_login(self, client: Any) -> None:
        response = await client.get("/api/v1/auth/oauth/discord/callback")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/login?error=oauth_failed")

    async def test_service_api_error_redirects_to_login_without_minting_a_code(
        self, client: Any, monkeypatch: Any
    ) -> None:
        from services.errors import bad_request

        async def fake_oauth_callback_raises(*args: Any, **kwargs: Any) -> str:
            raise bad_request("Invalid or expired OAuth state")

        monkeypatch.setattr(oauth_service, "oauth_callback", fake_oauth_callback_raises)
        response = await client.get(
            "/api/v1/auth/oauth/discord/callback",
            query_string={"code": "platform-auth-code", "state": "s"},
        )
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/login?error=oauth_failed")

    async def test_callback_redirect_never_contains_the_jwt(
        self, client: Any, monkeypatch: Any
    ) -> None:
        _patch_oauth_callback(monkeypatch, token="super-secret-session-jwt")
        response = await client.get(
            "/api/v1/auth/oauth/discord/callback",
            query_string={"code": "platform-auth-code", "state": "s"},
        )
        assert response.status_code == 302
        location = response.headers["Location"]
        assert "token=" not in location
        assert "super-secret-session-jwt" not in location
        assert "code=" in location

    async def test_callback_then_exchange_returns_the_real_jwt(
        self, client: Any, monkeypatch: Any
    ) -> None:
        _patch_oauth_callback(monkeypatch, token="real-jwt-value")
        callback_response = await client.get(
            "/api/v1/auth/oauth/discord/callback",
            query_string={"code": "platform-auth-code", "state": "s"},
        )
        code = callback_response.headers["Location"].split("code=")[1]

        exchange_response = await client.post("/api/v1/auth/exchange", json={"code": code})
        assert exchange_response.status_code == 200
        body = await exchange_response.get_json()
        assert body == {"success": True, "token": "real-jwt-value"}

    async def test_exchange_also_sets_the_httponly_session_cookie(
        self, client: Any, monkeypatch: Any
    ) -> None:
        """security.md C4: `/exchange` must also deliver the cookie, not just the body.

        The frontend no longer persists the session JWT to localStorage,
        so the OAuth flow's `/exchange` response has to carry it as the
        HttpOnly cookie too.
        """
        _patch_oauth_callback(monkeypatch, token="cookie-jwt-value")
        callback_response = await client.get(
            "/api/v1/auth/oauth/discord/callback",
            query_string={"code": "platform-auth-code", "state": "s"},
        )
        code = callback_response.headers["Location"].split("code=")[1]

        exchange_response = await client.post("/api/v1/auth/exchange", json={"code": code})
        cookies = [
            raw
            for raw in exchange_response.headers.getlist("Set-Cookie")
            if raw.startswith("wb_session=")
        ]
        assert len(cookies) == 1
        assert "cookie-jwt-value" in cookies[0]
        assert "HttpOnly" in cookies[0]
        assert "Secure" in cookies[0]
        assert "SameSite=Lax" in cookies[0]

    async def test_exchange_code_is_single_use(self, client: Any, monkeypatch: Any) -> None:
        _patch_oauth_callback(monkeypatch, token="one-time-jwt")
        callback_response = await client.get(
            "/api/v1/auth/oauth/discord/callback",
            query_string={"code": "platform-auth-code", "state": "s"},
        )
        code = callback_response.headers["Location"].split("code=")[1]

        first = await client.post("/api/v1/auth/exchange", json={"code": code})
        assert first.status_code == 200

        second = await client.post("/api/v1/auth/exchange", json={"code": code})
        assert second.status_code == 400

    async def test_unknown_exchange_code_is_rejected(self, client: Any) -> None:
        response = await client.post("/api/v1/auth/exchange", json={"code": "never-issued-code"})
        assert response.status_code == 400

    async def test_expired_exchange_code_is_rejected(self, client: Any, auth_db: Any) -> None:
        code = bound_state("expired-exchange-code", "n")
        auth_db.dal.hub_oauth_exchange_codes.insert(
            code=code,
            token="whatever-it-was",
            platform="discord",
            used=False,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
            created_at=datetime.now(UTC) - timedelta(minutes=2),
        )
        auth_db.dal.commit()
        response = await client.post(
            "/api/v1/auth/exchange",
            json={"code": code},
            headers={"Cookie": f"{oauth_service.EXCHANGE_BINDING_COOKIE}=n"},
        )
        assert response.status_code == 400
        assert "invalid_or_expired_state" in await response.get_data(as_text=True)


class TestSessionCookieBridgeEndToEnd:
    """Full round-trip proof of security.md's C4 fix, browser-SPA-shaped.

    Login purely through the wire contract the frontend actually uses --
    the session JWT is read only from the cookie the server set, an
    `Authorization` header is never sent by hand -- see `bridged_client`'s
    own docstring for why this needs its own app/client fixtures rather
    than the file's default `app`/`client`.
    """

    async def test_login_then_me_authenticates_via_cookie_alone(
        self, bridged_client: Any, auth_db: Any
    ) -> None:
        _seed_user(auth_db, email="frank@example.com", password="correcthorse")
        login_response = await bridged_client.post(
            "/api/v1/auth/login",
            json={"email": "frank@example.com", "password": "correcthorse"},
        )
        assert login_response.status_code == 200

        # No Authorization header set below -- only whatever cookie jar
        # `bridged_client` already carries from the login response above.
        me_response = await bridged_client.get("/api/v1/auth/me")
        assert me_response.status_code == 200
        body = await me_response.get_json()
        assert body["user"]["email"] == "frank@example.com"

    async def test_logout_then_me_is_unauthenticated_again(
        self, bridged_client: Any, auth_db: Any
    ) -> None:
        _seed_user(auth_db, email="grace@example.com", password="correcthorse")
        await bridged_client.post(
            "/api/v1/auth/login",
            json={"email": "grace@example.com", "password": "correcthorse"},
        )
        await bridged_client.post("/api/v1/auth/logout")

        me_response = await bridged_client.get("/api/v1/auth/me")
        body = await me_response.get_json()
        assert body["user"] is None
