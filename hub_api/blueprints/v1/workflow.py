"""v1 `workflow` blueprint -- direct DAL implementation over the 8 workflow tables.

Mounted at `/api/v1/admin/<cuuid:community_id>/workflows*`. Every route enforces:
  1. `@tenant_middleware` (tenant isolation before authorization).
  2. DB-backed `require_community_admin(..., scope=SCOPE_WORKFLOW_MANAGE)`.
  3. Community ownership via `workflow_service.get_workflow_or_403()`.
  4. Effective Premium tier gating (`require_workflow_tier()`) on mutations/runs.
  5. Explicit dataclass DTO responses (`@validate_response` / `jsonify_dto`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, cast

from flask_core.api_utils import error_response
from flask_core.tenancy import get_tenant_context, tenant_middleware
from quart import Blueprint, Response, current_app, request
from quart_schema import validate_response

from services import workflow_service as svc
from services.community_authz import require_community_admin, require_valid_community_id
from services.current_user import get_current_user_id
from services.dto_response import jsonify_dto
from services.errors import ApiError, bad_request

logger = logging.getLogger(__name__)

workflow_bp = Blueprint("v1_workflow", __name__, url_prefix="/api/v1/admin")


def _dal() -> tuple[Any, Any]:
    return current_app.config["async_dal"], current_app.config["dal"]


def _err(exc: ApiError) -> tuple[dict[str, object], int]:
    return cast(
        tuple[dict[str, object], int], error_response(exc.message, exc.status_code, exc.code)
    )


def _int_arg(name: str, default: int) -> int:
    raw = request.args.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _tenant_slug() -> str | None:
    ctx = get_tenant_context(request)
    return ctx.tenant_slug if ctx is not None else None


async def _guard(raw_community_id: str) -> int | tuple[dict[str, object], int]:
    try:
        community_id = require_valid_community_id(raw_community_id)
        async_dal, dal = _dal()
        await require_community_admin(
            async_dal, dal, request, community_id=community_id, scope=SCOPE_WORKFLOW_MANAGE
        )
    except ApiError as exc:
        logger.debug("workflow.rejected code=%s status=%s", exc.code, exc.status_code)
        return _err(exc)
    return community_id


async def _tier_gate(community_id: int) -> tuple[dict[str, object], int] | None:
    async_dal, dal = _dal()
    try:
        await svc.require_workflow_tier(
            async_dal, dal, community_id=community_id, tenant=_tenant_slug()
        )
    except ApiError as exc:
        logger.debug("workflow.rejected code=%s status=%s", exc.code, exc.status_code)
        return _err(exc)
    return None


# Import after helpers to keep import list tight and explicit.
from services.scope_registry import SCOPE_WORKFLOW_MANAGE  # noqa: E402


@dataclass(slots=True, frozen=True)
class PaginationDTO:
    """Pagination metadata."""

    page: int
    limit: int
    total: int
    totalPages: int


@dataclass(slots=True, frozen=True)
class WorkflowDTO:
    """Serialized workflow DTO."""

    id: str
    name: str
    description: str
    version: int
    status: str
    isActive: bool
    triggerType: str
    triggerCount: int
    definition: dict[str, Any]
    executionCount: int
    successCount: int
    failureCount: int
    lastExecutedAt: str | None
    createdAt: str | None
    updatedAt: str | None


@dataclass(slots=True, frozen=True)
class WorkflowListResponse:
    """List workflows response DTO."""

    success: bool
    workflows: list[WorkflowDTO]
    pagination: PaginationDTO


@dataclass(slots=True, frozen=True)
class WorkflowDetailResponse:
    """Single workflow response DTO."""

    success: bool
    workflow: WorkflowDTO


@dataclass(slots=True, frozen=True)
class MessageResponse:
    """Simple success message response DTO."""

    success: bool
    message: str


@dataclass(slots=True, frozen=True)
class ValidationResponse:
    """DAG validation response DTO."""

    success: bool
    isValid: bool
    errors: list[str]
    warnings: list[str]


@dataclass(slots=True, frozen=True)
class ExecutionStepDTO:
    """Per-node execution trace DTO."""

    nodeId: str
    nodeType: str
    status: str
    input: Any
    output: Any
    duration: int
    executionOrder: int
    errorMessage: str | None
    startedAt: str | None
    completedAt: str | None


@dataclass(slots=True, frozen=True)
class ExecutionDTO:
    """Workflow execution record DTO."""

    id: str
    executionId: str
    workflowId: str
    status: str
    triggerSource: str
    triggerData: dict[str, Any]
    executionPath: list[str]
    nodeStates: dict[str, Any]
    variables: dict[str, Any]
    nodesExecuted: int
    durationMs: int | None
    errorMessage: str | None
    startedAt: str | None
    completedAt: str | None
    createdAt: str | None
    steps: list[ExecutionStepDTO] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class ExecutionListResponse:
    """List executions response DTO."""

    success: bool
    executions: list[ExecutionDTO]
    pagination: PaginationDTO


@dataclass(slots=True, frozen=True)
class ExecutionResponse:
    """Execute workflow response DTO."""

    success: bool
    execution: ExecutionDTO


@dataclass(slots=True, frozen=True)
class TestExecutionResponse:
    """Test-run workflow response DTO."""

    success: bool
    result: ExecutionDTO


@dataclass(slots=True, frozen=True)
class WebhookDTO:
    """Workflow webhook DTO (never includes hashed secret)."""

    id: str
    workflowId: str
    webhookToken: str
    webhookUrl: str | None
    requireSignature: bool
    secretSet: bool
    isActive: bool
    triggerCount: int
    rateLimitPerMinute: int
    lastTriggeredAt: str | None
    createdAt: str | None
    updatedAt: str | None
    secret: str | None = None


@dataclass(slots=True, frozen=True)
class WebhookListResponse:
    """List webhooks response DTO."""

    success: bool
    webhooks: list[WebhookDTO]


@dataclass(slots=True, frozen=True)
class WebhookResponse:
    """Single webhook response DTO."""

    success: bool
    webhook: WebhookDTO


def _wf_dto(raw: dict[str, Any]) -> WorkflowDTO:
    return WorkflowDTO(
        id=raw["id"],
        name=raw["name"],
        description=raw["description"],
        version=raw["version"],
        status=raw["status"],
        isActive=raw["isActive"],
        triggerType=raw["triggerType"],
        triggerCount=raw["triggerCount"],
        definition=raw["definition"],
        executionCount=raw["executionCount"],
        successCount=raw["successCount"],
        failureCount=raw["failureCount"],
        lastExecutedAt=raw["lastExecutedAt"],
        createdAt=raw["createdAt"],
        updatedAt=raw["updatedAt"],
    )


def _exec_dto(raw: dict[str, Any]) -> ExecutionDTO:
    return ExecutionDTO(
        id=raw["id"],
        executionId=raw["executionId"],
        workflowId=raw["workflowId"],
        status=raw["status"],
        triggerSource=raw["triggerSource"],
        triggerData=raw["triggerData"],
        executionPath=raw["executionPath"],
        nodeStates=raw["nodeStates"],
        variables=raw["variables"],
        nodesExecuted=raw["nodesExecuted"],
        durationMs=raw["durationMs"],
        errorMessage=raw["errorMessage"],
        startedAt=raw["startedAt"],
        completedAt=raw["completedAt"],
        createdAt=raw["createdAt"],
        steps=[ExecutionStepDTO(**s) for s in (raw.get("steps") or [])],
    )


def _wh_dto(raw: dict[str, Any]) -> WebhookDTO:
    return WebhookDTO(
        id=raw["id"],
        workflowId=raw["workflowId"],
        webhookToken=raw["webhookToken"],
        webhookUrl=raw["webhookUrl"],
        requireSignature=raw["requireSignature"],
        secretSet=raw["secretSet"],
        isActive=raw["isActive"],
        triggerCount=raw["triggerCount"],
        rateLimitPerMinute=raw["rateLimitPerMinute"],
        lastTriggeredAt=raw["lastTriggeredAt"],
        createdAt=raw["createdAt"],
        updatedAt=raw["updatedAt"],
        secret=raw.get("secret"),
    )


# ---------------------------------------------------------------------------
# Workflow CRUD
# ---------------------------------------------------------------------------


@workflow_bp.route("/<cuuid:community_id>/workflows", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(WorkflowListResponse)
async def list_workflows(
    community_id: str,
) -> WorkflowListResponse | tuple[dict[str, object], int]:
    """List workflows."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    page, limit = max(1, _int_arg("page", 1)), min(100, max(1, _int_arg("limit", 25)))
    async_dal, dal = _dal()
    try:
        rows, pagination = await svc.list_workflows(
            async_dal,
            dal,
            community_id=guard,
            page=page,
            limit=limit,
            status=request.args.get("status"),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return WorkflowListResponse(
        success=True,
        workflows=[_wf_dto(r) for r in rows],
        pagination=PaginationDTO(**pagination),
    )


@workflow_bp.route("/<cuuid:community_id>/workflows", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
async def create_workflow(
    community_id: str,
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Create workflow."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    payload = await request.get_json(silent=True) or {}
    name = payload.get("name")
    definition = payload.get("definition")
    if not isinstance(name, str) or not name.strip() or not isinstance(definition, dict):
        return _err(bad_request("Name and definition are required"))
    if (denied := await _tier_gate(guard)) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        row = await svc.create_workflow(
            async_dal,
            dal,
            community_id=guard,
            name=name,
            description=payload.get("description"),
            definition=definition,
            created_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(WorkflowDetailResponse(success=True, workflow=_wf_dto(row)), 201)


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(WorkflowDetailResponse)
async def get_workflow(
    community_id: str, workflow_id: str
) -> WorkflowDetailResponse | tuple[dict[str, object], int]:
    """Get workflow."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        row = await svc.get_workflow_detail(
            async_dal, dal, community_id=guard, workflow_id=workflow_id
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return WorkflowDetailResponse(success=True, workflow=_wf_dto(row))


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
async def update_workflow(
    community_id: str, workflow_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Update workflow."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.get_workflow_or_403(async_dal, dal, community_id=guard, workflow_id=workflow_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    if (denied := await _tier_gate(guard)) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    try:
        row = await svc.update_workflow(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            name=payload.get("name"),
            description_present="description" in payload,
            description=payload.get("description"),
            definition=payload.get("definition"),
            updated_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(WorkflowDetailResponse(success=True, workflow=_wf_dto(row)))


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
async def delete_workflow(
    community_id: str, workflow_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Delete workflow."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.delete_workflow(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            deleted_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(MessageResponse(success=True, message="Workflow deleted successfully"))


# ---------------------------------------------------------------------------
# Publish / Unpublish / Validate
# ---------------------------------------------------------------------------


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>/publish", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
async def publish_workflow(
    community_id: str, workflow_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Publish workflow after DAG validation."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.get_workflow_or_403(async_dal, dal, community_id=guard, workflow_id=workflow_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    if (denied := await _tier_gate(guard)) is not None:
        return denied
    try:
        row = await svc.publish_workflow(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            published_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(WorkflowDetailResponse(success=True, workflow=_wf_dto(row)))


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>/unpublish", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
async def unpublish_workflow(
    community_id: str, workflow_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Unpublish workflow back to draft."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.get_workflow_or_403(async_dal, dal, community_id=guard, workflow_id=workflow_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    if (denied := await _tier_gate(guard)) is not None:
        return denied
    try:
        row = await svc.unpublish_workflow(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            unpublished_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(WorkflowDetailResponse(success=True, workflow=_wf_dto(row)))


@workflow_bp.route("/<cuuid:community_id>/workflows/validate", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@validate_response(ValidationResponse)
async def validate_workflow(
    community_id: str,
) -> ValidationResponse | tuple[dict[str, object], int]:
    """Validate an ad-hoc workflow definition."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    payload = await request.get_json(silent=True) or {}
    definition = payload.get("definition")
    if definition is None:
        return _err(bad_request("Workflow definition is required"))
    result = svc.validate_workflow_definition(definition)
    return ValidationResponse(
        success=True,
        isValid=result.is_valid,
        errors=result.errors,
        warnings=result.warnings,
    )


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>/validate", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@validate_response(ValidationResponse)
async def validate_saved_workflow(
    community_id: str, workflow_id: str
) -> ValidationResponse | tuple[dict[str, object], int]:
    """Validate a saved workflow (or an override definition supplied in the body)."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        detail = await svc.get_workflow_detail(
            async_dal, dal, community_id=guard, workflow_id=workflow_id
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    payload = await request.get_json(silent=True) or {}
    definition = payload.get("definition") if "definition" in payload else detail["definition"]
    result = svc.validate_workflow_definition(definition)
    return ValidationResponse(
        success=True,
        isValid=result.is_valid,
        errors=result.errors,
        warnings=result.warnings,
    )


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>/execute", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
async def execute_workflow(
    community_id: str, workflow_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Record a manual execution trace over the validated DAG."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.get_workflow_or_403(async_dal, dal, community_id=guard, workflow_id=workflow_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    if (denied := await _tier_gate(guard)) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    try:
        execution = await svc.record_execution(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            trigger_source="manual",
            input_data=payload.get("input") or {},
            context=payload.get("context") or {},
            executed_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(ExecutionResponse(success=True, execution=_exec_dto(execution)))


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>/test", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
async def test_workflow(
    community_id: str, workflow_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Record a dry-run test execution trace over the validated DAG."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.get_workflow_or_403(async_dal, dal, community_id=guard, workflow_id=workflow_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    if (denied := await _tier_gate(guard)) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    try:
        execution = await svc.record_execution(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            trigger_source="test",
            input_data=payload.get("input") or {},
            context=payload.get("context") or {},
            executed_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(TestExecutionResponse(success=True, result=_exec_dto(execution)))


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>/executions", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(ExecutionListResponse)
async def list_executions(
    community_id: str, workflow_id: str
) -> ExecutionListResponse | tuple[dict[str, object], int]:
    """List executions."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    page, limit = max(1, _int_arg("page", 1)), min(100, max(1, _int_arg("limit", 25)))
    async_dal, dal = _dal()
    try:
        rows, pagination = await svc.list_executions(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            page=page,
            limit=limit,
            status=request.args.get("status"),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return ExecutionListResponse(
        success=True,
        executions=[_exec_dto(r) for r in rows],
        pagination=PaginationDTO(**pagination),
    )


@workflow_bp.route(
    "/<cuuid:community_id>/workflows/<workflow_id>/executions/<execution_id>", methods=["GET"]
)
@tenant_middleware  # type: ignore[misc]
@validate_response(ExecutionResponse)
async def get_execution(
    community_id: str, workflow_id: str, execution_id: str
) -> ExecutionResponse | tuple[dict[str, object], int]:
    """Get execution detail with per-node trace."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        row = await svc.get_execution(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            execution_id=execution_id,
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return ExecutionResponse(success=True, execution=_exec_dto(row))


@workflow_bp.route(
    "/<cuuid:community_id>/workflows/<workflow_id>/executions/<execution_id>/cancel",
    methods=["POST"],
)
@tenant_middleware  # type: ignore[misc]
async def cancel_execution(
    community_id: str, workflow_id: str, execution_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Cancel a pending/running execution."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.cancel_execution(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            execution_id=execution_id,
            cancelled_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(MessageResponse(success=True, message="Execution cancelled successfully"))


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>/webhooks", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(WebhookListResponse)
async def list_webhooks(
    community_id: str, workflow_id: str
) -> WebhookListResponse | tuple[dict[str, object], int]:
    """List webhooks for a workflow."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        rows = await svc.list_webhooks(async_dal, dal, community_id=guard, workflow_id=workflow_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return WebhookListResponse(success=True, webhooks=[_wh_dto(r) for r in rows])


@workflow_bp.route("/<cuuid:community_id>/workflows/<workflow_id>/webhooks", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
async def create_webhook(
    community_id: str, workflow_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Create webhook; returns plaintext secret exactly once."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.get_workflow_or_403(async_dal, dal, community_id=guard, workflow_id=workflow_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    if (denied := await _tier_gate(guard)) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    webhook_url = payload.get("url") or payload.get("webhookUrl")
    if not isinstance(webhook_url, str) or not webhook_url.strip():
        return _err(bad_request("Webhook URL is required"))
    try:
        row = await svc.create_webhook(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            webhook_url=webhook_url,
            require_signature=bool(payload.get("requireSignature", True)),
            rate_limit_per_minute=int(payload.get("rateLimitPerMinute") or 60),
            created_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    except (TypeError, ValueError) as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(bad_request("Invalid rateLimitPerMinute"))
    return jsonify_dto(WebhookResponse(success=True, webhook=_wh_dto(row)), 201)


@workflow_bp.route(
    "/<cuuid:community_id>/workflows/<workflow_id>/webhooks/<webhook_id>", methods=["DELETE"]
)
@tenant_middleware  # type: ignore[misc]
async def delete_webhook(
    community_id: str, workflow_id: str, webhook_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Delete webhook."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        await svc.delete_webhook(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            webhook_id=webhook_id,
            deleted_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(MessageResponse(success=True, message="Webhook deleted successfully"))


@workflow_bp.route(
    "/<cuuid:community_id>/workflows/<workflow_id>/webhooks/<webhook_id>/regenerate",
    methods=["POST"],
)
@tenant_middleware  # type: ignore[misc]
async def regenerate_webhook_secret(
    community_id: str, workflow_id: str, webhook_id: str
) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Rotate webhook secret; returns plaintext secret exactly once."""
    guard = await _guard(community_id)
    if isinstance(guard, tuple):
        return guard
    async_dal, dal = _dal()
    try:
        row = await svc.regenerate_webhook_secret(
            async_dal,
            dal,
            community_id=guard,
            workflow_id=workflow_id,
            webhook_id=webhook_id,
            rotated_by=get_current_user_id(request),
        )
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(WebhookResponse(success=True, webhook=_wh_dto(row)))


BLUEPRINTS: list[Blueprint] = [workflow_bp]
