"""v1 `superadmin discovery` blueprint -- software repositories & service registry.

Mounted at `/api/v1/superadmin`. Every route requires `@tenant_middleware`,
`@require_scope("users:admin")`, and a DB-backed global-admin check (`is_global_admin_sync`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, cast

from flask_core.api_utils import error_response
from flask_core.authz import require_scope
from flask_core.tenancy import tenant_middleware
from quart import Blueprint, Response, current_app, request
from quart_schema import validate_response

from services import discovery_service as svc
from services.current_user import get_current_user_id
from services.dto_response import jsonify_dto
from services.errors import ApiError, forbidden
from services.global_identity import is_global_admin_sync

logger = logging.getLogger(__name__)

superadmin_discovery_bp = Blueprint(
    "v1_superadmin_discovery", __name__, url_prefix="/api/v1/superadmin"
)


def _dal() -> tuple[Any, Any]:
    return current_app.config["async_dal"], current_app.config["dal"]


def _err(exc: ApiError) -> tuple[dict[str, object], int]:
    return cast(
        tuple[dict[str, object], int], error_response(exc.message, exc.status_code, exc.code)
    )


def _require_global_admin() -> tuple[dict[str, object], int] | None:
    try:
        user_id = get_current_user_id(request)
        if not is_global_admin_sync(current_app.config["dal"], user_id):
            raise forbidden("Super admin access required")
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return None


@dataclass(slots=True, frozen=True)
class DependencyDTO:
    """Discovered software dependency DTO."""

    id: int
    repositoryId: int
    name: str
    version: str | None
    type: str
    file_path: str | None
    is_dev: bool
    license: str | None


@dataclass(slots=True, frozen=True)
class RepositoryDTO:
    """Software repository DTO (never exposes encrypted or plaintext credentials)."""

    id: int
    provider: str
    url: str
    name: str
    branch: str
    auto_scan: bool
    scan_interval_hours: int
    has_auth: bool
    status: str
    last_scanned: str | None
    error_message: str | None
    dependency_count: int
    dependencies: list[DependencyDTO]
    created_at: str | None
    updated_at: str | None


@dataclass(slots=True, frozen=True)
class RepositoryListResponse:
    """List repositories response DTO."""

    success: bool
    repositories: list[RepositoryDTO]


@dataclass(slots=True, frozen=True)
class RepositoryResponse:
    """Single repository response DTO."""

    success: bool
    repository: RepositoryDTO


@dataclass(slots=True, frozen=True)
class DependencyListResponse:
    """Repository dependencies response DTO."""

    success: bool
    dependencies: list[DependencyDTO]


@dataclass(slots=True, frozen=True)
class RepositoryTestResponse:
    """Repository connection test response DTO."""

    success: bool
    ok: bool
    statusCode: int
    message: str


@dataclass(slots=True, frozen=True)
class ServiceDTO:
    """Registered microservice DTO."""

    id: int
    name: str
    description: str | None
    category: str
    url: str
    port: int | None
    protocol: str
    healthEndpoint: str | None
    status: str
    responseTime: int | None
    uptime: float | None
    version: str | None
    lastChecked: str | None
    dependencies: list[Any]
    environment: dict[str, Any]
    recentEvents: list[dict[str, Any]]
    isActive: bool
    createdAt: str | None
    updatedAt: str | None


@dataclass(slots=True, frozen=True)
class ServiceListResponse:
    """List services response DTO."""

    success: bool
    services: list[ServiceDTO]


@dataclass(slots=True, frozen=True)
class ServiceResponse:
    """Single service response DTO."""

    success: bool
    service: ServiceDTO


@dataclass(slots=True, frozen=True)
class RefreshAllResponse:
    """Refresh-all response DTO."""

    success: bool
    refreshed: int
    healthy: int
    degraded: int
    unhealthy: int
    services: list[ServiceDTO]


@dataclass(slots=True, frozen=True)
class MessageResponse:
    """Simple success message DTO."""

    success: bool
    message: str


def _repo_dto(raw: dict[str, Any]) -> RepositoryDTO:
    return RepositoryDTO(
        **{
            **raw,
            "dependencies": [DependencyDTO(**d) for d in raw["dependencies"]],
        }
    )


def _service_dto(raw: dict[str, Any]) -> ServiceDTO:
    return ServiceDTO(**raw)


# ---------------------------------------------------------------------------
# Software repositories
# ---------------------------------------------------------------------------


@superadmin_discovery_bp.route("/software/repositories", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
@validate_response(RepositoryListResponse)
async def list_repositories() -> RepositoryListResponse | tuple[dict[str, object], int]:
    """List tracked software repositories."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    repos = await svc.list_repositories(async_dal, dal)
    return RepositoryListResponse(success=True, repositories=[_repo_dto(r) for r in repos])


@superadmin_discovery_bp.route("/software/repositories/<int:repo_id>", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
@validate_response(RepositoryResponse)
async def get_repository(repo_id: int) -> RepositoryResponse | tuple[dict[str, object], int]:
    """Get one software repository."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        repo = await svc.get_repository(async_dal, dal, repo_id=repo_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return RepositoryResponse(success=True, repository=_repo_dto(repo))


@superadmin_discovery_bp.route("/software/repositories", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def add_repository() -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Register a git repository for dependency discovery."""
    if (denied := _require_global_admin()) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        repo = await svc.add_repository(async_dal, dal, payload=payload)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(RepositoryResponse(success=True, repository=_repo_dto(repo)), 201)


@superadmin_discovery_bp.route("/software/repositories/<int:repo_id>", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def update_repository(repo_id: int) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Update repository settings."""
    if (denied := _require_global_admin()) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        repo = await svc.update_repository(async_dal, dal, repo_id=repo_id, payload=payload)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(RepositoryResponse(success=True, repository=_repo_dto(repo)))


@superadmin_discovery_bp.route("/software/repositories/<int:repo_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def delete_repository(repo_id: int) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Delete a software repository and its dependencies."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        await svc.delete_repository(async_dal, dal, repo_id=repo_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(MessageResponse(success=True, message="Repository removed"))


@superadmin_discovery_bp.route("/software/repositories/<int:repo_id>/scan", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def scan_repository(repo_id: int) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Run dependency manifest scan for a repository."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        repo = await svc.scan_repository(async_dal, dal, repo_id=repo_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(RepositoryResponse(success=True, repository=_repo_dto(repo)))


@superadmin_discovery_bp.route("/software/repositories/<int:repo_id>/dependencies", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
@validate_response(DependencyListResponse)
async def get_repository_dependencies(
    repo_id: int,
) -> DependencyListResponse | tuple[dict[str, object], int]:
    """List discovered dependencies for a repository."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        deps = await svc.get_repository_dependencies(async_dal, dal, repo_id=repo_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return DependencyListResponse(success=True, dependencies=[DependencyDTO(**d) for d in deps])


@superadmin_discovery_bp.route("/software/repositories/test", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
@validate_response(RepositoryTestResponse)
async def test_repository_connection() -> RepositoryTestResponse | tuple[dict[str, object], int]:
    """Test reachability of a repository URL."""
    if (denied := _require_global_admin()) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    try:
        res = await svc.test_repository_connection(payload)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return RepositoryTestResponse(success=True, **res)


# ---------------------------------------------------------------------------
# Service discovery registry
# ---------------------------------------------------------------------------


@superadmin_discovery_bp.route("/services", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
@validate_response(ServiceListResponse)
async def list_services() -> ServiceListResponse | tuple[dict[str, object], int]:
    """List all registered microservices."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    services = await svc.list_services(async_dal, dal)
    return ServiceListResponse(success=True, services=[_service_dto(s) for s in services])


@superadmin_discovery_bp.route("/services/<int:service_id>", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
@validate_response(ServiceResponse)
async def get_service(service_id: int) -> ServiceResponse | tuple[dict[str, object], int]:
    """Get a single registered microservice."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        service = await svc.get_service(async_dal, dal, service_id=service_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return ServiceResponse(success=True, service=_service_dto(service))


@superadmin_discovery_bp.route("/services", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def add_service() -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Register a microservice."""
    if (denied := _require_global_admin()) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        service = await svc.add_service(async_dal, dal, payload=payload)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(ServiceResponse(success=True, service=_service_dto(service)), 201)


@superadmin_discovery_bp.route("/services/<int:service_id>", methods=["PUT"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def update_service(service_id: int) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Update a registered microservice."""
    if (denied := _require_global_admin()) is not None:
        return denied
    payload = await request.get_json(silent=True) or {}
    async_dal, dal = _dal()
    try:
        service = await svc.update_service(async_dal, dal, service_id=service_id, payload=payload)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(ServiceResponse(success=True, service=_service_dto(service)))


@superadmin_discovery_bp.route("/services/<int:service_id>", methods=["DELETE"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def delete_service(service_id: int) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Delete a registered microservice."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        await svc.delete_service(async_dal, dal, service_id=service_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(MessageResponse(success=True, message="Service deleted"))


@superadmin_discovery_bp.route("/services/<int:service_id>/refresh", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def refresh_service(service_id: int) -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Probe health for a single registered microservice."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        service = await svc.refresh_service(async_dal, dal, service_id=service_id)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(ServiceResponse(success=True, service=_service_dto(service)))


@superadmin_discovery_bp.route("/services/refresh-all", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@require_scope("users:admin")  # type: ignore[misc]
async def refresh_all_services() -> tuple[Response, int] | tuple[dict[str, object], int]:
    """Probe health for all active registered microservices."""
    if (denied := _require_global_admin()) is not None:
        return denied
    async_dal, dal = _dal()
    try:
        result = await svc.refresh_all_services(async_dal, dal)
    except ApiError as exc:
        logger.debug("handled %s: %s", type(exc).__name__, exc)
        return _err(exc)
    return jsonify_dto(
        RefreshAllResponse(
            success=True,
            refreshed=result["refreshed"],
            healthy=result["healthy"],
            degraded=result["degraded"],
            unhealthy=result["unhealthy"],
            services=[_service_dto(s) for s in result["services"]],
        )
    )


BLUEPRINTS: list[Blueprint] = [superadmin_discovery_bp]
