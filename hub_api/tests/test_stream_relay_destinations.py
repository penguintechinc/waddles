"""Relay destinations (WP2): routes, per-action scopes, tier cap, SSRF guard, test RPC, no leaks.

Real DB (file-backed pydal `streaming_db`) and the real seal/open path; only the svc-streaming
gRPC peer is replaced by an in-process stub (and the no-config path runs the real client).
Every "never leaks" assertion reports a non-zero examined count (Verification Integrity).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from quart import Quart
from quart_schema import QuartSchema
from waddles.streaming.internal.v1 import relay_pb2

import blueprints.v1.streaming as streaming_module
from blueprints.v1.streaming import streaming_bp
from services import stream_keys_service as svc
from services import stream_relay_policy as policy
from services.community_tier_service import TIER_CODE_PREMIUM
from services.schema import bind_community_tier_tables
from services.stream_destination_crypto import FIELD_SERVER_URL, FIELD_STREAM_KEY, StreamRelayCrypto
from services.stream_relay_client import RelayClient, RelayUnavailableError
from tests.community_ids import install_community_ids, public_id
from tests.conftest import TENANT_SLUG, make_user_token, role_kind_fields
from tests.test_v1_streaming_blueprint import _FixedRelayKeys, _test_config

#: Synthetic, built at runtime (not a credential); distinctive so a leak is unambiguous.
KEY = "live_" + "TOPSECRET" * 3
KEY2 = "live_" + "ROTATED" * 3
DEST = {"platform": "twitch", "server_url": "rtmp://8.8.8.8/app", "stream_key": KEY}
SCOPE_READ = "stream:destinations.read"
SCOPE_MANAGE = "stream:destinations.manage"
SCOPE_TEST = "stream:destinations.test"

DTO_FIELDS = {
    "id",
    "platform",
    "platform_code",
    "rtmp_url",
    "max_resolution",
    "video_codec",
    "enabled",
    "force_cut",
    "created_at",
    "key_set",
    "key_reentry_required",
    "last_result_code",
    "last_checked_at",
}


class _Issuer:
    """Machine-JWT issuer stand-in: records the scope it was asked for."""

    def __init__(self) -> None:
        self.scopes: list[str] = []

    def issue(self, service_id: str, scope: str, *, ttl_seconds: int) -> str:
        self.scopes.append(scope)
        return "machine-jwt"


class _Stub:
    """`RelayServiceStub` stand-in returning a fixed response (or raising)."""

    def __init__(self, code: int, message: str = "ok", exc: BaseException | None = None) -> None:
        self.code, self.message, self.exc = code, message, exc
        self.requests: list[Any] = []

    async def TestDestination(self, request: Any, **_: Any) -> Any:  # noqa: N802 - gRPC name
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        return relay_pb2.TestDestinationResponse(result_code=self.code, message=self.message)


@pytest.fixture
def app(streaming_db: Any) -> Quart:
    bind_community_tier_tables(streaming_db.dal, migrate=True)
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.config["dal"] = streaming_db.dal
    quart_app.config["async_dal"] = streaming_db
    quart_app.config["HUB_API_CONFIG"] = _test_config()
    quart_app.config["stream_relay_keys"] = _FixedRelayKeys()
    install_community_ids(quart_app, streaming_db.dal)
    quart_app.register_blueprint(streaming_bp)
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


@pytest.fixture(autouse=True)
def flag(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Relay flag ON by default; tests flip `flag.return_value` for the OFF behaviour."""
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "22" * 32)
    monkeypatch.delenv("STREAMING_RTC_GRPC_TARGET", raising=False)
    stub = AsyncMock(return_value=True)
    monkeypatch.setattr(streaming_module, "feature_enabled", stub)
    return stub


@pytest.fixture
def relay_stub(monkeypatch: pytest.MonkeyPatch) -> _Stub:
    stub = _Stub(relay_pb2.TEST_DESTINATION_RESULT_OK, message=f"rtmp://8.8.8.8/app/{KEY}")
    monkeypatch.setattr(
        streaming_module,
        "_relay_client",
        RelayClient(stub=stub, issuer_provider=_Issuer, timeout_seconds=1.0),  # type: ignore[arg-type]
    )
    return stub


def _community(db: Any, name: str = "relay-community") -> tuple[int, str]:
    tenant = db.dal(db.dal.tenants.slug == TENANT_SLUG).select().first()
    cid: int = db.dal.communities.insert(name=name, tenant_id=int(tenant.id))
    db.dal.commit()
    return cid, public_id(db, cid)


def _member(db: Any, cid: int, *, user_id: int, role: str, scopes: list[str]) -> dict[str, str]:
    role_id = db.dal.community_roles.insert(
        community_id=cid, name=role, base_claims={"scopes": scopes}, **role_kind_fields(role)
    )
    db.dal.community_members.insert(
        community_id=cid,
        user_id=str(user_id),
        role=role,
        community_role_id=role_id,
        is_active=True,
    )
    db.dal.commit()
    return {"Authorization": f"Bearer {make_user_token(user_id=user_id)}"}


def _admin(db: Any, cid: int, user_id: int = 1) -> dict[str, str]:
    return _member(db, cid, user_id=user_id, role="community-admin", scopes=[])


def _premium(db: Any, cid: int) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    tenant = db.dal(db.dal.tenants.slug == TENANT_SLUG).select().first()
    db.dal.community_tier_allocations.insert(
        public_id=str(uuid.uuid4()),
        tenant_id=int(tenant.id),
        community_id=cid,
        tier_code=TIER_CODE_PREMIUM,
        source_code=1,
        allocated_at=now,
        last_active_at=now,
        created_at=now,
        updated_at=now,
    )
    db.dal.commit()


def _url(cuuid: str, tail: str = "") -> str:
    return f"/api/v1/admin/{cuuid}/streams/destinations{tail}"


async def _setup(client: Any, db: Any) -> tuple[int, str, dict[str, str]]:
    cid, cuuid = _community(db)
    headers = _admin(db, cid)
    assert (await client.post(f"/api/v1/admin/{cuuid}/streams", headers=headers)).status_code == 201
    return cid, cuuid, headers


async def _add(client: Any, cuuid: str, headers: dict[str, str], **over: Any) -> Any:
    return await client.post(_url(cuuid), headers=headers, json={**DEST, **over})


def _rows(db: Any) -> int:
    return int(db.dal(db.dal.streaming_destinations.id > 0).count())


class TestScopeMatrix:
    """Each route needs exactly its own per-action scope; config.manage alone grants none."""

    ROUTES = (
        ("get", "", SCOPE_READ),
        ("get", "/{d}", SCOPE_READ),
        ("post", "", SCOPE_MANAGE),
        ("patch", "/{d}", SCOPE_MANAGE),
        ("put", "/{d}/force-cut", SCOPE_MANAGE),
        ("post", "/{d}/test", SCOPE_TEST),
        ("delete", "/{d}", SCOPE_MANAGE),
    )

    @pytest.mark.parametrize(
        "held",
        [SCOPE_READ, SCOPE_MANAGE, SCOPE_TEST, "stream:config.manage", "overlay:manage"],
    )
    async def test_matrix(
        self, client: Any, streaming_db: Any, relay_stub: _Stub, held: str
    ) -> None:
        cid, cuuid, admin = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, admin)).get_json())["destination"]["id"]
        headers = _member(streaming_db, cid, user_id=7, role="relay-custom", scopes=[held])
        examined = 0
        for method, tail, needed in self.ROUTES:
            body = {"enabled": True} if method == "patch" else None
            kwargs: dict[str, Any] = {"headers": headers}
            if body is not None:
                kwargs["json"] = body
            if method == "post" and tail == "":
                kwargs["json"] = DEST
            response = await getattr(client, method)(_url(cuuid, tail.format(d=did)), **kwargs)
            examined += 1
            if held == needed:
                assert response.status_code in (200, 201), (method, tail, response.status_code)
            else:
                assert response.status_code == 403, (method, tail, held)
        assert examined == len(self.ROUTES)

    def test_scopes_registered_admin_level_only(self) -> None:
        from services import scope_registry as reg

        new = {SCOPE_READ, SCOPE_MANAGE, SCOPE_TEST}
        assert new <= reg.all_scopes()
        assert not new & set(reg.MODERATOR_SEED_SCOPES)


class TestTierCap:
    async def test_free_fourth_enabled_is_402_upsell_and_existing_rows_kept(
        self, client: Any, streaming_db: Any
    ) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        for _ in range(3):
            assert (await _add(client, cuuid, headers)).status_code == 201
        response = await _add(client, cuuid, headers)
        assert response.status_code == 402
        error = (await response.get_json())["error"]
        assert error["code"] == "RELAY_DESTINATION_CAP_REACHED"
        assert error["details"]["upgrade"] is True
        assert error["details"]["limit"] == 3 and error["details"]["requiredTier"] == "premium"
        assert "Premium" in error["message"]
        assert _rows(streaming_db) == 3
        # A disabled 4th is fine (only ENABLED rows consume the tier cap)...
        disabled = await _add(client, cuuid, headers, enabled=False)
        assert disabled.status_code == 201
        did = (await disabled.get_json())["destination"]["id"]
        # ...but enabling it is the same 402, and the row stays disabled.
        flip = await client.patch(_url(cuuid, f"/{did}"), headers=headers, json={"enabled": True})
        assert flip.status_code == 402
        listing = (await (await client.get(_url(cuuid), headers=headers)).get_json())[
            "destinations"
        ]
        assert sum(d["enabled"] for d in listing) == 3 and len(listing) == 4

    async def test_premium_is_unlimited(self, client: Any, streaming_db: Any) -> None:
        cid, cuuid, headers = await _setup(client, streaming_db)
        _premium(streaming_db, cid)
        for _ in range(6):
            assert (await _add(client, cuuid, headers)).status_code == 201

    async def test_downgrade_never_strips_rows(self, client: Any, streaming_db: Any) -> None:
        cid, cuuid, headers = await _setup(client, streaming_db)
        _premium(streaming_db, cid)
        for _ in range(5):
            assert (await _add(client, cuuid, headers)).status_code == 201
        streaming_db.dal(streaming_db.dal.community_tier_allocations.community_id == cid).delete()
        streaming_db.dal.commit()
        assert (await _add(client, cuuid, headers)).status_code == 402
        listing = (await (await client.get(_url(cuuid), headers=headers)).get_json())[
            "destinations"
        ]
        assert len(listing) == 5 and all(d["enabled"] for d in listing)

    async def test_parallel_creates_at_cap_minus_one_exactly_one_wins(
        self, client: Any, streaming_db: Any
    ) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        for _ in range(2):
            assert (await _add(client, cuuid, headers)).status_code == 201
        responses = await asyncio.gather(*(_add(client, cuuid, headers) for _ in range(6)))
        codes = sorted(r.status_code for r in responses)
        assert codes == [201] + [402] * 5, codes
        assert _rows(streaming_db) == 3

    async def test_parallel_enables_at_cap_minus_one_exactly_one_wins(
        self, client: Any, streaming_db: Any
    ) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        for _ in range(2):
            assert (await _add(client, cuuid, headers)).status_code == 201
        ids = [
            (await (await _add(client, cuuid, headers, enabled=False)).get_json())["destination"][
                "id"
            ]
            for _ in range(5)
        ]
        responses = await asyncio.gather(
            *(
                client.patch(_url(cuuid, f"/{d}"), headers=headers, json={"enabled": True})
                for d in ids
            )
        )
        codes = sorted(r.status_code for r in responses)
        assert codes == [200] + [402] * 4, codes
        dal = streaming_db.dal
        assert dal(dal.streaming_destinations.enabled == True).count() == 3  # noqa: E712

    async def test_absolute_ceiling_applies_to_premium_and_disabled(
        self, client: Any, streaming_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("STREAM_RELAY_MAX_DESTINATIONS_PER_COMMUNITY", "4")
        cid, cuuid, headers = await _setup(client, streaming_db)
        _premium(streaming_db, cid)
        for enabled in (True, False, False, True):
            assert (await _add(client, cuuid, headers, enabled=enabled)).status_code == 201
        assert (await _add(client, cuuid, headers, enabled=False)).status_code == 409
        assert _rows(streaming_db) == 4

    def test_bad_cap_env_fails_loud(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("STREAM_RELAY_FREE_MAX_DESTINATIONS", "-1")
        with pytest.raises(ValueError):
            policy.max_enabled_destinations("free")
        assert policy.max_enabled_destinations("premium") is None


class TestDtoAndPatch:
    async def test_exact_field_sets_on_every_route(
        self, client: Any, streaming_db: Any, relay_stub: _Stub
    ) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        created = await (await _add(client, cuuid, headers)).get_json()
        did = created["destination"]["id"]
        one = await (await client.get(_url(cuuid, f"/{did}"), headers=headers)).get_json()
        patched = await (
            await client.patch(
                _url(cuuid, f"/{did}"), headers=headers, json={"max_resolution": "720p"}
            )
        ).get_json()
        listing = await (await client.get(_url(cuuid), headers=headers)).get_json()
        tested = await (await client.post(_url(cuuid, f"/{did}/test"), headers=headers)).get_json()
        for body in (created, one, patched):
            assert set(body) == {"success", "destination"}
            assert set(body["destination"]) == DTO_FIELDS
        assert set(listing) == {"success", "destinations"}
        assert set(listing["destinations"][0]) == DTO_FIELDS
        assert set(tested) == {"success", "result"}
        assert set(tested["result"]) == {"destination_id", "result_code", "message"}
        assert patched["destination"]["max_resolution"] == "720p"
        assert one["destination"]["rtmp_url"] == "rtmp://8.8.8.8"  # scheme://host only
        uuid.UUID(did)

    async def test_platform_code_enum_input(self, client: Any, streaming_db: Any) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        body = {"platform_code": 4, "server_url": "rtmps://8.8.4.4:443/app", "stream_key": KEY}
        dest = (await (await client.post(_url(cuuid), headers=headers, json=body)).get_json())[
            "destination"
        ]
        assert dest["platform"] == "kick" and dest["platform_code"] == 4
        for bad in (
            {"platform_code": 9},
            {"platform_code": True},
            {"platform_code": 1, "platform": "kick"},
        ):
            payload = {**body, **bad}
            assert (
                await client.post(_url(cuuid), headers=headers, json=payload)
            ).status_code == 400

    async def test_rotate_key_only_reseals_and_keeps_url(
        self, client: Any, streaming_db: Any
    ) -> None:
        cid, cuuid, headers = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        response = await client.patch(
            _url(cuuid, f"/{did}"), headers=headers, json={"stream_key": KEY2}
        )
        assert response.status_code == 200
        row = (
            streaming_db.dal(streaming_db.dal.streaming_destinations.public_id == did)
            .select()
            .first()
        )
        relay = StreamRelayCrypto(_FixedRelayKeys())
        opened = {
            f: await svc.open_destination_secret(
                streaming_db, streaming_db.dal, community_id=cid, row=row, field=f, relay=relay
            )
            for f in (FIELD_STREAM_KEY, FIELD_SERVER_URL)
        }
        assert opened == {FIELD_STREAM_KEY: KEY2, FIELD_SERVER_URL: "rtmp://8.8.8.8/app"}

    async def test_legacy_row_needs_both_and_patch_validation(
        self, client: Any, streaming_db: Any
    ) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        dal = streaming_db.dal
        dal(dal.streaming_destinations.public_id == did).update(seal_format=1)
        dal.commit()
        path = _url(cuuid, f"/{did}")
        assert (
            await client.patch(path, headers=headers, json={"stream_key": KEY2})
        ).status_code == 400
        both = await client.patch(
            path, headers=headers, json={"stream_key": KEY2, "server_url": "rtmp://8.8.4.4/a"}
        )
        assert both.status_code == 200
        assert (await both.get_json())["destination"]["key_reentry_required"] is False
        for bad in ({}, {"platform": "kick"}, {"enabled": "yes"}, {"max_resolution": "8k"}):
            assert (await client.patch(path, headers=headers, json=bad)).status_code == 400
        missing = _url(cuuid, f"/{uuid.uuid4()}")
        assert (
            await client.patch(missing, headers=headers, json={"enabled": False})
        ).status_code == 404


class TestNoKeyLeak:
    async def test_key_never_in_any_response_or_log(
        self, client: Any, streaming_db: Any, relay_stub: _Stub, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        _, cuuid, headers = await _setup(client, streaming_db)
        bodies: list[str] = []

        async def call(method: str, tail: str, **kw: Any) -> Any:
            response = await getattr(client, method)(_url(cuuid, tail), headers=headers, **kw)
            bodies.append(await response.get_data(as_text=True))
            return response

        did = (await (await call("post", "", json=DEST)).get_json())["destination"]["id"]
        await call("post", "", json={**DEST, "server_url": f"rtmp://10.0.0.1/app/{KEY}"})  # 400
        await call("post", "", json={**DEST, "stream_key": KEY + "x" * 600})  # 400
        await call("get", "")
        await call("get", f"/{did}")
        await call("patch", f"/{did}", json={"stream_key": KEY2})
        await call("patch", f"/{did}", json={"server_url": f"rtmp://8.8.4.4/live/{KEY}"})
        await call("post", f"/{did}/test")  # stub message carries the key: must not be relayed
        await call("put", f"/{did}/force-cut")
        for _ in range(3):
            await call("post", "", json=DEST)  # the 4th enabled -> 402
        await call("delete", f"/{did}")
        records = [r.getMessage() for r in caplog.records]
        assert len(bodies) == 13 and len(records) > 0
        haystack = "\n".join(bodies + records)
        for secret in (KEY, KEY2, "/app", "/live"):
            assert secret not in haystack, secret
        assert any("RELAY_DESTINATION_CAP_REACHED" in b for b in bodies)

    async def test_lifecycle_logs_use_community_uuid(
        self, client: Any, streaming_db: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO)
        cid, cuuid, headers = await _setup(client, streaming_db)
        await client.post(f"/api/v1/admin/{cuuid}/streams/key/regenerate", headers=headers)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        await client.delete(_url(cuuid, f"/{did}"), headers=headers)
        lines = [r.getMessage() for r in caplog.records if r.name == svc.log.name]
        events = ("stream_config_created", "stream_key_rotated", "stream_destination_removed")
        for event in events:
            matching = [ln for ln in lines if ln.startswith(event)]
            assert matching, event
            assert all(f"community_uuid={cuuid}" in ln for ln in matching)
        assert not any("community_id=" in ln for ln in lines)


class TestSsrfGuard:
    @pytest.mark.parametrize(
        "url",
        [
            "rtmp://127.0.0.1/app",
            "rtmp://10.0.0.5/app",
            "rtmp://192.168.1.1/app",
            "rtmp://169.254.169.254/app",
            "rtmp://100.64.0.10/app",  # CGNAT / cluster ranges
            "rtmp://0.0.0.0/app",
            "rtmp://[::1]/app",
            "rtmp://[fd00::1]/app",
            "rtmp://[::ffff:10.0.0.1]/app",
            "rtmp://localhost/app",
            "rtmp://svc-streaming/app",
            "rtmp://hub-api.waddles.svc.cluster.local/app",
            "rtmp://metadata.google.internal/app",
            "http://8.8.8.8/app",
            "rtmp://user:pw@8.8.8.8/app",
        ],
    )
    async def test_route_rejects(self, client: Any, streaming_db: Any, url: str) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        response = await _add(client, cuuid, headers, server_url=url)
        assert response.status_code == 400
        assert _rows(streaming_db) == 0

    async def test_hostname_resolving_private_rejected_public_allowed(
        self, client: Any, streaming_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        table = {"evil.example.com": "10.1.2.3", "good.example.com": "8.8.8.8"}

        def fake(host: str, *_: Any, **__: Any) -> list[Any]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], 0))]

        monkeypatch.setattr(policy.socket, "getaddrinfo", fake)
        _, cuuid, headers = await _setup(client, streaming_db)
        bad = await _add(client, cuuid, headers, server_url="rtmp://evil.example.com/app")
        assert bad.status_code == 400
        good = await _add(client, cuuid, headers, server_url="rtmps://good.example.com:443/app")
        assert good.status_code == 201

    async def test_patch_url_is_guarded(self, client: Any, streaming_db: Any) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        response = await client.patch(
            _url(cuuid, f"/{did}"), headers=headers, json={"server_url": "rtmp://10.0.0.1/a"}
        )
        assert response.status_code == 400

    @pytest.mark.parametrize(
        ("addr", "allowed"),
        [
            # NAT64 well-known + local-use prefixes
            ("64:ff9b::a9fe:a9fe", False),  # 169.254.169.254
            ("64:ff9b::a00:1", False),  # 10.0.0.1
            ("64:ff9b::7f00:1", False),  # 127.0.0.1
            ("64:ff9b::808:808", True),  # 8.8.8.8
            ("64:ff9b:1::a9fe:a9fe", False),
            ("64:ff9b:1::808:808", True),
            # Teredo: server 8.8.8.8, client stored inverted
            ("2001:0:808:808::5601:5601", False),  # client 169.254.169.254
            ("2001:0:808:808::f5ff:fffe", False),  # client 10.0.0.1
            ("2001:0:808:808::80ff:fffe", False),  # client 127.0.0.1
            ("2001:0:a00:1::fefe:fefe", False),  # server 10.0.0.1
            ("2001:0:808:808::fefe:fefe", True),  # client 1.1.1.1
            # 6to4
            ("2002:a9fe:a9fe::1", False),
            ("2002:a00:1::1", False),
            ("2002:7f00:1::1", False),
            ("2002:808:808::1", True),
            # IPv4-mapped / IPv4-compatible
            ("::ffff:a9fe:a9fe", False),
            ("::ffff:808:808", True),
            ("::a9fe:a9fe", False),
            ("::808:808", False),  # IPv4-compatible refused outright
            ("::", False),
            ("::1", False),
            ("2606:4700:4700::1111", True),
            ("ff02::1", False),
            ("224.0.0.1", False),
        ],
    )
    def test_embedded_ipv4_forms(self, addr: str, allowed: bool) -> None:
        assert policy._ip_allowed(ipaddress.ip_address(addr)) is allowed

    async def test_nat64_metadata_rejected_at_route(self, client: Any, streaming_db: Any) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        response = await _add(client, cuuid, headers, server_url="rtmp://[64:ff9b::a9fe:a9fe]/a")
        assert response.status_code == 400


class TestFlagOff:
    async def test_every_destination_route_403_and_nothing_written(
        self, client: Any, streaming_db: Any, flag: AsyncMock, relay_stub: _Stub
    ) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        flag.return_value = False
        calls = [
            ("get", ""),
            ("get", f"/{did}"),
            ("post", ""),
            ("patch", f"/{did}"),
            ("put", f"/{did}/force-cut"),
            ("delete", f"/{did}"),
            ("post", f"/{did}/test"),
        ]
        for method, tail in calls:
            kw: dict[str, Any] = {"headers": headers}
            if method in ("post", "patch") and not tail.endswith("/test"):
                kw["json"] = DEST if method == "post" else {"enabled": False}
            response = await getattr(client, method)(_url(cuuid, tail), **kw)
            assert response.status_code == 403, (method, tail)
            assert (await response.get_json())["error"]["code"] == "FEATURE_DISABLED"
        assert flag.await_args.args[0] == "waddles.streaming.relay"
        assert _rows(streaming_db) == 1 and relay_stub.requests == []


class TestDestinationTest:
    async def test_ok_maps_closed_message_and_sends_uuids(
        self, client: Any, streaming_db: Any, relay_stub: _Stub
    ) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        body = await (await client.post(_url(cuuid, f"/{did}/test"), headers=headers)).get_json()
        assert body["result"]["result_code"] == relay_pb2.TEST_DESTINATION_RESULT_OK
        assert body["result"]["message"] == "Destination accepted the connection"
        sent = relay_stub.requests[0]
        assert (sent.api_version, sent.community_uuid, sent.destination_uuid) == ("v1", cuuid, did)

    async def test_unconfigured_peer_is_503_fail_closed(
        self, client: Any, streaming_db: Any
    ) -> None:
        """Real client, no STREAMING_RTC_GRPC_TARGET: 503, never a fake success."""
        _, cuuid, headers = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        response = await client.post(_url(cuuid, f"/{did}/test"), headers=headers)
        assert response.status_code == 503

    @pytest.mark.parametrize("code", [relay_pb2.TEST_DESTINATION_RESULT_UNSPECIFIED, 99])
    async def test_unknown_result_is_503(
        self, client: Any, streaming_db: Any, monkeypatch: pytest.MonkeyPatch, code: int
    ) -> None:
        stub = _Stub(code)
        monkeypatch.setattr(
            streaming_module,
            "_relay_client",
            RelayClient(stub=stub, issuer_provider=_Issuer),  # type: ignore[arg-type]
        )
        _, cuuid, headers = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        assert (await client.post(_url(cuuid, f"/{did}/test"), headers=headers)).status_code == 503

    async def test_missing_issuer_is_503(
        self, client: Any, streaming_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub = _Stub(relay_pb2.TEST_DESTINATION_RESULT_OK)
        monkeypatch.setattr(
            streaming_module, "_relay_client", RelayClient(stub=stub, issuer_provider=lambda: None)
        )  # type: ignore[arg-type]
        _, cuuid, headers = await _setup(client, streaming_db)
        did = (await (await _add(client, cuuid, headers)).get_json())["destination"]["id"]
        assert (await client.post(_url(cuuid, f"/{did}/test"), headers=headers)).status_code == 503
        assert stub.requests == []

    async def test_foreign_destination_404_never_reaches_peer(
        self, client: Any, streaming_db: Any, relay_stub: _Stub
    ) -> None:
        _, cuuid, headers = await _setup(client, streaming_db)
        response = await client.post(_url(cuuid, f"/{uuid.uuid4()}/test"), headers=headers)
        assert response.status_code == 404 and relay_stub.requests == []

    async def test_client_requests_test_scope_and_raises_on_rpc_error(self) -> None:
        import grpc

        issuer = _Issuer()
        err = grpc.aio.AioRpcError(
            grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata(), "down"
        )
        rpc_client = RelayClient(stub=_Stub(1, exc=err), issuer_provider=lambda: issuer)  # type: ignore[arg-type]
        with pytest.raises(RelayUnavailableError):
            await rpc_client.test_destination(
                community_uuid=str(uuid.uuid4()), destination_uuid=str(uuid.uuid4())
            )
        assert issuer.scopes == ["streaming.relay:test"]
