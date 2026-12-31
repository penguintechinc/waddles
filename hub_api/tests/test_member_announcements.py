"""Member-facing `GET /api/v1/communities/<cuuid>/announcements` route tests (real guards)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from quart import Quart
from quart_schema import QuartSchema

import blueprints.v1.community_announcements as mod
from services.community_common import ensure_community_tables
from tests.community_ids import cpath, install_community_ids
from tests.conftest import TENANT_SLUG, make_user_token, seed_community, seed_membership


@pytest.fixture
def app(automation_db: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    quart_app.config["dal"] = automation_db.dal
    quart_app.config["async_dal"] = automation_db
    install_community_ids(quart_app, automation_db.dal)
    quart_app.register_blueprint(mod.announcements_member_bp)
    return quart_app


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    stub = AsyncMock(return_value=True)
    monkeypatch.setattr(mod, "feature_enabled", stub)
    return stub


def _hdr(user_id: int, tenant: str = TENANT_SLUG) -> dict[str, str]:
    return {"Authorization": f"Bearer {make_user_token(user_id=user_id, tenant=tenant)}"}


def _seed(db: Any) -> int:
    dal = db.dal
    ensure_community_tables(dal, migrate=True)
    cid = seed_community(db)
    seed_membership(db, community_id=cid, user_id=10, role="member")
    now = datetime.now(UTC).replace(tzinfo=None)
    dal.announcements.insert(
        community_id=cid,
        title="Older pinned",
        content="Pinned notice",
        announcement_type="important",
        status="published",
        is_pinned=True,
        created_by=1,
        created_by_name="Mod",
        created_at=now - timedelta(days=5),
        published_at=now - timedelta(days=5),
    )
    dal.announcements.insert(
        community_id=cid,
        title="Newest published",
        content="Latest news",
        announcement_type="update",
        status="published",
        is_pinned=False,
        created_by=1,
        created_by_name="Mod",
        created_at=now - timedelta(hours=1),
        published_at=now - timedelta(hours=1),
    )
    dal.announcements.insert(
        community_id=cid,
        title="Hidden draft",
        content="Secret",
        status="draft",
        is_pinned=True,
        created_at=now,
    )
    dal.announcements.insert(
        community_id=cid,
        title="Hidden archived",
        content="Old",
        status="archived",
        is_pinned=False,
        created_at=now,
    )
    dal.commit()
    return cid


class TestMemberAnnouncements:
    async def test_member_gets_published_only_pinned_first_without_numeric_user_ids(
        self, app: Quart, automation_db: Any
    ) -> None:
        cid = _seed(automation_db)
        url = cpath(automation_db, "/api/v1/communities/{community_id}/announcements", cid)
        resp = await app.test_client().get(url + "?status=draft", headers=_hdr(10))
        assert resp.status_code == 200
        body = await resp.get_json()
        assert body["success"] is True
        rows = body["data"]
        assert [r["title"] for r in rows] == ["Older pinned", "Newest published"]
        expected_keys = {
            "id",
            "community_id",
            "title",
            "content",
            "announcement_type",
            "is_pinned",
            "created_by_name",
            "created_at",
            "published_at",
        }
        assert all(set(r) == expected_keys for r in rows)
        assert all(len(r["id"]) == 36 and len(r["community_id"]) == 36 for r in rows)
        assert body["pagination"]["total"] == 2

    async def test_non_member_is_403(self, app: Quart, automation_db: Any) -> None:
        cid = _seed(automation_db)
        url = cpath(automation_db, "/api/v1/communities/{community_id}/announcements", cid)
        resp = await app.test_client().get(url, headers=_hdr(999))
        assert resp.status_code == 403

    async def test_foreign_tenant_is_404(self, app: Quart, automation_db: Any) -> None:
        _seed(automation_db)
        dal = automation_db.dal
        other_tenant = dal.tenants.insert(slug="other", display_name="Other", is_active=True)
        foreign_cid = int(
            dal.communities.insert(
                name="foreign", display_name="Foreign", tenant_id=other_tenant, is_active=True
            )
        )
        dal.commit()
        url = cpath(automation_db, "/api/v1/communities/{community_id}/announcements", foreign_cid)
        resp = await app.test_client().get(url, headers=_hdr(10))
        assert resp.status_code == 404

    async def test_flag_disabled_returns_402(
        self, app: Quart, automation_db: Any, _flag_on: AsyncMock
    ) -> None:
        cid = _seed(automation_db)
        _flag_on.return_value = False
        url = cpath(automation_db, "/api/v1/communities/{community_id}/announcements", cid)
        resp = await app.test_client().get(url, headers=_hdr(10))
        assert resp.status_code == 402
