"""Direct DAL workflow service over the 8 workflow tables (`003_add_workflow_tables.sql`).

Replaces the dead `workflow-core:8070` HTTP reverse proxy with direct, SQLite/Postgres-portable
pydal CRUD, server-side DAG validation (duplicate ids, dangling edges, cycle detection, trigger
presence, unreachable node warnings), publish/unpublish lifecycle, dry-run/manual execution
recording across `workflow_executions` and `workflow_node_executions`, audit trail recording in
`workflow_audit_log`, and webhook secret hashing/rotation (`workflow_webhooks`).

Security invariants preserved:
  1. `validate_license()` / `require_workflow_tier()` gate every workflow create/update/publish/
     execute/test/webhook-create call on the community's allocated effective tier (fail closed).
  2. `get_workflow_or_403()` enforces community ownership (`404` when missing, `403` when owned
     by another community) on every `<workflow_id>` route.
  3. Webhook HMAC secrets are hashed with SHA-256 before storage and returned strictly once on
     creation or rotation.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from services.community_tier_service import TIER_NAME_PREMIUM, resolve_effective_tier
from services.errors import bad_request, forbidden, not_found
from services.schema import bind_workflow_tables
from services.url_guard import SSRFError, validate_url

logger = logging.getLogger(__name__)

_WORKFLOW_REQUIRED_TIER = TIER_NAME_PREMIUM
_LICENSE_DENIED_REASON = "Workflows not included in current license tier"
_VALID_STATUSES = frozenset({"draft", "published", "archived"})
_VALID_EXECUTION_STATUSES = frozenset(
    {"pending", "running", "completed", "failed", "cancelled", "timeout"}
)
_VALID_NODE_TYPES = frozenset({"trigger", "condition", "action", "data", "loop", "flow"})
_CANCELLABLE_EXECUTION_STATUSES = frozenset({"pending", "running"})


@dataclass(slots=True, frozen=True)
class LicenseCheckResult:
    """Result of `validate_license()` -- `{valid, reason}`."""

    valid: bool
    reason: str | None = None


@dataclass(slots=True, frozen=True)
class ValidationResult:
    """Result of server-side DAG validation."""

    is_valid: bool
    errors: list[str]
    warnings: list[str]
    topo_order: list[str]


def _iso(value: Any) -> str | None:
    return value.isoformat() if value else None


def _hash_secret(secret: str) -> str:
    return "sha256:" + hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _extract_graph(definition: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract normalized `(nodes, edges)` lists from a workflow definition payload."""
    raw_nodes = definition.get("nodes")
    raw_edges = definition.get("edges")
    if raw_edges is None:
        raw_edges = definition.get("connections")
    nodes = [n for n in raw_nodes if isinstance(n, dict)] if isinstance(raw_nodes, list) else []
    edges = [e for e in raw_edges if isinstance(e, dict)] if isinstance(raw_edges, list) else []
    return nodes, edges


def _detect_trigger_type(nodes: list[dict[str, Any]]) -> str:
    for node in nodes:
        if node.get("type") == "trigger":
            raw_data = node.get("data")
            data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
            raw_cfg = data.get("config")
            cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
            raw = cfg.get("triggerType") or data.get("triggerType") or data.get("label")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()[:100]
            return "event"
    return "manual"


def _trigger_count(nodes: list[dict[str, Any]]) -> int:
    return sum(1 for node in nodes if isinstance(node, dict) and node.get("type") == "trigger")


def _serialize_workflow(row: Any) -> dict[str, Any]:
    nodes = list(row.nodes or []) if isinstance(row.nodes, list) else []
    connections = list(row.connections or []) if isinstance(row.connections, list) else []
    return {
        "id": str(row.workflow_id),
        "name": row.name,
        "description": row.description or "",
        "version": int(row.version or 1),
        "status": row.status,
        "isActive": bool(row.is_active),
        "triggerType": row.trigger_type,
        "triggerCount": _trigger_count(nodes),
        "definition": {"nodes": nodes, "edges": connections},
        "executionCount": int(row.execution_count or 0),
        "successCount": int(row.success_count or 0),
        "failureCount": int(row.failure_count or 0),
        "lastExecutedAt": _iso(row.last_executed_at),
        "createdAt": _iso(row.created_at),
        "updatedAt": _iso(row.updated_at),
    }


def _serialize_execution(row: Any, *, steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(row.execution_id),
        "executionId": str(row.execution_id),
        "workflowId": str(row.workflow_id),
        "status": row.status,
        "triggerSource": row.trigger_source,
        "triggerData": row.trigger_data if isinstance(row.trigger_data, dict) else {},
        "executionPath": list(row.execution_path or [])
        if isinstance(row.execution_path, list)
        else [],
        "nodeStates": row.node_states if isinstance(row.node_states, dict) else {},
        "variables": row.variables if isinstance(row.variables, dict) else {},
        "nodesExecuted": int(row.nodes_executed or 0),
        "durationMs": row.duration_ms,
        "errorMessage": row.error_message,
        "startedAt": _iso(row.started_at),
        "completedAt": _iso(row.completed_at),
        "createdAt": _iso(row.created_at),
    }
    if steps is not None:
        payload["steps"] = steps
    return payload


def _serialize_node_step(row: Any) -> dict[str, Any]:
    return {
        "nodeId": row.node_id,
        "nodeType": row.node_type,
        "status": row.status,
        "input": row.input_data,
        "output": row.output_data,
        "duration": int(row.duration_ms or 0),
        "executionOrder": int(row.execution_order or 0),
        "errorMessage": row.error_message,
        "startedAt": _iso(row.started_at),
        "completedAt": _iso(row.completed_at),
    }


def _serialize_webhook(row: Any, *, revealed_secret: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(row.webhook_id),
        "workflowId": str(row.workflow_id),
        "webhookToken": row.webhook_token,
        "webhookUrl": row.webhook_url,
        "requireSignature": bool(row.require_signature),
        "secretSet": bool(row.hmac_secret),
        "isActive": bool(row.is_active),
        "triggerCount": int(row.trigger_count or 0),
        "rateLimitPerMinute": int(row.rate_limit_per_minute or 60),
        "lastTriggeredAt": _iso(row.last_triggered_at),
        "createdAt": _iso(row.created_at),
        "updatedAt": _iso(row.updated_at),
    }
    if revealed_secret is not None:
        payload["secret"] = revealed_secret
    return payload


def validate_workflow_definition(definition: Any) -> ValidationResult:
    """Validate nodes, edges, trigger presence, and acyclicity (DFS 3-color + Kahn topo order)."""
    if not isinstance(definition, dict):
        return ValidationResult(False, ["Workflow definition must be an object"], [], [])

    nodes, edges = _extract_graph(definition)
    errors: list[str] = []
    warnings: list[str] = []

    if not nodes:
        errors.append("Workflow must contain at least one node")
        errors.append("Workflow must have at least one trigger node")
        return ValidationResult(False, errors, warnings, [])

    node_ids: list[str] = []
    seen_ids: set[str] = set()
    trigger_ids: list[str] = []
    for index, node in enumerate(nodes):
        raw_id = node.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            errors.append(f"Node at index {index} is missing a valid string id")
            continue
        node_id = raw_id.strip()
        if node_id in seen_ids:
            errors.append(f"Duplicate node id '{node_id}'")
            continue
        seen_ids.add(node_id)
        node_ids.append(node_id)
        node_type = node.get("type")
        if not isinstance(node_type, str) or node_type not in _VALID_NODE_TYPES:
            errors.append(f"Node '{node_id}' has unsupported type '{node_type}'")
        elif node_type == "trigger":
            trigger_ids.append(node_id)

    if not trigger_ids:
        errors.append("Workflow must have at least one trigger node")

    adjacency: dict[str, list[str]] = {nid: [] for nid in node_ids}
    in_degree: dict[str, int] = {nid: 0 for nid in node_ids}
    for index, edge in enumerate(edges):
        src = edge.get("source")
        dst = edge.get("target")
        if not isinstance(src, str) or src not in seen_ids:
            errors.append(f"Edge at index {index} references unknown source node '{src}'")
            continue
        if not isinstance(dst, str) or dst not in seen_ids:
            errors.append(f"Edge at index {index} references unknown target node '{dst}'")
            continue
        if src == dst:
            errors.append(f"Cycle detected: self-loop on node '{src}'")
            continue
        adjacency[src].append(dst)
        in_degree[dst] += 1

    # 3-color DFS for explicit cycle detection.
    color: dict[str, int] = dict.fromkeys(node_ids, 0)
    cycle_found = False

    def _dfs(current: str) -> None:
        nonlocal cycle_found
        if cycle_found:
            return
        color[current] = 1
        for nxt in adjacency[current]:
            if color[nxt] == 1:
                cycle_found = True
                errors.append(f"Cycle detected involving node '{nxt}'")
                return
            if color[nxt] == 0:
                _dfs(nxt)
        color[current] = 2

    for nid in node_ids:
        if color[nid] == 0:
            _dfs(nid)

    # Topological order via Kahn's algorithm (only meaningful when acyclic).
    topo_order: list[str] = []
    if not cycle_found:
        queue: deque[str] = deque(nid for nid in node_ids if in_degree[nid] == 0)
        degrees = dict(in_degree)
        while queue:
            current = queue.popleft()
            topo_order.append(current)
            for nxt in adjacency[current]:
                degrees[nxt] -= 1
                if degrees[nxt] == 0:
                    queue.append(nxt)

    # Reachability warnings from trigger nodes.
    if trigger_ids and not errors:
        reachable: set[str] = set(trigger_ids)
        bfs: deque[str] = deque(trigger_ids)
        while bfs:
            current = bfs.popleft()
            for nxt in adjacency[current]:
                if nxt not in reachable:
                    reachable.add(nxt)
                    bfs.append(nxt)
        for nid in node_ids:
            if nid not in reachable:
                warnings.append(f"Node '{nid}' is not reachable from any trigger node")

    return ValidationResult(
        is_valid=len(errors) == 0, errors=errors, warnings=warnings, topo_order=topo_order
    )


async def _write_audit(
    async_dal: Any,
    dal: Any,
    *,
    workflow_id: str,
    action: str,
    action_by: int,
    changes: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    await async_dal.insert_async(
        dal.workflow_audit_log,
        workflow_id=workflow_id,
        action=action,
        action_by=action_by,
        changes=changes or {},
        metadata=metadata or {},
        created_at=datetime.now(UTC),
    )


async def validate_license(
    async_dal: Any, dal: Any, *, community_id: int, tenant: str | None = None
) -> LicenseCheckResult:
    """Gate workflow writes/runs on the community's allocated Premium tier (fail closed)."""
    denied = LicenseCheckResult(False, _LICENSE_DENIED_REASON)
    try:
        rows = await async_dal.select_async(
            dal((dal.communities.id == community_id) & (dal.communities.is_active == True))  # noqa: E712
        )
        row = rows.first() if rows else None
        if row is None or row.tenant_id is None:
            return denied
        if tenant is not None:
            owner = await async_dal.select_async(dal(dal.tenants.id == int(row.tenant_id)))
            owner_row = owner.first() if owner else None
            if owner_row is None or str(owner_row.slug or "") != tenant:
                return denied
        tier = await resolve_effective_tier(async_dal, dal, int(row.tenant_id), community_id)
    except Exception as exc:  # noqa: BLE001 - gate fails closed, never 500s on a tier lookup
        logger.error("workflow_license_check_failed error_type=%s", type(exc).__name__)
        return denied

    if tier != _WORKFLOW_REQUIRED_TIER:
        return denied
    return LicenseCheckResult(True)


async def require_workflow_tier(
    async_dal: Any, dal: Any, *, community_id: int, tenant: str | None = None
) -> None:
    """Raise 403 `ApiError` unless `validate_license` passes."""
    check = await validate_license(async_dal, dal, community_id=community_id, tenant=tenant)
    if not check.valid:
        raise forbidden(f"Workflows not available: {check.reason}")


async def get_workflow_or_403(
    async_dal: Any, dal: Any, *, community_id: int, workflow_id: str
) -> Any:
    """Fetch a workflow by UUID and enforce community ownership (404 missing, 403 foreign)."""
    bind_workflow_tables(dal)
    rows = await async_dal.select_async(dal(dal.workflows.workflow_id == workflow_id))
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Workflow not found")
    if int(row.community_id) != community_id:
        raise forbidden("Access denied")
    return row


async def list_workflows(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    page: int,
    limit: int,
    status: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """List workflows owned by `community_id` with pagination and optional status filter."""
    bind_workflow_tables(dal)
    query = dal.workflows.community_id == community_id
    if status:
        if status not in _VALID_STATUSES:
            raise bad_request("Invalid workflow status filter")
        query &= dal.workflows.status == status
    total = int(await async_dal.count_async(query))
    offset = (page - 1) * limit
    rows = await async_dal.select_async(
        dal(query), orderby=~dal.workflows.updated_at, limitby=(offset, offset + limit)
    )
    total_pages = (total + limit - 1) // limit if total else 0
    return [_serialize_workflow(r) for r in rows], {
        "page": page,
        "limit": limit,
        "total": total,
        "totalPages": total_pages,
    }


async def create_workflow(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    name: str,
    description: str | None,
    definition: dict[str, Any],
    created_by: int,
) -> dict[str, Any]:
    """Create a draft workflow row and write its audit entry."""
    bind_workflow_tables(dal)
    clean_name = name.strip()
    if not clean_name or len(clean_name) > 255:
        raise bad_request("Workflow name must be between 1 and 255 characters")
    if not isinstance(definition, dict):
        raise bad_request("Workflow definition must be an object")
    nodes, edges = _extract_graph(definition)
    workflow_uuid = str(uuid.uuid4())
    now = datetime.now(UTC)
    await async_dal.insert_async(
        dal.workflows,
        workflow_id=workflow_uuid,
        community_id=community_id,
        entity_id=community_id,
        name=clean_name,
        description=(description or "").strip() or None,
        version=1,
        status="draft",
        is_active=False,
        nodes=nodes,
        connections=edges,
        trigger_type=_detect_trigger_type(nodes),
        trigger_config={},
        created_by=created_by,
        updated_by=created_by,
        created_at=now,
        updated_at=now,
    )
    await _write_audit(
        async_dal,
        dal,
        workflow_id=workflow_uuid,
        action="created",
        action_by=created_by,
        changes={"name": clean_name, "nodeCount": len(nodes), "edgeCount": len(edges)},
    )
    row = await get_workflow_or_403(
        async_dal, dal, community_id=community_id, workflow_id=workflow_uuid
    )
    return _serialize_workflow(row)


async def get_workflow_detail(
    async_dal: Any, dal: Any, *, community_id: int, workflow_id: str
) -> dict[str, Any]:
    """Return one community-owned workflow serialized for API responses."""
    row = await get_workflow_or_403(
        async_dal, dal, community_id=community_id, workflow_id=workflow_id
    )
    return _serialize_workflow(row)


async def update_workflow(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    workflow_id: str,
    name: str | None,
    description_present: bool,
    description: str | None,
    definition: dict[str, Any] | None,
    updated_by: int,
) -> dict[str, Any]:
    """Update a community-owned workflow and increment its version."""
    existing = await get_workflow_or_403(
        async_dal, dal, community_id=community_id, workflow_id=workflow_id
    )
    updates: dict[str, Any] = {
        "updated_by": updated_by,
        "updated_at": datetime.now(UTC),
        "version": int(existing.version or 1) + 1,
    }
    changes: dict[str, Any] = {}
    if name is not None:
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 255:
            raise bad_request("Workflow name must be between 1 and 255 characters")
        updates["name"] = clean_name
        changes["name"] = clean_name
    if description_present:
        updates["description"] = (description or "").strip() or None
        changes["descriptionUpdated"] = True
    if definition is not None:
        if not isinstance(definition, dict):
            raise bad_request("Workflow definition must be an object")
        nodes, edges = _extract_graph(definition)
        updates["nodes"] = nodes
        updates["connections"] = edges
        updates["trigger_type"] = _detect_trigger_type(nodes)
        changes["nodeCount"] = len(nodes)
        changes["edgeCount"] = len(edges)

    await async_dal.update_async(dal.workflows.workflow_id == workflow_id, **updates)
    await _write_audit(
        async_dal,
        dal,
        workflow_id=workflow_id,
        action="updated",
        action_by=updated_by,
        changes=changes,
    )
    refreshed = await get_workflow_or_403(
        async_dal, dal, community_id=community_id, workflow_id=workflow_id
    )
    return _serialize_workflow(refreshed)


async def delete_workflow(
    async_dal: Any, dal: Any, *, community_id: int, workflow_id: str, deleted_by: int
) -> None:
    """Delete a community-owned workflow and its dependent records (portable across SQLite/PG)."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    # SQLite tests don't always enable FK ON DELETE CASCADE; clean children explicitly.
    exec_rows = await async_dal.select_async(
        dal(dal.workflow_executions.workflow_id == workflow_id),
        dal.workflow_executions.execution_id,
    )
    for exec_row in exec_rows:
        await async_dal.delete_async(
            dal.workflow_node_executions.execution_id == exec_row.execution_id
        )
    await async_dal.delete_async(dal.workflow_executions.workflow_id == workflow_id)
    await async_dal.delete_async(dal.workflow_schedules.workflow_id == workflow_id)
    await async_dal.delete_async(dal.workflow_permissions.workflow_id == workflow_id)
    await async_dal.delete_async(dal.workflow_webhooks.workflow_id == workflow_id)
    await async_dal.delete_async(dal.workflows.workflow_id == workflow_id)
    await _write_audit(
        async_dal, dal, workflow_id=workflow_id, action="deleted", action_by=deleted_by
    )


async def publish_workflow(
    async_dal: Any, dal: Any, *, community_id: int, workflow_id: str, published_by: int
) -> dict[str, Any]:
    """Validate DAG and transition a workflow to `published` (`is_active=True`)."""
    existing = await get_workflow_or_403(
        async_dal, dal, community_id=community_id, workflow_id=workflow_id
    )
    validation = validate_workflow_definition(
        {"nodes": list(existing.nodes or []), "edges": list(existing.connections or [])}
    )
    if not validation.is_valid:
        raise bad_request("Cannot publish invalid workflow: " + "; ".join(validation.errors))
    now = datetime.now(UTC)
    await async_dal.update_async(
        dal.workflows.workflow_id == workflow_id,
        status="published",
        is_active=True,
        updated_by=published_by,
        updated_at=now,
    )
    await _write_audit(
        async_dal, dal, workflow_id=workflow_id, action="published", action_by=published_by
    )
    refreshed = await get_workflow_or_403(
        async_dal, dal, community_id=community_id, workflow_id=workflow_id
    )
    return _serialize_workflow(refreshed)


async def unpublish_workflow(
    async_dal: Any, dal: Any, *, community_id: int, workflow_id: str, unpublished_by: int
) -> dict[str, Any]:
    """Transition a workflow back to `draft` (`is_active=False`)."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    now = datetime.now(UTC)
    await async_dal.update_async(
        dal.workflows.workflow_id == workflow_id,
        status="draft",
        is_active=False,
        updated_by=unpublished_by,
        updated_at=now,
    )
    await _write_audit(
        async_dal, dal, workflow_id=workflow_id, action="unpublished", action_by=unpublished_by
    )
    refreshed = await get_workflow_or_403(
        async_dal, dal, community_id=community_id, workflow_id=workflow_id
    )
    return _serialize_workflow(refreshed)


async def record_execution(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    workflow_id: str,
    trigger_source: str,
    input_data: dict[str, Any],
    context: dict[str, Any],
    executed_by: int,
) -> dict[str, Any]:
    """Validate and record a workflow run (manual execute or test run) with per-node trace."""
    row = await get_workflow_or_403(
        async_dal, dal, community_id=community_id, workflow_id=workflow_id
    )
    nodes = list(row.nodes or []) if isinstance(row.nodes, list) else []
    edges = list(row.connections or []) if isinstance(row.connections, list) else []
    validation = validate_workflow_definition({"nodes": nodes, "edges": edges})
    if not validation.is_valid:
        raise bad_request("Workflow failed validation: " + "; ".join(validation.errors))

    nodes_by_id = {str(n["id"]): n for n in nodes if isinstance(n, dict) and n.get("id")}
    execution_uuid = str(uuid.uuid4())
    started_at = datetime.now(UTC)
    steps_out: list[dict[str, Any]] = []
    node_states: dict[str, Any] = {}
    current_variables = dict(context) if isinstance(context, dict) else {}

    for order, node_id in enumerate(validation.topo_order, start=1):
        node = nodes_by_id[node_id]
        node_type = str(node.get("type") or "flow")
        raw_node_data = node.get("data")
        node_data: dict[str, Any] = raw_node_data if isinstance(raw_node_data, dict) else {}
        label = str(node_data.get("label") or node_type)
        step_started = datetime.now(UTC)
        step_input = (
            dict(input_data) if order == 1 else {"previousNodeId": validation.topo_order[order - 2]}
        )
        step_output = {
            "label": label,
            "nodeType": node_type,
            "mode": "dry_run" if trigger_source == "test" else "recorded",
        }
        step_completed = datetime.now(UTC)
        duration_ms = max(0, int((step_completed - step_started).total_seconds() * 1000))
        await async_dal.insert_async(
            dal.workflow_node_executions,
            execution_id=execution_uuid,
            node_id=node_id,
            node_type=node_type,
            status="completed",
            input_data=step_input,
            output_data=step_output,
            variables_before=dict(current_variables),
            variables_after=dict(current_variables),
            started_at=step_started,
            completed_at=step_completed,
            duration_ms=duration_ms,
            retry_count=0,
            execution_order=order,
            created_at=step_completed,
        )
        node_states[node_id] = {"status": "completed", "durationMs": duration_ms}
        steps_out.append(
            {
                "nodeId": node_id,
                "nodeType": node_type,
                "status": "completed",
                "input": step_input,
                "output": step_output,
                "duration": duration_ms,
                "executionOrder": order,
                "errorMessage": None,
                "startedAt": _iso(step_started),
                "completedAt": _iso(step_completed),
            }
        )

    completed_at = datetime.now(UTC)
    total_ms = max(0, int((completed_at - started_at).total_seconds() * 1000))
    await async_dal.insert_async(
        dal.workflow_executions,
        execution_id=execution_uuid,
        workflow_id=workflow_id,
        status="completed",
        trigger_source=trigger_source,
        trigger_data=input_data if isinstance(input_data, dict) else {},
        execution_path=list(validation.topo_order),
        node_states=node_states,
        variables=current_variables,
        entity_id=community_id,
        user_id=executed_by,
        started_at=started_at,
        completed_at=completed_at,
        duration_ms=total_ms,
        nodes_executed=len(steps_out),
        retry_count=0,
        created_at=started_at,
        updated_at=completed_at,
    )
    await async_dal.update_async(
        dal.workflows.workflow_id == workflow_id,
        execution_count=int(row.execution_count or 0) + 1,
        success_count=int(row.success_count or 0) + 1,
        last_executed_at=completed_at,
        updated_at=completed_at,
    )
    await _write_audit(
        async_dal,
        dal,
        workflow_id=workflow_id,
        action="tested" if trigger_source == "test" else "executed",
        action_by=executed_by,
        metadata={"executionId": execution_uuid, "nodesExecuted": len(steps_out)},
    )
    exec_rows = await async_dal.select_async(
        dal(dal.workflow_executions.execution_id == execution_uuid)
    )
    return _serialize_execution(exec_rows.first(), steps=steps_out)


async def list_executions(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    workflow_id: str,
    page: int,
    limit: int,
    status: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """List recorded executions for a community-owned workflow."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    query = dal.workflow_executions.workflow_id == workflow_id
    if status:
        if status not in _VALID_EXECUTION_STATUSES:
            raise bad_request("Invalid execution status filter")
        query &= dal.workflow_executions.status == status
    total = int(await async_dal.count_async(query))
    offset = (page - 1) * limit
    rows = await async_dal.select_async(
        dal(query),
        orderby=~dal.workflow_executions.created_at,
        limitby=(offset, offset + limit),
    )
    total_pages = (total + limit - 1) // limit if total else 0
    return [_serialize_execution(r) for r in rows], {
        "page": page,
        "limit": limit,
        "total": total,
        "totalPages": total_pages,
    }


async def get_execution(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    workflow_id: str,
    execution_id: str,
) -> dict[str, Any]:
    """Fetch one execution with its per-node execution steps."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    rows = await async_dal.select_async(
        dal(
            (dal.workflow_executions.workflow_id == workflow_id)
            & (dal.workflow_executions.execution_id == execution_id)
        )
    )
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Execution not found")
    step_rows = await async_dal.select_async(
        dal(dal.workflow_node_executions.execution_id == execution_id),
        orderby=dal.workflow_node_executions.execution_order,
    )
    return _serialize_execution(row, steps=[_serialize_node_step(s) for s in step_rows])


async def cancel_execution(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    workflow_id: str,
    execution_id: str,
    cancelled_by: int,
) -> None:
    """Cancel a pending/running execution for a community-owned workflow."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    rows = await async_dal.select_async(
        dal(
            (dal.workflow_executions.workflow_id == workflow_id)
            & (dal.workflow_executions.execution_id == execution_id)
        )
    )
    row = rows.first() if rows else None
    if row is None:
        raise not_found("Execution not found")
    if row.status not in _CANCELLABLE_EXECUTION_STATUSES:
        raise bad_request(f"Execution in status '{row.status}' cannot be cancelled")
    now = datetime.now(UTC)
    await async_dal.update_async(
        dal.workflow_executions.execution_id == execution_id,
        status="cancelled",
        completed_at=now,
        updated_at=now,
    )
    await _write_audit(
        async_dal,
        dal,
        workflow_id=workflow_id,
        action="execution_cancelled",
        action_by=cancelled_by,
        metadata={"executionId": execution_id},
    )


async def list_webhooks(
    async_dal: Any, dal: Any, *, community_id: int, workflow_id: str
) -> list[dict[str, Any]]:
    """List webhooks for a community-owned workflow (never exposing secret values)."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    rows = await async_dal.select_async(
        dal(dal.workflow_webhooks.workflow_id == workflow_id),
        orderby=~dal.workflow_webhooks.created_at,
    )
    return [_serialize_webhook(r) for r in rows]


async def create_webhook(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    workflow_id: str,
    webhook_url: str,
    require_signature: bool = True,
    rate_limit_per_minute: int = 60,
    created_by: int,
) -> dict[str, Any]:
    """Create a workflow webhook; hashes the generated secret and returns it once."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    clean_url = webhook_url.strip()
    if not clean_url:
        raise bad_request("Webhook URL is required")
    try:
        validate_url(clean_url)
    except SSRFError as exc:
        raise bad_request(f"Invalid webhook URL: {exc}") from exc

    bounded_rate = max(1, min(600, int(rate_limit_per_minute)))
    webhook_uuid = str(uuid.uuid4())
    token = secrets.token_urlsafe(24)
    raw_secret = secrets.token_hex(32)
    now = datetime.now(UTC)
    await async_dal.insert_async(
        dal.workflow_webhooks,
        webhook_id=webhook_uuid,
        workflow_id=workflow_id,
        webhook_token=token,
        webhook_url=clean_url,
        hmac_secret=_hash_secret(raw_secret),
        ip_allowlist=[],
        require_signature=bool(require_signature),
        is_active=True,
        trigger_count=0,
        rate_limit_per_minute=bounded_rate,
        created_at=now,
        updated_at=now,
    )
    await _write_audit(
        async_dal,
        dal,
        workflow_id=workflow_id,
        action="webhook_created",
        action_by=created_by,
        metadata={"webhookId": webhook_uuid},
    )
    rows = await async_dal.select_async(dal(dal.workflow_webhooks.webhook_id == webhook_uuid))
    return _serialize_webhook(rows.first(), revealed_secret=raw_secret)


async def delete_webhook(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    workflow_id: str,
    webhook_id: str,
    deleted_by: int,
) -> None:
    """Delete a webhook belonging to a community-owned workflow."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    rows = await async_dal.select_async(
        dal(
            (dal.workflow_webhooks.workflow_id == workflow_id)
            & (dal.workflow_webhooks.webhook_id == webhook_id)
        )
    )
    if not rows:
        raise not_found("Webhook not found")
    await async_dal.delete_async(dal.workflow_webhooks.webhook_id == webhook_id)
    await _write_audit(
        async_dal,
        dal,
        workflow_id=workflow_id,
        action="webhook_deleted",
        action_by=deleted_by,
        metadata={"webhookId": webhook_id},
    )


async def regenerate_webhook_secret(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    workflow_id: str,
    webhook_id: str,
    rotated_by: int,
) -> dict[str, Any]:
    """Rotate a webhook's HMAC secret (stored hashed, returned strictly once)."""
    await get_workflow_or_403(async_dal, dal, community_id=community_id, workflow_id=workflow_id)
    rows = await async_dal.select_async(
        dal(
            (dal.workflow_webhooks.workflow_id == workflow_id)
            & (dal.workflow_webhooks.webhook_id == webhook_id)
        )
    )
    if not rows:
        raise not_found("Webhook not found")
    new_secret = secrets.token_hex(32)
    await async_dal.update_async(
        dal.workflow_webhooks.webhook_id == webhook_id,
        hmac_secret=_hash_secret(new_secret),
        updated_at=datetime.now(UTC),
    )
    await _write_audit(
        async_dal,
        dal,
        workflow_id=workflow_id,
        action="webhook_secret_rotated",
        action_by=rotated_by,
        metadata={"webhookId": webhook_id},
    )
    refreshed = await async_dal.select_async(dal(dal.workflow_webhooks.webhook_id == webhook_id))
    return _serialize_webhook(refreshed.first(), revealed_secret=new_secret)
