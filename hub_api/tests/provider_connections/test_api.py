"""The HTTP surface: auth chain order, feature/tier gates, DTO shapes, error mapping, internal API."""

from __future__ import annotations

import json
from typing import Any

import pytest
from flask_core.service_jwt import ServiceIdentity, ServiceJwtIssuer

from services.provider_connections.store import SealedSecrets  # noqa: F401 - import smoke
from tests.community_ids import public_id
from tests.conftest import insert_global_admin, make_user_token
from tests.provider_connections.conftest import (
    BOT,
    CHANNEL_ID,
    CHANNEL_LOGIN,
    OTHER_CHANNEL_LOGIN,
    SERVICE_AUDIENCE,
    SYSTEM_SERVICE_ID,
    FakeClock,
    admin_headers,
)
from tests.provider_connections.fake_twitch import FakeAccount, FakeTwitch
from tests.provider_connections.support import numeric_connection_id, raw_rows, set_column
from tests.sso.conftest import Entitlements

#: A well-formed public UUID no connection owns (a numeric id no longer routes at all).
UNKNOWN_CONN = "00000000-0000-4000-8000-000000000001"

ADMIN_FIELDS = {
    "id",
    "kind",
    "provider",
    "resourceType",
    "status",
    "statusReason",
    "enabled",
    "access",
    "usable",
    "shared",
    "hasRefreshToken",
    "hasApiCredential",
    "ownershipVerified",
    "expiresAt",
    "capabilities",
    "metadata",
    "createdAt",
    "updatedAt",
}


def _base(db: Any, community_id: int | None = None) -> str:
    return f"/api/v1/communities/{public_id(db, community_id or db.seed.community_id)}/provider-connections"


def _body(tokens: tuple[str, str | None], **overrides: Any) -> str:
    body: dict[str, Any] = {
        "provider": "twitch",
        "credentials": {"access_token": tokens[0], "refresh_token": tokens[1]},
        "metadata": {"channel_login": CHANNEL_LOGIN},
    }
    body.update(overrides)
    return json.dumps(body)


async def _create(client: Any, db: Any, tokens: tuple[str, str | None], **overrides: Any) -> Any:
    return await client.post(_base(db), headers=admin_headers(db), data=_body(tokens, **overrides))


class TestDescriptors:
    async def test_descriptor_is_everything_a_generic_ui_needs(
        self, client: Any, pc_db: Any
    ) -> None:
        response = await client.get("/api/v1/connection-providers", headers=admin_headers(pc_db))
        assert response.status_code == 200
        body = await response.get_json()
        assert set(body) == {"success", "providers"}
        (twitch,) = body["providers"]
        assert set(twitch) == {
            "provider",
            "displayName",
            "installKind",
            "resourceType",
            "capabilities",
            "requiredScopes",
            "refreshable",
            "kind",
            "secretSchemes",
            "credentialFields",
            "metadataFields",
            "maxPerCommunity",
        }
        assert twitch["maxPerCommunity"] is None
        assert twitch["provider"] == "twitch" and twitch["installKind"] == "credentials"
        assert twitch["capabilities"] == ["action_relay", "chat_ingest"]
        assert twitch["requiredScopes"] == ["chat:read"]
        assert twitch["kind"] == 1 and twitch["secretSchemes"] == []
        assert [f["name"] for f in twitch["credentialFields"]] == ["access_token", "refresh_token"]
        assert [f["required"] for f in twitch["credentialFields"]] == [True, False]
        (channel,) = twitch["metadataFields"]
        assert set(channel) == {"name", "required", "description", "pattern", "maxLength"}
        assert channel["name"] == "channel_login" and channel["required"] is True

    async def test_descriptors_need_auth_scope_and_the_feature(
        self, client: Any, pc_db: Any, entitlements: Entitlements
    ) -> None:
        assert (await client.get("/api/v1/connection-providers")).status_code == 401
        # A seeded tenant-owner/community-admin carries only `*:read` in a real session and passes.
        admin_viewer = admin_headers(pc_db, scope="*:read")
        assert (
            await client.get("/api/v1/connection-providers", headers=admin_viewer)
        ).status_code == 200
        # An outsider with `*:read` (no community admin standing) is refused.
        outsider_id = int(pc_db.dal.hub_users.insert(username="descriptors-outsider"))
        pc_db.dal.commit()
        outsider = admin_headers(pc_db, scope="*:read", user_id=outsider_id)
        assert (
            await client.get("/api/v1/connection-providers", headers=outsider)
        ).status_code == 403
        entitlements.flag_off("waddles.integrations.provider_connections")
        gated = await client.get("/api/v1/connection-providers", headers=admin_headers(pc_db))
        assert gated.status_code == 402


class TestAuthChain:
    async def test_unauthenticated(self, client: Any, pc_db: Any) -> None:
        for method in ("get", "post", "patch", "delete"):
            response = await getattr(client, method)(
                _base(pc_db) + (f"/{UNKNOWN_CONN}" if method in ("patch", "delete") else "")
            )
            assert response.status_code == 401, method

    async def test_the_universal_read_wildcard_is_not_enough(self, client: Any, pc_db: Any) -> None:
        """An outsider carrying ``*:read`` is refused; a seeded community admin passes via DB."""
        outsider_id = int(pc_db.dal.hub_users.insert(username="viewer-outsider"))
        pc_db.dal.commit()
        assert (
            await client.get(
                _base(pc_db), headers=admin_headers(pc_db, scope="*:read", user_id=outsider_id)
            )
        ).status_code == 403
        assert (
            await client.get(_base(pc_db), headers=admin_headers(pc_db, scope="*:read"))
        ).status_code == 200

    async def test_a_scoped_token_for_an_unrelated_admin_scope_is_refused(
        self, client: Any, pc_db: Any
    ) -> None:
        response = await client.get(
            _base(pc_db), headers=admin_headers(pc_db, scope="auth.sso:admin")
        )
        assert response.status_code == 403

    async def test_global_admin_wildcard_satisfies_the_scope(self, client: Any, pc_db: Any) -> None:
        insert_global_admin(pc_db.dal, username="root")
        pc_db.dal.commit()
        root_id = pc_db.dal(pc_db.dal.hub_users.username == "root").select().first().id
        headers = admin_headers(pc_db, scope="*:read *:admin", user_id=root_id)
        # Scope passes via *:admin; the per-community DB check then decides (not a tenant admin,
        # not a member) -> 403. Possession of a broad scope is never sufficient on its own.
        assert (await client.get(_base(pc_db), headers=headers)).status_code == 403

    async def test_scope_holder_who_does_not_administer_the_community_is_refused(
        self, client: Any, pc_db: Any
    ) -> None:
        pc_db.dal.hub_users.insert(username="stranger")
        pc_db.dal.commit()
        stranger = pc_db.dal(pc_db.dal.hub_users.username == "stranger").select().first().id
        response = await client.get(_base(pc_db), headers=admin_headers(pc_db, user_id=stranger))
        assert response.status_code == 403

    async def test_a_plain_member_is_refused_even_with_the_scope(
        self, client: Any, pc_db: Any
    ) -> None:
        pc_db.dal.hub_users.insert(username="member")
        pc_db.dal.commit()
        member = pc_db.dal(pc_db.dal.hub_users.username == "member").select().first().id
        pc_db.dal.community_members.insert(
            community_id=pc_db.seed.community_id, user_id=str(member), is_active=True
        )
        pc_db.dal.commit()
        response = await client.get(_base(pc_db), headers=admin_headers(pc_db, user_id=member))
        assert response.status_code == 403

    async def test_a_community_admin_with_the_scope_is_allowed_without_being_tenant_admin(
        self, client: Any, pc_db: Any
    ) -> None:
        pc_db.dal.hub_users.insert(username="comm-admin")
        role_id = pc_db.dal.community_roles.insert(
            community_id=pc_db.seed.community_id,
            name="moderator",
            priority=2,
            role_kind=0,
            base_claims={"scopes": ["community:manage_channels", "provider.connections:manage"]},
        )
        pc_db.dal.commit()
        user = pc_db.dal(pc_db.dal.hub_users.username == "comm-admin").select().first().id
        role_id = pc_db.dal.community_roles.insert(
            community_id=pc_db.seed.community_id,
            name="scoped-moderator",
            role_kind=0,
            base_claims={"scopes": ["community:manage_channels", "provider.connections:manage"]},
        )
        pc_db.dal.community_members.insert(
            community_id=pc_db.seed.community_id,
            user_id=str(user),
            community_role_id=role_id,
            is_active=True,
            claims_cache={"scopes": ["community:manage_channels", "provider.connections:manage"]},
        )
        pc_db.dal.commit()
        ok = await client.get(_base(pc_db), headers=admin_headers(pc_db, user_id=user))
        assert ok.status_code == 200
        # ...but only for THEIR community.
        other = await client.get(
            _base(pc_db, pc_db.seed.second_community_id), headers=admin_headers(pc_db, user_id=user)
        )
        assert other.status_code == 403

    async def test_a_community_admin_without_the_tenant_scope_is_refused(
        self, client: Any, pc_db: Any
    ) -> None:
        pc_db.dal.hub_users.insert(username="comm-admin2")
        role_id = pc_db.dal.community_roles.insert(
            community_id=pc_db.seed.community_id,
            name="moderator-no-pc",
            priority=2,
            role_kind=0,
            base_claims={"scopes": ["community:manage_channels"]},
        )
        pc_db.dal.commit()
        user = pc_db.dal(pc_db.dal.hub_users.username == "comm-admin2").select().first().id
        role_id = pc_db.dal.community_roles.insert(
            community_id=pc_db.seed.community_id,
            name="scoped-moderator",
            role_kind=0,
            base_claims={"scopes": ["community:manage_channels"]},
        )
        pc_db.dal.community_members.insert(
            community_id=pc_db.seed.community_id,
            user_id=str(user),
            community_role_id=role_id,
            is_active=True,
            claims_cache={"scopes": ["community:manage_channels"]},
        )
        pc_db.dal.commit()
        response = await client.get(
            _base(pc_db), headers=admin_headers(pc_db, scope="*:read", user_id=user)
        )
        assert response.status_code == 403

    async def test_a_tenant_owner_cannot_reach_another_tenants_community(
        self, client: Any, pc_db: Any
    ) -> None:
        response = await client.get(
            _base(pc_db, pc_db.seed.other_community_id), headers=admin_headers(pc_db)
        )
        # Anti-enumeration: community_admin_scope returns 404 for foreign-tenant communities.
        assert response.status_code == 404

    async def test_a_token_for_the_other_tenant_cannot_reach_this_tenants_community(
        self, client: Any, pc_db: Any
    ) -> None:
        owner_of_other = admin_headers(pc_db, tenant="other-corp")
        response = await client.get(_base(pc_db), headers=owner_of_other)
        # Anti-enumeration: community_admin_scope returns 404 for foreign-tenant communities.
        assert response.status_code == 404

    async def test_the_tenant_never_comes_from_the_request(
        self, client: Any, pc_db: Any, bot_tokens: Any
    ) -> None:
        response = await client.post(
            _base(pc_db, pc_db.seed.other_community_id),
            headers=admin_headers(pc_db),
            data=_body(bot_tokens, tenant_id=pc_db.seed.other_tenant_id),
        )
        assert response.status_code in (400, 403, 404)  # unknown field / foreign community refused
        assert await raw_rows(pc_db, "platform_connections") == []


class TestFeatureGates:
    async def test_flag_off_is_a_402_on_every_admin_route(
        self, client: Any, pc_db: Any, entitlements: Entitlements, bot_tokens: Any
    ) -> None:
        entitlements.flag_off("waddles.integrations.provider_connections")
        headers = admin_headers(pc_db)
        assert (await client.get(_base(pc_db), headers=headers)).status_code == 402
        assert (
            await client.post(_base(pc_db), headers=headers, data=_body(bot_tokens))
        ).status_code == 402
        assert (
            await client.get(_base(pc_db) + f"/{UNKNOWN_CONN}", headers=headers)
        ).status_code == 402
        assert (
            await client.patch(_base(pc_db) + f"/{UNKNOWN_CONN}", headers=headers, data="{}")
        ).status_code == 402
        assert (
            await client.delete(_base(pc_db) + f"/{UNKNOWN_CONN}", headers=headers)
        ).status_code == 402
        assert await raw_rows(pc_db, "platform_connections") == []

    async def test_the_free_tier_is_denied_even_with_the_flag_on(
        self, client: Any, pc_db: Any, entitlements: Entitlements
    ) -> None:
        entitlements.set_tier("free")
        response = await client.get(_base(pc_db), headers=admin_headers(pc_db))
        assert response.status_code == 402
        body = await response.get_json()
        assert body["error"]["code"] == "FEATURE_NOT_ENABLED"

    async def test_professional_and_enterprise_are_allowed(
        self, client: Any, pc_db: Any, entitlements: Entitlements
    ) -> None:
        for tier in ("professional", "enterprise"):
            entitlements.set_tier(tier)
            assert (await client.get(_base(pc_db), headers=admin_headers(pc_db))).status_code == 200

    async def test_the_gate_runs_after_the_authz_check(
        self, client: Any, pc_db: Any, entitlements: Entitlements
    ) -> None:
        """An outsider learns nothing about whether the feature is on for someone else's tenant."""
        entitlements.flag_off("waddles.integrations.provider_connections")
        response = await client.get(
            _base(pc_db, pc_db.seed.other_community_id), headers=admin_headers(pc_db)
        )
        assert response.status_code == 404


class TestCrudOverHttp:
    async def test_full_lifecycle_and_exact_dto_shape(
        self, client: Any, pc_db: Any, bot_tokens: Any, fake_twitch: FakeTwitch
    ) -> None:
        created = await _create(client, pc_db, bot_tokens)
        assert created.status_code == 201
        body = await created.get_json()
        assert set(body) == {"success", "connection"}
        conn = body["connection"]
        assert (
            set(conn) == ADMIN_FIELDS
        )  # an extra field fails loudly (security.md Output Validation)
        assert conn["provider"] == "twitch" and conn["resourceType"] == "twitch_channel"
        assert (conn["status"], conn["enabled"], conn["access"], conn["usable"]) == (
            "active",
            True,
            "approved",
            True,
        )
        assert conn["shared"] is False and conn["hasRefreshToken"] is True
        assert conn["metadata"]["channel_login"] == CHANNEL_LOGIN
        assert conn["metadata"]["bot_login"] == BOT.login
        assert "client_id" not in conn["metadata"]
        cid = conn["id"]

        listed = await (await client.get(_base(pc_db), headers=admin_headers(pc_db))).get_json()
        assert [c["id"] for c in listed["connections"]] == [cid]
        assert set(listed["connections"][0]) == ADMIN_FIELDS
        got = await (
            await client.get(f"{_base(pc_db)}/{cid}", headers=admin_headers(pc_db))
        ).get_json()
        assert got["connection"] == conn

        off = await client.patch(
            f"{_base(pc_db)}/{cid}",
            headers=admin_headers(pc_db),
            data=json.dumps({"enabled": False}),
        )
        assert off.status_code == 200
        assert (await off.get_json())["connection"]["enabled"] is False
        moved = await client.patch(
            f"{_base(pc_db)}/{cid}",
            headers=admin_headers(pc_db),
            data=json.dumps({"metadata": {"channel_login": OTHER_CHANNEL_LOGIN}}),
        )
        assert (await moved.get_json())["connection"]["metadata"][
            "channel_login"
        ] == OTHER_CHANNEL_LOGIN
        new_access, new_refresh = fake_twitch.mint(account=BOT)
        rotated = await client.patch(
            f"{_base(pc_db)}/{cid}",
            headers=admin_headers(pc_db),
            data=json.dumps(
                {"credentials": {"access_token": new_access, "refresh_token": new_refresh}}
            ),
        )
        assert rotated.status_code == 200

        deleted = await client.delete(f"{_base(pc_db)}/{cid}", headers=admin_headers(pc_db))
        assert deleted.status_code == 200
        assert await deleted.get_json() == {"success": True, "purged": True}
        gone = await client.get(f"{_base(pc_db)}/{cid}", headers=admin_headers(pc_db))
        assert gone.status_code == 404
        assert (await gone.get_json())["error"]["code"] == "NOT_FOUND"

    async def test_no_response_ever_contains_a_token_or_ciphertext(
        self, client: Any, pc_db: Any, bot_tokens: Any, fake_twitch: FakeTwitch
    ) -> None:
        created = await _create(client, pc_db, bot_tokens)
        cid = (await created.get_json())["connection"]["id"]
        new_access, new_refresh = fake_twitch.mint(account=BOT)
        responses = [
            created,
            await client.get(_base(pc_db), headers=admin_headers(pc_db)),
            await client.get(f"{_base(pc_db)}/{cid}", headers=admin_headers(pc_db)),
            await client.patch(
                f"{_base(pc_db)}/{cid}",
                headers=admin_headers(pc_db),
                data=json.dumps(
                    {"credentials": {"access_token": new_access, "refresh_token": new_refresh}}
                ),
            ),
            await client.patch(
                f"{_base(pc_db)}/{cid}",
                headers=admin_headers(pc_db),
                data=json.dumps({"enabled": False}),
            ),
        ]
        row = (await raw_rows(pc_db, "platform_connections"))[0]
        needles = [*bot_tokens, new_access, new_refresh, row["access_token"], row["refresh_token"]]
        assert all(needles)
        for response in responses:
            text = await response.get_data(as_text=True)
            assert text  # the scan below must examine real output
            for needle in needles:
                assert needle not in text

    async def test_the_request_secret_is_not_echoed_in_validation_errors(
        self, client: Any, pc_db: Any, bot_tokens: Any
    ) -> None:
        response = await client.post(
            _base(pc_db),
            headers=admin_headers(pc_db),
            data=json.dumps(
                {
                    "provider": "twitch",
                    "credentials": {"access_token": "SECRET-IN-BAD-REQUEST", "oops": 1},
                    "metadata": {"channel_login": CHANNEL_LOGIN},
                }
            ),
        )
        assert response.status_code == 400
        assert "SECRET-IN-BAD-REQUEST" not in await response.get_data(as_text=True)

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"provider": "twitch"}, 400),  # credentials missing
            ({"provider": "twitch", "credentials": {}}, 400),
            ({"provider": "twitch", "credentials": {"access_token": "t"}, "extra": 1}, 400),
            (
                {
                    "provider": "twitch",
                    "credentials": {"access_token": "t"},
                    "metadata": {"channel_login": 5},
                },
                400,
            ),
            ({"provider": "twitch", "credentials": {"access_token": "t"}, "metadata": {}}, 400),
            ({"provider": "slack", "credentials": {"access_token": "t"}, "metadata": {}}, 400),
        ],
    )
    async def test_malformed_requests_are_400_and_store_nothing(
        self, client: Any, pc_db: Any, payload: dict[str, Any], expected: int
    ) -> None:
        response = await client.post(
            _base(pc_db), headers=admin_headers(pc_db), data=json.dumps(payload)
        )
        assert response.status_code == expected
        assert await raw_rows(pc_db, "platform_connections") == []

    async def test_provider_errors_map_to_clear_statuses(
        self, client: Any, pc_db: Any, bot_tokens: Any, fake_twitch: FakeTwitch
    ) -> None:
        rejected = await client.post(
            _base(pc_db),
            headers=admin_headers(pc_db),
            data=_body(("not-a-token", None)),
        )
        assert rejected.status_code == 422
        assert (await rejected.get_json())["error"]["code"] == "CREDENTIALS_REJECTED"

        missing_scope_token, _ = fake_twitch.mint(account=BOT, scopes=["user:read:email"])
        scope = await client.post(
            _base(pc_db), headers=admin_headers(pc_db), data=_body((missing_scope_token, None))
        )
        assert (scope.status_code, (await scope.get_json())["error"]["code"]) == (
            422,
            "INSUFFICIENT_SCOPES",
        )

        no_channel = await client.post(
            _base(pc_db),
            headers=admin_headers(pc_db),
            data=_body(bot_tokens, metadata={"channel_login": "nosuchchannel"}),
        )
        assert (no_channel.status_code, (await no_channel.get_json())["error"]["code"]) == (
            422,
            "RESOURCE_NOT_FOUND",
        )

        fake_twitch.down = True
        down = await _create(client, pc_db, bot_tokens)
        assert (down.status_code, (await down.get_json())["error"]["code"]) == (
            502,
            "PROVIDER_UNAVAILABLE",
        )
        fake_twitch.down = False
        assert await raw_rows(pc_db, "platform_connections") == []

    async def test_duplicate_resource_is_409(
        self, client: Any, pc_db: Any, bot_tokens: Any, fake_twitch: FakeTwitch
    ) -> None:
        assert (await _create(client, pc_db, bot_tokens)).status_code == 201
        other = fake_twitch.mint(account=BOT)
        again = await _create(client, pc_db, other)
        assert (again.status_code, (await again.get_json())["error"]["code"]) == (409, "CONFLICT")

    async def test_unknown_ids_are_404_for_get_patch_delete(self, client: Any, pc_db: Any) -> None:
        headers = admin_headers(pc_db)
        assert (await client.get(f"{_base(pc_db)}/999", headers=headers)).status_code == 404
        assert (
            await client.patch(
                f"{_base(pc_db)}/999", headers=headers, data=json.dumps({"enabled": True})
            )
        ).status_code == 404
        assert (await client.delete(f"{_base(pc_db)}/999", headers=headers)).status_code == 404

    async def test_empty_patch_is_400(self, client: Any, pc_db: Any, bot_tokens: Any) -> None:
        cid = (await (await _create(client, pc_db, bot_tokens)).get_json())["connection"]["id"]
        response = await client.patch(
            f"{_base(pc_db)}/{cid}", headers=admin_headers(pc_db), data="{}"
        )
        assert response.status_code == 400

    async def test_a_shared_link_reports_shared_and_refuses_changes(
        self, client: Any, pc_db: Any, bot_tokens: Any, fake_twitch: FakeTwitch
    ) -> None:
        from tests.provider_connections.support import grant_to

        cid = (await (await _create(client, pc_db, bot_tokens)).get_json())["connection"]["id"]
        await grant_to(
            pc_db,
            community_id=pc_db.seed.second_community_id,
            connection_id=await numeric_connection_id(pc_db, cid),
        )
        got = await (
            await client.get(f"{_base(pc_db)}/{cid}", headers=admin_headers(pc_db))
        ).get_json()
        assert got["connection"]["shared"] is True
        new_access, _ = fake_twitch.mint(account=BOT)
        response = await client.patch(
            f"{_base(pc_db)}/{cid}",
            headers=admin_headers(pc_db),
            data=json.dumps({"credentials": {"access_token": new_access}}),
        )
        assert response.status_code == 409
        deleted = await client.delete(f"{_base(pc_db)}/{cid}", headers=admin_headers(pc_db))
        assert (await deleted.get_json()) == {"success": True, "purged": False}

    async def test_cross_community_ids_are_404_not_403(
        self, client: Any, pc_db: Any, bot_tokens: Any
    ) -> None:
        cid = (await (await _create(client, pc_db, bot_tokens)).get_json())["connection"]["id"]
        sibling = _base(pc_db, pc_db.seed.second_community_id)
        headers = admin_headers(pc_db)
        assert (await client.get(f"{sibling}/{cid}", headers=headers)).status_code == 404
        assert (await client.delete(f"{sibling}/{cid}", headers=headers)).status_code == 404
        assert len(await raw_rows(pc_db, "platform_connections")) == 1

    async def test_vault_failure_is_a_503_that_never_names_the_key_value(
        self, client: Any, pc_db: Any, bot_tokens: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("CREDENTIAL_ENCRYPTION_KEY")
        response = await _create(client, pc_db, bot_tokens)
        assert response.status_code == 503
        body = await response.get_json()
        assert body["error"]["code"] == "CONNECTIONS_UNAVAILABLE"
        assert "CREDENTIAL_ENCRYPTION_KEY" not in json.dumps(body)  # generic text for 5xx

    async def test_the_default_service_is_built_lazily_from_install_dal(
        self, pc_app: Any, client: Any, pc_db: Any
    ) -> None:
        from blueprints.v1.provider_connections import SERVICE_CONFIG_KEY

        del pc_app.config[SERVICE_CONFIG_KEY]
        response = await client.get("/api/v1/connection-providers", headers=admin_headers(pc_db))
        assert response.status_code == 200
        assert SERVICE_CONFIG_KEY in pc_app.config


def _service_token(
    issuer: ServiceJwtIssuer,
    scope: str = "connections:list",
    service_id: str = SYSTEM_SERVICE_ID,
) -> str:
    return issuer.issue(service_id, scope)


def _svc(issuer: ServiceJwtIssuer, **kwargs: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {_service_token(issuer, **kwargs)}"}


def _bound(
    issuer: ServiceJwtIssuer, community_id: int, connection_id: int | None = None
) -> dict[str, str]:
    """Bearer for a community-bound ``connections:resolve`` token (what resolve now requires)."""
    extra = {"community": community_id}
    if connection_id is not None:
        extra["conn"] = connection_id
    token, _claims = issuer.issue_with_claims(
        SYSTEM_SERVICE_ID, "connections:resolve", extra_claims=extra
    )
    return {"Authorization": f"Bearer {token}"}


INTERNAL = "/api/v1/internal"


class TestInternalApi:
    async def test_list_and_resolve_for_the_data_plane(
        self, client: Any, pc_db: Any, bot_tokens: Any, service_issuer: ServiceJwtIssuer
    ) -> None:
        cid = (await (await _create(client, pc_db, bot_tokens)).get_json())["connection"]["id"]
        listed = await client.get(
            f"{INTERNAL}/provider-connections?provider=twitch&capability=chat_ingest",
            headers=_svc(service_issuer),
        )
        assert listed.status_code == 200
        body = await listed.get_json()
        assert set(body) == {"success", "items", "nextAfter"}
        (item,) = body["items"]
        assert set(item) == {
            "grantId",
            "connectionId",
            "communityId",
            "tenantId",
            "provider",
            "resourceType",
            "resourceId",
            "capabilities",
            "expiresAt",
            "updatedAt",
            "metadata",
            "kind",
            "secretVersion",
        }
        assert (item["connectionId"], item["communityId"], item["resourceId"]) == (
            await numeric_connection_id(pc_db, cid),
            pc_db.seed.community_id,
            CHANNEL_ID,
        )
        text = await listed.get_data(as_text=True)
        assert bot_tokens[0] not in text and bot_tokens[1] not in text

        resolved = await client.post(
            f"{INTERNAL}/communities/{pc_db.seed.community_id}/provider-connections/{cid}/resolve",
            headers=_bound(service_issuer, pc_db.seed.community_id),
        )
        assert resolved.status_code == 200
        out = await resolved.get_json()
        assert set(out) == {
            "success",
            "connectionId",
            "communityId",
            "provider",
            "kind",
            "accessToken",
            "expiresAt",
            "endpoint",
            "secret",
            "metadata",
        }
        assert (out["kind"], out["secret"]) == (1, None)
        assert out["accessToken"] == bot_tokens[0]
        assert bot_tokens[1] not in await resolved.get_data(
            as_text=True
        )  # refresh token never leaves
        assert out["metadata"]["bot_login"] == BOT.login

    async def test_resolve_refreshes_a_stale_token_for_the_caller(
        self,
        client: Any,
        pc_db: Any,
        bot_tokens: Any,
        service_issuer: ServiceJwtIssuer,
        clock: FakeClock,
        fake_twitch: FakeTwitch,
    ) -> None:
        cid = (await (await _create(client, pc_db, bot_tokens)).get_json())["connection"]["id"]
        clock.advance(seconds=14000)
        resolved = await client.post(
            f"{INTERNAL}/communities/{pc_db.seed.community_id}/provider-connections/{cid}/resolve",
            headers=_bound(service_issuer, pc_db.seed.community_id),
        )
        assert resolved.status_code == 200 and fake_twitch.refresh_calls == 1
        assert (await resolved.get_json())["accessToken"] != bot_tokens[0]

    async def test_every_internal_route_demands_a_machine_jwt(
        self, client: Any, pc_db: Any
    ) -> None:
        urls = [
            ("get", f"{INTERNAL}/provider-connections?provider=twitch"),
            ("post", f"{INTERNAL}/communities/1/provider-connections/1/resolve"),
        ]
        for method, url in urls:
            assert (await getattr(client, method)(url)).status_code == 401
            bad = await getattr(client, method)(url, headers={"Authorization": "Bearer not-a-jwt"})
            assert bad.status_code == 401
            # a user JWT is not a machine JWT
            user = {
                "Authorization": f"Bearer {make_user_token(user_id=1, scope='connections:resolve')}"
            }
            assert (await getattr(client, method)(url, headers=user)).status_code == 401
            # the old shared-key mechanism is not accepted
            key = await getattr(client, method)(url, headers={"X-Service-Key": "anything"})
            assert key.status_code == 401

    async def test_the_scope_is_exact(
        self, client: Any, pc_db: Any, service_issuer: ServiceJwtIssuer
    ) -> None:
        response = await client.get(
            f"{INTERNAL}/provider-connections?provider=twitch",
            headers=_svc(service_issuer, scope="other:scope"),
        )
        assert response.status_code == 401

    async def test_only_the_operator_plane_tenant_may_call(self, client: Any, pc_db: Any) -> None:
        from cryptography.hazmat.primitives.asymmetric import ec
        from flask_core.service_jwt import SigningKey

        private = ec.generate_private_key(ec.SECP256R1())
        issuer = ServiceJwtIssuer(
            keys={"k1": SigningKey("k1", private, private.public_key())},
            active_kid="k1",
            identities={
                SYSTEM_SERVICE_ID: ServiceIdentity(
                    SYSTEM_SERVICE_ID,
                    "waddlebot",
                    "svc-ingest",
                    frozenset({"connections:list"}),
                    tenant="acme-corp",
                )
            },
            audience=SERVICE_AUDIENCE,
        )
        client.app.config["SERVICE_JWT_VERIFIER"] = issuer.as_verifier()
        response = await client.get(
            f"{INTERNAL}/provider-connections?provider=twitch", headers=_svc(issuer)
        )
        assert (
            response.status_code == 403
        )  # a single-tenant service identity cannot enumerate tenants

    async def test_input_validation_on_the_list(
        self, client: Any, service_issuer: ServiceJwtIssuer
    ) -> None:
        h = _svc(service_issuer)
        assert (await client.get(f"{INTERNAL}/provider-connections", headers=h)).status_code == 400
        for query in (
            "provider=slack",
            "provider=twitch&capability=telepathy",
            "provider=twitch&after=-1",
            "provider=twitch&limit=5000",
        ):
            assert (
                await client.get(f"{INTERNAL}/provider-connections?{query}", headers=h)
            ).status_code == 400, query

    async def test_pagination_cursor_round_trip(
        self, client: Any, pc_db: Any, fake_twitch: FakeTwitch, service_issuer: ServiceJwtIssuer
    ) -> None:
        for n in range(3):
            login = f"chan{n}x"
            fake_twitch.channels[login] = f"90{n}"
            # The broadcaster's own token proves ownership of each extra channel.
            tokens = fake_twitch.mint(account=FakeAccount(user_id=f"90{n}", login=login))
            assert (
                await _create(client, pc_db, tokens, metadata={"channel_login": login})
            ).status_code == 201
        first = await (
            await client.get(
                f"{INTERNAL}/provider-connections?provider=twitch&limit=2",
                headers=_svc(service_issuer),
            )
        ).get_json()
        assert len(first["items"]) == 2 and first["nextAfter"] is not None
        second = await (
            await client.get(
                f"{INTERNAL}/provider-connections?provider=twitch&limit=2&after={first['nextAfter']}",
                headers=_svc(service_issuer),
            )
        ).get_json()
        assert len(second["items"]) == 1 and second["nextAfter"] is None

    async def test_resolve_refusals_carry_a_machine_readable_reason(
        self, client: Any, pc_db: Any, bot_tokens: Any, service_issuer: ServiceJwtIssuer
    ) -> None:
        created = (await (await _create(client, pc_db, bot_tokens)).get_json())["connection"]
        cid = created["id"]
        url = f"{INTERNAL}/communities/{pc_db.seed.community_id}/provider-connections/{cid}/resolve"
        await client.patch(
            f"{_base(pc_db)}/{cid}",
            headers=admin_headers(pc_db),
            data=json.dumps({"enabled": False}),
        )
        refused = await client.post(url, headers=_bound(service_issuer, pc_db.seed.community_id))
        assert refused.status_code == 409
        assert await refused.get_json() == {
            "success": False,
            "error": "not_usable",
            "reason": "disabled",
        }
        missing = await client.post(
            f"{INTERNAL}/communities/{pc_db.seed.community_id}/provider-connections/777/resolve",
            headers=_bound(service_issuer, pc_db.seed.community_id),
        )
        assert missing.status_code == 404

    async def test_provider_outage_during_refresh_is_retryable_unavailable(
        self,
        client: Any,
        pc_db: Any,
        bot_tokens: Any,
        service_issuer: ServiceJwtIssuer,
        clock: FakeClock,
        fake_twitch: FakeTwitch,
    ) -> None:
        cid = (await (await _create(client, pc_db, bot_tokens)).get_json())["connection"]["id"]
        clock.advance(seconds=14000)
        fake_twitch.down = True
        response = await client.post(
            f"{INTERNAL}/communities/{pc_db.seed.community_id}/provider-connections/{cid}/resolve",
            headers=_bound(service_issuer, pc_db.seed.community_id),
        )
        assert response.status_code == 503  # gRPC UNAVAILABLE: the retryable class
        assert response.detail == "connections temporarily unavailable"
        row = (await raw_rows(pc_db, "platform_connections"))[0]
        assert row["status"] == "active"  # an outage never kills the connection

    async def test_a_tampered_row_is_a_500_with_generic_text(
        self, client: Any, pc_db: Any, bot_tokens: Any, service_issuer: ServiceJwtIssuer
    ) -> None:
        cid = (await (await _create(client, pc_db, bot_tokens)).get_json())["connection"]["id"]
        await set_column(
            pc_db, "platform_connections", cid, access_token="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        )
        response = await client.post(
            f"{INTERNAL}/communities/{pc_db.seed.community_id}/provider-connections/{cid}/resolve",
            headers=_bound(service_issuer, pc_db.seed.community_id),
        )
        assert response.status_code == 500
        text = await response.get_data(as_text=True)
        assert "AAAA" not in text and "authentication" not in text  # no internals leaked


class TestHttpDoesNotLeakIntoLogs:
    async def test_http_flow_logs_no_secret(
        self,
        client: Any,
        pc_db: Any,
        bot_tokens: Any,
        service_issuer: ServiceJwtIssuer,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        for name in (
            "services.provider_connections",
            "blueprints.v1.provider_connections",
            "httpx",
        ):
            caplog.set_level(logging.DEBUG, logger=name)
        created = await _create(client, pc_db, bot_tokens)
        cid = (await created.get_json())["connection"]["id"]
        resolved = await client.post(
            f"{INTERNAL}/communities/{pc_db.seed.community_id}/provider-connections/{cid}/resolve",
            headers=_bound(service_issuer, pc_db.seed.community_id),
        )
        await client.get(_base(pc_db), headers=admin_headers(pc_db))
        await _create(client, pc_db, ("bogus-token", None))
        token = (await resolved.get_json())["accessToken"]
        records = [
            r
            for r in caplog.records
            if r.name.startswith(
                ("services.provider_connections", "blueprints.v1.provider_connections", "httpx")
            )
        ]
        assert len(records) > 3
        text = "\n".join(r.getMessage() for r in records)
        for secret in (*bot_tokens, token, "bogus-token", _service_token(service_issuer)):
            assert secret not in text
        assert BOT.login not in text and CHANNEL_LOGIN not in text


# --------------------------------------------------------------------------
# Static-secret kinds (migration 0064) over HTTP
# --------------------------------------------------------------------------

STATIC_FLAG = "waddles.integrations.static_connections"
SECRET_TOKEN = "HTTP-STATIC-SECRET-abcdef0123456789"


def _static_body(**overrides: Any) -> str:
    body: dict[str, Any] = {
        "provider": "external_http",
        "secret": {"scheme": 1, "document": {"token": SECRET_TOKEN}},
        "metadata": {"url": "https://hooks.example.com/waddles"},
    }
    body.update(overrides)
    return json.dumps(body)


async def _create_static_http(client: Any, db: Any, **overrides: Any) -> Any:
    return await client.post(_base(db), headers=admin_headers(db), data=_static_body(**overrides))


class TestStaticConnectionsApi:
    async def test_creating_static_kind_requires_flag(
        self, static_client: Any, pc_db: Any, entitlements: Entitlements
    ) -> None:
        entitlements.flag_off(STATIC_FLAG)
        response = await _create_static_http(static_client, pc_db)
        assert response.status_code == 402
        assert (await response.get_json())["error"]["code"] == "FEATURE_NOT_ENABLED"
        assert await raw_rows(pc_db, "platform_connections") == []
        # the base feature is still on: listing works and nothing static is advertised
        listing = await static_client.get(
            "/api/v1/connection-providers", headers=admin_headers(pc_db)
        )
        assert [p["provider"] for p in (await listing.get_json())["providers"]] == ["twitch"]

    async def test_the_free_tier_cannot_create_a_static_connection(
        self, static_client: Any, pc_db: Any, entitlements: Entitlements
    ) -> None:
        entitlements.set_tier("free")
        assert (await _create_static_http(static_client, pc_db)).status_code == 402

    async def test_static_connection_secret_never_in_admin_dto_or_list(
        self, static_client: Any, pc_db: Any
    ) -> None:
        created = await _create_static_http(static_client, pc_db)
        assert created.status_code == 201
        raw_body = await created.get_data(as_text=True)
        body = json.loads(raw_body)
        conn = body["connection"]
        assert set(body) == {"success", "connection"}
        assert set(conn) == ADMIN_FIELDS  # an extra field fails loudly (regression field-set test)
        assert (conn["provider"], conn["resourceType"], conn["kind"]) == (
            "external_http",
            "external_http",
            2,
        )
        assert conn["hasRefreshToken"] is False and conn["usable"] is True
        assert conn["capabilities"] == ["dispatch"]
        assert set(conn["metadata"]) == {"url", "secret_scheme", "capabilities"}
        assert conn["id"] == (await raw_rows(pc_db, "platform_connections"))[0]["public_id"]
        listed = await static_client.get(_base(pc_db), headers=admin_headers(pc_db))
        got = await static_client.get(f"{_base(pc_db)}/{conn['id']}", headers=admin_headers(pc_db))
        for response in (listed, got):
            text = await response.get_data(as_text=True)
            assert SECRET_TOKEN not in text and "token" not in json.loads(text).get(
                "connection", {}
            )
        assert set((await listed.get_json())["connections"][0]) == ADMIN_FIELDS
        assert SECRET_TOKEN not in raw_body

    async def test_the_descriptor_advertises_kind_and_schemes(
        self, static_client: Any, pc_db: Any
    ) -> None:
        response = await static_client.get(
            "/api/v1/connection-providers", headers=admin_headers(pc_db)
        )
        by_name = {p["provider"]: p for p in (await response.get_json())["providers"]}
        assert set(by_name) == {"twitch", "external_http", "aws_lambda", "gcp_function"}
        assert (by_name["external_http"]["kind"], by_name["external_http"]["secretSchemes"]) == (
            2,
            [1, 2, 3],
        )
        assert by_name["aws_lambda"]["secretSchemes"] == [4]
        assert by_name["gcp_function"]["secretSchemes"] == [5]
        assert by_name["external_http"]["credentialFields"] == []

    async def test_unknown_provider_still_unsupported(self, static_client: Any, pc_db: Any) -> None:
        response = await _create_static_http(static_client, pc_db, provider="carrier_pigeon")
        assert response.status_code == 400
        assert (await response.get_json())["error"]["code"] == "UNKNOWN_PROVIDER"

    async def test_the_credentials_and_secret_shapes_are_not_interchangeable(
        self, static_client: Any, pc_db: Any, bot_tokens: Any
    ) -> None:
        both = await _create_static_http(static_client, pc_db, credentials={"access_token": "x"})
        assert both.status_code == 400
        no_secret = await static_client.post(
            _base(pc_db),
            headers=admin_headers(pc_db),
            data=json.dumps(
                {"provider": "external_http", "metadata": {"url": "https://a.example"}}
            ),
        )
        assert no_secret.status_code == 400
        oauth_with_secret = await _create(
            static_client, pc_db, bot_tokens, secret={"scheme": 1, "document": {"token": "x"}}
        )
        assert oauth_with_secret.status_code == 400
        oauth_without_credentials = await static_client.post(
            _base(pc_db),
            headers=admin_headers(pc_db),
            data=json.dumps({"provider": "twitch", "metadata": {"channel_login": CHANNEL_LOGIN}}),
        )
        assert oauth_without_credentials.status_code == 400
        assert await raw_rows(pc_db, "platform_connections") == []

    @pytest.mark.parametrize(
        "overrides",
        [
            {"secret": {"scheme": 1, "document": {"token": "x", "extra": "y"}}},
            {"secret": {"scheme": 1, "document": {}}},
            {"secret": {"scheme": 99, "document": {"token": "x"}}},
            {"secret": {"scheme": 4, "document": {"access_key_id": "a", "secret_access_key": "b"}}},
            {"secret": {"scheme": "bearer", "document": {"token": "x"}}},
            {"secret": {"scheme": 1, "document": {"token": 5}}},
            {"secret": {"scheme": 1, "document": {"token": "x"}, "extra": 1}},
            {"metadata": {"url": "http://insecure.example"}},
            {"metadata": {"url": "https://169.254.169.254/latest"}},
            {"metadata": {}},
        ],
    )
    async def test_hostile_or_malformed_static_bodies_are_400_and_store_nothing(
        self, static_client: Any, pc_db: Any, overrides: dict[str, Any]
    ) -> None:
        response = await _create_static_http(static_client, pc_db, **overrides)
        assert response.status_code == 400
        assert SECRET_TOKEN not in await response.get_data(as_text=True)
        assert await raw_rows(pc_db, "platform_connections") == []

    async def test_aws_and_gcp_create_over_http(self, static_client: Any, pc_db: Any) -> None:
        aws = await _create_static_http(
            static_client,
            pc_db,
            provider="aws_lambda",
            secret={
                "scheme": 4,
                "document": {"access_key_id": "AKIAX", "secret_access_key": "S3CR3T"},
            },
            metadata={"region": "us-east-1", "function": "hook"},
        )
        assert aws.status_code == 201 and (await aws.get_json())["connection"]["kind"] == 3
        gcp = await _create_static_http(
            static_client,
            pc_db,
            provider="gcp_function",
            secret={"scheme": 5, "document": {"client_email": "a@b.c", "private_key": "PEM"}},
            metadata={"project": "my-project-1", "region": "us-central1", "function": "hook"},
        )
        assert gcp.status_code == 201 and (await gcp.get_json())["connection"]["kind"] == 4
        bad_region = await _create_static_http(
            static_client,
            pc_db,
            provider="aws_lambda",
            secret={"scheme": 4, "document": {"access_key_id": "A", "secret_access_key": "B"}},
            metadata={"region": "us-east-1\n", "function": "hook"},
        )
        assert bad_region.status_code == 400

    async def test_auth_chain_applies_to_static_create(
        self, static_client: Any, pc_db: Any
    ) -> None:
        assert (await static_client.post(_base(pc_db), data=_static_body())).status_code == 401
        outsider_id = int(pc_db.dal.hub_users.insert(username="static-outsider"))
        pc_db.dal.commit()
        outsider_viewer = admin_headers(pc_db, scope="*:read", user_id=outsider_id)
        assert (
            await static_client.post(_base(pc_db), headers=outsider_viewer, data=_static_body())
        ).status_code == 403
        narrow = admin_headers(pc_db, scope="something:else")
        assert (
            await static_client.post(_base(pc_db), headers=narrow, data=_static_body())
        ).status_code == 403
        other = await static_client.post(
            _base(pc_db, pc_db.seed.other_community_id),
            headers=admin_headers(pc_db),
            data=_static_body(),
        )
        assert other.status_code == 404
        assert await raw_rows(pc_db, "platform_connections") == []

    async def test_patching_a_static_link_is_refused_but_the_switch_works(
        self, static_client: Any, pc_db: Any
    ) -> None:
        cid = (await (await _create_static_http(static_client, pc_db)).get_json())["connection"][
            "id"
        ]
        url = f"{_base(pc_db)}/{cid}"
        refused = await static_client.patch(
            url,
            headers=admin_headers(pc_db),
            data=json.dumps({"credentials": {"access_token": "x"}}),
        )
        assert refused.status_code == 400
        off = await static_client.patch(
            url, headers=admin_headers(pc_db), data=json.dumps({"enabled": False})
        )
        assert off.status_code == 200 and (await off.get_json())["connection"]["enabled"] is False
        deleted = await static_client.delete(url, headers=admin_headers(pc_db))
        assert deleted.status_code == 200 and (await deleted.get_json())["purged"] is True


class TestValidationErrorsDoNotEchoSecrets:
    """A secret in a position that fails pydantic validation must not come back in the 400 body."""

    @pytest.mark.parametrize(
        "payload",
        [
            # secret string in the int `scheme` field of SecretBody
            {
                "provider": "external_http",
                "secret": {"scheme": "LEAKME-secret-value", "document": {"token": "x"}},
                "metadata": {"url": "https://a.example"},
            },
            # non-string document value carrying a secret-looking structure
            {
                "provider": "external_http",
                "secret": {"scheme": 1, "document": {"token": {"nested": "LEAKME-secret-value"}}},
                "metadata": {"url": "https://a.example"},
            },
            # unknown key whose NAME is the secret (extra=forbid reports the key)
            {
                "provider": "external_http",
                "secret": {"scheme": 1, "document": {"token": "x"}, "LEAKME-secret-value": 1},
                "metadata": {"url": "https://a.example"},
            },
            # CredentialsBody: secret in a position that must be str|None
            {
                "provider": "twitch",
                "credentials": {"access_token": ["LEAKME-secret-value"]},
                "metadata": {"channel_login": "x"},
            },
            {
                "provider": "twitch",
                "credentials": {"access_token": "ok", "LEAKME-secret-value": "x"},
                "metadata": {"channel_login": "x"},
            },
        ],
    )
    async def test_the_error_body_never_contains_the_submitted_value(
        self, static_client: Any, pc_db: Any, payload: dict[str, Any]
    ) -> None:
        response = await static_client.post(
            _base(pc_db), headers=admin_headers(pc_db), data=json.dumps(payload)
        )
        assert response.status_code == 400
        assert "LEAKME" not in await response.get_data(as_text=True)
