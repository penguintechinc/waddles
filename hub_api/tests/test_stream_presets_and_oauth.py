"""Tests for stream destination presets catalog + OBS-style OAuth autofill."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from quart import Quart
from quart_schema import QuartSchema

import blueprints.v1.streaming as streaming_module
from services import community_connections as conn_svc
from services import stream_keys_service as stream_svc
from services import stream_oauth_autofill as autofill_svc
from services import stream_presets_service as presets_svc
from services.credential_resolver import store_tenant_credentials
from services.schema import bind_guild_pairing_tables
from services.stream_destination_crypto import (
    FIELD_SERVER_URL,
    FIELD_STREAM_KEY,
    StreamRelayCrypto,
)
from tests.community_ids import install_community_ids, public_id
from tests.conftest import TENANT_SLUG, make_user_token, role_kind_fields
from tests.test_v1_streaming_blueprint import _FixedRelayKeys, _test_config


class _FakeRedis:
    """In-memory async Valkey stand-in supporting get/set/getdel."""

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self._store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self._store.get(key)

    async def getdel(self, key: str) -> str | None:
        return self._store.pop(key, None)


_PUBLIC_IDS: dict[int, str] = {}


def _community(db: Any, name: str = "preset-comm") -> int:
    tenant = db.dal(db.dal.tenants.slug == TENANT_SLUG).select().first()
    cid: int = db.dal.communities.insert(name=name, tenant_id=int(tenant.id))
    db.dal.commit()
    _PUBLIC_IDS[cid] = public_id(db, cid)
    return cid


def _admin(db: Any, *, community_id: int, user_id: int = 1) -> dict[str, str]:
    role_id = db.dal.community_roles.insert(
        community_id=community_id,
        name="community-admin",
        base_claims={"scopes": ["community:manage_members"]},
        **role_kind_fields("community-admin"),
    )
    db.dal.community_members.insert(
        community_id=community_id,
        user_id=str(user_id),
        community_role_id=role_id,
        is_active=True,
    )
    db.dal.commit()
    return {"Authorization": f"Bearer {make_user_token(user_id=user_id)}"}


def _url(cid: int, tail: str = "") -> str:
    return f"/api/v1/admin/{_PUBLIC_IDS[cid]}/streams{tail}"


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    redis = _FakeRedis()
    monkeypatch.setattr(autofill_svc, "_redis_client", lambda: redis)
    return redis


@pytest.fixture
def app(streaming_db: Any, _env: AsyncMock) -> Quart:
    bind_guild_pairing_tables(streaming_db.dal, migrate=True)
    tenant = streaming_db.dal(streaming_db.dal.tenants.slug == TENANT_SLUG).select().first()
    store_tenant_credentials(
        streaming_db.dal,
        tenant_id=int(tenant.id),
        is_global_tenant=False,
        platform="twitch",
        payload={"client_id": "tw-client-id", "client_secret": "tw-client-secret"},
        installed_by_user_id=None,
    )
    store_tenant_credentials(
        streaming_db.dal,
        tenant_id=int(tenant.id),
        is_global_tenant=False,
        platform="youtube",
        payload={"client_id": "yt-client-id", "client_secret": "yt-client-secret"},
        installed_by_user_id=None,
    )
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.config["dal"] = streaming_db.dal
    quart_app.config["async_dal"] = streaming_db
    quart_app.config["HUB_API_CONFIG"] = _test_config()
    quart_app.config["stream_relay_keys"] = _FixedRelayKeys()
    install_community_ids(quart_app, streaming_db.dal)
    quart_app.register_blueprint(streaming_module.streaming_bp)
    quart_app.register_blueprint(streaming_module.streaming_oauth_callback_bp)
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    presets_svc.clear_presets_cache()
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "33" * 32)
    monkeypatch.setenv("TWITCH_CLIENT_ID", "tw-client-id")
    monkeypatch.setenv("TWITCH_CLIENT_SECRET", "tw-client-secret")
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "yt-client-id")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "yt-client-secret")
    monkeypatch.setattr(presets_svc, "validate_outbound_url", AsyncMock(return_value="ok"))
    monkeypatch.setattr(autofill_svc, "validate_outbound_url", AsyncMock(return_value="ok"))
    monkeypatch.setattr(autofill_svc, "validate_relay_url", AsyncMock(return_value=None))
    monkeypatch.setattr(streaming_module, "validate_relay_url", AsyncMock(return_value=None))
    monkeypatch.setattr(conn_svc, "get_connection", AsyncMock(return_value=None))
    stub = AsyncMock(return_value=True)
    monkeypatch.setattr(streaming_module, "feature_enabled", stub)
    yield stub
    presets_svc.clear_presets_cache()
    monkeypatch.setattr(presets_svc, "_transport", None)
    monkeypatch.setattr(autofill_svc, "_transport", None)


class TestStreamPresets:
    async def test_live_twitch_fetch_strips_key_upgrades_rtmps_and_caches(
        self, client: Any, streaming_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200,
                json={
                    "ingests": [
                        {
                            "_id": 10,
                            "name": "US East: Ashburn, VA",
                            "url_template": "rtmp://iad05.contribute.live-video.net/app/{stream_key}",
                            "default": True,
                            "availability": 1.0,
                        },
                        {
                            "_id": 99,
                            "name": "Evil host",
                            "url_template": "rtmp://evil.example/app/{stream_key}",
                            "availability": 1.0,
                        },
                        {
                            "_id": 20,
                            "name": "Down pop",
                            "url_template": "rtmp://fra02.contribute.live-video.net/app/{stream_key}",
                            "availability": 0,
                        },
                    ]
                },
            )

        monkeypatch.setattr(presets_svc, "_transport", httpx.MockTransport(handler))
        cid = _community(streaming_db)
        headers = _admin(streaming_db, community_id=cid)

        r1 = await client.get(_url(cid, "/presets"), headers=headers)
        assert r1.status_code == 200
        body = await r1.get_json()
        assert body["success"] is True
        by_platform = {p["platform"]: p for p in body["platforms"]}
        assert set(by_platform) == {"twitch", "youtube", "kick", "facebook", "custom"}
        twitch = by_platform["twitch"]
        assert twitch["source"] == "live"
        assert twitch["oauth_configured"] is True
        assert len(twitch["servers"]) == 1
        assert twitch["servers"][0]["url"] == "rtmps://iad05.contribute.live-video.net:443/app"
        assert twitch["servers"][0]["recommended"] is True
        assert "{stream_key}" not in str(twitch)
        assert by_platform["kick"]["endpoint_mode"] == "template_manual"
        assert by_platform["kick"]["help_url"] == "https://kick.com/dashboard/settings/stream"

        # Second call hits 1h cache.
        r2 = await client.get(_url(cid, "/presets"), headers=headers)
        assert r2.status_code == 200
        assert calls == 1

    async def test_twitch_fetch_failure_falls_back_to_static_rtmps(
        self, client: Any, streaming_db: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503)

        monkeypatch.setattr(presets_svc, "_transport", httpx.MockTransport(fail))
        cid = _community(streaming_db)
        headers = _admin(streaming_db, community_id=cid)

        resp = await client.get(_url(cid, "/presets"), headers=headers)
        assert resp.status_code == 200
        twitch = next(p for p in (await resp.get_json())["platforms"] if p["platform"] == "twitch")
        assert twitch["source"] == "fallback"
        assert len(twitch["servers"]) >= 5
        assert all(s["url"].startswith("rtmps://") for s in twitch["servers"])


class TestOAuthAutofill:
    async def _setup(self, client: Any, db: Any) -> tuple[int, dict[str, str]]:
        cid = _community(db)
        headers = _admin(db, community_id=cid)
        r = await client.post(_url(cid), headers=headers)
        assert r.status_code == 201
        return cid, headers

    async def test_twitch_authorize_and_callback_seals_without_leaking_key(
        self,
        client: Any,
        streaming_db: Any,
        fake_redis: _FakeRedis,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        cid, headers = await self._setup(client, streaming_db)
        secret_key = "live_test_twitch_key_" + "0" * 12

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).startswith(autofill_svc.TWITCH_TOKEN_URL):
                return httpx.Response(200, json={"access_token": "ephemeral-tw-token"})
            if str(request.url).startswith(autofill_svc.TWITCH_USERS_URL):
                return httpx.Response(200, json={"data": [{"id": "broadcaster-42"}]})
            if str(request.url).startswith(autofill_svc.TWITCH_STREAM_KEY_URL):
                assert request.url.params.get("broadcaster_id") == "broadcaster-42"
                return httpx.Response(200, json={"data": [{"stream_key": secret_key}]})
            return httpx.Response(404)

        monkeypatch.setattr(autofill_svc, "_transport", httpx.MockTransport(handler))

        auth_resp = await client.post(
            _url(cid, "/destinations/oauth/twitch/authorize"),
            headers=headers,
            json={
                "ingestUrl": "rtmps://iad05.contribute.live-video.net:443/app",
                "maxResolution": "1080p",
            },
        )
        assert auth_resp.status_code == 200
        authorize_url = (await auth_resp.get_json())["authorizeUrl"]
        assert "channel%3Aread%3Astream_key" in authorize_url
        state = str(httpx.URL(authorize_url).params["state"])
        set_cookie = auth_resp.headers["Set-Cookie"]
        assert "__Host-stream_oauth_twitch=" in set_cookie
        nonce = set_cookie.split("__Host-stream_oauth_twitch=", 1)[1].split(";", 1)[0]

        # Wrong cookie fails with 400 and does NOT consume the pending state.
        bad = await client.get(
            f"/api/v1/streams/destinations/oauth/twitch/callback?state={state}&code=abc",
            headers={"Cookie": "__Host-stream_oauth_twitch=wrong"},
        )
        assert bad.status_code == 400
        assert f"stream:oauth:state:{state}" in fake_redis._store

        # Valid callback seals the destination and never leaks the key or token.
        cb = await client.get(
            f"/api/v1/streams/destinations/oauth/twitch/callback?state={state}&code=abc",
            headers={"Cookie": f"__Host-stream_oauth_twitch={nonce}"},
        )
        assert cb.status_code == 200
        html = await cb.get_data(as_text=True)
        assert '"ok": true' in html
        assert "STREAM_DEST_OAUTH_CALLBACK" in html
        assert secret_key not in html + caplog.text
        assert "ephemeral-tw-token" not in html + caplog.text

        # State is single-use.
        replay = await client.get(
            f"/api/v1/streams/destinations/oauth/twitch/callback?state={state}&code=abc",
            headers={"Cookie": f"__Host-stream_oauth_twitch={nonce}"},
        )
        assert replay.status_code == 400

        row = streaming_db.dal(streaming_db.dal.streaming_destinations.id > 0).select().first()
        assert row is not None
        assert row.platform == "twitch"
        relay = StreamRelayCrypto(_FixedRelayKeys())
        opened_key = await stream_svc.open_destination_secret(
            streaming_db,
            streaming_db.dal,
            community_id=cid,
            row=row,
            field=FIELD_STREAM_KEY,
            relay=relay,
        )
        opened_url = await stream_svc.open_destination_secret(
            streaming_db,
            streaming_db.dal,
            community_id=cid,
            row=row,
            field=FIELD_SERVER_URL,
            relay=relay,
        )
        assert opened_key == secret_key
        assert opened_url == "rtmps://iad05.contribute.live-video.net:443/app"

    async def test_youtube_multi_stream_picker_and_select(
        self,
        client: Any,
        streaming_db: Any,
        fake_redis: _FakeRedis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cid, headers = await self._setup(client, streaming_db)
        k1, k2 = "yt-secret-key-one", "yt-secret-key-two"

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).startswith(autofill_svc.GOOGLE_TOKEN_URL):
                return httpx.Response(200, json={"access_token": "ephemeral-yt-token"})
            if str(request.url).startswith(autofill_svc.YOUTUBE_LIVE_STREAMS_URL):
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "stream-1",
                                "snippet": {"title": "Main Channel"},
                                "cdn": {
                                    "ingestionType": "rtmp",
                                    "ingestionInfo": {
                                        "streamName": k1,
                                        "rtmpsIngestionAddress": "rtmps://a.rtmps.youtube.com:443/live2",
                                    },
                                },
                            },
                            {
                                "id": "stream-2",
                                "snippet": {"title": "Backup Feed"},
                                "cdn": {
                                    "ingestionType": "rtmp",
                                    "ingestionInfo": {
                                        "streamName": k2,
                                        "rtmpsIngestionAddress": "rtmps://b.rtmps.youtube.com:443/live2?backup=1",
                                    },
                                },
                            },
                        ]
                    },
                )
            return httpx.Response(404)

        monkeypatch.setattr(autofill_svc, "_transport", httpx.MockTransport(handler))

        auth_resp = await client.post(
            _url(cid, "/destinations/oauth/youtube/authorize"),
            headers=headers,
            json={"maxResolution": "1440p"},
        )
        assert auth_resp.status_code == 200
        authorize_url = (await auth_resp.get_json())["authorizeUrl"]
        assert "code_challenge_method=S256" in authorize_url
        state = str(httpx.URL(authorize_url).params["state"])
        nonce = (
            auth_resp.headers["Set-Cookie"]
            .split("__Host-stream_oauth_youtube=", 1)[1]
            .split(";", 1)[0]
        )

        cb = await client.get(
            f"/api/v1/streams/destinations/oauth/youtube/callback?state={state}&code=ytcode",
            headers={"Cookie": f"__Host-stream_oauth_youtube={nonce}"},
        )
        assert cb.status_code == 200
        html = await cb.get_data(as_text=True)
        assert k1 not in html and k2 not in html
        msg_line = next(
            line for line in html.splitlines() if line.strip().startswith("var message = ")
        )
        parsed = json.loads(msg_line.split("var message = ", 1)[1].rstrip(";"))
        assert parsed["ok"] is True
        assert len(parsed["candidates"]) == 2
        sel_token = parsed["selectionToken"]

        # Select second stream.
        select_resp = await client.post(
            _url(cid, "/destinations/oauth/youtube/select"),
            headers=headers,
            json={"selectionToken": sel_token, "candidateId": "stream-2"},
        )
        assert select_resp.status_code == 201
        sel_body = await select_resp.get_json()
        assert sel_body["destination"]["platform"] == "youtube"
        assert sel_body["destination"]["max_resolution"] == "1440p"
        assert k2 not in str(sel_body)

    async def test_import_from_connected_youtube(
        self,
        client: Any,
        streaming_db: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cid, headers = await self._setup(client, streaming_db)
        yt_key = "yt-imported-secret-999"
        monkeypatch.setattr(
            conn_svc,
            "get_decrypted_tokens",
            AsyncMock(
                return_value=conn_svc.DecryptedTokens(
                    access_token="stored-yt-token",
                    refresh_token="stored-yt-refresh",
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                    scopes=["https://www.googleapis.com/auth/youtube.readonly"],
                )
            ),
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "only-stream",
                            "snippet": {"title": "Default"},
                            "cdn": {
                                "ingestionType": "rtmp",
                                "ingestionInfo": {
                                    "streamName": yt_key,
                                    "rtmpsIngestionAddress": "rtmps://a.rtmps.youtube.com:443/live2",
                                },
                            },
                        }
                    ]
                },
            )

        monkeypatch.setattr(autofill_svc, "_transport", httpx.MockTransport(handler))
        resp = await client.post(
            _url(cid, "/destinations/import/youtube"),
            headers=headers,
            json={"maxResolution": "1080p"},
        )
        assert resp.status_code == 201
        body = await resp.get_json()
        assert body["destination"]["platform"] == "youtube"
        assert yt_key not in str(body)

    async def test_relay_flag_off_blocks_presets_and_oauth(
        self, client: Any, streaming_db: Any, _env: AsyncMock
    ) -> None:
        cid, headers = await self._setup(client, streaming_db)
        _env.return_value = False
        assert (await client.get(_url(cid, "/presets"), headers=headers)).status_code == 403
        assert (
            await client.post(_url(cid, "/destinations/oauth/twitch/authorize"), headers=headers)
        ).status_code == 403
        assert (
            await client.post(_url(cid, "/destinations/import/youtube"), headers=headers)
        ).status_code == 403

    async def test_invalid_callback_platform_rejected(self, client: Any) -> None:
        resp = await client.get(
            "/api/v1/streams/destinations/oauth/myspace/callback?state=x&code=y"
        )
        assert resp.status_code == 400
