"""Process wiring for the envelope service: build once at startup, close on shutdown.

hub-api constructs exactly one :class:`EnvelopeRuntime` in ``app.py``'s
``before_serving`` hook and stores it at ``app.config["envelope_runtime"]``.
Nothing here is "on" by default:

- **Baseline.** The platform KEK (``TENANT_KEK_HEX``) is resolved *lazily* by
  :class:`~services.envelope.platform_kek.LazyPlatformKek`, so hub-api boots
  with zero KMS configuration and the platform-managed baseline keeps working
  exactly as before. A consumer that does reach for the baseline without the
  KEK mounted fails loud with ``PlatformKekError`` -- never a derived or
  empty key.
- **External KMS.** The provider registry is empty until an operator sets
  ``ENVELOPE_KMS_PROVIDERS``; an enabled provider with bad platform
  credentials fails the *startup* (loud), not a tenant's first request. Using
  a provider additionally needs the Enterprise ``compliance.external_kms``
  entitlement per tenant at call time (see :mod:`services.envelope.gate`).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field

from penguin_dal import AsyncDB

from services.bundle_install_dal import raw_sql_rows
from services.envelope.gate import ExternalKmsEntitlement, ExternalKmsGate
from services.envelope.invalidation import InvalidationReason, publish_dek_invalidation
from services.envelope.platform_kek import LazyPlatformKek
from services.envelope.providers import KmsProviders, ProviderSettings, build_providers
from services.envelope.repository import (
    PURPOSE_INGEST_STREAM,
    PURPOSE_STREAM_RELAY,
    PenguinDalEnvelopeRepository,
)
from services.envelope.service import EnvelopeSettings, SlugResolver, TenantEnvelopeService

logger = logging.getLogger(__name__)

_SQL_TENANT_SLUG = "SELECT slug FROM tenants WHERE id = :t"


@dataclass(slots=True)
class EnvelopeRuntime:
    """The process-wide envelope service and the network resources behind it."""

    service: TenantEnvelopeService
    #: Stream identity-field DEK lineage (``ingest-stream``), served by KeyService.GetStreamDek.
    stream_service: TenantEnvelopeService
    providers: KmsProviders
    enabled_providers: tuple[str, ...]
    #: Provider id -> the public identity a customer must trust/grant (shown by ``GET /kms``).
    platform_principals: Mapping[str, str] = field(default_factory=dict)
    #: Relay-destination secret key (``stream-relay``): the at-rest DEK rows, HKDF-derived under
    #: its own lineage label, so it shares no key bytes with the bundle-data (at-rest) subkey.
    #: Served by KeyService.GetTenantDek(STREAM_RELAY) to svc-streaming only.
    relay_service: TenantEnvelopeService | None = None

    async def aclose(self) -> None:
        """Release pooled HTTP clients (idempotent); called from the shutdown hook."""
        await self.providers.aclose()


def tenant_slug_resolver(dal: AsyncDB) -> SlugResolver:
    """Return a resolver mapping a tenant id to its slug (the entitlement system keys on slugs)."""

    async def resolve(tenant_id: int) -> str | None:
        rows = await raw_sql_rows(dal, _SQL_TENANT_SLUG, {"t": tenant_id})
        return str(rows[0]["slug"]) if rows else None

    return resolve


def build_envelope_runtime(
    dal: AsyncDB,
    *,
    environ: Mapping[str, str] | None = None,
    gate: ExternalKmsEntitlement | None = None,
    providers: KmsProviders | None = None,
    platform_kek: LazyPlatformKek | None = None,
) -> EnvelopeRuntime:
    """Assemble the envelope service over hub-api's penguin-dal connection.

    Raises:
        KmsConfigError: ``ENVELOPE_KMS_PROVIDERS`` names an unknown provider, or an enabled
            provider's platform credentials are missing/malformed -- at startup, by design.
        ValueError: an ``ENVELOPE_*`` tunable is out of range.
    """
    settings = ProviderSettings.from_env(environ)
    built = providers or build_providers(settings)
    repository = PenguinDalEnvelopeRepository(dal)
    stream_repository = PenguinDalEnvelopeRepository(dal, purpose=PURPOSE_INGEST_STREAM)
    lazy_kek = platform_kek or LazyPlatformKek()
    entitlement = gate or ExternalKmsGate()
    envelope_settings = EnvelopeSettings.from_env(environ)
    slugs = tenant_slug_resolver(dal)
    # Relay-destination subkey (owner decision 2026-12-03: DERIVE from the at-rest DEK, no new
    # key rows). Same at-rest repository, different HKDF lineage label -> disjoint subkey. It
    # never runs BYOK lifecycle itself (the at-rest service owns that for these very rows); the
    # at-rest service's rotate/revoke evicts this cache too (see `_publish` below).
    relay_service = TenantEnvelopeService(
        keys=repository,
        configs=repository,
        registry=built.registry,
        platform_kek=lazy_kek.get,
        gate=entitlement,
        settings=envelope_settings,
        slug_resolver=slugs,
        lineage=PURPOSE_STREAM_RELAY,
        sibling_keys=(stream_repository,),
    )

    async def _publish(tenant_id: int, reason: InvalidationReason) -> None:
        """Evict the relay subkey cache on at-rest rotate/revoke, then notify the data plane."""
        relay_service.invalidate(tenant_id)
        await publish_dek_invalidation(tenant_id, reason)

    # The at-rest service owns BYOK lifecycle (activate/disable/re-wrap) for EVERY lineage:
    # the stream repository is its sibling, so stream DEKs move KEK together with at-rest ones.
    service = TenantEnvelopeService(
        keys=repository,
        configs=repository,
        registry=built.registry,
        platform_kek=lazy_kek.get,
        gate=entitlement,
        settings=envelope_settings,
        slug_resolver=slugs,
        invalidation_publisher=_publish,
        sibling_keys=(stream_repository,),
    )
    # Stream identity-field DEKs (KeyService.GetStreamDek): own lineage + subkey domain, same
    # tenant KMS config, so a BYOK tenant's stream DEKs are wrapped by the customer key too.
    stream_service = TenantEnvelopeService(
        keys=stream_repository,
        configs=repository,
        registry=built.registry,
        platform_kek=lazy_kek.get,
        gate=entitlement,
        settings=envelope_settings,
        slug_resolver=slugs,
        lineage=PURPOSE_INGEST_STREAM,
        sibling_keys=(repository,),
    )
    enabled = tuple(sorted(settings.enabled))
    logger.info("envelope.runtime.ready", extra={"providers": list(enabled)})
    return EnvelopeRuntime(
        service=service,
        stream_service=stream_service,
        relay_service=relay_service,
        providers=built,
        enabled_providers=enabled,
        platform_principals=dict(settings.platform_principals),
    )
