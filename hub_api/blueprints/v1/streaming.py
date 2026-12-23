"""v1 `streaming` group -- stream key + restream destination admin, native to hub-api.

Mounted at `/api/v1/admin/<community_id>/streams/*` (paths unchanged from the legacy Node
`streamingController.js` and `frontend/src/services/api.js`). This used to be a reverse proxy to
the standalone `video_proxy_module`, which stored stream keys in plaintext and returned them on
every GET; it is now backed by svc-streaming's `streaming_configs` + the 0076
`streaming_destinations` table via `services.stream_keys_service` (hash-only inbound key,
AES-GCM-sealed destination credentials -- see that module and alembic 0076).

Contract highlights:

- The plaintext stream key appears ONLY in the `streamKey` field of the `POST .../streams` (create)
  and `POST .../streams/key/regenerate` responses, with `Cache-Control: no-store`; no GET ever
  returns it (the config DTO carries `stream_key_set` + a non-secret `stream_key_fingerprint`).
- Auth: community admin via `services.community_authz.authorize_community(admin=True)` (tenant
  middleware first). Config/key routes need `stream:config.manage`; relay destinations use one
  scope per action: `stream:destinations.read` (list/get), `stream:destinations.manage`
  (create/patch/delete/force-cut), `stream:destinations.test` (`POST .../test`).
- Relay destinations are NOT tier-gated (paywall gates scale, not features): they sit behind the
  `waddles.streaming.relay` kill-switch flag (OFF -> 403) and the per-community-tier cap of
  ENABLED destinations (Free 3, Premium unlimited; over cap -> 402 upsell), both in
  `services.stream_relay_policy`. Server URL + stream key are write-only, sealed under the tenant
  `stream-relay` key (seal_format 2); responses carry `key_set` + a `scheme://host` only.
- Every response is an explicit dataclass DTO (`@validate_response`), never a raw row.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, cast

from flask_core.api_utils import error_response
from flask_core.feature_flags import feature_enabled
from flask_core.tenancy import get_tenant_context, tenant_middleware
from quart import Blueprint, current_app, request
from quart_schema import validate_response

from services import stream_keys_service as svc
from services.community_authz import authorize_community
from services.community_public_id import UNKNOWN_COMMUNITY_ID
from services.errors import ApiError, bad_request, not_found
from services.schema import bind_stream_keys_tables
from services.scope_registry import (
    SCOPE_STREAM_CONFIG,
    SCOPE_STREAM_DESTINATIONS_MANAGE,
    SCOPE_STREAM_DESTINATIONS_READ,
    SCOPE_STREAM_DESTINATIONS_TEST,
)
from services.stream_destination_crypto import (
    StreamRelayKeyUnavailableError,
    relay_crypto_from_config,
)
from services.stream_keys_service import (
    StreamConfigDTO,
    StreamDestinationDTO,
    StreamStatusDTO,
)
from services.stream_relay_client import RelayClient, RelayUnavailableError
from services.stream_relay_policy import (
    FEATURE_DISABLED_CODE,
    FLAG_STREAMING_RELAY,
    validate_relay_url,
)

streaming_bp = Blueprint("v1_streaming", __name__, url_prefix="/api/v1/admin")

_relay_client = RelayClient(
    issuer_provider=lambda: current_app.config.get("SERVICE_JWT_ISSUER"),
    deployment_env=lambda: str(current_app.config.get("DEPLOYMENT_ENV", "alpha")),
)

#: Never let a browser/proxy cache a response that carries a one-time secret.
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


@dataclass(slots=True, frozen=True)
class ConfigResponse:
    """Response DTO for `GET .../streams` -- `config` is null until one is created."""

    success: bool
    config: StreamConfigDTO | None


@dataclass(slots=True, frozen=True)
class KeyRevealResponse:
    """Response DTO for create/regenerate -- the ONLY place a plaintext stream key is returned."""

    success: bool
    config: StreamConfigDTO
    streamKey: str  # noqa: N815 - wire name pinned to the legacy `{streamKey}` contract


@dataclass(slots=True, frozen=True)
class DestinationsResponse:
    """Response DTO for `GET .../streams/destinations`."""

    success: bool
    destinations: list[StreamDestinationDTO]


@dataclass(slots=True, frozen=True)
class DestinationResponse:
    """Response DTO for destination create / force-cut."""

    success: bool
    destination: StreamDestinationDTO


@dataclass(slots=True, frozen=True)
class DestinationTestDTO:
    """Outcome of `POST .../destinations/<id>/test` -- int enum code + closed message only."""

    destination_id: str
    result_code: int
    message: str


@dataclass(slots=True, frozen=True)
class DestinationTestResponse:
    """Response DTO for the destination test route."""

    success: bool
    result: DestinationTestDTO


@dataclass(slots=True, frozen=True)
class MessageResponse:
    """Response DTO for destination delete."""

    success: bool
    message: str


@dataclass(slots=True, frozen=True)
class StatusResponse:
    """Response DTO for `GET .../streams/status`."""

    success: bool
    status: StreamStatusDTO


def _err(exc: ApiError) -> tuple[dict[str, object], int]:
    """Convert an `ApiError` into the flask_core `error_response()` JSON envelope."""
    return cast(
        tuple[dict[str, object], int],
        error_response(exc.message, exc.status_code, exc.code, exc.details),
    )


@streaming_bp.errorhandler(ApiError)  # type: ignore[misc]
async def _handle_api_error(exc: ApiError) -> tuple[dict[str, object], int]:
    """Render any service-layer `ApiError` as the flask_core error envelope."""
    return _err(exc)


def _dal() -> tuple[Any, Any]:
    """Return `(async_dal, dal)` from app config with this group's tables bound."""
    async_dal, dal = current_app.config["async_dal"], current_app.config["dal"]
    bind_stream_keys_tables(dal)
    return async_dal, dal


async def _authorize(
    community_id: int, *, scope: str = SCOPE_STREAM_CONFIG, relay: bool = False
) -> tuple[Any, Any]:
    """Tenant + per-action-scope community-admin gate (and, for relay routes, the relay flag)."""
    async_dal, dal = _dal()
    await authorize_community(
        request, async_dal, dal, community_id=community_id, admin=True, scope=scope
    )
    # An unknown community UUID resolves to the -1 sentinel and a platform/system admin passes
    # the authz helper for ANY id; without this the create path inserted community_id=-1 and hit
    # `streaming_configs_community_id_fkey` (500). Checked AFTER authz so non-admins still get the
    # same response they always did (no existence oracle).
    if community_id == UNKNOWN_COMMUNITY_ID:
        raise not_found("Community not found")
    if relay:
        ctx = get_tenant_context(request)
        assert ctx is not None  # nosec B101 -- tenant_middleware guarantees this
        # Kill-switch, not a tier gate: OFF (or never seen) -> 403, never a 402 upsell.
        if not await feature_enabled(FLAG_STREAMING_RELAY, tenant=ctx.tenant_slug):
            raise ApiError("Stream relay destinations are not enabled", 403, FEATURE_DISABLED_CODE)
    return async_dal, dal


def _relay_crypto() -> Any:
    """The tenant stream-relay sealer, or 503 (fail loud: never a platform-key seal)."""
    relay = relay_crypto_from_config(current_app.config)
    if relay is None:
        raise ApiError("Stream relay key service unavailable", 503, "SERVICE_UNAVAILABLE")
    return relay


def _key_unavailable(exc: StreamRelayKeyUnavailableError) -> ApiError:
    """503 for a tenant-key outage (logged by the sealer; constant, key-free message)."""
    return ApiError("Stream relay key temporarily unavailable", 503, "SERVICE_UNAVAILABLE")


def _ingest_url() -> str | None:
    """Public RTMP ingest base URL (operator-set; the key is NOT part of it)."""
    return os.getenv("STREAMING_INGEST_RTMP_URL") or None


async def _json_body() -> dict[str, Any]:
    body = await request.get_json(force=True, silent=True)
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise bad_request("Request body must be a JSON object")
    return body


@streaming_bp.route("/<cuuid:community_id>/streams", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(ConfigResponse)
async def get_stream_config(
    community_id: int,
) -> ConfigResponse | tuple[dict[str, object], int]:
    """Get the stream configuration (never the key). Not tier-gated."""
    async_dal, dal = await _authorize(community_id)
    config = await svc.get_config(
        async_dal, dal, community_id=community_id, ingest_url=_ingest_url()
    )
    return ConfigResponse(success=True, config=config)


@streaming_bp.route("/<cuuid:community_id>/streams", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@validate_response(KeyRevealResponse, 201)
async def create_stream_config(
    community_id: int,
) -> tuple[KeyRevealResponse, int, dict[str, str]] | tuple[dict[str, object], int]:
    """Create the community's stream config; the one-time plaintext key is in `streamKey`."""
    async_dal, dal = await _authorize(community_id)
    body = await _json_body()
    config, key = await svc.create_config(
        async_dal,
        dal,
        community_id=community_id,
        enabled=body.get("enabled") is not False,
        ingest_url=_ingest_url(),
    )
    return KeyRevealResponse(success=True, config=config, streamKey=key), 201, _NO_STORE


@streaming_bp.route("/<cuuid:community_id>/streams/key/regenerate", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@validate_response(KeyRevealResponse)
async def regenerate_stream_key(
    community_id: int,
) -> tuple[KeyRevealResponse, int, dict[str, str]] | tuple[dict[str, object], int]:
    """Rotate the stream key; the old key stops authorizing immediately."""
    async_dal, dal = await _authorize(community_id)
    config, key = await svc.rotate_key(
        async_dal, dal, community_id=community_id, ingest_url=_ingest_url()
    )
    return KeyRevealResponse(success=True, config=config, streamKey=key), 200, _NO_STORE


@streaming_bp.route("/<cuuid:community_id>/streams/destinations", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(DestinationsResponse)
async def get_destinations(
    community_id: int,
) -> DestinationsResponse | tuple[dict[str, object], int]:
    """List relay destinations (URL redacted to scheme://host, key never returned)."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_READ, relay=True
    )
    destinations = await svc.list_destinations(async_dal, dal, community_id=community_id)
    return DestinationsResponse(success=True, destinations=destinations)


@streaming_bp.route("/<cuuid:community_id>/streams/destinations/<destination_id>", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(DestinationResponse)
async def get_destination(
    community_id: int, destination_id: str
) -> DestinationResponse | tuple[dict[str, object], int]:
    """Get one relay destination (masked); 404 if it is not this community's."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_READ, relay=True
    )
    destination = await svc.get_destination(
        async_dal, dal, community_id=community_id, destination_id=destination_id
    )
    return DestinationResponse(success=True, destination=destination)


@streaming_bp.route("/<cuuid:community_id>/streams/destinations", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@validate_response(DestinationResponse, 201)
async def add_destination(
    community_id: int,
) -> tuple[DestinationResponse, int] | tuple[dict[str, object], int]:
    """Add a relay destination; its URL and key are sealed at rest (Free cap -> 402)."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_MANAGE, relay=True
    )
    data = svc.validate_destination_input(await _json_body())
    # SSRF guard: runs in this frame, before anything is stored for svc-streaming to dial.
    await validate_relay_url(data.rtmp_url)
    relay = _relay_crypto()
    try:
        destination = await svc.add_destination(
            async_dal, dal, community_id=community_id, data=data, relay=relay
        )
    except StreamRelayKeyUnavailableError as exc:
        raise _key_unavailable(exc) from exc
    return DestinationResponse(success=True, destination=destination), 201


@streaming_bp.route(
    "/<cuuid:community_id>/streams/destinations/<destination_id>", methods=["PATCH"]
)
@tenant_middleware  # type: ignore[misc]
@validate_response(DestinationResponse)
async def update_destination(
    community_id: int, destination_id: str
) -> DestinationResponse | tuple[dict[str, object], int]:
    """Patch enabled/force_cut/max_resolution, or rotate server_url/stream_key (write-only)."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_MANAGE, relay=True
    )
    patch = svc.validate_destination_patch(await _json_body())
    if patch.rtmp_url is not None:
        await validate_relay_url(patch.rtmp_url)
    relay = _relay_crypto()
    try:
        destination = await svc.update_destination(
            async_dal,
            dal,
            community_id=community_id,
            destination_id=destination_id,
            patch=patch,
            relay=relay,
        )
    except StreamRelayKeyUnavailableError as exc:
        raise _key_unavailable(exc) from exc
    return DestinationResponse(success=True, destination=destination)


@streaming_bp.route(
    "/<cuuid:community_id>/streams/destinations/<destination_id>/test", methods=["POST"]
)
@tenant_middleware  # type: ignore[misc]
@validate_response(DestinationTestResponse)
async def test_destination(
    community_id: int, destination_id: str
) -> DestinationTestResponse | tuple[dict[str, object], int]:
    """Ask svc-streaming (gRPC `RelayService.TestDestination`) to test-connect; 503 if down."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_TEST, relay=True
    )
    # Ownership first: a foreign/unknown destination is 404 and never reaches svc-streaming.
    destination = await svc.get_destination(
        async_dal, dal, community_id=community_id, destination_id=destination_id
    )
    community_uuid = await svc.community_uuid(async_dal, dal, community_id)
    try:
        outcome = await _relay_client.test_destination(
            community_uuid=community_uuid, destination_uuid=destination.id
        )
    except RelayUnavailableError as exc:
        raise ApiError("Stream relay service unavailable", 503, "SERVICE_UNAVAILABLE") from exc
    return DestinationTestResponse(
        success=True,
        result=DestinationTestDTO(
            destination_id=destination.id,
            result_code=outcome.result_code,
            message=outcome.message,
        ),
    )


@streaming_bp.route(
    "/<cuuid:community_id>/streams/destinations/<destination_id>", methods=["DELETE"]
)
@tenant_middleware  # type: ignore[misc]
@validate_response(MessageResponse)
async def remove_destination(
    community_id: int, destination_id: str
) -> MessageResponse | tuple[dict[str, object], int]:
    """Remove a relay destination (404 if it is not this community's)."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_MANAGE, relay=True
    )
    await svc.remove_destination(
        async_dal, dal, community_id=community_id, destination_id=destination_id
    )
    return MessageResponse(success=True, message="Destination removed successfully")


@streaming_bp.route(
    "/<cuuid:community_id>/streams/destinations/<destination_id>/force-cut", methods=["PUT"]
)
@tenant_middleware  # type: ignore[misc]
@validate_response(DestinationResponse)
async def toggle_force_cut(
    community_id: int, destination_id: str
) -> DestinationResponse | tuple[dict[str, object], int]:
    """Set force-cut from a boolean body field, or toggle it when the body omits one."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_MANAGE, relay=True
    )
    body = await _json_body()
    raw = body.get("force_cut", body.get("forceCut"))
    if raw is not None and not isinstance(raw, bool):
        raise bad_request("force_cut must be a boolean")
    destination = await svc.set_force_cut(
        async_dal,
        dal,
        community_id=community_id,
        destination_id=destination_id,
        force_cut=raw,
    )
    return DestinationResponse(success=True, destination=destination)


@streaming_bp.route("/<cuuid:community_id>/streams/status", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(StatusResponse)
async def get_stream_status(
    community_id: int,
) -> StatusResponse | tuple[dict[str, object], int]:
    """Get live streaming status for a community."""
    async_dal, dal = await _authorize(community_id)
    status = await svc.get_status(async_dal, dal, community_id=community_id)
    return StatusResponse(success=True, status=status)


BLUEPRINTS: list[Blueprint] = [streaming_bp]
