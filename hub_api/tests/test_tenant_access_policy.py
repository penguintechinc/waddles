"""Tests for per-tenant access policy: community self-create & registration restrictions."""

# ruff: noqa: F811 - reused fixtures re-declared as args

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from flask_core.auth import (
    DEFAULT_TENANT_SLUG,
    SCOPE_COMMUNITIES_CREATE,
    SCOPE_TENANT_ACCESS_POLICY_WRITE,
    SCOPE_TENANT_SIGNUP_DOMAINS_WRITE,
    verify_jwt_token,
)
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.auth import auth_bp
from blueprints.v1.public import public_bp, signup_settings_alias_bp
from blueprints.v1.tenant import tenant_bp
from services import auth_service, oauth_service, public_service
from services import tenant_access_policy as tap
from services.errors import ApiError
from tests.conftest import TENANT_SLUG, make_user_token
from tests.test_dsar_email_sender import make_sink, pki  # noqa: F401 - fixtures
from tests.test_email_verification import (  # noqa: F401 - fixtures + helpers
    _seed_settings,
    _test_config,
    kill_switch_off,
    no_smtp_env,
    smtp,
)

ADMIN_POLICY = f"tenant:admin {SCOPE_TENANT_ACCESS_POLICY_WRITE}"
ADMIN_DOMAINS = f"tenant:admin {SCOPE_TENANT_SIGNUP_DOMAINS_WRITE}"
URL = f"/api/v1/tenant/{TENANT_SLUG}/access-policy"
GUILD_1 = "123456789012345678"
GUILD_2 = "234567890123456789"
CLAN_1 = "345678901234567890"
CLAN_OTHER = "999999999999999999"
_RealAsyncClient = httpx.AsyncClient


def _hdr(scope: str, tenant: str = TENANT_SLUG, user_id: int = 1) -> dict[str, str]:
    tok = make_user_token(user_id=user_id, scope=scope, tenant=tenant)
    return {"Authorization": f"Bearer {tok}"}


def _ensure_tenant(db: Any, slug: str) -> int:
    dal = db.dal
    row = dal(dal.tenants.slug == slug).select().first()
    if row is not None:
        return int(row.id)
    tid = int(dal.tenants.insert(slug=slug, display_name=slug, is_active=True))
    dal.commit()
    return tid


def _open_local_signup(db: Any) -> None:
    _seed_settings(db, signup_enabled="true", email_configured="true")


def _discord_user(
    ident: str = "1001",
    *,
    email: str | None = None,
    email_verified: bool = True,
    guild_ids: frozenset[str] | None = None,
    primary_guild_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": ident,
        "username": f"user{ident}",
        "email": f"user{ident}@example.com" if email is None else email,
        "email_verified": email_verified,
        "avatar_url": None,
        "guild_ids": guild_ids,
        "primary_guild_id": primary_guild_id,
    }


def _patch_discord_http(
    monkeypatch: pytest.MonkeyPatch,
    *,
    token_scope: str = "identify email guilds",
    user_payload: dict[str, Any],
    guild_pages: list[tuple[int, Any]] | None = None,
) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    pages = list(guild_pages or [(200, [])])
    page_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal page_idx
        seen.append(request)
        if request.url.path == "/api/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "scope": token_scope})
        if request.url.path == "/api/users/@me":
            return httpx.Response(200, json=user_payload)
        if request.url.path == "/api/users/@me/guilds":
            status, payload = pages[min(page_idx, len(pages) - 1)]
            page_idx += 1
            return httpx.Response(status, json=payload)
        return httpx.Response(404)

    def factory(*a: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(handler)
        return _RealAsyncClient(*a, **kw)

    monkeypatch.setattr(oauth_service.httpx, "AsyncClient", factory)
    return seen


class TestValidationAndService:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("allow_all", tap.RegistrationMode.ALLOW_ALL),
            ("email_domains", tap.RegistrationMode.EMAIL_DOMAINS),
            ("discord_members", tap.RegistrationMode.DISCORD_MEMBERS),
            ("disabled", tap.RegistrationMode.DISABLED),
        ],
    )
    def test_parse_registration_mode_name(self, raw: str, expected: tap.RegistrationMode) -> None:
        assert tap.parse_registration_mode_name(raw) is expected

    def test_parse_registration_mode_unknown_raises_400(self) -> None:
        with pytest.raises(ApiError) as err:
            tap.parse_registration_mode_name("magic")
        assert err.value.status_code == 400

    def test_invalid_stored_mode_falls_back_to_allow_all(self) -> None:
        assert tap._parse_stored_mode("not-a-code") is tap.RegistrationMode.ALLOW_ALL
        assert tap._parse_stored_mode("") is tap.RegistrationMode.ALLOW_ALL

    def test_snowflake_validation_and_dedup(self) -> None:
        assert tap.normalize_discord_snowflakes(
            [f" {GUILD_1}, {GUILD_2} ", GUILD_1, ""], field_label="Discord server ID"
        ) == [GUILD_1, GUILD_2]
        assert tap.parse_stored_snowflakes(f"{GUILD_1},bad,{GUILD_2},") == (GUILD_1, GUILD_2)
        for bad in ("abc", "12345", "1" * 21):
            with pytest.raises(ApiError) as err:
                tap.normalize_discord_snowflakes([bad], field_label="Discord server ID")
            assert err.value.status_code == 400
        too_many = [str(10**17 + i) for i in range(51)]
        with pytest.raises(ApiError) as err:
            tap.normalize_discord_snowflakes(too_many, field_label="Discord server ID")
        assert err.value.status_code == 400

    async def test_legacy_signup_domains_maps_to_email_domains_mode(self, auth_db: Any) -> None:
        tid = _ensure_tenant(auth_db, DEFAULT_TENANT_SLUG)
        await tap._upsert_setting(
            auth_db,
            auth_db.dal,
            tenant_id=tid,
            key=tap.KEY_SIGNUP_ALLOWED_DOMAINS,
            value="acme.test",
        )
        policy = await tap.get_tenant_access_policy(auth_db, auth_db.dal, tenant_id=tid)
        assert policy.registration_mode is tap.RegistrationMode.EMAIL_DOMAINS
        assert policy.allowed_domains == ("acme.test",)
        assert policy.allow_verified_community_creation is True

    async def test_missing_tenant_defaults_open(self, auth_db: Any) -> None:
        policy = await tap.resolve_tenant_access_policy(
            auth_db, auth_db.dal, tenant_slug="does-not-exist"
        )
        assert policy.allow_verified_community_creation is True
        assert policy.registration_mode is tap.RegistrationMode.ALLOW_ALL

    async def test_update_cross_field_validation_and_mode_cleanup(self, auth_db: Any) -> None:
        tid = _ensure_tenant(auth_db, DEFAULT_TENANT_SLUG)
        with pytest.raises(ApiError) as err:
            await tap.update_tenant_access_policy(
                auth_db, auth_db.dal, tenant_id=tid, registration_mode="email_domains"
            )
        assert err.value.status_code == 400

        with pytest.raises(ApiError) as err:
            await tap.update_tenant_access_policy(
                auth_db, auth_db.dal, tenant_id=tid, registration_mode="discord_members"
            )
        assert err.value.status_code == 400

        # Switching modes clears the prior mode's lists so email_verification stays consistent.
        p1 = await tap.update_tenant_access_policy(
            auth_db,
            auth_db.dal,
            tenant_id=tid,
            registration_mode="email_domains",
            allowed_domains=["acme.test"],
        )
        assert p1.mode_name == "email_domains" and p1.allowed_domains == ("acme.test",)

        p2 = await tap.update_tenant_access_policy(
            auth_db,
            auth_db.dal,
            tenant_id=tid,
            registration_mode="discord_members",
            discord_guild_ids=[GUILD_1],
            discord_clan_ids=[CLAN_1],
        )
        assert p2.mode_name == "discord_members"
        assert p2.allowed_domains == ()
        assert p2.discord_guild_ids == (GUILD_1,)
        assert p2.discord_clan_ids == (CLAN_1,)

        p3 = await tap.update_tenant_access_policy(
            auth_db, auth_db.dal, tenant_id=tid, registration_mode="disabled"
        )
        assert p3.mode_name == "disabled"
        assert p3.discord_guild_ids == ()
        assert p3.discord_clan_ids == ()

    async def test_is_user_verified_checks_inactive_missing_email_oauth_sso(
        self, auth_db: Any
    ) -> None:
        dal = auth_db.dal
        assert not await tap.is_user_verified(auth_db, dal, user_id=99999)
        inactive = int(
            dal.hub_users.insert(
                email="off@example.com", username="off", is_active=False, email_verified=True
            )
        )
        dal.commit()
        assert not await tap.is_user_verified(auth_db, dal, user_id=inactive)


class TestTenantAccessPolicyBlueprint:
    @pytest.fixture
    def client(self, tenant_admin_db: Any) -> Any:
        app = Quart(__name__)
        QuartSchema(app)
        app.register_blueprint(tenant_bp)
        app.config["dal"] = tenant_admin_db.dal
        app.config["async_dal"] = tenant_admin_db
        return app.test_client()

    async def test_get_defaults_and_put_updates_all_fields(self, client: Any) -> None:
        res = await client.get(URL, headers=_hdr("tenant:admin"))
        assert res.status_code == 200
        body = await res.get_json()
        assert body["allowVerifiedCommunityCreation"] is True
        assert body["registrationMode"] == "allow_all"
        assert body["registrationModeCode"] == 1

        updated = await client.put(
            URL,
            json={
                "allowVerifiedCommunityCreation": False,
                "registrationMode": "discord_members",
                "discordGuildIds": [GUILD_1],
                "discordClanIds": [CLAN_1],
            },
            headers=_hdr(ADMIN_POLICY),
        )
        assert updated.status_code == 200
        ubody = await updated.get_json()
        assert ubody["allowVerifiedCommunityCreation"] is False
        assert ubody["registrationMode"] == "discord_members"
        assert ubody["registrationModeCode"] == 3
        assert ubody["discordGuildIds"] == [GUILD_1]
        assert ubody["discordClanIds"] == [CLAN_1]

    @pytest.mark.parametrize("scope", ["tenant:admin", "tenant:read", "tenant:write"])
    async def test_put_without_access_policy_write_scope_is_403(
        self, client: Any, scope: str
    ) -> None:
        res = await client.put(
            URL, json={"allowVerifiedCommunityCreation": False}, headers=_hdr(scope)
        )
        assert res.status_code == 403

    async def test_tenant_mismatch_is_403(self, client: Any, tenant_admin_db: Any) -> None:
        _ensure_tenant(tenant_admin_db, "other-co")
        res = await client.put(
            "/api/v1/tenant/other-co/access-policy",
            json={"registrationMode": "disabled"},
            headers=_hdr(ADMIN_POLICY, tenant=TENANT_SLUG),
        )
        assert res.status_code == 403

    async def test_generic_settings_cannot_touch_any_reserved_policy_key(self, client: Any) -> None:
        await client.put(
            URL,
            json={
                "allowVerifiedCommunityCreation": False,
                "registrationMode": "discord_members",
                "discordGuildIds": [GUILD_1],
            },
            headers=_hdr(ADMIN_POLICY),
        )
        for key in sorted(tap.RESERVED_POLICY_KEYS):
            bypass = await client.put(
                f"/api/v1/tenant/{TENANT_SLUG}/settings",
                json={"settings": [{"key": key, "value": "x"}]},
                headers=_hdr("tenant:admin"),
            )
            assert bypass.status_code == 400
        listed = await client.get(
            f"/api/v1/tenant/{TENANT_SLUG}/settings", headers=_hdr("tenant:admin")
        )
        keys = [s["key"] for s in (await listed.get_json())["settings"]]
        assert not (set(keys) & tap.RESERVED_POLICY_KEYS)

    async def test_signup_domains_endpoint_syncs_registration_mode(self, client: Any) -> None:
        res = await client.put(
            f"/api/v1/tenant/{TENANT_SLUG}/signup-domains",
            json={"domains": ["acme.test"]},
            headers=_hdr(ADMIN_DOMAINS),
        )
        assert res.status_code == 200
        policy = await (await client.get(URL, headers=_hdr("tenant:admin"))).get_json()
        assert policy["registrationMode"] == "email_domains"
        assert policy["allowedDomains"] == ["acme.test"]

        cleared = await client.put(
            f"/api/v1/tenant/{TENANT_SLUG}/signup-domains",
            json={"domains": []},
            headers=_hdr(ADMIN_DOMAINS),
        )
        assert cleared.status_code == 200
        policy2 = await (await client.get(URL, headers=_hdr("tenant:admin"))).get_json()
        assert policy2["registrationMode"] == "allow_all"


class TestScopesAndAuthMe:
    @pytest.fixture
    def app(self, auth_db: Any, monkeypatch: pytest.MonkeyPatch) -> Quart:
        quart_app = Quart(__name__)
        QuartSchema(quart_app)
        quart_app.register_blueprint(auth_bp)
        quart_app.config["dal"] = auth_db.dal
        quart_app.config["async_dal"] = auth_db
        quart_app.config["HUB_API_CONFIG"] = _test_config()
        monkeypatch.setattr("blueprints.v1.auth.feature_enabled", AsyncMock(return_value=False))
        return quart_app

    async def test_verified_user_gets_communities_create_scope_and_me_flags(
        self, app: Quart, auth_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dal = auth_db.dal
        tid = _ensure_tenant(auth_db, TENANT_SLUG)
        verified_id = int(
            dal.hub_users.insert(
                email="v@example.com", username="v", is_active=True, email_verified=True
            )
        )
        unverified_id = int(
            dal.hub_users.insert(
                email="u@example.com", username="u", is_active=True, email_verified=False
            )
        )
        dal.commit()

        _, v_scopes = await auth_service._scopes_for(
            auth_db,
            dal,
            user=auth_service.SessionUser(id=verified_id, email="v@example.com", username="v"),
            tenant_id=tid,
        )
        _, u_scopes = await auth_service._scopes_for(
            auth_db,
            dal,
            user=auth_service.SessionUser(id=unverified_id, email="u@example.com", username="u"),
            tenant_id=tid,
        )
        assert SCOPE_COMMUNITIES_CREATE in v_scopes
        assert SCOPE_COMMUNITIES_CREATE not in u_scopes

        client = app.test_client()
        v_tok = make_user_token(user_id=verified_id, scope="communities:create", tenant=TENANT_SLUG)
        u_tok = make_user_token(user_id=unverified_id, scope="*:read", tenant=TENANT_SLUG)
        admin_tok = make_user_token(
            user_id=unverified_id, scope="tenant:admin communities:create", tenant=TENANT_SLUG
        )

        me_v = await (
            await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {v_tok}"})
        ).get_json()
        assert me_v["user"]["isVerified"] is True
        assert me_v["user"]["canCreateCommunity"] is True

        me_u = await (
            await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {u_tok}"})
        ).get_json()
        assert me_u["user"]["isVerified"] is False
        assert me_u["user"]["canCreateCommunity"] is False

        # Tenant toggle OFF hides canCreateCommunity for verified members, not admins.
        await tap.update_tenant_access_policy(
            auth_db, dal, tenant_id=tid, allow_verified_community_creation=False
        )
        me_v_off = await (
            await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {v_tok}"})
        ).get_json()
        assert me_v_off["user"]["canCreateCommunity"] is False

        me_admin = await (
            await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {admin_tok}"})
        ).get_json()
        assert me_admin["user"]["canCreateCommunity"] is True

        # Kill-switch ON disables canCreateCommunity for everyone.
        monkeypatch.setattr("blueprints.v1.auth.feature_enabled", AsyncMock(return_value=True))
        me_killed = await (
            await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {admin_tok}"})
        ).get_json()
        assert me_killed["user"]["canCreateCommunity"] is False


class TestRegistrationPolicyEnforcement:
    @pytest.fixture
    def app(self, auth_db: Any) -> Quart:
        quart_app = Quart(__name__)
        QuartSchema(quart_app)
        quart_app.register_blueprint(auth_bp)
        quart_app.register_blueprint(public_bp)
        quart_app.register_blueprint(signup_settings_alias_bp)
        quart_app.config["dal"] = auth_db.dal
        quart_app.config["async_dal"] = auth_db
        quart_app.config["HUB_API_CONFIG"] = _test_config()
        return quart_app

    async def test_oauth_persists_email_verified_when_provider_asserts_it(
        self, auth_db: Any
    ) -> None:
        cfg = _test_config()
        user = await oauth_service._find_or_create_user_from_oauth(
            auth_db,
            auth_db.dal,
            platform="discord",
            user_data=_discord_user("501", email="ok@example.com", email_verified=True),
            cfg=cfg,
        )
        row = auth_db.dal(auth_db.dal.hub_users.id == user.id).select().first()
        assert row.email_verified is True

        twitch = await oauth_service._find_or_create_user_from_oauth(
            auth_db,
            auth_db.dal,
            platform="twitch",
            user_data=_discord_user("502", email="tw@example.com", email_verified=False),
            cfg=cfg,
        )
        trow = auth_db.dal(auth_db.dal.hub_users.id == twitch.id).select().first()
        assert trow.email_verified is False

    async def test_disabled_mode_blocks_local_and_oauth_but_allows_existing_login(
        self, app: Quart, auth_db: Any, smtp: Any
    ) -> None:
        smtp()
        _open_local_signup(auth_db)
        cfg = _test_config()
        # Seed existing Discord user before disabling registrations.
        existing = await oauth_service._find_or_create_user_from_oauth(
            auth_db, auth_db.dal, platform="discord", user_data=_discord_user("700"), cfg=cfg
        )
        tid = _ensure_tenant(auth_db, DEFAULT_TENANT_SLUG)
        await tap.update_tenant_access_policy(
            auth_db, auth_db.dal, tenant_id=tid, registration_mode="disabled"
        )

        # Public signup settings reflect disabled local signup.
        client = app.test_client()
        pub = await (await client.get("/api/v1/signup-settings")).get_json()
        assert pub["signupEnabled"] is False
        assert pub["registrationMode"] == "disabled"
        assert pub["requiresDiscordRegistration"] is False

        # Local register rejected with 403 registration_disabled.
        resp = await client.post(
            "/api/v1/auth/register",
            json={"email": "new@example.com", "password": "Password123!"},
        )
        assert resp.status_code == 403
        assert (await resp.get_json())["error"]["code"] == tap.ERR_REGISTRATION_DISABLED

        # New OAuth rejected, zero new rows created.
        before = auth_db.dal(auth_db.dal.hub_users).count()
        with pytest.raises(ApiError) as err:
            await oauth_service._find_or_create_user_from_oauth(
                auth_db, auth_db.dal, platform="discord", user_data=_discord_user("701"), cfg=cfg
            )
        assert err.value.code == tap.ERR_REGISTRATION_DISABLED
        assert auth_db.dal(auth_db.dal.hub_users).count() == before

        # Existing OAuth user still logs in.
        again = await oauth_service._find_or_create_user_from_oauth(
            auth_db, auth_db.dal, platform="discord", user_data=_discord_user("700"), cfg=cfg
        )
        assert int(again.id) == int(existing.id)

    async def test_discord_members_guild_scope_pagination_and_fail_closed(
        self, app: Quart, auth_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tid = _ensure_tenant(auth_db, DEFAULT_TENANT_SLUG)
        await tap.update_tenant_access_policy(
            auth_db,
            auth_db.dal,
            tenant_id=tid,
            registration_mode="discord_members",
            discord_guild_ids=[GUILD_2],
        )
        monkeypatch.setenv("DISCORD_CLIENT_ID", "123456789012345678")
        monkeypatch.setenv("DISCORD_CLIENT_SECRET", "sec")

        # start_oauth requests `guilds` scope when guild IDs are configured.
        auth_url, state = await oauth_service.start_oauth(
            auth_db,
            auth_db.dal,
            platform="discord",
            mode="login",
            callback_base_url="https://example.test",
            binding_nonce="n",
        )
        qs = parse_qs(urlparse(auth_url).query)
        assert "guilds" in qs["scope"][0].split()

        # Public signup settings disable email signup and advertise Discord requirement.
        pub = await public_service.get_signup_settings(auth_db, auth_db.dal)
        assert pub.signup_enabled is False
        assert pub.registration_mode == "discord_members"
        assert pub.requires_discord_registration is True

        # Non-Discord OAuth and local registration are refused.
        with pytest.raises(ApiError) as twitch_err:
            await oauth_service._find_or_create_user_from_oauth(
                auth_db,
                auth_db.dal,
                platform="twitch",
                user_data=_discord_user("800"),
                cfg=_test_config(),
            )
        assert twitch_err.value.code == tap.ERR_REGISTRATION_DISCORD_REQUIRED

        _open_local_signup(auth_db)
        local_resp = await app.test_client().post(
            "/api/v1/auth/register",
            json={"email": "new@example.com", "password": "Password123!"},
        )
        assert local_resp.status_code == 403
        err_code = (await local_resp.get_json())["error"]["code"]
        assert err_code == tap.ERR_REGISTRATION_DISCORD_REQUIRED

        # Guild pagination finds GUILD_2 on page 2 and succeeds.
        page1 = [{"id": str(10**17 + i)} for i in range(200)]
        page2 = [{"id": GUILD_2}]
        reqs = _patch_discord_http(
            monkeypatch,
            user_payload={
                "id": "801",
                "username": "guildmember",
                "email": "gm@example.com",
                "verified": True,
            },
            guild_pages=[(200, page1), (200, page2)],
        )
        tok = await oauth_service.oauth_callback(
            auth_db,
            auth_db.dal,
            _test_config(),
            platform="discord",
            code="c",
            state=state,
            callback_base_url="https://example.test",
            binding_nonce="n",
        )
        payload = verify_jwt_token(tok)
        assert payload is not None
        assert SCOPE_COMMUNITIES_CREATE in payload["scope"].split()
        guild_reqs = [r for r in reqs if r.url.path == "/api/users/@me/guilds"]
        assert len(guild_reqs) == 2

        # Missing `guilds` scope fails closed with discord_guild_check_failed.
        auth_db.dal.hub_oauth_states.insert(
            state="st2",
            mode="login",
            platform="discord",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            created_at=datetime.now(UTC),
        )
        auth_db.dal.commit()
        monkeypatch.setattr(oauth_service, "verify_state_binding", lambda _s, _n: None)
        _patch_discord_http(
            monkeypatch,
            token_scope="identify email",
            user_payload={"id": "802", "username": "noscope", "email": None},
        )
        with pytest.raises(ApiError) as scope_err:
            await oauth_service.oauth_callback(
                auth_db,
                auth_db.dal,
                _test_config(),
                platform="discord",
                code="c",
                state="st2",
                callback_base_url="https://example.test",
                binding_nonce="n",
            )
        assert scope_err.value.code == tap.ERR_DISCORD_CHECK_FAILED

    async def test_discord_clan_primary_guild_verification_and_or_matching(
        self, auth_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tid = _ensure_tenant(auth_db, DEFAULT_TENANT_SLUG)
        await tap.update_tenant_access_policy(
            auth_db,
            auth_db.dal,
            tenant_id=tid,
            registration_mode="discord_members",
            discord_clan_ids=[CLAN_1],
        )
        monkeypatch.setenv("DISCORD_CLIENT_ID", "123456789012345678")
        monkeypatch.setenv("DISCORD_CLIENT_SECRET", "sec")

        # Clan-only mode keeps default `identify email` scope (no `guilds`).
        auth_url, _state = await oauth_service.start_oauth(
            auth_db,
            auth_db.dal,
            platform="discord",
            mode="login",
            callback_base_url="https://example.test",
            binding_nonce="n",
        )
        assert "guilds" not in parse_qs(urlparse(auth_url).query)["scope"][0].split()

        assert (
            oauth_service._extract_discord_primary_guild_id(
                {"primary_guild": {"identity_guild_id": CLAN_1, "identity_enabled": True}}
            )
            == CLAN_1
        )
        assert (
            oauth_service._extract_discord_primary_guild_id(
                {"primary_guild": {"identity_guild_id": CLAN_1, "identity_enabled": False}}
            )
            is None
        )
        assert (
            oauth_service._extract_discord_primary_guild_id(
                {"clan": {"identity_guild_id": CLAN_1, "identity_enabled": True}}
            )
            == CLAN_1
        )

        # Matching active clan succeeds; non-matching clan fails.
        cfg = _test_config()
        u = await oauth_service._find_or_create_user_from_oauth(
            auth_db,
            auth_db.dal,
            platform="discord",
            user_data=_discord_user("901", primary_guild_id=CLAN_1),
            cfg=cfg,
        )
        assert u.id
        with pytest.raises(ApiError) as nope:
            await oauth_service._find_or_create_user_from_oauth(
                auth_db,
                auth_db.dal,
                platform="discord",
                user_data=_discord_user("902", primary_guild_id=CLAN_OTHER),
                cfg=cfg,
            )
        assert nope.value.code == tap.ERR_DISCORD_NOT_MEMBER

        # Combined guild + clan allows either match.
        await tap.update_tenant_access_policy(
            auth_db,
            auth_db.dal,
            tenant_id=tid,
            registration_mode="discord_members",
            discord_guild_ids=[GUILD_1],
            discord_clan_ids=[CLAN_1],
        )
        # Clan match passes even if guild_ids lookup returned None.
        u2 = await oauth_service._find_or_create_user_from_oauth(
            auth_db,
            auth_db.dal,
            platform="discord",
            user_data=_discord_user("903", guild_ids=None, primary_guild_id=CLAN_1),
            cfg=cfg,
        )
        assert u2.id
        # Guild match passes when clan does not match.
        u3 = await oauth_service._find_or_create_user_from_oauth(
            auth_db,
            auth_db.dal,
            platform="discord",
            user_data=_discord_user(
                "904", guild_ids=frozenset({GUILD_1}), primary_guild_id=CLAN_OTHER
            ),
            cfg=cfg,
        )
        assert u3.id

    async def test_discord_guilds_api_error_fails_closed_for_new_user(
        self, auth_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_discord_http(
            monkeypatch,
            user_payload={"id": "910", "username": "erruser", "email": None},
            guild_pages=[(500, {"message": "boom"})],
        )
        out = await oauth_service._exchange_code(
            "discord",
            {"client_id": "123456789012345678", "client_secret": "s"},
            "c",
            "https://x/cb",
            fetch_discord_guilds=True,
        )
        assert out["guild_ids"] is None

    async def test_sso_blocked_when_registration_disabled(self, auth_db: Any) -> None:
        tid = _ensure_tenant(auth_db, DEFAULT_TENANT_SLUG)
        await tap.update_tenant_access_policy(
            auth_db, auth_db.dal, tenant_id=tid, registration_mode="disabled"
        )
        with pytest.raises(ApiError) as err:
            await tap.enforce_registration_allowed(
                auth_db, auth_db.dal, flow="sso", tenant_slug=DEFAULT_TENANT_SLUG
            )
        assert err.value.code == tap.ERR_REGISTRATION_DISABLED

    async def test_discord_guild_check_failed_and_empty_guild_list_paths(
        self, auth_db: Any
    ) -> None:
        tid = _ensure_tenant(auth_db, DEFAULT_TENANT_SLUG)
        await tap.update_tenant_access_policy(
            auth_db,
            auth_db.dal,
            tenant_id=tid,
            registration_mode="discord_members",
            discord_guild_ids=[GUILD_1],
        )
        with pytest.raises(ApiError) as failed:
            await tap.enforce_registration_allowed(
                auth_db,
                auth_db.dal,
                flow="oauth",
                tenant_slug=DEFAULT_TENANT_SLUG,
                platform="discord",
                discord_guild_ids=None,
            )
        assert failed.value.code == tap.ERR_DISCORD_CHECK_FAILED

        with pytest.raises(ApiError) as not_member:
            await tap.enforce_registration_allowed(
                auth_db,
                auth_db.dal,
                flow="oauth",
                tenant_slug=DEFAULT_TENANT_SLUG,
                platform="discord",
                discord_guild_ids=frozenset({GUILD_2}),
            )
        assert not_member.value.code == tap.ERR_DISCORD_NOT_MEMBER

        # Defensive policy with neither clan nor guild IDs returns False (fail closed).
        empty = tap.TenantAccessPolicy(
            allow_verified_community_creation=True,
            registration_mode=tap.RegistrationMode.DISCORD_MEMBERS,
            allowed_domains=(),
            platform_domains=(),
            effective_domains=(),
            discord_guild_ids=(),
            discord_clan_ids=(),
        )
        assert empty.discord_member_allowed(frozenset({GUILD_1}), CLAN_1) is False

    async def test_otel_metrics_recorded_for_policy_checks(self, auth_db: Any) -> None:
        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader])
        orig_counter = tap.registration_policy_checks
        orig_hist = tap.registration_policy_duration
        meter = provider.get_meter("test.tenant_access_policy")
        tap.registration_policy_checks = meter.create_counter("waddles_registration_policy_checks")
        tap.registration_policy_duration = meter.create_histogram(
            "waddles_registration_policy_duration"
        )
        try:
            await tap.enforce_registration_allowed(
                auth_db, auth_db.dal, flow="local", tenant_slug=DEFAULT_TENANT_SLUG
            )
            data = reader.get_metrics_data()
            assert data is not None
            names = {
                m.name
                for rm in data.resource_metrics
                for sm in rm.scope_metrics
                for m in sm.metrics
            }
            assert "waddles_registration_policy_checks" in names
            assert "waddles_registration_policy_duration" in names
        finally:
            tap.registration_policy_checks = orig_counter
            tap.registration_policy_duration = orig_hist
            provider.shutdown()
            assert metrics.get_meter_provider() is not None
