"""`blueprints/v1/workflow.py` -- direct DAL CRUD, DAG validation, execution, and webhooks."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from quart import Quart
from quart_schema import QuartSchema

from blueprints.v1.workflow import workflow_bp
from services import community_tier_service as tier_svc
from services.schema import bind_workflow_tables
from tests.ai_routing_helpers import ensure_tier_tables, grant_tier, patch_tenant_tier
from tests.community_ids import cpath, install_community_ids
from tests.conftest import TENANT_SLUG

COMMUNITY_ID = 1
OTHER_COMMUNITY_ID = 2
ADMIN_USER_ID = 42
NON_ADMIN_USER_ID = 99

VALID_DEFINITION = {
    "nodes": [
        {"id": "n1", "type": "trigger", "data": {"label": "Message Received"}},
        {"id": "n2", "type": "action", "data": {"label": "Send Reply"}},
    ],
    "edges": [{"id": "e1", "source": "n1", "target": "n2"}],
}


@pytest.fixture(autouse=True)
def _free_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_tenant_tier(monkeypatch, "free")


@pytest.fixture
def wf_dal(automation_db: Any) -> Any:
    bind_workflow_tables(automation_db.dal, migrate=True)
    for table_name in automation_db.dal.tables:
        automation_db.dal(automation_db.dal[table_name]).count()
    return automation_db


@pytest.fixture
def app(wf_dal: Any) -> Quart:
    quart_app = Quart(__name__)
    QuartSchema(quart_app)
    install_community_ids(quart_app, wf_dal.dal)
    quart_app.register_blueprint(workflow_bp)
    quart_app.config["dal"] = wf_dal.dal
    quart_app.config["async_dal"] = wf_dal
    return quart_app


@pytest.fixture
def client(app: Quart) -> Any:
    return app.test_client()


def _ensure_community(db: Any, community_id: int) -> None:
    dal = db.dal
    if dal(dal.communities.id == community_id).count():
        return
    tenant_id = dal(dal.tenants.slug == TENANT_SLUG).select().first().id
    dal.communities.insert(
        id=community_id,
        tenant_id=tenant_id,
        name=f"community-{community_id}",
        display_name=f"Community {community_id}",
    )
    dal.commit()


def _cpath(client: Any, template: str, community_id: int, **fmt: Any) -> str:
    db = client.app.config["async_dal"]
    _ensure_community(db, community_id)
    return cpath(db, template, community_id, **fmt)


def _seed_admin(db: Any, *, user_id: int, community_id: int, licensed: bool = False) -> None:
    dal = db.dal
    ensure_tier_tables(dal)
    _ensure_community(db, community_id)
    if licensed:
        grant_tier(dal, community_id, tier_svc.TIER_CODE_PREMIUM)
    role_id = dal.community_roles.insert(
        community_id=community_id,
        name="admin",
        is_system=True,
        role_kind=1,
        base_claims={"scopes": ["community:manage_members"]},
    )
    dal.community_members.insert(
        community_id=community_id,
        user_id=str(user_id),
        is_active=True,
        community_role_id=role_id,
    )
    dal.commit()


def _seed_workflow(db: Any, *, community_id: int, name: str = "Seeded") -> str:
    wf_id = str(uuid.uuid4())
    db.dal.workflows.insert(
        workflow_id=wf_id,
        community_id=community_id,
        entity_id=community_id,
        name=name,
        status="draft",
        is_active=False,
        nodes=VALID_DEFINITION["nodes"],
        connections=VALID_DEFINITION["edges"],
        trigger_type="event",
        version=1,
    )
    db.dal.commit()
    return wf_id


class TestAuthAndGuards:
    async def test_missing_token_is_401(self, client: Any) -> None:
        resp = await client.get(
            _cpath(client, "/api/v1/admin/{community_id}/workflows", COMMUNITY_ID)
        )
        assert resp.status_code == 401

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/workflows"),
            ("POST", "/workflows"),
            ("GET", "/workflows/wf-1"),
            ("PUT", "/workflows/wf-1"),
            ("DELETE", "/workflows/wf-1"),
            ("POST", "/workflows/wf-1/publish"),
            ("POST", "/workflows/wf-1/unpublish"),
            ("POST", "/workflows/validate"),
            ("POST", "/workflows/wf-1/validate"),
            ("POST", "/workflows/wf-1/execute"),
            ("POST", "/workflows/wf-1/test"),
            ("GET", "/workflows/wf-1/executions"),
            ("GET", "/workflows/wf-1/executions/ex-1"),
            ("POST", "/workflows/wf-1/executions/ex-1/cancel"),
            ("GET", "/workflows/wf-1/webhooks"),
            ("POST", "/workflows/wf-1/webhooks"),
            ("DELETE", "/workflows/wf-1/webhooks/wh-1"),
            ("POST", "/workflows/wf-1/webhooks/wh-1/regenerate"),
        ],
    )
    async def test_every_route_rejects_non_admin(
        self, client: Any, user_auth_headers: Any, method: str, path: str
    ) -> None:
        headers = user_auth_headers(user_id=NON_ADMIN_USER_ID)
        resp = await client.open(
            _cpath(client, "/api/v1/admin/{community_id}{path}", COMMUNITY_ID, path=path),
            method=method,
            headers=headers,
        )
        assert resp.status_code == 403


class TestWorkflowLifecycle:
    async def test_crud_validate_publish_unpublish_and_cross_community_403(
        self, client: Any, user_auth_headers: Any, wf_dal: Any
    ) -> None:
        _seed_admin(wf_dal, user_id=ADMIN_USER_ID, community_id=COMMUNITY_ID, licensed=True)
        foreign_wf = _seed_workflow(wf_dal, community_id=OTHER_COMMUNITY_ID, name="Victim")
        headers = user_auth_headers(user_id=ADMIN_USER_ID)
        base = _cpath(client, "/api/v1/admin/{community_id}/workflows", COMMUNITY_ID)

        # Create
        create = await client.post(
            base,
            headers=headers,
            json={
                "name": "Welcome Flow",
                "description": "Greets newcomers",
                "definition": VALID_DEFINITION,
            },
        )
        assert create.status_code == 201
        wf_id = (await create.get_json())["workflow"]["id"]

        # List & get
        listing = await client.get(base, headers=headers)
        assert listing.status_code == 200
        assert [w["id"] for w in (await listing.get_json())["workflows"]] == [wf_id]

        detail = await client.get(f"{base}/{wf_id}", headers=headers)
        assert detail.status_code == 200
        assert (await detail.get_json())["workflow"]["name"] == "Welcome Flow"

        # Cross-community IDOR protection
        assert (await client.get(f"{base}/{foreign_wf}", headers=headers)).status_code == 403
        assert (
            await client.put(f"{base}/{foreign_wf}", headers=headers, json={"name": "Hijack"})
        ).status_code == 403
        assert (await client.delete(f"{base}/{foreign_wf}", headers=headers)).status_code == 403

        # Validate ad-hoc cycle fails, saved valid passes
        cyc = await client.post(
            f"{base}/validate",
            headers=headers,
            json={
                "definition": {
                    "nodes": [{"id": "n1", "type": "trigger"}, {"id": "n2", "type": "action"}],
                    "edges": [
                        {"source": "n1", "target": "n2"},
                        {"source": "n2", "target": "n1"},
                    ],
                }
            },
        )
        assert cyc.status_code == 200
        assert (await cyc.get_json())["isValid"] is False

        val_saved = await client.post(f"{base}/{wf_id}/validate", headers=headers, json={})
        assert val_saved.status_code == 200
        assert (await val_saved.get_json())["isValid"] is True

        # Update -> publish -> unpublish
        upd = await client.put(f"{base}/{wf_id}", headers=headers, json={"name": "Welcome Flow v2"})
        assert upd.status_code == 200
        assert (await upd.get_json())["workflow"]["version"] == 2

        pub = await client.post(f"{base}/{wf_id}/publish", headers=headers)
        assert pub.status_code == 200
        assert (await pub.get_json())["workflow"]["status"] == "published"

        unpub = await client.post(f"{base}/{wf_id}/unpublish", headers=headers)
        assert unpub.status_code == 200
        assert (await unpub.get_json())["workflow"]["status"] == "draft"

        # Test & execute record executions and node traces
        test_run = await client.post(
            f"{base}/{wf_id}/test", headers=headers, json={"input": {"msg": "hi"}}
        )
        assert test_run.status_code == 200
        test_body = (await test_run.get_json())["result"]
        assert len(test_body["steps"]) == 2
        exec_id = test_body["executionId"]

        exec_list = await client.get(f"{base}/{wf_id}/executions", headers=headers)
        assert exec_list.status_code == 200
        assert len((await exec_list.get_json())["executions"]) == 1

        exec_detail = await client.get(f"{base}/{wf_id}/executions/{exec_id}", headers=headers)
        assert exec_detail.status_code == 200
        assert len((await exec_detail.get_json())["execution"]["steps"]) == 2

        # Audit trail populated
        assert wf_dal.dal(wf_dal.dal.workflow_audit_log.workflow_id == wf_id).count() >= 5

        # Delete cleans up workflow + executions
        deleted = await client.delete(f"{base}/{wf_id}", headers=headers)
        assert deleted.status_code == 200
        assert (await client.get(f"{base}/{wf_id}", headers=headers)).status_code == 404

    async def test_free_tier_blocks_mutations(
        self, client: Any, user_auth_headers: Any, wf_dal: Any
    ) -> None:
        _seed_admin(wf_dal, user_id=ADMIN_USER_ID, community_id=COMMUNITY_ID, licensed=False)
        wf_id = _seed_workflow(wf_dal, community_id=COMMUNITY_ID)
        headers = user_auth_headers(user_id=ADMIN_USER_ID)
        base = _cpath(client, "/api/v1/admin/{community_id}/workflows", COMMUNITY_ID)

        assert (
            await client.post(
                base, headers=headers, json={"name": "Nope", "definition": VALID_DEFINITION}
            )
        ).status_code == 403
        assert (await client.post(f"{base}/{wf_id}/publish", headers=headers)).status_code == 403
        assert (
            await client.post(f"{base}/{wf_id}/test", headers=headers, json={})
        ).status_code == 403

    async def test_webhooks_hash_secret_and_rotate_once(
        self, client: Any, user_auth_headers: Any, wf_dal: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _seed_admin(wf_dal, user_id=ADMIN_USER_ID, community_id=COMMUNITY_ID, licensed=True)
        wf_id = _seed_workflow(wf_dal, community_id=COMMUNITY_ID)
        headers = user_auth_headers(user_id=ADMIN_USER_ID)
        base = _cpath(
            client,
            "/api/v1/admin/{community_id}/workflows/{wf_id}/webhooks",
            COMMUNITY_ID,
            wf_id=wf_id,
        )

        # Reject private SSRF webhook URL (real url_guard)
        bad = await client.post(base, headers=headers, json={"url": "http://127.0.0.1/hook"})
        assert bad.status_code == 400

        # Allow example.com in offline test sandbox without external DNS.
        monkeypatch.setattr("services.workflow_service.validate_url", lambda _url: None)
        created = await client.post(
            base, headers=headers, json={"url": "https://example.com/webhook"}
        )
        assert created.status_code == 201
        wh = (await created.get_json())["webhook"]
        secret_v1 = wh["secret"]
        assert secret_v1 and len(secret_v1) == 64

        # Secret stored hashed, never plaintext
        row = wf_dal.dal(wf_dal.dal.workflow_webhooks.webhook_id == wh["id"]).select().first()
        assert row.hmac_secret.startswith("sha256:")
        assert secret_v1 not in row.hmac_secret

        # GET never returns secret
        listed = await client.get(base, headers=headers)
        assert listed.status_code == 200
        listed_wh = (await listed.get_json())["webhooks"][0]
        assert listed_wh["secretSet"] is True
        assert listed_wh["secret"] is None

        # Rotate returns a new secret once and updates hash
        rotated = await client.post(f"{base}/{wh['id']}/regenerate", headers=headers)
        assert rotated.status_code == 200
        secret_v2 = (await rotated.get_json())["webhook"]["secret"]
        assert secret_v2 and secret_v2 != secret_v1

        row_after = wf_dal.dal(wf_dal.dal.workflow_webhooks.webhook_id == wh["id"]).select().first()
        assert row_after.hmac_secret != row.hmac_secret
        assert secret_v2 not in row_after.hmac_secret

        assert (await client.delete(f"{base}/{wh['id']}", headers=headers)).status_code == 200
