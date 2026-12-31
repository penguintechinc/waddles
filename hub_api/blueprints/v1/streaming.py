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

import json
import logging
import os
from dataclasses import asdict, dataclass
from typing import Any, cast

from flask_core.api_utils import error_response
from flask_core.feature_flags import feature_enabled
from flask_core.tenancy import get_tenant_context, tenant_middleware
from quart import Blueprint, Response, after_this_request, current_app, request
from quart_schema import validate_response

from services import install_state_binding as state_binding
from services import stream_keys_service as svc
from services import stream_oauth_autofill as autofill_svc
from services import stream_presets_service as presets_svc
from services.community_authz import authorize_community
from services.community_public_id import UNKNOWN_COMMUNITY_ID
from services.current_user import get_current_user_id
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
from services.stream_oauth_autofill import YoutubeCandidateDTO
from services.stream_presets_service import StreamPlatformPresetDTO
from services.stream_relay_client import RelayClient, RelayUnavailableError
from services.stream_relay_policy import (
    FEATURE_DISABLED_CODE,
    FLAG_STREAMING_RELAY,
    validate_relay_url,
)

logger = logging.getLogger(__name__)

streaming_bp = Blueprint("v1_streaming", __name__, url_prefix="/api/v1/admin")
streaming_oauth_callback_bp = Blueprint(
    "v1_streaming_oauth_callback", __name__, url_prefix="/api/v1"
)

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


@dataclass(slots=True, frozen=True)
class PresetsResponse:
    """Response DTO for `GET .../streams/presets`."""

    success: bool
    platforms: list[StreamPlatformPresetDTO]
    youtube_import_available: bool


@dataclass(slots=True, frozen=True)
class OAuthAuthorizeResponse:
    """Response DTO for `POST .../streams/destinations/oauth/<platform>/authorize`."""

    success: bool
    authorizeUrl: str  # noqa: N815


@dataclass(slots=True, frozen=True)
class YoutubeImportResponse:
    """Response DTO for `POST .../streams/destinations/import/youtube`."""

    success: bool
    destination: StreamDestinationDTO | None
    selectionToken: str | None  # noqa: N815
    candidates: list[YoutubeCandidateDTO]


def _oauth_callback_html(
    *,
    platform: str,
    ok: bool,
    destination_id: str | None = None,
    selection_token: str | None = None,
    candidates: list[YoutubeCandidateDTO] | None = None,
    error: str | None = None,
) -> Response:
    """Render popup-closing HTML that posts non-secret outcome to `window.opener` (same origin)."""
    message: dict[str, Any] = {
        "type": "STREAM_DEST_OAUTH_CALLBACK",
        "platform": platform,
        "ok": ok,
    }
    if destination_id is not None:
        message["destinationId"] = destination_id
    if selection_token is not None:
        message["selectionToken"] = selection_token
    if candidates is not None:
        message["candidates"] = [asdict(c) for c in candidates]
    if error is not None:
        message["error"] = error
    safe_platform = (
        platform if platform in autofill_svc.SUPPORTED_AUTOFILL_PLATFORMS else "platform"
    )
    body = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Connecting {safe_platform}...</title></head>
<body>
<p>You can close this window.</p>
<script>
(function () {{
  var message = {json.dumps(message)};
  if (window.opener) {{
    window.opener.postMessage(message, window.location.origin);
  }}
  window.close();
}})();
</script>
</body>
</html>"""
    return Response(
        body,
        mimetype="text/html",
        headers={
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


@streaming_bp.route("/<cuuid:community_id>/streams/presets", methods=["GET"])
@tenant_middleware  # type: ignore[misc]
@validate_response(PresetsResponse)
async def get_stream_presets_route(
    community_id: int,
) -> PresetsResponse | tuple[dict[str, object], int]:
    """Return structured ingest-server presets and OAuth autofill availability."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_READ, relay=True
    )
    ctx = get_tenant_context(request)
    assert ctx is not None  # nosec B101
    twitch_ok = await autofill_svc.is_platform_oauth_configured(
        dal, tenant_id=ctx.tenant_id, platform="twitch"
    )
    youtube_ok = await autofill_svc.is_platform_oauth_configured(
        dal, tenant_id=ctx.tenant_id, platform="youtube"
    )
    platforms = await presets_svc.get_stream_presets(
        twitch_oauth_configured=twitch_ok,
        youtube_oauth_configured=youtube_ok,
    )
    import_available = await autofill_svc.has_connected_youtube(
        async_dal,
        tenant_id=ctx.tenant_id,
        community_id=community_id,
        provider_service=current_app.config.get("provider_connection_service"),
    )
    return PresetsResponse(
        success=True,
        platforms=platforms,
        youtube_import_available=import_available,
    )


@streaming_bp.route(
    "/<cuuid:community_id>/streams/destinations/oauth/<platform>/authorize", methods=["POST"]
)
@tenant_middleware  # type: ignore[misc]
@validate_response(OAuthAuthorizeResponse)
async def authorize_destination_oauth(
    community_id: int, platform: str
) -> OAuthAuthorizeResponse | tuple[dict[str, object], int]:
    """Start OBS-style one-shot OAuth autofill for Twitch or YouTube (Free-tier eligible)."""
    _async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_MANAGE, relay=True
    )
    ctx = get_tenant_context(request)
    assert ctx is not None  # nosec B101
    body = await _json_body()
    raw_url = body.get("ingestUrl", body.get("ingest_url"))
    if raw_url is not None and not isinstance(raw_url, str):
        raise bad_request("ingestUrl must be a string")
    raw_res = body.get("maxResolution", body.get("max_resolution"))
    if raw_res is not None and not isinstance(raw_res, str):
        raise bad_request("maxResolution must be a string")
    platform_key = platform.lower()
    authorize_url, nonce = await autofill_svc.begin_autofill(
        dal,
        platform=platform_key,
        tenant_id=ctx.tenant_id,
        community_id=community_id,
        user_id=get_current_user_id(request),
        ingest_url=raw_url,
        max_resolution=raw_res,
    )

    cookie = autofill_svc.binding_cookie(platform_key)

    @after_this_request
    def _bind_browser(response: Any) -> Any:
        state_binding.set_binding_cookie(response, cookie, nonce, autofill_svc.ttl_seconds())
        return response

    return OAuthAuthorizeResponse(success=True, authorizeUrl=authorize_url)


@streaming_oauth_callback_bp.route(
    "/streams/destinations/oauth/<platform>/callback", methods=["GET"]
)
async def destination_oauth_callback(platform: str) -> tuple[Response, int] | Response:
    """PUBLIC callback for one-shot stream-key autofill; CSRF-bound via `__Host-` cookie."""
    platform_key = platform.lower()
    try:
        cookie_name = autofill_svc.binding_cookie(platform_key)
    except ValueError as exc:
        logger.warning(
            "stream oauth callback rejected unsupported platform (%s)", type(exc).__name__
        )
        return (
            _oauth_callback_html(platform=platform_key, ok=False, error=autofill_svc.ERR_STATE),
            400,
        )
    relay = relay_crypto_from_config(current_app.config)
    if relay is None:
        return (
            _oauth_callback_html(platform=platform_key, ok=False, error=autofill_svc.ERR_SAVE),
            503,
        )
    async_dal, dal = _dal()
    try:
        outcome = await autofill_svc.complete_autofill(
            async_dal,
            dal,
            platform=platform_key,
            state=request.args.get("state", ""),
            binding_nonce=request.cookies.get(cookie_name),
            code=request.args.get("code"),
            provider_error=request.args.get("error"),
            relay=relay,
        )
    except autofill_svc.AutofillError as exc:
        status = (
            400
            if exc.code
            in (autofill_svc.ERR_STATE, state_binding.ERR_BINDING, autofill_svc.ERR_NO_CODE)
            else 200
        )
        page = _oauth_callback_html(platform=platform_key, ok=False, error=exc.code)
        if exc.code not in (autofill_svc.ERR_STATE, state_binding.ERR_BINDING):
            state_binding.clear_binding_cookie(page, cookie_name)
        return page, status
    page = _oauth_callback_html(
        platform=outcome.platform,
        ok=True,
        destination_id=outcome.destination_id,
        selection_token=outcome.selection_token,
        candidates=outcome.candidates,
    )
    state_binding.clear_binding_cookie(page, cookie_name)
    return page


@streaming_bp.route(
    "/<cuuid:community_id>/streams/destinations/oauth/youtube/select", methods=["POST"]
)
@tenant_middleware  # type: ignore[misc]
@validate_response(DestinationResponse, 201)
async def select_youtube_stream_destination(
    community_id: int,
) -> tuple[DestinationResponse, int] | tuple[dict[str, object], int]:
    """Seal the chosen YouTube reusable stream from an opaque short-TTL selection token."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_MANAGE, relay=True
    )
    ctx = get_tenant_context(request)
    assert ctx is not None  # nosec B101
    body = await _json_body()
    token = body.get("selectionToken", body.get("selection_token"))
    candidate_id = body.get("candidateId", body.get("candidate_id"))
    max_res = body.get("maxResolution", body.get("max_resolution"))
    if not isinstance(token, str) or not isinstance(candidate_id, str):
        raise bad_request("selectionToken and candidateId are required")
    if max_res is not None and not isinstance(max_res, str):
        raise bad_request("maxResolution must be a string")
    relay = _relay_crypto()
    try:
        destination = await autofill_svc.select_youtube_candidate(
            async_dal,
            dal,
            tenant_id=ctx.tenant_id,
            community_id=community_id,
            user_id=get_current_user_id(request),
            selection_token=token,
            candidate_id=candidate_id,
            max_resolution=max_res,
            relay=relay,
        )
    except StreamRelayKeyUnavailableError as exc:
        raise _key_unavailable(exc) from exc
    return DestinationResponse(success=True, destination=destination), 201


@streaming_bp.route("/<cuuid:community_id>/streams/destinations/import/youtube", methods=["POST"])
@tenant_middleware  # type: ignore[misc]
@validate_response(YoutubeImportResponse, 200)
@validate_response(YoutubeImportResponse, 201)
async def import_youtube_stream_destination(
    community_id: int,
) -> tuple[YoutubeImportResponse, int] | tuple[dict[str, object], int]:
    """1-click import YouTube stream destination from an existing YouTube connection."""
    async_dal, dal = await _authorize(
        community_id, scope=SCOPE_STREAM_DESTINATIONS_MANAGE, relay=True
    )
    ctx = get_tenant_context(request)
    assert ctx is not None  # nosec B101
    body = await _json_body()
    raw_url = body.get("ingestUrl", body.get("ingest_url"))
    raw_res = body.get("maxResolution", body.get("max_resolution"))
    if raw_url is not None and not isinstance(raw_url, str):
        raise bad_request("ingestUrl must be a string")
    if raw_res is not None and not isinstance(raw_res, str):
        raise bad_request("maxResolution must be a string")
    relay = _relay_crypto()
    try:
        dest, token, candidates = await autofill_svc.import_from_connected_youtube(
            async_dal,
            dal,
            tenant_id=ctx.tenant_id,
            community_id=community_id,
            user_id=get_current_user_id(request),
            ingest_url=raw_url,
            max_resolution=raw_res,
            relay=relay,
            provider_service=current_app.config.get("provider_connection_service"),
        )
    except StreamRelayKeyUnavailableError as exc:
        raise _key_unavailable(exc) from exc
    status_code = 201 if dest is not None else 200
    return (
        YoutubeImportResponse(
            success=True,
            destination=dest,
            selectionToken=token,
            candidates=candidates,
        ),
        status_code,
    )


BLUEPRINTS: list[Blueprint] = [streaming_bp, streaming_oauth_callback_bp]
