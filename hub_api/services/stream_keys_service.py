"""Stream-key and restream-destination management for a community (svc-streaming's tables).

Security model (see alembic 0077):

- The community's inbound RTMP/SRT/WHIP stream key is generated here with a CSPRNG, only its
  SHA-256 is stored (`streaming_configs.stream_key_hash`; svc-streaming's ingest-auth hashes the
  presented key and matches it), and the plaintext is returned exactly once by `create_config` /
  `rotate_key` -- never by a read path, never logged. Rotation overwrites the hash, so the old key
  stops authorizing the instant the UPDATE commits.
- Third-party destination credentials (the RTMP URL and the platform stream key) are sealed under
  the tenant's `stream-relay` subkey (seal_format 2, `services.stream_destination_crypto`; AAD
  binds tenant/community/destination UUIDs + field) so svc-streaming can open them via
  `KeyService.GetTenantDek(STREAM_RELAY)` without the platform KEK. Legacy seal_format 1 rows
  (platform key, AAD `(config_id, public_id)`) stay readable by hub-api only and surface
  `key_reentry_required=true` until the owner re-enters them. No API read ever decrypts; the
  list/get DTOs expose only a redacted `scheme://host[:port]`.
- Every lookup is scoped `community_id -> config -> destination`; a destination id belonging to
  another community's config is indistinguishable from a missing one (404). The caller has
  already been tenant-checked against `communities.tenant_id` by `authorize_community`.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from services.errors import bad_request, conflict, not_found
from services.free_tier_caps import _take_lock
from services.stream_destination_crypto import (
    FIELD_SERVER_URL,
    FIELD_STREAM_KEY,
    PLATFORM_CODES,
    SEAL_FORMAT_LEGACY,
    SEAL_FORMAT_TENANT,
    SealBinding,
    StreamRelayCrypto,
    StreamRelayCryptoError,
    open_legacy_secret,
)
from services.stream_relay_policy import (
    DestinationLimits,
    check_enabled,
    check_total,
    resolve_destination_limits,
)

log = logging.getLogger(__name__)

_KEY_PREFIX = "wbsk_"
_KEY_BYTES = 32
VALID_PLATFORMS: frozenset[str] = frozenset({"twitch", "youtube", "facebook", "kick", "custom"})
VALID_RESOLUTIONS: frozenset[str] = frozenset({"720p", "1080p", "1440p", "2160p"})
#: int code -> platform name (inverse of `PLATFORM_CODES`); requests may send either form.
PLATFORM_NAMES: dict[int, str] = {code: name for name, code in PLATFORM_CODES.items()}
_MAX_URL_LEN = 1024
_MAX_KEY_LEN = 500
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
#: Codecs svc-streaming's FLV/RTMP egress cannot carry (`spec_builder.rs` rule) -- rejected loudly.
_FLV_UNSUPPORTED_CODECS: frozenset[str] = frozenset({"h265", "hevc", "av1"})
FLV_CODEC_MESSAGE = (
    "FLV/RTMP cannot carry HEVC/AV1 (needs enhanced-RTMP); use H.264 for RTMP destinations"
)


@dataclass(slots=True, frozen=True)
class StreamConfigDTO:
    """Wire DTO for a community's stream config -- never includes the key or its hash."""

    enabled: bool
    ingest_url: str | None
    stream_key_set: bool
    stream_key_fingerprint: str | None
    stream_key_rotated_at: str | None
    video_codec: str
    audio_codec: str
    created_at: str | None
    updated_at: str | None


@dataclass(slots=True, frozen=True)
class StreamDestinationDTO:
    """Wire DTO for one restream destination -- URL redacted to scheme://host, key never sent."""

    id: str
    platform: str
    #: Int enum (1 twitch, 2 youtube, 3 facebook, 4 kick, 5 custom) -- `PLATFORM_CODES`.
    platform_code: int
    #: REDACTED to `scheme://host[:port]` (path/query/userinfo can carry the key); never the full
    #: URL. Wire name kept for the webui contract.
    rtmp_url: str
    max_resolution: str
    video_codec: str
    enabled: bool
    force_cut: bool
    created_at: str | None
    #: True when a sealed stream key is stored. The key itself is write-only.
    key_set: bool
    #: True for a legacy (seal_format 1, platform-key) row: svc-streaming cannot open it, so the
    #: owner must re-enter the key. Never carries key material.
    key_reentry_required: bool
    #: Last relay/test outcome written by svc-streaming (`TestDestinationResult` int code).
    last_result_code: int | None
    last_checked_at: str | None


@dataclass(slots=True, frozen=True)
class StreamStatusDTO:
    """Wire DTO for live status derived from svc-streaming's `streaming_sessions`."""

    is_streaming: bool
    started_at: str | None
    transcode_applied: bool
    destinations_enabled: int


@dataclass(slots=True, frozen=True)
class DestinationPatch:
    """Validated PATCH body; `None` = leave unchanged. URL/key are write-only (re-sealed)."""

    enabled: bool | None
    force_cut: bool | None
    max_resolution: str | None
    rtmp_url: str | None
    stream_key: str | None


@dataclass(slots=True, frozen=True)
class DestinationInput:
    """Validated input for `add_destination` (plaintext only until sealed)."""

    platform: str
    rtmp_url: str
    stream_key: str
    max_resolution: str
    enabled: bool
    force_cut: bool


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


#: svc-streaming refuses presented keys shorter than this (`stream_key::MIN_KEY_LEN`).
MIN_KEY_LEN = 16


def generate_stream_key() -> str:
    """Return a fresh 256-bit CSPRNG stream key (`wbsk_` + 43 URL-safe chars)."""
    key = _KEY_PREFIX + secrets.token_urlsafe(_KEY_BYTES)
    if len(key) < MIN_KEY_LEN:  # defensive: can only trip if the constants above are edited
        raise RuntimeError("generated stream key is shorter than the ingest minimum")
    return key


def hash_stream_key(key: str) -> str:
    """Hex SHA-256 of `key` -- the only form persisted; identical to svc-streaming's lookup."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def redact_rtmp_url(url: str) -> str:
    """Reduce an RTMP URL to `scheme://host[:port]` -- path/query/userinfo can carry the key."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme.lower()}://{host}{port}"[:300]


def _config_dto(row: Any, *, ingest_url: str | None) -> StreamConfigDTO:
    return StreamConfigDTO(
        enabled=bool(row.enabled),
        ingest_url=ingest_url,
        stream_key_set=bool(row.stream_key_hash),
        stream_key_fingerprint=row.stream_key_fingerprint,
        stream_key_rotated_at=_iso(row.stream_key_rotated_at),
        video_codec=row.video_codec,
        audio_codec=row.audio_codec,
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
    )


def _destination_dto(row: Any) -> StreamDestinationDTO:
    return StreamDestinationDTO(
        id=row.public_id,
        platform=row.platform,
        platform_code=int(row.platform_code or PLATFORM_CODES.get(row.platform, 0)),
        rtmp_url=row.display_url,
        max_resolution=row.max_resolution,
        video_codec=row.video_codec,
        enabled=bool(row.enabled),
        force_cut=bool(row.force_cut),
        created_at=_iso(row.created_at),
        key_set=bool(row.stream_key_enc),
        key_reentry_required=int(row.seal_format or SEAL_FORMAT_LEGACY) != SEAL_FORMAT_TENANT,
        last_result_code=(int(row.last_result_code) if row.last_result_code is not None else None),
        last_checked_at=_iso(row.last_checked_at),
    )


async def community_uuid(async_dal: Any, dal: Any, community_id: int) -> str:
    """Public UUID of a community (logs/RPCs carry it, never the numeric id); fails loud."""
    rows = await async_dal.select_async(
        dal(dal.communities.id == community_id), dal.communities.public_id
    )
    row = rows.first() if rows else None
    if row is None or not row.public_id:
        raise RuntimeError("community has no public_id")
    return str(row.public_id)


async def _seal_binding(
    async_dal: Any, dal: Any, *, community_id: int, destination_uuid: str
) -> SealBinding:
    """Resolve the tenant id + tenant/community UUIDs a destination seal is bound to.

    Every community has a tenant and every tenant/community a public UUID (alembic 0084); a
    missing one is a data bug and fails loud rather than sealing under a partial binding.
    """
    rows = await async_dal.select_async(
        dal(dal.communities.id == community_id),
        dal.communities.tenant_id,
        dal.communities.public_id,
    )
    community = rows.first() if rows else None
    if community is None or not community.tenant_id or not community.public_id:
        raise RuntimeError("community has no tenant or public_id; cannot bind a relay seal")
    tenants = await async_dal.select_async(
        dal(dal.tenants.id == int(community.tenant_id)), dal.tenants.public_id
    )
    tenant = tenants.first() if tenants else None
    if tenant is None or not tenant.public_id:
        raise RuntimeError("tenant has no public_id; cannot bind a relay seal")
    return SealBinding(
        tenant_id=int(community.tenant_id),
        tenant_uuid=str(tenant.public_id),
        community_uuid=str(community.public_id),
        destination_uuid=destination_uuid,
    )


async def open_destination_secret(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    row: Any,
    field: str,
    relay: StreamRelayCrypto,
) -> str:
    """Open one destination secret inside hub-api (both seal formats). Never exposed by a route.

    `field` is `server_url` or `stream_key`. Format 2 opens under the tenant `stream-relay`
    subkey; format 1 under the platform key (hub-api only). Any failure raises (fail loud).
    """
    if field not in (FIELD_SERVER_URL, FIELD_STREAM_KEY):
        raise StreamRelayCryptoError("unknown destination field")
    column = row.rtmp_url_enc if field == FIELD_SERVER_URL else row.stream_key_enc
    seal_format = int(row.seal_format or SEAL_FORMAT_LEGACY)
    if seal_format == SEAL_FORMAT_TENANT:
        binding = await _seal_binding(
            async_dal, dal, community_id=community_id, destination_uuid=str(row.public_id)
        )
        return await relay.open(binding, field=field, wire=column)
    if seal_format == SEAL_FORMAT_LEGACY:
        return open_legacy_secret(column, config_id=int(row.config_id), public_id=row.public_id)
    raise StreamRelayCryptoError("unknown seal_format")


async def _config_row(async_dal: Any, dal: Any, community_id: int) -> Any | None:
    rows = await async_dal.select_async(
        dal(dal.streaming_configs.community_id == community_id),
        dal.streaming_configs.ALL,
    )
    return rows.first() if rows else None


async def _require_config(async_dal: Any, dal: Any, community_id: int) -> Any:
    row = await _config_row(async_dal, dal, community_id)
    if row is None:
        raise not_found("Stream configuration not found")
    return row


async def get_config(
    async_dal: Any, dal: Any, *, community_id: int, ingest_url: str | None
) -> StreamConfigDTO | None:
    """Return the community's config DTO, or `None` when none exists (webui shows setup CTA)."""
    row = await _config_row(async_dal, dal, community_id)
    return _config_dto(row, ingest_url=ingest_url) if row else None


async def create_config(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    enabled: bool,
    ingest_url: str | None,
) -> tuple[StreamConfigDTO, str]:
    """Create the community's config and mint its first key; returns `(dto, plaintext_key)`.

    The plaintext is the caller's one chance to show it. 409 if a config already exists.
    """
    if await _config_row(async_dal, dal, community_id) is not None:
        raise conflict("Stream configuration already exists")
    key = generate_stream_key()
    digest = hash_stream_key(key)
    now = _now()
    try:
        await async_dal.insert_async(
            dal.streaming_configs,
            community_id=community_id,
            # NOT NULL column that svc-streaming no longer matches (ingest auth is hash-only);
            # an unguessable placeholder, never an empty string.
            source_url=f"hubapi-unset:{uuid.uuid4().hex}",
            source_type="rtmp",
            enabled=enabled,
            stream_key_hash=digest,
            stream_key_fingerprint=digest[:8],
            stream_key_rotated_at=now,
            created_at=now,
            updated_at=now,
        )
    except Exception:
        # Lost a create race against the UNIQUE(community_id) -- report it as the conflict it is.
        if await _config_row(async_dal, dal, community_id) is not None:
            raise conflict("Stream configuration already exists") from None
        raise
    row = await _require_config(async_dal, dal, community_id)
    log.info(
        "stream_config_created community_uuid=%s",
        await community_uuid(async_dal, dal, community_id),
    )
    return _config_dto(row, ingest_url=ingest_url), key


async def rotate_key(
    async_dal: Any, dal: Any, *, community_id: int, ingest_url: str | None
) -> tuple[StreamConfigDTO, str]:
    """Mint a new key and overwrite the stored hash; the previous key stops authorizing at once."""
    row = await _require_config(async_dal, dal, community_id)
    key = generate_stream_key()
    digest = hash_stream_key(key)
    now = _now()
    await async_dal.update_async(
        dal.streaming_configs.id == row.id,
        stream_key_hash=digest,
        stream_key_fingerprint=digest[:8],
        stream_key_rotated_at=now,
        updated_at=now,
    )
    fresh = await _require_config(async_dal, dal, community_id)
    log.warning(
        "stream_key_rotated community_uuid=%s",
        await community_uuid(async_dal, dal, community_id),
    )
    return _config_dto(fresh, ingest_url=ingest_url), key


def validate_destination_input(body: dict[str, Any]) -> DestinationInput:
    """Validate + normalize a destination create body (snake_case, camelCase aliases accepted).

    Raises `ApiError` 400 on a missing/oversized field, unknown platform/resolution, non-rtmp(s)
    URL, or an HEVC/AV1 codec request (FLV cannot carry them -- svc-streaming's rule).
    """
    platform = _parse_platform(body)
    rtmp_url = _url_field(body)
    stream_key = body.get("stream_key", body.get("streamKey"))
    if not platform or not isinstance(rtmp_url, str) or not isinstance(stream_key, str):
        raise bad_request("Missing required fields: platform, rtmp_url, stream_key")
    rtmp_url = _check_url(rtmp_url)
    _check_key(stream_key)
    resolution = str(body.get("max_resolution", body.get("maxResolution")) or "1080p")
    if resolution not in VALID_RESOLUTIONS:
        raise bad_request("Invalid max_resolution")
    codec = body.get("video_codec", body.get("videoCodec"))
    if codec is not None:
        codec_key = str(codec).lower()
        if codec_key in _FLV_UNSUPPORTED_CODECS:
            raise bad_request(FLV_CODEC_MESSAGE)
        if codec_key != "h264":
            raise bad_request("Invalid video_codec")
    force_cut = body.get("force_cut", body.get("forceCut"))
    return DestinationInput(
        platform=platform,
        rtmp_url=rtmp_url,
        stream_key=stream_key,
        max_resolution=resolution,
        enabled=body.get("enabled") is not False,
        force_cut=force_cut is True,
    )


def _parse_platform(body: dict[str, Any]) -> str:
    """Platform from `platform_code` (int enum) or `platform` (name); "" when absent."""
    code = body.get("platform_code", body.get("platformCode"))
    if code is not None:
        if isinstance(code, bool) or not isinstance(code, int) or code not in PLATFORM_NAMES:
            raise bad_request("Invalid platform_code")
        name = PLATFORM_NAMES[code]
        given = body.get("platform")
        if given is not None and str(given).lower() != name:
            raise bad_request("platform and platform_code disagree")
        return name
    platform = str(body.get("platform") or "").lower()
    if platform and platform not in VALID_PLATFORMS:
        raise bad_request("Invalid platform")
    return platform


def _url_field(body: dict[str, Any]) -> Any:
    """The server URL from `server_url` / `rtmp_url` (camelCase aliases accepted)."""
    for name in ("server_url", "serverUrl", "rtmp_url", "rtmpUrl"):
        if name in body:
            return body[name]
    return None


def _check_url(raw: str) -> str:
    """Shape-check a server URL (rtmp/rtmps + host, bounded); the SSRF guard runs separately."""
    url = raw.strip()
    if not url or len(url) > _MAX_URL_LEN:
        raise bad_request("Invalid RTMP URL")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("rtmp", "rtmps") or not parsed.hostname:
        raise bad_request("Invalid RTMP URL format")
    return url


def _check_key(key: str) -> None:
    """Bounds-check a stream key (never echoed in the error)."""
    if not key or len(key) > _MAX_KEY_LEN:
        raise bad_request("Invalid stream key")


def _optional_bool(body: dict[str, Any], *names: str) -> bool | None:
    """A boolean PATCH field (any alias), `None` when absent; non-bool -> 400."""
    for name in names:
        if name in body:
            value = body[name]
            if not isinstance(value, bool):
                raise bad_request(f"{names[0]} must be a boolean")
            return value
    return None


def validate_destination_patch(body: dict[str, Any]) -> DestinationPatch:
    """Validate a PATCH body. Platform is immutable (delete + re-add); empty patch -> 400."""
    if any(k in body for k in ("platform", "platform_code", "platformCode")):
        raise bad_request("platform cannot be changed; remove and re-add the destination")
    url = _url_field(body)
    key = body.get("stream_key", body.get("streamKey"))
    if url is not None and not isinstance(url, str):
        raise bad_request("Invalid RTMP URL")
    if key is not None:
        if not isinstance(key, str):
            raise bad_request("Invalid stream key")
        _check_key(key)
    resolution = body.get("max_resolution", body.get("maxResolution"))
    if resolution is not None and resolution not in VALID_RESOLUTIONS:
        raise bad_request("Invalid max_resolution")
    patch = DestinationPatch(
        enabled=_optional_bool(body, "enabled"),
        force_cut=_optional_bool(body, "force_cut", "forceCut"),
        max_resolution=resolution,
        rtmp_url=_check_url(url) if url is not None else None,
        stream_key=key,
    )
    if all(getattr(patch, f) is None for f in DestinationPatch.__slots__):
        raise bad_request("No updatable fields supplied")
    return patch


def parse_destination_id(raw: str) -> str:
    """Normalize a path `destination_id` to a lowercase UUID string, or raise 404."""
    candidate = raw.lower()
    if not _UUID_RE.match(candidate):
        raise not_found("Destination not found")
    return candidate


async def list_destinations(
    async_dal: Any, dal: Any, *, community_id: int
) -> list[StreamDestinationDTO]:
    """List the community's destinations (empty when it has no config)."""
    config = await _config_row(async_dal, dal, community_id)
    if config is None:
        return []
    rows = await async_dal.select_async(
        dal(dal.streaming_destinations.config_id == config.id),
        dal.streaming_destinations.ALL,
        orderby=dal.streaming_destinations.id,
    )
    return [_destination_dto(r) for r in rows]


def _count_sync(dal: Any, config_id: int, *, enabled_only: bool, exclude_row_id: int = 0) -> int:
    """Rows under a config (optionally enabled-only, excluding one row) -- runs inside the lock."""
    t = dal.streaming_destinations
    query = (t.config_id == config_id) & (t.id != exclude_row_id)
    if enabled_only:
        query &= t.enabled == True  # noqa: E712 - pydal comparison
    return int(dal(query).count())


async def _locked_write[T](async_dal: Any, dal: Any, config_id: int, job: Callable[[], T]) -> T:
    """Run `job` as ONE executor transaction holding the per-config lock, then commit.

    Lock -> count -> write -> commit with no `await` in between, so two concurrent creates or
    enables cannot both pass the cap (same pattern as `free_tier_caps.capped_write`). Postgres
    serializes on `pg_advisory_xact_lock`; sqlite already serializes writers. Any raise rolls back.
    """

    def _run() -> T:
        try:
            _take_lock(dal, f"stream_destinations:{config_id}")
            result = job()
            dal.commit()
            return result
        except Exception:
            dal.rollback()
            raise

    return await asyncio.get_running_loop().run_in_executor(async_dal.executor, _run)


async def _limits(
    async_dal: Any, dal: Any, *, community_id: int, binding: SealBinding
) -> DestinationLimits:
    """Resolve the community's caps (async tier lookup) before entering the locked job."""
    return await resolve_destination_limits(
        async_dal,
        dal,
        tenant_id=binding.tenant_id,
        community_id=community_id,
        community_uuid=binding.community_uuid,
    )


async def add_destination(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    data: DestinationInput,
    relay: StreamRelayCrypto,
) -> StreamDestinationDTO:
    """Seal (tenant `stream-relay` key, format 2) and store a destination.

    404 without a config; past the absolute row ceiling 409; an enabled create past the
    community's tier cap is a 402 upsell (`stream_relay_policy`). Caps are checked and the row
    inserted in one locked transaction. An unavailable tenant key raises (nothing is stored,
    never a platform-key fallback).
    """
    config = await _require_config(async_dal, dal, community_id)
    public_id = str(uuid.uuid4())
    binding = await _seal_binding(
        async_dal, dal, community_id=community_id, destination_uuid=public_id
    )
    limits = await _limits(async_dal, dal, community_id=community_id, binding=binding)
    sealed = await relay.seal(binding, server_url=data.rtmp_url, stream_key=data.stream_key)
    now = _now()

    def _job() -> None:
        check_total(limits, _count_sync(dal, config.id, enabled_only=False))
        if data.enabled:
            check_enabled(limits, _count_sync(dal, config.id, enabled_only=True))
        dal.streaming_destinations.insert(
            public_id=public_id,
            config_id=config.id,
            platform=data.platform,
            platform_code=PLATFORM_CODES[data.platform],
            display_url=redact_rtmp_url(data.rtmp_url),
            rtmp_url_enc=sealed.server_url_enc,
            stream_key_enc=sealed.stream_key_enc,
            seal_format=SEAL_FORMAT_TENANT,
            dek_version=sealed.dek_version,
            max_resolution=data.max_resolution,
            video_codec="h264",
            enabled=data.enabled,
            force_cut=data.force_cut,
            created_at=now,
            updated_at=now,
        )

    await _locked_write(async_dal, dal, config.id, _job)
    row = await _destination_row(async_dal, dal, config.id, public_id)
    log.info(
        "stream_destination_added community_uuid=%s destination_uuid=%s platform=%s",
        binding.community_uuid,
        public_id,
        data.platform,
    )
    return _destination_dto(row)


async def _destination_row(async_dal: Any, dal: Any, config_id: int, public_id: str) -> Any:
    rows = await async_dal.select_async(
        dal(
            (dal.streaming_destinations.config_id == config_id)
            & (dal.streaming_destinations.public_id == public_id)
        ),
        dal.streaming_destinations.ALL,
    )
    if not rows:
        raise not_found("Destination not found")
    return rows.first()


async def remove_destination(
    async_dal: Any, dal: Any, *, community_id: int, destination_id: str
) -> None:
    """Delete a destination; 404 if it is not under this community's config."""
    config = await _require_config(async_dal, dal, community_id)
    row = await _destination_row(async_dal, dal, config.id, parse_destination_id(destination_id))
    await async_dal.delete_async(dal.streaming_destinations.id == row.id)
    log.info(
        "stream_destination_removed community_uuid=%s destination_uuid=%s",
        await community_uuid(async_dal, dal, community_id),
        row.public_id,
    )


async def get_destination(
    async_dal: Any, dal: Any, *, community_id: int, destination_id: str
) -> StreamDestinationDTO:
    """One destination DTO; 404 if it is not under this community's config."""
    config = await _require_config(async_dal, dal, community_id)
    row = await _destination_row(async_dal, dal, config.id, parse_destination_id(destination_id))
    return _destination_dto(row)


async def update_destination(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    destination_id: str,
    patch: DestinationPatch,
    relay: StreamRelayCrypto,
) -> StreamDestinationDTO:
    """Apply a PATCH; a new URL or key re-seals BOTH secrets under the tenant relay key.

    Enabling a disabled row re-checks the tier cap (402). A legacy (format 1) row must be
    re-entered with both `server_url` and `stream_key`; a format-2 row may rotate either one
    (the other is opened in-process and re-sealed).
    """
    config = await _require_config(async_dal, dal, community_id)
    public_id = parse_destination_id(destination_id)
    row = await _destination_row(async_dal, dal, config.id, public_id)
    binding = await _seal_binding(
        async_dal, dal, community_id=community_id, destination_uuid=public_id
    )
    limits = (
        await _limits(async_dal, dal, community_id=community_id, binding=binding)
        if patch.enabled is True
        else None
    )
    fields: dict[str, Any] = {}
    if patch.enabled is not None:
        fields["enabled"] = patch.enabled
    if patch.force_cut is not None:
        fields["force_cut"] = patch.force_cut
    if patch.max_resolution is not None:
        fields["max_resolution"] = patch.max_resolution
    rotated = patch.rtmp_url is not None or patch.stream_key is not None
    if rotated:
        legacy = int(row.seal_format or SEAL_FORMAT_LEGACY) != SEAL_FORMAT_TENANT
        if legacy and (patch.rtmp_url is None or patch.stream_key is None):
            raise bad_request(
                "This destination predates per-tenant keys: re-enter both server_url and stream_key"
            )
        url = patch.rtmp_url
        if url is None:
            url = await relay.open(binding, field=FIELD_SERVER_URL, wire=row.rtmp_url_enc)
        key = patch.stream_key
        if key is None:
            key = await relay.open(binding, field=FIELD_STREAM_KEY, wire=row.stream_key_enc)
        sealed = await relay.seal(binding, server_url=url, stream_key=key)
        fields.update(
            rtmp_url_enc=sealed.server_url_enc,
            stream_key_enc=sealed.stream_key_enc,
            seal_format=SEAL_FORMAT_TENANT,
            dek_version=sealed.dek_version,
            display_url=redact_rtmp_url(url),
            # A new credential invalidates the last health result.
            last_result_code=None,
            last_checked_at=None,
        )
    fields["updated_at"] = _now()

    def _job() -> None:
        t = dal.streaming_destinations
        if limits is not None:
            # Re-read under the lock: only a false -> true flip consumes a cap slot.
            current = dal(t.id == row.id).select(t.enabled).first()
            if current is None:
                raise not_found("Destination not found")
            if not bool(current.enabled):
                check_enabled(
                    limits,
                    _count_sync(dal, config.id, enabled_only=True, exclude_row_id=row.id),
                )
        dal(t.id == row.id).update(**fields)

    await _locked_write(async_dal, dal, config.id, _job)
    log.info(
        "stream_destination_updated community_uuid=%s destination_uuid=%s rotated=%s",
        binding.community_uuid,
        public_id,
        rotated,
    )
    return _destination_dto(await _destination_row(async_dal, dal, config.id, public_id))


async def set_force_cut(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    destination_id: str,
    force_cut: bool | None,
) -> StreamDestinationDTO:
    """Set (or, when `force_cut` is None, toggle) a destination's force-cut flag."""
    config = await _require_config(async_dal, dal, community_id)
    public_id = parse_destination_id(destination_id)
    row = await _destination_row(async_dal, dal, config.id, public_id)
    target = (not bool(row.force_cut)) if force_cut is None else force_cut
    await async_dal.update_async(
        dal.streaming_destinations.id == row.id, force_cut=target, updated_at=_now()
    )
    return _destination_dto(await _destination_row(async_dal, dal, config.id, public_id))


async def get_status(async_dal: Any, dal: Any, *, community_id: int) -> StreamStatusDTO:
    """Live status from the newest `streaming_sessions` row; offline when no config/session."""
    config = await _config_row(async_dal, dal, community_id)
    if config is None:
        return StreamStatusDTO(False, None, False, 0)
    sessions = await async_dal.select_async(
        dal(dal.streaming_sessions.config_id == config.id),
        dal.streaming_sessions.ALL,
        orderby=~dal.streaming_sessions.id,
        limitby=(0, 1),
    )
    session = sessions.first() if sessions else None
    live = session if session is not None and session.status == "running" else None
    dests = await async_dal.select_async(
        dal(
            (dal.streaming_destinations.config_id == config.id)
            & (dal.streaming_destinations.enabled == True)  # noqa: E712 - pydal comparison
        ),
        dal.streaming_destinations.id,
    )
    return StreamStatusDTO(
        is_streaming=live is not None,
        started_at=_iso(live.started_at) if live is not None else None,
        transcode_applied=bool(live.transcode_applied) if live is not None else False,
        destinations_enabled=len(dests),
    )
