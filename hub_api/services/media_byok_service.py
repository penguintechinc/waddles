"""Media (Gemini) BYOK key management, effective-tier resolution, and the internal resolver core.

Harness media generation (`docs/superpowers/specs/2026-11-06-harness-media-generation.md`) is
Premium-community AND BYOK-only: there is no platform-funded media key. A community's Gemini
key lives in the existing `ai_byok_keys` store (AES-256-GCM, `AI_BYOK_ENCRYPTION_KEY`, provider
`gemini`) -- the AI router/config paths never select it (`config_service._VALID_PROVIDERS`).

Invariants this module owns:

* the plaintext key leaves this module ONLY through `resolve_media_key` (the internal resolver);
  every other accessor returns `key_last4` metadata;
* tier is the community's own (Premium iff allocated), resolved from trusted server state (the one
  `community_tier_service.resolve_effective_tier`, numeric-id keyed), never from a caller-supplied
  value, and fails closed to `free` on anything unresolvable;
* every lookup is tenant-bound: a community that is not in the stated tenant never resolves.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Final

import httpx

from services.ai_routing import config_service
from services.ai_routing.config_service import ByokKeyInfo
from services.ai_routing.errors import invalid_byok_key, provider_error
from services.community_authz import community_belongs_to_tenant
from services.community_tier_service import (
    TIER_NAME_FREE,
    TIER_NAME_PREMIUM,
    resolve_effective_tier,
)
from services.errors import ApiError, bad_request

logger = logging.getLogger(__name__)

#: The only media provider in v3.0 (single BYOK Gemini key; OpenAI/others deferred to v3.1.x).
MEDIA_PROVIDER_GEMINI: Final = "gemini"
SUPPORTED_MEDIA_PROVIDERS: Final = frozenset({MEDIA_PROVIDER_GEMINI})

#: Pinned provider host -- the key is only ever sent here (never a caller-supplied URL).
GEMINI_MODELS_URL: Final = "https://generativelanguage.googleapis.com/v1beta/models"

#: Minimum effective tier for any media generation (spec §1).
MIN_MEDIA_TIER: Final = TIER_NAME_PREMIUM
#: Upper bound on a pasted API key; real Gemini keys are ~40 chars.
MAX_KEY_CHARS: Final = 512

STATUS_OK: Final = "ok"
STATUS_NOT_CONFIGURED: Final = "not_configured"
STATUS_TIER_REQUIRED: Final = "tier_required"


@dataclass(slots=True, frozen=True)
class MediaResolution:
    """Outcome of one resolver call. `api_key` is set only when `status == "ok"`."""

    status: str
    tier: str
    api_key: str | None = None


class CommunityScopeError(Exception):
    """The community does not exist inside the stated tenant (or the tenant is unknown)."""


def tier_meets_media_floor(tier: str) -> bool:
    """True only for the Premium community tier; Free or an unknown tier is below the floor."""
    return tier == MIN_MEDIA_TIER


async def effective_tier(async_dal: Any, dal: Any, *, tenant_id: int, community_id: int) -> str:
    """Premium iff allocated (tenant tier never uplifts), for a community INSIDE `tenant_id`.

    Delegates to the single resolver (`community_tier_service.resolve_effective_tier`), keyed by
    numeric tenant and community ids -- never a tenant slug. A resolver failure reports `free`
    (and logs ERROR). Raises `CommunityScopeError` when the community is not in the tenant -- a
    tier is never reported for a pair that does not exist.
    """
    try:
        belongs = await community_belongs_to_tenant(
            async_dal, dal, community_id=community_id, tenant_id=tenant_id
        )
    except Exception as exc:  # noqa: BLE001 - an entitlement gate fails closed to free
        logger.error("media_byok_tier_scope_check_failed error_type=%s", type(exc).__name__)
        return TIER_NAME_FREE
    if not belongs:
        raise CommunityScopeError("community not in tenant")
    try:
        return await resolve_effective_tier(async_dal, dal, tenant_id, community_id)
    except Exception as exc:  # noqa: BLE001 - belt and braces; the resolver already fails closed
        logger.error("media_byok_tier_resolve_failed error_type=%s", type(exc).__name__)
        return TIER_NAME_FREE


async def _validate_gemini_key(api_key: str) -> None:
    """Cheap authenticated `models` call to the pinned Gemini host; never persist a dead key.

    The key travels in the `x-goog-api-key` header only (never the URL), and no part of it or of
    the provider's response body is put in an error message.
    """
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(
                GEMINI_MODELS_URL,
                params={"pageSize": "1"},
                headers={"x-goog-api-key": api_key},
            )
    except httpx.HTTPError as exc:
        raise provider_error(
            f"gemini key validation request failed ({type(exc).__name__})"
        ) from exc
    if response.status_code in (400, 401, 403):
        raise invalid_byok_key("gemini rejected this API key")
    if response.is_error:
        raise provider_error(f"gemini key validation returned HTTP {response.status_code}")


async def require_media_entitlement(
    async_dal: Any, dal: Any, *, tenant_id: int, community_id: int
) -> None:
    """Raise 402 `TIER_REQUIRED` unless the community's effective tier is Premium."""
    try:
        tier = await effective_tier(async_dal, dal, tenant_id=tenant_id, community_id=community_id)
    except CommunityScopeError as exc:
        raise ApiError("Community not found", 404, "NOT_FOUND") from exc
    if not tier_meets_media_floor(tier):
        raise ApiError("Media generation requires a Premium community", 402, "TIER_REQUIRED")


def _require_provider(provider: str) -> None:
    if provider not in SUPPORTED_MEDIA_PROVIDERS:
        raise bad_request(f"invalid provider: {provider!r}")


async def set_media_key(
    async_dal: Any,
    dal: Any,
    *,
    tenant_id: int,
    community_id: int,
    provider: str,
    api_key: str,
    user_id: int,
) -> ByokKeyInfo:
    """Entitle, validate against Gemini, encrypt, and upsert (set-or-rotate) the community's key."""
    _require_provider(provider)
    if not api_key or not api_key.strip():
        raise bad_request("api_key is required")
    if len(api_key) > MAX_KEY_CHARS:
        raise bad_request("api_key is too long")
    await require_media_entitlement(async_dal, dal, tenant_id=tenant_id, community_id=community_id)
    await _validate_gemini_key(api_key.strip())
    return await config_service.store_byok_key(
        async_dal,
        dal,
        community_id=community_id,
        provider=provider,
        plaintext_key=api_key.strip(),
        created_by_user_id=user_id,
    )


async def media_key_status(
    async_dal: Any, dal: Any, *, tenant_id: int, community_id: int
) -> list[ByokKeyInfo]:
    """Masked metadata for the community's media keys. The community must be in `tenant_id`."""
    if not await community_belongs_to_tenant(
        async_dal, dal, community_id=community_id, tenant_id=tenant_id
    ):
        raise ApiError("Community not found", 404, "NOT_FOUND")
    config_service.bind_ai_routing_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.ai_byok_keys.community_id == community_id)
            & dal.ai_byok_keys.provider.belongs(sorted(SUPPORTED_MEDIA_PROVIDERS))
        ),
        orderby=dal.ai_byok_keys.provider,
    )
    return [config_service._key_info(r) for r in rows]  # noqa: SLF001 - same package family


async def delete_media_key(
    async_dal: Any, dal: Any, *, tenant_id: int, community_id: int, provider: str
) -> None:
    """Deactivate the community's key. Deliberately NOT tier-gated (a downgrade may revoke)."""
    _require_provider(provider)
    if not await community_belongs_to_tenant(
        async_dal, dal, community_id=community_id, tenant_id=tenant_id
    ):
        raise ApiError("Community not found", 404, "NOT_FOUND")
    await config_service.deactivate_byok_key(
        async_dal, dal, community_id=community_id, provider=provider
    )


async def resolve_media_key(
    async_dal: Any, dal: Any, *, tenant_id: int, community_id: int, provider: str
) -> MediaResolution:
    """Tier-gate then decrypt the community's active key for the Rust media host.

    Order is fixed and fail-closed: scope check (raises `CommunityScopeError`) -> effective tier
    (`tier_required` below Premium) -> key lookup (`not_configured` when absent/inactive).
    The community-level key is the only level stored today; a tenant-level fallback is deferred
    (the stored scope is the community). Returns the plaintext ONLY on `ok`; the caller must never
    log or persist it.
    """
    _require_provider(provider)
    tier = await effective_tier(async_dal, dal, tenant_id=tenant_id, community_id=community_id)
    if not tier_meets_media_floor(tier):
        return MediaResolution(STATUS_TIER_REQUIRED, tier)
    key = await config_service.get_active_byok_key_plaintext(
        async_dal, dal, community_id=community_id, provider=provider
    )
    if key is None:
        return MediaResolution(STATUS_NOT_CONFIGURED, tier)
    return MediaResolution(STATUS_OK, tier, key)


@dataclass(slots=True, frozen=True)
class MediaUsageHourDTO:
    """One hourly usage bucket from `workstream_usage_hourly`."""

    hour: str
    stage: str
    appId: str | None
    events: int
    invocations: int
    hostCalls: int
    outboundBytes: int
    mediaMinutes: float


@dataclass(slots=True, frozen=True)
class MediaUsageSummaryDTO:
    """Aggregated media/streaming usage for a community (zeroed when no rows exist)."""

    configured: bool
    provider: str
    totalMediaMinutes: float
    totalHostCalls: int
    totalInvocations: int
    totalEvents: int
    totalOutboundBytes: int
    hourly: list[MediaUsageHourDTO]


async def get_media_usage(
    async_dal: Any,
    dal: Any,
    install_dal: Any | None,
    *,
    tenant_id: int,
    community_id: int,
    limit: int = 48,
) -> MediaUsageSummaryDTO:
    """Read real media/streaming usage from `workstream_usage_hourly` (zero mocks)."""
    keys = await media_key_status(async_dal, dal, tenant_id=tenant_id, community_id=community_id)
    configured = any(k.is_active for k in keys)
    if install_dal is None:
        return MediaUsageSummaryDTO(
            configured=configured,
            provider=MEDIA_PROVIDER_GEMINI,
            totalMediaMinutes=0.0,
            totalHostCalls=0,
            totalInvocations=0,
            totalEvents=0,
            totalOutboundBytes=0,
            hourly=[],
        )

    from services import usage_query_service

    bounded = max(1, min(200, limit))
    rows, _total = await usage_query_service.query_usage(
        install_dal,
        tenant_id=tenant_id,
        community_id=community_id,
        stage="streaming",
        limit=bounded,
        offset=0,
    )
    hourly = [
        MediaUsageHourDTO(
            hour=r.hour.isoformat() if hasattr(r.hour, "isoformat") else str(r.hour),
            stage=str(r.stage),
            appId=r.app_id,
            events=int(r.events or 0),
            invocations=int(r.invocations or 0),
            hostCalls=int(r.host_calls or 0),
            outboundBytes=int(r.outbound_bytes or 0),
            mediaMinutes=round(float(r.media_minutes or 0.0), 3),
        )
        for r in rows
    ]
    return MediaUsageSummaryDTO(
        configured=configured,
        provider=MEDIA_PROVIDER_GEMINI,
        totalMediaMinutes=round(sum(h.mediaMinutes for h in hourly), 3),
        totalHostCalls=sum(h.hostCalls for h in hourly),
        totalInvocations=sum(h.invocations for h in hourly),
        totalEvents=sum(h.events for h in hourly),
        totalOutboundBytes=sum(h.outboundBytes for h in hourly),
        hourly=hourly,
    )
