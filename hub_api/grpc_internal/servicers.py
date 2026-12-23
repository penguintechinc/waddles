"""Thin gRPC servicer adapters for `waddles.hub.internal.v1`.

`MintEphemeralPseudonyms` (#429), `ResolveDisplayNames` (#427), `ResolveHandle` and
`GetStreamDek` (#442, `services.stream_dek_broker`) are real; identity RPCs delegate to
`services.identity_resolution_service`. Keep these methods thin adapters over plain
service functions -- no business logic here. Every failure aborts with a gRPC
status; none returns a default UUID or name.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NoReturn

import grpc
from waddles.hub.internal.v1 import identity_pb2, identity_pb2_grpc, key_pb2, key_pb2_grpc

from grpc_internal.dataplane_servicers import DATAPLANE_REQUIRED_SCOPES
from grpc_internal.interceptors import service_claims
from services.envelope.repository import PURPOSE_STREAM_RELAY
from services.identity_resolution_service import (
    AmbiguousHandleError,
    HandleNotFoundError,
    IdentityRequest,
    IdentityResolutionError,
    IdentityValidationError,
    PlatformUserNotFoundError,
    TenantAccessDeniedError,
    TenantNotFoundError,
    audit_platform_user_resolution,
    authorize_tenant,
    resolve_display_names,
    resolve_identities,
    resolve_platform_users,
    resolve_target,
)
from services.stream_dek_broker import (
    PURPOSE_AT_REST,
    STREAM_DEK_SCOPE,
    TENANT_DEK_SCOPE,
    X25519_KEY_LENGTH,
    StreamDekBroker,
    StreamDekDeniedError,
    StreamDekError,
    StreamDekInvalidError,
    StreamDekNotFoundError,
    StreamDekRequest,
    StreamDekServiceDeniedError,
    StreamDekUnavailableError,
    broker_from_config,
)

#: Method -> required scope, consumed by `interceptors.AuthInterceptor`.
REQUIRED_SCOPES: dict[str, str | tuple[str, ...]] = {
    "/waddles.hub.internal.v1.IdentityService/MintEphemeralPseudonyms": "identity:ephemeral:mint",
    "/waddles.hub.internal.v1.IdentityService/ResolveDisplayNames": "identity:displayname:read",
    "/waddles.hub.internal.v1.IdentityService/ResolveHandle": "identity:handle:resolve",
    "/waddles.hub.internal.v1.IdentityService/ResolvePlatformUser": (
        "identity:platform-user:resolve"
    ),
    "/waddles.hub.internal.v1.KeyService/GetStreamDek": STREAM_DEK_SCOPE,
    "/waddles.hub.internal.v1.KeyService/GetTenantDek": TENANT_DEK_SCOPE,
    # Data-plane reads (provider connections, distribution, media): dataplane_servicers.py.
    **DATAPLANE_REQUIRED_SCOPES,
}

_MATCH_KINDS: dict[str, int] = {
    "mention": identity_pb2.MATCH_KIND_MENTION,
    "handle": identity_pb2.MATCH_KIND_HANDLE,
}


async def _abort_for(
    exc: IdentityResolutionError, context: grpc.aio.ServicerContext[Any, Any]
) -> NoReturn:
    """Map a resolution failure to its gRPC status (messages are PII-free constants)."""
    if isinstance(exc, IdentityValidationError):
        code, detail = grpc.StatusCode.INVALID_ARGUMENT, str(exc)
    elif isinstance(exc, TenantNotFoundError | HandleNotFoundError | PlatformUserNotFoundError):
        code, detail = grpc.StatusCode.NOT_FOUND, str(exc)
    elif isinstance(exc, AmbiguousHandleError):
        code, detail = grpc.StatusCode.FAILED_PRECONDITION, str(exc)
    elif isinstance(exc, TenantAccessDeniedError):
        code, detail = grpc.StatusCode.PERMISSION_DENIED, str(exc)
    else:
        code, detail = grpc.StatusCode.INTERNAL, "identity resolution failed"
    await context.abort(code, detail)
    raise AssertionError("unreachable") from exc


class IdentityServicer(identity_pb2_grpc.IdentityServiceServicer):  # type: ignore[misc]
    """Adapter for `IdentityService`: pseudonym mint (#429), display names (#427), handles."""

    def __init__(self, async_dal: Any = None) -> None:
        """Bind the AsyncDAL; without one every RPC fails UNAVAILABLE (never a default)."""
        self._async_dal = async_dal

    async def _require_dal(self, context: grpc.aio.ServicerContext[Any, Any]) -> Any:
        """Return the bound AsyncDAL or abort UNAVAILABLE."""
        if self._async_dal is None:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "identity store not configured")
            raise AssertionError("unreachable")
        return self._async_dal

    async def _caller(self, context: grpc.aio.ServicerContext[Any, Any]) -> tuple[str, str]:
        """Return `(tenant claim, sub)` of the verified caller, or abort UNAUTHENTICATED.

        Reads the claims `AuthInterceptor` stored after verifying the token. Absent
        claims mean this servicer was reached around the interceptor chain -- fail
        closed rather than fall back to trusting the request body's tenant.
        """
        claims = service_claims.get()
        tenant = claims.get("tenant") if claims else None
        if not claims or not isinstance(tenant, str) or not tenant.strip():
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "unauthorized")
            raise AssertionError("unreachable")
        return tenant.strip(), str(claims.get("sub", ""))

    async def MintEphemeralPseudonyms(  # noqa: N802 - grpc-generated servicer method name
        self,
        request: identity_pb2.MintEphemeralPseudonymsRequest,
        context: grpc.aio.ServicerContext[Any, Any],
    ) -> identity_pb2.MintEphemeralPseudonymsResponse:
        """Mint-or-return the stable UUID for each platform identity (batch <=100).

        Every distinct tenant in the batch is authorized against the caller's token
        before anything is minted -- one denied tenant rejects the whole batch.
        """
        claim_tenant, caller = await self._caller(context)
        dal = await self._require_dal(context)
        try:
            effective: dict[str, str] = {}
            for ref in dict.fromkeys(i.tenant_id for i in request.items):
                effective[ref] = await authorize_tenant(
                    dal, claim_tenant, ref, op="mint", caller=caller
                )
            items = [
                IdentityRequest(effective[i.tenant_id], i.platform, i.platform_user_id, i.handle)
                for i in request.items
            ]
            resolved = await resolve_identities(dal, items)
        except IdentityResolutionError as exc:
            await _abort_for(exc, context)
        return identity_pb2.MintEphemeralPseudonymsResponse(
            pseudonyms=[
                identity_pb2.EphemeralPseudonym(
                    platform_user_id=r.platform_user_id, pseudonym=str(r.uuid)
                )
                for r in resolved
            ]
        )

    async def ResolveDisplayNames(  # noqa: N802 - grpc-generated servicer method name
        self,
        request: identity_pb2.ResolveDisplayNamesRequest,
        context: grpc.aio.ServicerContext[Any, Any],
    ) -> identity_pb2.ResolveDisplayNamesResponse:
        """Resolve a tenant-scoped batch of UUIDs to display names (egress detokenizer)."""
        claim_tenant, caller = await self._caller(context)
        dal = await self._require_dal(context)
        try:
            tenant = await authorize_tenant(
                dal, claim_tenant, request.tenant_id, op="display_names", caller=caller
            )
            result = await resolve_display_names(dal, tenant, list(request.uuids))
        except IdentityResolutionError as exc:
            await _abort_for(exc, context)
        return identity_pb2.ResolveDisplayNamesResponse(
            names=[
                identity_pb2.ResolvedDisplayName(
                    uuid=n.uuid, display_name=n.display_name, is_hub_user=n.is_hub_user
                )
                for n in result.names
            ],
            unresolved_uuids=list(result.unresolved),
        )

    async def ResolveHandle(  # noqa: N802 - grpc-generated servicer method name
        self,
        request: identity_pb2.ResolveHandleRequest,
        context: grpc.aio.ServicerContext[Any, Any],
    ) -> identity_pb2.ResolveHandleResponse:
        """Resolve one raw handle/mention to a UUID; the handle never leaves hub-api.

        Only a verified login (never a display name / nickname) of a CURRENT tenant member
        resolves; a mention never mints for a non-member. Every refusal -- unknown, not a
        member, display-name-only, ambiguous -- is a loud NOT_FOUND / FAILED_PRECONDITION,
        and `HandleUnverifiedError` / `TargetNotMemberError` map to NOT_FOUND like any miss.
        """
        claim_tenant, caller = await self._caller(context)
        dal = await self._require_dal(context)
        try:
            tenant = await authorize_tenant(
                dal, claim_tenant, request.tenant_id, op="resolve_handle", caller=caller
            )
            resolved = await resolve_target(dal, tenant, request.platform, request.target)
        except IdentityResolutionError as exc:
            await _abort_for(exc, context)
        return identity_pb2.ResolveHandleResponse(
            uuid=str(resolved.uuid), match_kind=_MATCH_KINDS[resolved.kind]
        )

    async def ResolvePlatformUser(  # noqa: N802 - grpc-generated servicer method name
        self,
        request: identity_pb2.ResolvePlatformUserRequest,
        context: grpc.aio.ServicerContext[Any, Any],
    ) -> identity_pb2.ResolvePlatformUserResponse:
        """Detokenize <=25 member UUIDs of ONE community to raw platform user ids.

        The only RPC that returns raw platform ids. The tenant comes from the verified token
        (`authorize_tenant`), the community is a numeric id that must belong to it, and any miss
        -- wrong community, non-member, unknown -- is the same constant NOT_FOUND. Every call,
        success or refusal, writes one PII-free audit record (caller, community id, count,
        outcome); the ids themselves are never logged and nothing is cached.
        """
        claim_tenant, caller = await self._caller(context)
        dal = await self._require_dal(context)
        count = len(request.uuids)
        outcome = "ok"
        try:
            tenant = await authorize_tenant(
                dal, claim_tenant, request.tenant_id, op="resolve_platform_user", caller=caller
            )
            result = await resolve_platform_users(
                dal, tenant, request.community_id, request.platform, list(request.uuids)
            )
        except IdentityResolutionError as exc:
            outcome = {
                PlatformUserNotFoundError: "not_found",
                TenantNotFoundError: "not_found",
                TenantAccessDeniedError: "denied",
                IdentityValidationError: "invalid",
            }.get(type(exc), "error")
            audit_platform_user_resolution(
                caller=caller,
                community_id=request.community_id,
                platform=request.platform,
                count=count,
                outcome=outcome,
            )
            await _abort_for(exc, context)
        audit_platform_user_resolution(
            caller=caller,
            community_id=request.community_id,
            platform=request.platform,
            count=count,
            outcome=outcome,
        )
        return identity_pb2.ResolvePlatformUserResponse(
            users=[
                identity_pb2.ResolvedPlatformUser(uuid=r.uuid, platform_user_id=r.platform_user_id)
                for r in result
            ]
        )


#: GetTenantDek purpose enum -> broker lineage. Anything else (UNSPECIFIED, INGEST_STREAM, unknown)
#: is INVALID_ARGUMENT before the broker is reached.
_TENANT_DEK_LINEAGES: dict[int, str] = {
    key_pb2.TENANT_DEK_PURPOSE_AT_REST: PURPOSE_AT_REST,
    key_pb2.TENANT_DEK_PURPOSE_STREAM_RELAY: PURPOSE_STREAM_RELAY,
}

_DEK_STATUS: dict[type[StreamDekError], grpc.StatusCode] = {
    StreamDekInvalidError: grpc.StatusCode.INVALID_ARGUMENT,
    StreamDekServiceDeniedError: grpc.StatusCode.PERMISSION_DENIED,
    StreamDekDeniedError: grpc.StatusCode.PERMISSION_DENIED,
    StreamDekNotFoundError: grpc.StatusCode.NOT_FOUND,
    StreamDekUnavailableError: grpc.StatusCode.UNAVAILABLE,
}


class KeyServicer(key_pb2_grpc.KeyServiceServicer):  # type: ignore[misc]
    """Adapter for `KeyService`: sealed per-tenant DEKs, all through one `StreamDekBroker`.

    `GetStreamDek` serves the ingest-stream lineage, `GetTenantDek` the at-rest lineage (bundle
    kv sealing); both share the broker's authorization, sealing and audit path
    (`services.stream_dek_broker`).
    """

    def __init__(self, app_config: Mapping[str, Any] | None = None) -> None:
        """Bind the app config; the broker is resolved per call (built after startup wiring)."""
        self._config: Mapping[str, Any] = app_config if app_config is not None else {}

    async def _verified_claims(
        self, context: grpc.aio.ServicerContext[Any, Any]
    ) -> tuple[dict[str, Any], str, StreamDekBroker]:
        """Return (claims, tenant claim, broker) or abort fail-closed (no claims / no store)."""
        claims = service_claims.get()
        tenant = claims.get("tenant") if claims else None
        if not claims or not isinstance(tenant, str) or not tenant.strip():
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "unauthorized")
            raise AssertionError("unreachable")
        broker = broker_from_config(self._config)
        if broker is None:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "key store not configured")
            raise AssertionError("unreachable")
        return claims, tenant, broker

    async def GetStreamDek(  # noqa: N802 - grpc-generated servicer method name
        self,
        request: key_pb2.GetStreamDekRequest,
        context: grpc.aio.ServicerContext[Any, Any],
    ) -> key_pb2.GetStreamDekResponse:
        """Return the tenant's stream DEK sealed to the caller's ephemeral X25519 key.

        Claims come only from the verified token (`AuthInterceptor`); absent claims or an
        unwired key store fail closed. Status messages are constant and key/PII-free.
        """
        claims, tenant, broker = await self._verified_claims(context)
        try:
            issued = await broker.issue(
                StreamDekRequest(
                    tenant_id=request.tenant_id,
                    purpose=request.purpose,
                    version=int(request.version),
                    caller_public_key=bytes(request.caller_ephemeral_public_key),
                    claim_tenant=tenant,
                    caller_sub=str(claims.get("sub", "")),
                )
            )
        except StreamDekError as exc:
            await context.abort(_DEK_STATUS.get(type(exc), grpc.StatusCode.UNAVAILABLE), str(exc))
            raise AssertionError("unreachable") from exc
        return key_pb2.GetStreamDekResponse(
            sealed_dek=issued.sealed_dek, version=issued.version, ttl_seconds=issued.ttl_seconds
        )

    async def GetTenantDek(  # noqa: N802 - grpc-generated servicer method name
        self,
        request: key_pb2.GetTenantDekRequest,
        context: grpc.aio.ServicerContext[Any, Any],
    ) -> key_pb2.GetTenantDekResponse:
        """Return a tenant's at-rest data subkey sealed to the caller's ephemeral X25519 key.

        The numeric `tenant_id` is bound into the seal context and checked against the token's
        tenant (tenant-bound tokens get only their own; `system` any existing tenant). AT_REST
        (bundle kv holders) and STREAM_RELAY (svc-streaming only) are served here; the broker
        enforces each lineage's holder allowlist. Ingest-stream keys come from `GetStreamDek`.
        The raw DEK never leaves hub-api: the data plane receives the HKDF-derived subkey.
        """
        claims, tenant, broker = await self._verified_claims(context)
        lineage = _TENANT_DEK_LINEAGES.get(int(request.purpose))
        if lineage is None:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "purpose is not served here")
            raise AssertionError("unreachable")
        try:
            issued = await broker.issue(
                StreamDekRequest(
                    tenant_id=str(request.tenant_id),
                    purpose=lineage,
                    version=int(request.dek_version),
                    caller_public_key=bytes(request.caller_ephemeral_public_key),
                    claim_tenant=tenant,
                    caller_sub=str(claims.get("sub", "")),
                ),
                lineage=lineage,
            )
        except StreamDekError as exc:
            await context.abort(_DEK_STATUS.get(type(exc), grpc.StatusCode.UNAVAILABLE), str(exc))
            raise AssertionError("unreachable") from exc
        return key_pb2.GetTenantDekResponse(
            enc=issued.sealed_dek[:X25519_KEY_LENGTH],
            ciphertext=issued.sealed_dek[X25519_KEY_LENGTH:],
            dek_version=issued.version,
            ttl_seconds=issued.ttl_seconds,
        )
