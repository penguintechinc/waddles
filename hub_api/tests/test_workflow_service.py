"""`services/workflow_service.py` -- DAG validation + effective-tier license gate."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from services import community_tier_service as tier_svc
from services.errors import ApiError
from services.workflow_service import (
    require_workflow_tier,
    validate_license,
    validate_workflow_definition,
)
from tests.ai_routing_helpers import ensure_tier_tables, patch_tenant_tier, set_tier

TENANT = "acme-corp"
PREMIUM = tier_svc.TIER_CODE_PREMIUM


class TestValidateWorkflowDefinition:
    def test_valid_dag_produces_topological_order(self) -> None:
        definition = {
            "nodes": [
                {"id": "n1", "type": "trigger", "data": {"label": "On Message"}},
                {"id": "n2", "type": "condition", "data": {"label": "Has Keyword"}},
                {"id": "n3", "type": "action", "data": {"label": "Reply"}},
            ],
            "edges": [
                {"id": "e1", "source": "n1", "target": "n2"},
                {"id": "e2", "source": "n2", "target": "n3"},
            ],
        }
        result = validate_workflow_definition(definition)
        assert result.is_valid is True
        assert result.errors == []
        assert result.warnings == []
        assert result.topo_order == ["n1", "n2", "n3"]

    def test_empty_definition_requires_node_and_trigger(self) -> None:
        result = validate_workflow_definition({"nodes": [], "edges": []})
        assert result.is_valid is False
        assert any("at least one trigger" in e for e in result.errors)

    def test_missing_trigger_fails(self) -> None:
        result = validate_workflow_definition(
            {"nodes": [{"id": "a1", "type": "action"}], "edges": []}
        )
        assert result.is_valid is False
        assert any("trigger" in e for e in result.errors)

    def test_duplicate_node_ids_fail(self) -> None:
        result = validate_workflow_definition(
            {
                "nodes": [
                    {"id": "n1", "type": "trigger"},
                    {"id": "n1", "type": "action"},
                ],
                "edges": [],
            }
        )
        assert result.is_valid is False
        assert any("Duplicate" in e for e in result.errors)

    def test_dangling_edge_fails(self) -> None:
        result = validate_workflow_definition(
            {
                "nodes": [{"id": "n1", "type": "trigger"}],
                "edges": [{"source": "n1", "target": "ghost"}],
            }
        )
        assert result.is_valid is False
        assert any("unknown target" in e for e in result.errors)

    def test_self_loop_and_cycle_fail(self) -> None:
        self_loop = validate_workflow_definition(
            {
                "nodes": [{"id": "n1", "type": "trigger"}],
                "edges": [{"source": "n1", "target": "n1"}],
            }
        )
        assert self_loop.is_valid is False
        assert any("Cycle" in e for e in self_loop.errors)

        cycle = validate_workflow_definition(
            {
                "nodes": [
                    {"id": "t", "type": "trigger"},
                    {"id": "a", "type": "action"},
                    {"id": "b", "type": "condition"},
                ],
                "edges": [
                    {"source": "t", "target": "a"},
                    {"source": "a", "target": "b"},
                    {"source": "b", "target": "a"},
                ],
            }
        )
        assert cycle.is_valid is False
        assert any("Cycle" in e for e in cycle.errors)

    def test_unreachable_node_produces_warning_only(self) -> None:
        result = validate_workflow_definition(
            {
                "nodes": [
                    {"id": "t", "type": "trigger"},
                    {"id": "orphan", "type": "action"},
                ],
                "edges": [],
            }
        )
        assert result.is_valid is True
        assert result.errors == []
        assert any("orphan" in w and "reachable" in w for w in result.warnings)


@pytest.fixture(autouse=True)
def _free_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_tenant_tier(monkeypatch, "free")


@pytest.fixture
def wf_db(automation_db: Any) -> Any:
    ensure_tier_tables(automation_db.dal)
    return automation_db


def _community(db: Any, *, tenant_slug: str = TENANT, **extra: Any) -> int:
    dal = db.dal
    tenant_id = dal(dal.tenants.slug == tenant_slug).select().first().id
    cid = int(dal.communities.insert(name="acme", tenant_id=tenant_id, **extra))
    dal.commit()
    return cid


class TestValidateLicense:
    async def test_community_not_found(self, wf_db: Any) -> None:
        result = await validate_license(wf_db, wf_db.dal, community_id=999)
        assert result.valid is False
        assert result.reason == "Workflows not included in current license tier"

    async def test_inactive_community_denied_like_free(self, wf_db: Any) -> None:
        cid = _community(wf_db)
        await set_tier(wf_db, cid, PREMIUM)
        assert (await validate_license(wf_db, wf_db.dal, community_id=cid)).valid is True
        await wf_db.update_async(wf_db.dal.communities.id == cid, is_active=False)
        result = await validate_license(wf_db, wf_db.dal, community_id=cid)
        assert result.valid is False

    async def test_other_tenant_caller_gets_the_free_denial(self, wf_db: Any) -> None:
        cid = _community(wf_db)
        await set_tier(wf_db, cid, PREMIUM)
        own = await validate_license(wf_db, wf_db.dal, community_id=cid, tenant=TENANT)
        other = await validate_license(wf_db, wf_db.dal, community_id=cid, tenant="other-corp")
        assert own.valid is True
        assert other.valid is False

    async def test_require_workflow_tier_raises_403_for_free(self, wf_db: Any) -> None:
        cid = _community(wf_db)
        with pytest.raises(ApiError) as exc:
            await require_workflow_tier(wf_db, wf_db.dal, community_id=cid)
        assert exc.value.status_code == 403
        await set_tier(wf_db, cid, PREMIUM)
        await require_workflow_tier(wf_db, wf_db.dal, community_id=cid)

    async def test_allocated_premium_allowed_without_license_key(self, wf_db: Any) -> None:
        cid = _community(wf_db, license_key=None, license_expires_at=None)
        await set_tier(wf_db, cid, PREMIUM)
        result = await validate_license(wf_db, wf_db.dal, community_id=cid)
        assert result.valid is True
        assert result.reason is None

    async def test_expired_legacy_license_key_is_ignored(self, wf_db: Any) -> None:
        cid = _community(
            wf_db,
            license_key="lic-1",
            license_expires_at=datetime.now(UTC) - timedelta(days=1),
        )
        await set_tier(wf_db, cid, PREMIUM)
        assert (await validate_license(wf_db, wf_db.dal, community_id=cid)).valid is True

    @pytest.mark.parametrize("tenant_tier", ["free", "professional", "enterprise"])
    async def test_tenant_tier_never_uplifts_a_community(
        self, wf_db: Any, monkeypatch: pytest.MonkeyPatch, tenant_tier: str
    ) -> None:
        cid = _community(wf_db)
        patch_tenant_tier(monkeypatch, {TENANT: tenant_tier})
        assert (await validate_license(wf_db, wf_db.dal, community_id=cid)).valid is False

    async def test_resolver_failure_denies_and_logs_error(
        self, wf_db: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        cid = _community(wf_db)
        await set_tier(wf_db, cid, PREMIUM)

        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("allocation store down")

        monkeypatch.setattr(tier_svc, "_community_active_row", _boom)
        with caplog.at_level(logging.ERROR):
            result = await validate_license(wf_db, wf_db.dal, community_id=cid)
        assert result.valid is False
        assert any(
            r.levelno >= logging.ERROR and "RuntimeError" in r.getMessage() for r in caplog.records
        )
