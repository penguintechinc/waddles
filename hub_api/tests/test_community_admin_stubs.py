"""Unit & integration tests for all 9 eradicated community-admin stub features.

Covers:
1. Custom domains CRUD, RFC 1035 TXT parser, real resolver hook (verified & failure/timeout),
   plus `platform_service.get_community` `domain_count`.
2. Music dashboard aggregation & playback control persistence (play/pause/skip/stop/volume/
   shuffle/repeat).
3. Bot detection list, bot score, suspected bots, review/mark-reviewed, optional `analytics_fp`.
4. Community analytics (basic, health-score, bad-actors, retention) over attached `analytics_fp`,
   `activity_stats_daily` fallback, and empty DBs.
5. Mirror groups CRUD + member management + cross-community server IDOR refusal.
6. Community security config (including legacy list compatibility), blocked words CRUD,
   warnings, moderation log.
7. AI knowledge settings GET/PUT and health GET (empty & populated) reachable by community owner.
8. AI insights list/filter/detail + cross-community 404.
9. Media BYOK usage endpoint (empty without install_dal and populated with install_dal).
"""

from __future__ import annotations

import struct
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from flask_core.database import AsyncDAL
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1 import (
    ai_insights,
    analytics,
    bot,
    bot_detection,
    community_domains,
    community_security,
    media_byok,
    mirror_groups,
    music,
)
from services import community_domains as domains_svc
from services import platform_service
from services.bot_tables import bind_bot_tables
from services.community_common import ensure_community_tables
from services.community_public_id import install_community_public_ids
from services.errors import ApiError
from services.global_identity import ensure_tables as ensure_global_tables
from services.schema import (
    bind_ai_insights_tables,
    bind_ai_routing_tables,
    bind_bot_detection_tables,
    bind_community_domains_table,
    bind_community_security_tables,
    bind_marketplace_module_tables,
    bind_mirror_group_tables,
    bind_music_playback_tables,
    bind_platform_tables,
    bind_streaming_tables,
)
from tests.community_ids import cpath
from tests.conftest import (
    OTHER_TENANT_SLUG,
    TENANT_SLUG,
    make_user_token,
    seed_community,
    seed_membership,
)


@pytest.fixture
def stubs_db(tmp_path: Any) -> Any:
    db_file = tmp_path / "stubs.sqlite"
    async_dal = AsyncDAL(f"sqlite://{db_file}", folder=str(tmp_path))
    dal = async_dal.dal
    bind_platform_tables(dal, migrate=True)
    bind_marketplace_module_tables(dal, migrate=True)
    ensure_global_tables(dal, migrate=True)
    ensure_community_tables(dal, migrate=True)
    bind_community_domains_table(dal, migrate=True)
    bind_streaming_tables(dal, migrate=True)
    bind_music_playback_tables(dal, migrate=True)
    bind_bot_detection_tables(dal, migrate=True)
    bind_mirror_group_tables(dal, migrate=True)
    bind_community_security_tables(dal, migrate=True)
    bind_ai_insights_tables(dal, migrate=True)
    bind_ai_routing_tables(dal, migrate=True)
    bind_bot_tables(dal)
    # Create bot tables missing in sqlite (bind_bot_tables uses migrate=False).
    dal.executesql(
        """
        CREATE TABLE IF NOT EXISTS ai_knowledge_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_id TEXT,
            community_id INTEGER,
            vendor_id INTEGER,
            module_id INTEGER,
            source_name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_url TEXT,
            branch TEXT DEFAULT 'main',
            docs_path TEXT DEFAULT '/',
            refresh_interval TEXT DEFAULT 'weekly',
            encrypted_token TEXT,
            is_active INTEGER DEFAULT 1,
            last_indexed_at TEXT,
            indexed_page_count INTEGER DEFAULT 0,
            index_errors TEXT,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    dal.executesql(
        """
        CREATE TABLE IF NOT EXISTS ai_ticket_suggestions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_id TEXT,
            ticket_id INTEGER NOT NULL,
            community_id INTEGER,
            suggestion_text TEXT NOT NULL,
            confidence_score REAL NOT NULL,
            cited_chunks TEXT,
            feedback TEXT,
            is_auto_posted INTEGER DEFAULT 0,
            created_at TEXT
        )
        """
    )

    t1 = dal.tenants.insert(slug=TENANT_SLUG, name="Tenant One", is_active=True)
    t2 = dal.tenants.insert(slug=OTHER_TENANT_SLUG, name="Tenant Two", is_active=True)
    dal.commit()
    owner_uid = int(dal.hub_users.insert(display_name="Owner", username="owner", is_active=True))
    member_uid = int(dal.hub_users.insert(display_name="Member", username="member", is_active=True))
    other_uid = int(dal.hub_users.insert(display_name="Other", username="other", is_active=True))
    dal.commit()
    db = SimpleNamespace(
        dal=dal,
        async_dal=async_dal,
        executor=async_dal.executor,
        select_async=async_dal.select_async,
        count_async=async_dal.count_async,
        insert_async=async_dal.insert_async,
        update_async=async_dal.update_async,
        delete_async=async_dal.delete_async,
        t1=int(t1),
        t2=int(t2),
        owner_uid=owner_uid,
        member_uid=member_uid,
        other_uid=other_uid,
    )
    cid = seed_community(db, tenant_slug=TENANT_SLUG, name="acme")
    other_cid = seed_community(db, tenant_slug=OTHER_TENANT_SLUG, name="other-co")
    seed_membership(db, community_id=cid, user_id=owner_uid, role="community-owner")
    seed_membership(db, community_id=cid, user_id=member_uid, role="member")
    seed_membership(db, community_id=other_cid, user_id=other_uid, role="community-owner")
    db.cid = cid
    db.other_cid = other_cid
    yield db
    async_dal.close()


@pytest.fixture
def stubs_app(stubs_db: Any) -> Quart:
    app = Quart(__name__)
    QuartSchema(app)
    app.config["dal"] = stubs_db.dal
    app.config["async_dal"] = stubs_db.async_dal
    install_community_public_ids(app)
    for bp in (
        community_domains.domains_bp,
        music.music_bp,
        bot_detection.bot_detection_bp,
        analytics.admin_analytics_bp,
        mirror_groups.mirror_groups_bp,
        community_security.security_bp,
        bot.bot_bp,
        ai_insights.ai_insights_bp,
        media_byok.media_byok_admin_bp,
    ):
        app.register_blueprint(bp)
    return app


def _owner_hdrs(db: Any, *, scope: str = "") -> dict[str, str]:
    # Community owner token deliberately has NO flat admin scope (matches real auth_service).
    tok = make_user_token(user_id=db.owner_uid, scope=scope or "*:read", tenant=TENANT_SLUG)
    return {"Authorization": f"Bearer {tok}"}


def _member_hdrs(db: Any) -> dict[str, str]:
    tok = make_user_token(user_id=db.member_uid, scope="*:read", tenant=TENANT_SLUG)
    return {"Authorization": f"Bearer {tok}"}


def _other_hdrs(db: Any) -> dict[str, str]:
    tok = make_user_token(user_id=db.other_uid, scope="*:read", tenant=OTHER_TENANT_SLUG)
    return {"Authorization": f"Bearer {tok}"}


def _build_txt_packet(txid: int, host: str, txt_values: list[str], *, rcode: int = 0) -> bytes:
    labels = b"".join(bytes([len(p)]) + p.encode("ascii") for p in host.split(".")) + b"\x00"
    header = struct.pack("!HHHHHH", txid, 0x8180 | rcode, 1, len(txt_values), 0, 0)
    question = labels + struct.pack("!HH", 16, 1)
    answers = b""
    for val in txt_values:
        encoded = val.encode("utf-8")
        rdata = bytes([len(encoded)]) + encoded
        answers += b"\xc0\x0c" + struct.pack("!HHIH", 16, 1, 300, len(rdata)) + rdata
    return header + question + answers


class TestCustomDomains:
    def test_parse_txt_response_and_domain_validation(self) -> None:
        pkt = _build_txt_packet(42, "_waddles-verify.example.com", ["waddles-verify=abc"])
        truncated, records = domains_svc.parse_txt_response(pkt, 42)
        assert not truncated
        assert records == ["waddles-verify=abc"]

        nx = _build_txt_packet(43, "_waddles-verify.example.com", [], rcode=3)
        assert domains_svc.parse_txt_response(nx, 43) == (False, [])

        with pytest.raises(domains_svc.DnsLookupError):
            domains_svc.parse_txt_response(pkt, 99)

        assert domains_svc.normalize_and_validate_domain("  SUB.Example.COM. ") == "sub.example.com"
        for bad in ("", "localhost", "127.0.0.1", "https://example.com", "*.example.com", "nodot"):
            with pytest.raises(ApiError):
                domains_svc.normalize_and_validate_domain(bad)

    async def test_crud_verify_and_platform_domain_count(
        self, stubs_app: Quart, stubs_db: Any
    ) -> None:
        client = stubs_app.test_client()
        base = cpath(stubs_db, "/api/v1/admin/{community_id}/domains", stubs_db.cid)

        # Authz: unauthenticated 401, plain member 403, foreign tenant 404.
        assert (await client.get(base)).status_code == 401
        assert (await client.get(base, headers=_member_hdrs(stubs_db))).status_code == 403
        assert (await client.get(base, headers=_other_hdrs(stubs_db))).status_code == 404

        # Empty list
        res = await client.get(base, headers=_owner_hdrs(stubs_db))
        assert res.status_code == 200
        assert (await res.get_json())["domains"] == []

        # Create
        created = await client.post(
            base, headers=_owner_hdrs(stubs_db), json={"domain": "MySite.Example.COM"}
        )
        assert created.status_code == 201
        domain_obj = (await created.get_json())["domain"]
        domain_id = domain_obj["id"]
        token = domain_obj["verificationToken"]
        assert domain_obj["domain"] == "mysite.example.com"
        assert domain_obj["verificationHost"] == "_waddles-verify.mysite.example.com"
        assert domain_obj["isVerified"] is False

        # Duplicate refused with 409
        dup = await client.post(
            base, headers=_owner_hdrs(stubs_db), json={"domain": "mysite.example.com"}
        )
        assert dup.status_code == 409

        # Platform domain_count reflects real rows
        detail = await platform_service.get_community(
            stubs_db.async_dal, stubs_db.dal, community_id=stubs_db.cid
        )
        assert detail["domain_count"] == 1

        # Verify fails cleanly on DNS mismatch (never fakes verified=true)
        async def _mismatch(_host: str) -> list[str]:
            return ["wrong-token"]

        stubs_app.config["DOMAIN_TXT_RESOLVER"] = _mismatch
        r_fail = await client.post(f"{base}/{domain_id}/verify", headers=_owner_hdrs(stubs_db))
        assert r_fail.status_code == 200
        body = await r_fail.get_json()
        assert body["success"] is False and body["verified"] is False
        assert body["domain"]["isVerified"] is False

        # Verify fails cleanly on DNS lookup error
        async def _boom(_host: str) -> list[str]:
            raise domains_svc.DnsLookupError("timeout")

        stubs_app.config["DOMAIN_TXT_RESOLVER"] = _boom
        r_err = await client.post(f"{base}/{domain_id}/verify", headers=_owner_hdrs(stubs_db))
        assert (await r_err.get_json())["verified"] is False

        # Verify succeeds when resolver returns matching TXT token
        seen_hosts: list[str] = []

        async def _ok(host: str) -> list[str]:
            seen_hosts.append(host)
            return [token]

        stubs_app.config["DOMAIN_TXT_RESOLVER"] = _ok
        r_ok = await client.post(f"{base}/{domain_id}/verify", headers=_owner_hdrs(stubs_db))
        body_ok = await r_ok.get_json()
        assert seen_hosts == ["_waddles-verify.mysite.example.com"]
        assert body_ok["success"] is True and body_ok["verified"] is True
        assert body_ok["domain"]["isVerified"] is True

        # Delete
        r_del = await client.delete(f"{base}/{domain_id}", headers=_owner_hdrs(stubs_db))
        assert r_del.status_code == 200
        assert (
            await client.delete(f"{base}/{domain_id}", headers=_owner_hdrs(stubs_db))
        ).status_code == 404


class TestMusicDashboardAndPlayback:
    async def test_dashboard_and_playback_controls(self, stubs_app: Quart, stubs_db: Any) -> None:
        client = stubs_app.test_client()
        dash_url = cpath(stubs_db, "/api/v1/admin/{community_id}/music/dashboard", stubs_db.cid)
        ctrl_url = cpath(
            stubs_db, "/api/v1/admin/{community_id}/music/playback/control", stubs_db.cid
        )
        assert (await client.get(dash_url, headers=_member_hdrs(stubs_db))).status_code == 403

        dal = stubs_db.dal
        dal.music_queue.insert(
            community_id=stubs_db.cid,
            provider="youtube",
            track_id="t1",
            track_name="Song One",
            artist_name="Artist A",
            duration_ms=180_000,
            position=1,
            status="queued",
            votes=3,
        )
        dal.music_queue.insert(
            community_id=stubs_db.cid,
            provider="youtube",
            track_id="t2",
            track_name="Song Two",
            artist_name="Artist B",
            duration_ms=210_000,
            position=2,
            status="queued",
            votes=1,
        )
        dal.community_music_providers.insert(
            community_id=stubs_db.cid,
            provider_name="spotify",
            is_connected=True,
            is_active=True,
        )
        dal.commit()

        # Dashboard returns real queue & providers
        r = await client.get(dash_url, headers=_owner_hdrs(stubs_db))
        assert r.status_code == 200
        d = await r.get_json()
        assert len(d["queue"]) == 2
        assert d["isPlaying"] is False
        assert any(
            p["providerName"] == "spotify" and p["status"] == "connected" for p in d["providers"]
        )

        # Play promotes first queued track
        r_play = await client.post(ctrl_url, headers=_owner_hdrs(stubs_db), json={"action": "play"})
        assert r_play.status_code == 200
        p = await r_play.get_json()
        assert p["isPlaying"] is True
        assert p["currentTrack"]["title"] == "Song One"

        # Volume, shuffle, repeat
        assert (
            await (
                await client.post(
                    ctrl_url, headers=_owner_hdrs(stubs_db), json={"action": "volume", "volume": 80}
                )
            ).get_json()
        )["volume"] == 80
        assert (
            await (
                await client.post(
                    ctrl_url, headers=_owner_hdrs(stubs_db), json={"action": "shuffle"}
                )
            ).get_json()
        )["shuffle"] is True
        assert (
            await (
                await client.post(
                    ctrl_url, headers=_owner_hdrs(stubs_db), json={"action": "repeat"}
                )
            ).get_json()
        )["repeatMode"] == "context"

        # Pause, skip, stop
        assert (
            await (
                await client.post(ctrl_url, headers=_owner_hdrs(stubs_db), json={"action": "pause"})
            ).get_json()
        )["isPlaying"] is False
        skip_body = await (
            await client.post(ctrl_url, headers=_owner_hdrs(stubs_db), json={"action": "skip"})
        ).get_json()
        assert skip_body["currentTrack"]["title"] == "Song Two"
        stop_body = await (
            await client.post(ctrl_url, headers=_owner_hdrs(stubs_db), json={"action": "stop"})
        ).get_json()
        assert stop_body["isPlaying"] is False and stop_body["currentTrack"] is None

        bad = await client.post(ctrl_url, headers=_owner_hdrs(stubs_db), json={"action": "explode"})
        assert bad.status_code == 400


class TestBotDetection:
    async def test_empty_and_review_workflow(self, stubs_app: Quart, stubs_db: Any) -> None:
        client = stubs_app.test_client()
        base = cpath(stubs_db, "/api/v1/admin/{community_id}/bot-detection", stubs_db.cid)
        score_url = cpath(stubs_db, "/api/v1/admin/{community_id}/bot-score", stubs_db.cid)
        suspect_url = cpath(stubs_db, "/api/v1/admin/{community_id}/suspected-bots", stubs_db.cid)

        # Empty state returns real empty arrays, never mocks
        assert (await (await client.get(base, headers=_owner_hdrs(stubs_db))).get_json())[
            "detections"
        ] == []
        assert (await (await client.get(score_url, headers=_owner_hdrs(stubs_db))).get_json())[
            "botScore"
        ]["isCalculated"] is False
        assert (await (await client.get(suspect_url, headers=_owner_hdrs(stubs_db))).get_json())[
            "suspectedBots"
        ] == []
        assert (await client.get(base, headers=_member_hdrs(stubs_db))).status_code == 403

        dal = stubs_db.dal
        res_id = int(
            dal.bot_detection_results.insert(
                community_id=stubs_db.cid,
                user_id=stubs_db.member_uid,
                username="bot_suspect",
                confidence=0.87,
                reasons=["burst"],
                review_status="pending",
            )
        )
        dal.analytics_bot_scores.insert(
            community_id=stubs_db.cid,
            score=82,
            grade="B",
            bad_actor_score=80,
            reputation_score=85,
            security_score=90,
            ai_behavioral_score=75,
            suspected_bot_count=1,
            high_confidence_bot_count=1,
            total_users_analyzed=25,
        )
        dal.analytics_suspected_bots.insert(
            community_id=stubs_db.cid,
            platform="discord",
            platform_user_id="12345",
            username="spammer",
            confidence_score=92,
            detection_reasons=["raid"],
        )
        dal.commit()

        r_list = await (
            await client.get(
                f"{base}?status=unreviewed&minConfidence=80", headers=_owner_hdrs(stubs_db)
            )
        ).get_json()
        assert len(r_list["detections"]) == 1
        assert r_list["detections"][0]["confidenceScore"] == 87

        r_score = await (await client.get(score_url, headers=_owner_hdrs(stubs_db))).get_json()
        assert r_score["botScore"]["isCalculated"] is True
        assert r_score["botScore"]["grade"] == "B"

        r_susp = await (await client.get(suspect_url, headers=_owner_hdrs(stubs_db))).get_json()
        assert len(r_susp["suspectedBots"]) == 1

        # Review & invalid action
        bad_act = await client.post(
            f"{base}/{res_id}/review", headers=_owner_hdrs(stubs_db), json={"action": "nuke"}
        )
        assert bad_act.status_code == 400
        r_rev = await client.post(
            f"{base}/{res_id}/review",
            headers=_owner_hdrs(stubs_db),
            json={"action": "warn", "notes": "checked"},
        )
        assert r_rev.status_code == 200
        rev_det = (await r_rev.get_json())["detection"]
        assert rev_det["reviewed"] is True and rev_det["reviewAction"] == "warn"

        r_mark = await client.post(f"{base}/{res_id}/mark-reviewed", headers=_owner_hdrs(stubs_db))
        assert r_mark.status_code == 200
        assert (await r_mark.get_json())["detection"]["reviewed"] is True


class TestCommunityAnalytics:
    async def test_analytics_reads_real_tables_and_empty_state(
        self, stubs_app: Quart, stubs_db: Any
    ) -> None:
        client = stubs_app.test_client()
        base = cpath(stubs_db, "/api/v1/admin/{community_id}/analytics", stubs_db.cid)

        # Authz
        assert (
            await client.get(f"{base}/basic", headers=_member_hdrs(stubs_db))
        ).status_code == 403

        # Empty analytics_fp fallback (only seeded community members exist)
        empty_basic = await (
            await client.get(f"{base}/basic", headers=_owner_hdrs(stubs_db))
        ).get_json()
        assert empty_basic["data"]["totalMessages"] == 0
        assert empty_basic["data"]["activityChart"] == []

        # Populate activity_stats_daily fallback
        stubs_db.dal.activity_stats_daily.insert(
            community_id=stubs_db.cid,
            hub_user_id=stubs_db.member_uid,
            platform_user_id="p1",
            stat_date="2026-12-01",
            watch_time_seconds=3600,
            message_count=12,
        )
        stubs_db.dal.commit()
        fb_basic = await (
            await client.get(f"{base}/basic", headers=_owner_hdrs(stubs_db))
        ).get_json()
        assert fb_basic["data"]["totalMessages"] == 12
        assert fb_basic["data"]["totalStreamTime"] == 60
        assert len(fb_basic["data"]["activityChart"]) == 1

        # Health score, empty bad actors, empty retention
        health = await (
            await client.get(f"{base}/health-score", headers=_owner_hdrs(stubs_db))
        ).get_json()
        assert health["data"]["totalMembers"] == 2
        assert health["data"]["score"] == 100
        actors = await (
            await client.get(f"{base}/bad-actors", headers=_owner_hdrs(stubs_db))
        ).get_json()
        assert actors["data"] == []
        ret = await (
            await client.get(f"{base}/retention", headers=_owner_hdrs(stubs_db))
        ).get_json()
        assert ret["data"]["cohorts"] == []

        # Attach in-memory analytics_fp schema on the current connection and test the SQL queries
        # directly (SQLite `:memory:` attachments are per-connection, not visible across threads).
        from services import community_analytics_service as ca_svc

        stubs_db.dal.executesql("ATTACH DATABASE ':memory:' AS analytics_fp")
        stubs_db.dal.executesql(
            "CREATE TABLE analytics_fp.member_daily "
            "(community_id INT, user_uuid TEXT, day TEXT, msgs INT, cmds INT, presence_s INT)"
        )
        stubs_db.dal.executesql(
            "CREATE TABLE analytics_fp.cohort_weekly "
            "(community_id INT, cohort_week TEXT, week_offset INT, "
            "active_members INT, cohort_size INT)"
        )
        stubs_db.dal.executesql(
            "CREATE TABLE analytics_fp.member_signals_daily "
            "(community_id INT, user_uuid TEXT, day TEXT, signal_code INT, score INT)"
        )
        stubs_db.dal.executesql(
            "INSERT INTO analytics_fp.member_daily "
            "VALUES (?, 'u-uuid-1', '2026-12-02', 30, 5, 1800)",
            placeholders=[stubs_db.cid],
        )
        stubs_db.dal.executesql(
            "INSERT INTO analytics_fp.cohort_weekly VALUES "
            "(?, '2026-11-23', 0, 10, 10), (?, '2026-11-23', 1, 6, 10)",
            placeholders=[stubs_db.cid, stubs_db.cid],
        )
        stubs_db.dal.executesql(
            "INSERT INTO analytics_fp.member_signals_daily "
            "VALUES (?, 'u-uuid-bad', '2026-12-02', 1, 88)",
            placeholders=[stubs_db.cid],
        )
        stubs_db.dal.commit()

        fp_basic = ca_svc._basic_analytics_sync(stubs_db.dal, stubs_db.cid)
        assert fp_basic.totalMessages == 30
        assert fp_basic.totalChatters == 1
        fp_actors = ca_svc._bad_actors_sync(stubs_db.dal, stubs_db.cid, limit=50)
        assert fp_actors[0].userId == "u-uuid-bad"
        assert fp_actors[0].riskLevel == "high"
        fp_ret = ca_svc._retention_sync(stubs_db.dal, stubs_db.cid)
        assert fp_ret.day1 == 100.0
        assert fp_ret.day7 == 60.0


class TestMirrorGroups:
    async def test_full_crud_and_cross_community_server_refused(
        self, stubs_app: Quart, stubs_db: Any
    ) -> None:
        client = stubs_app.test_client()
        base = cpath(stubs_db, "/api/v1/admin/{community_id}/mirror-groups", stubs_db.cid)
        dal = stubs_db.dal
        srv_id = int(
            dal.community_servers.insert(
                community_id=stubs_db.cid,
                platform="discord",
                platform_server_id="g1",
                platform_server_name="Main Discord",
                status="approved",
            )
        )
        foreign_srv_id = int(
            dal.community_servers.insert(
                community_id=stubs_db.other_cid,
                platform="discord",
                platform_server_id="g2",
                platform_server_name="Foreign Discord",
                status="approved",
            )
        )
        dal.commit()

        assert (await client.get(base, headers=_member_hdrs(stubs_db))).status_code == 403
        created = await client.post(
            base,
            headers=_owner_hdrs(stubs_db),
            json={
                "name": "General Bridge",
                "description": "Sync chat",
                "config": {"messageTypes": ["chat"]},
            },
        )
        assert created.status_code == 201
        gid = (await created.get_json())["group"]["id"]

        # Update group
        upd = await client.put(
            f"{base}/{gid}", headers=_owner_hdrs(stubs_db), json={"isActive": False}
        )
        assert upd.status_code == 200
        assert (await upd.get_json())["group"]["isActive"] is False

        # Cross-community server refused with 404
        foreign = await client.post(
            f"{base}/{gid}/members",
            headers=_owner_hdrs(stubs_db),
            json={"communityServerId": foreign_srv_id, "direction": "bidirectional"},
        )
        assert foreign.status_code == 404

        # Add, update, remove member
        added = await client.post(
            f"{base}/{gid}/members",
            headers=_owner_hdrs(stubs_db),
            json={"communityServerId": srv_id, "direction": "bidirectional"},
        )
        assert added.status_code == 201
        mid = (await added.get_json())["member"]["id"]

        upd_m = await client.put(
            f"{base}/{gid}/members/{mid}",
            headers=_owner_hdrs(stubs_db),
            json={"direction": "send_only"},
        )
        assert upd_m.status_code == 200
        assert (await upd_m.get_json())["member"]["direction"] == "send_only"

        detail = await (await client.get(f"{base}/{gid}", headers=_owner_hdrs(stubs_db))).get_json()
        assert detail["group"]["memberCount"] == 1

        assert (
            await client.delete(f"{base}/{gid}/members/{mid}", headers=_owner_hdrs(stubs_db))
        ).status_code == 200
        assert (
            await client.delete(f"{base}/{gid}", headers=_owner_hdrs(stubs_db))
        ).status_code == 200
        assert (await client.get(f"{base}/{gid}", headers=_owner_hdrs(stubs_db))).status_code == 404


class TestCommunitySecurity:
    async def test_config_legacy_list_blocked_words_warnings_and_log(
        self, stubs_app: Quart, stubs_db: Any
    ) -> None:
        client = stubs_app.test_client()
        base = cpath(stubs_db, "/api/v1/admin/{community_id}/security", stubs_db.cid)

        # Seed legacy JSON list format
        stubs_db.dal.community_moderation_config.insert(
            community_id=stubs_db.cid, enabled_categories=["hate_speech"]
        )
        stubs_db.dal.commit()

        cfg = await (await client.get(f"{base}/config", headers=_owner_hdrs(stubs_db))).get_json()
        assert cfg["data"]["enabledCategories"] == ["hate_speech"]
        assert cfg["data"]["spamDetectionEnabled"] is False

        upd = await client.put(
            f"{base}/config",
            headers=_owner_hdrs(stubs_db),
            json={"spamDetectionEnabled": True, "filterAction": "delete"},
        )
        assert upd.status_code == 200
        upd_data = (await upd.get_json())["data"]
        assert upd_data["spamDetectionEnabled"] is True
        assert upd_data["enabledCategories"] == ["hate_speech"]

        # Blocked words CRUD
        add = await client.post(
            f"{base}/blocked-words",
            headers=_owner_hdrs(stubs_db),
            json={"word": "badword", "reason": "spam"},
        )
        assert add.status_code == 201
        wid = (await add.get_json())["data"]["id"]
        assert (
            await client.post(
                f"{base}/blocked-words", headers=_owner_hdrs(stubs_db), json={"word": "BADWORD"}
            )
        ).status_code == 409

        edit = await client.put(
            f"{base}/blocked-words/{wid}",
            headers=_owner_hdrs(stubs_db),
            json={"reason": "updated"},
        )
        assert edit.status_code == 200
        assert (await edit.get_json())["data"]["reason"] == "updated"

        assert (
            await (
                await client.get(f"{base}/blocked-words", headers=_owner_hdrs(stubs_db))
            ).get_json()
        )["data"][0]["word"] == "badword"
        assert (
            await client.delete(f"{base}/blocked-words/{wid}", headers=_owner_hdrs(stubs_db))
        ).status_code == 200
        assert (
            await (
                await client.get(f"{base}/blocked-words", headers=_owner_hdrs(stubs_db))
            ).get_json()
        )["data"] == []

        # Warnings & moderation log
        assert (
            await (await client.get(f"{base}/warnings", headers=_owner_hdrs(stubs_db))).get_json()
        )["data"] == []
        stubs_db.dal.music_moderation_log.insert(
            tenant_id=stubs_db.t1,
            community_id=stubs_db.cid,
            actor_user_id=stubs_db.owner_uid,
            action="kick_song",
            reason="off-topic",
        )
        stubs_db.dal.audit_log.insert(
            user_id=stubs_db.owner_uid,
            action="member_warning",
            target_type="community",
            target_id=str(stubs_db.cid),
            details={"reason": "flooding", "count": 2},
        )
        stubs_db.dal.commit()

        warns = await (
            await client.get(f"{base}/warnings", headers=_owner_hdrs(stubs_db))
        ).get_json()
        assert len(warns["data"]) == 1 and warns["data"][0]["reason"] == "flooding"
        logs = await (
            await client.get(f"{base}/moderation-log", headers=_owner_hdrs(stubs_db))
        ).get_json()
        assert len(logs["data"]) == 2


class TestAIKnowledgeSettingsAndHealth:
    async def test_settings_and_health_accessible_to_owner(
        self, stubs_app: Quart, stubs_db: Any
    ) -> None:
        client = stubs_app.test_client()
        settings_url = cpath(
            stubs_db, "/api/v1/admin/ai-knowledge/settings/{community_id}", stubs_db.cid
        )
        health_url = cpath(
            stubs_db, "/api/v1/admin/ai-knowledge/health/{community_id}", stubs_db.cid
        )

        assert (await client.get(settings_url, headers=_member_hdrs(stubs_db))).status_code == 403
        assert (await client.get(health_url, headers=_other_hdrs(stubs_db))).status_code == 404

        cur = await (await client.get(settings_url, headers=_owner_hdrs(stubs_db))).get_json()
        assert cur["settings"]["confidenceThreshold"] == 0.7

        upd = await client.put(
            settings_url,
            headers=_owner_hdrs(stubs_db),
            json={"confidenceThreshold": 0.85, "autoReply": True, "notifyOnNoMatch": False},
        )
        assert upd.status_code == 200
        s = (await upd.get_json())["settings"]
        assert s == {"confidenceThreshold": 0.85, "autoReply": True, "notifyOnNoMatch": False}

        # Empty health returns null
        assert (await (await client.get(health_url, headers=_owner_hdrs(stubs_db))).get_json())[
            "health"
        ] is None

        # Seed source + suggestions via pydal (SQLite stores pydal booleans as 'T'/'F').
        fresh_dt = datetime.now(UTC)
        stale_dt = fresh_dt - timedelta(days=30)
        stubs_db.dal.ai_knowledge_sources.insert(
            community_id=stubs_db.cid,
            source_name="Docs",
            source_type="manual",
            refresh_interval="weekly",
            is_active=True,
            last_indexed_at=fresh_dt,
        )
        stubs_db.dal.ai_knowledge_sources.insert(
            community_id=stubs_db.cid,
            source_name="Old",
            source_type="manual",
            refresh_interval="weekly",
            is_active=True,
            last_indexed_at=stale_dt,
        )
        stubs_db.dal.ai_ticket_suggestions.insert(
            ticket_id=1,
            community_id=stubs_db.cid,
            suggestion_text="A",
            confidence_score=0.9,
            feedback="helpful",
        )
        stubs_db.dal.ai_ticket_suggestions.insert(
            ticket_id=2,
            community_id=stubs_db.cid,
            suggestion_text="B",
            confidence_score=0.5,
            feedback="not_helpful",
        )
        stubs_db.dal.commit()
        h = (await (await client.get(health_url, headers=_owner_hdrs(stubs_db))).get_json())[
            "health"
        ]
        assert h["indexFreshness"] == 0.5
        assert h["helpfulnessScore"] == 0.5
        assert h["matchRate"] == 0.5
        assert h["noMatchCount"] == 1


class TestAIInsights:
    async def test_list_filter_detail_and_isolation(self, stubs_app: Quart, stubs_db: Any) -> None:
        client = stubs_app.test_client()
        base = cpath(stubs_db, "/api/v1/admin/{community_id}/ai-insights", stubs_db.cid)

        assert (await (await client.get(base, headers=_owner_hdrs(stubs_db))).get_json())[
            "insights"
        ] == []
        i1 = int(
            stubs_db.dal.ai_insights.insert(
                community_id=stubs_db.cid,
                insight_type="stream_summary",
                title="Stream #1",
                summary="Great stream",
                metadata={"sentiment": "positive"},
                confidence_score=0.91,
            )
        )
        foreign_i = int(
            stubs_db.dal.ai_insights.insert(
                community_id=stubs_db.other_cid,
                insight_type="weekly_rollup",
                title="Secret",
                summary="Nope",
            )
        )
        stubs_db.dal.commit()

        listed = await (
            await client.get(f"{base}?type=stream_summary", headers=_owner_hdrs(stubs_db))
        ).get_json()
        assert len(listed["insights"]) == 1
        assert listed["insights"][0]["content"] == "Great stream"

        detail = await client.get(f"{base}/{i1}", headers=_owner_hdrs(stubs_db))
        assert detail.status_code == 200
        assert (await detail.get_json())["insight"]["title"] == "Stream #1"
        assert (
            await client.get(f"{base}/{foreign_i}", headers=_owner_hdrs(stubs_db))
        ).status_code == 404


class TestMediaUsage:
    async def test_usage_empty_without_install_dal(self, stubs_app: Quart, stubs_db: Any) -> None:
        client = stubs_app.test_client()
        url = cpath(stubs_db, "/api/v1/admin/{community_id}/media/usage", stubs_db.cid)
        assert (await client.get(url, headers=_member_hdrs(stubs_db))).status_code == 403
        res = await client.get(url, headers=_owner_hdrs(stubs_db))
        assert res.status_code == 200
        usage = (await res.get_json())["usage"]
        assert usage["configured"] is False
        assert usage["totalMediaMinutes"] == 0.0
        assert usage["hourly"] == []

    async def test_usage_reads_workstream_usage_hourly(
        self, stubs_app: Quart, stubs_db: Any, install_dal: Any
    ) -> None:
        stubs_app.config["install_dal"] = install_dal
        hour_ts = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        # Ensure FK-less sqlite row works in workstream_usage_hourly
        await install_dal.workstream_usage_hourly.async_insert(
            tenant_id=int(stubs_db.t1),
            community_id=int(stubs_db.cid),
            workstream_id="00000000-0000-4000-8000-000000000001",
            stage="streaming",
            app_id=None,
            hour=hour_ts,
            events=4,
            invocations=3,
            host_calls=7,
            actions_delivered=2,
            fuel_ms=100,
            outbound_bytes=2048,
            media_minutes=12.5,
            recorded_at=hour_ts,
        )
        client = stubs_app.test_client()
        url = cpath(stubs_db, "/api/v1/admin/{community_id}/media/usage", stubs_db.cid)
        res = await client.get(url, headers=_owner_hdrs(stubs_db))
        assert res.status_code == 200
        usage = (await res.get_json())["usage"]
        assert usage["totalMediaMinutes"] == 12.5
        assert usage["totalHostCalls"] == 7
        assert usage["totalOutboundBytes"] == 2048
        assert len(usage["hourly"]) == 1
