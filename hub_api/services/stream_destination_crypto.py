"""Per-tenant sealing of owner-entered relay destinations (`streaming_destinations`, seal_format 2).

svc-streaming must open these secrets to relay a stream, but must never hold the platform KEK
(the legacy, seal_format 1 path). So new writes are sealed under the tenant's ``stream-relay``
subkey -- the exact key `KeyService.GetTenantDek(STREAM_RELAY)` hands svc-streaming:

```
stream-relay key = HKDF-SHA256(tenant at-rest DEK, salt "waddles-envelope-v1",
                               info "waddles-envelope-data-v1|tenant:<id>|lineage:stream-relay")
column value     = base64(MAGIC FE'WBD' | alg 1 | dek_version u32 BE | nonce(12) | ct||tag)
AAD              = build_aad(["stream-destination", tenant_uuid, community_uuid,
                              destination_uuid, field], dek_version)
                   field = server_url | stream_key
```

The envelope layout and length-prefixed AAD are byte-identical to
``core/bundle_host_crypto/src/envelope.rs`` (``open_with_subkey`` + ``build_aad``), so svc-streaming
opens a value with the broker-issued key directly (no further derivation). The key is disjoint
from the bundle-data (``at-rest``) subkey: a bundle holder cannot open a destination and
svc-streaming cannot open bundle data (different HKDF lineage, different broker holder sets).

Fail loud: an unavailable key, a malformed envelope or a failed authentication raises -- never a
plaintext or platform-key fallback. Key bytes, plaintext and ciphertext are never logged, put in
span attributes or metric labels; logs carry the destination UUID, dek version and error type.
"""

from __future__ import annotations

import base64
import binascii
import logging
import os
import struct
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from opentelemetry import metrics, trace

from services.envelope.crypto import open_sealed as envelope_open_sealed
from services.envelope.crypto import seal as envelope_seal
from services.envelope.errors import EnvelopeError, EnvelopeIntegrityError
from services.platform_integrations_crypto import stream_destination_aad
from services.provider_connections.vault import SEAL_AAD, open_secret

logger = logging.getLogger(__name__)
_tracer = trace.get_tracer("hub_api.stream_destination_crypto")
_meter = metrics.get_meter("hub_api.stream_destination_crypto")
_ops = _meter.create_counter(
    name="waddles_stream_relay_seal_ops",
    description="Relay-destination seal/open operations by op and outcome (no tenant label).",
)
_duration = _meter.create_histogram(
    name="waddles_stream_relay_seal_duration_ms",
    unit="ms",
    description="Relay-destination seal/open latency by op and outcome.",
)

#: `streaming_destinations.seal_format` int enum (alembic 0146).
SEAL_FORMAT_LEGACY: Final = 1
SEAL_FORMAT_TENANT: Final = 2

#: `streaming_destinations.platform_code` int enum (alembic 0146 backfill agrees).
PLATFORM_CODES: Final[Mapping[str, int]] = {
    "twitch": 1,
    "youtube": 2,
    "facebook": 3,
    "kick": 4,
    "custom": 5,
}

#: AAD field labels (the columns `rtmp_url_enc` / `stream_key_enc`).
FIELD_SERVER_URL: Final = "server_url"
FIELD_STREAM_KEY: Final = "stream_key"
_FIELDS: Final = frozenset({FIELD_SERVER_URL, FIELD_STREAM_KEY})
#: First AAD part: domain-separates destination ciphertext from every other envelope user.
AAD_DOMAIN: Final = "stream-destination"

#: Envelope constants -- identical to core/bundle_host_crypto/src/envelope.rs.
MAGIC: Final = b"\xfeWBD"
ALG_AES256GCM_V1: Final = 1
KEY_LENGTH: Final = 32
NONCE_LENGTH: Final = 12
TAG_LENGTH: Final = 16
HEADER_LENGTH: Final = len(MAGIC) + 1 + 4
OVERHEAD: Final = HEADER_LENGTH + NONCE_LENGTH + TAG_LENGTH
_MAX_U32: Final = 0xFFFFFFFF


class StreamRelayCryptoError(Exception):
    """Base for relay-seal failures; messages are constant and key/plaintext-free."""


class StreamRelayKeyUnavailableError(StreamRelayCryptoError):
    """The tenant's stream-relay key cannot be obtained right now (fail closed, no fallback)."""


class StreamRelayIntegrityError(StreamRelayCryptoError):
    """A sealed value is malformed, tampered with, or bound to another row/field/tenant."""


class RelayKeySource(Protocol):
    """The ``stream-relay`` lineage key provider (``EnvelopeRuntime.relay_service``)."""

    async def data_key(self, tenant_id: int, version: int | None = None) -> tuple[int, bytes]:
        """Return ``(dek_version, subkey)``; ``None`` = active version."""
        ...


@dataclass(slots=True, frozen=True)
class SealBinding:
    """The row identity a destination secret is cryptographically bound to (all UUIDs)."""

    tenant_id: int
    tenant_uuid: str
    community_uuid: str
    destination_uuid: str


@dataclass(slots=True, frozen=True)
class SealedDestination:
    """Both destination secrets sealed under one tenant DEK version (column-ready text)."""

    dek_version: int
    server_url_enc: str
    stream_key_enc: str


def _canonical_uuid(value: str, what: str) -> str:
    """Lowercase canonical UUID text, or raise (no free-form value reaches the AAD)."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise StreamRelayCryptoError(f"{what} must be a UUID") from exc


def build_aad(parts: Sequence[str], dek_version: int) -> bytes:
    """Length-prefixed AAD over `parts` then the decimal `dek_version` (mirrors Rust `build_aad`).

    Each part is ``u32 BE byte-length || UTF-8 bytes``; length prefixes (never delimiters) mean
    no two part lists can collide.
    """
    out = bytearray()
    for part in (*parts, str(dek_version)):
        raw = part.encode("utf-8")
        out += struct.pack(">I", len(raw)) + raw
    return bytes(out)


def destination_aad(binding: SealBinding, field: str, dek_version: int) -> bytes:
    """AAD binding one destination secret to its tenant, community, row, field and DEK version."""
    if field not in _FIELDS:
        raise StreamRelayCryptoError("unknown destination field")
    if isinstance(dek_version, bool) or not 1 <= dek_version <= _MAX_U32:
        raise StreamRelayCryptoError("dek_version out of range")
    return build_aad(
        [
            AAD_DOMAIN,
            _canonical_uuid(binding.tenant_uuid, "tenant_uuid"),
            _canonical_uuid(binding.community_uuid, "community_uuid"),
            _canonical_uuid(binding.destination_uuid, "destination_uuid"),
            field,
        ],
        dek_version,
    )


def seal_envelope(
    subkey: bytes, plaintext: bytes, aad: bytes, dek_version: int, *, nonce: bytes | None = None
) -> bytes:
    """AES-256-GCM seal into the shared envelope layout; `nonce` is for golden vectors only."""
    if len(subkey) != KEY_LENGTH:
        raise StreamRelayKeyUnavailableError("stream-relay key has an unexpected length")
    if isinstance(dek_version, bool) or not 1 <= dek_version <= _MAX_U32:
        raise StreamRelayCryptoError("dek_version out of range")
    if nonce is not None and len(nonce) != NONCE_LENGTH:
        raise StreamRelayCryptoError("nonce must be 12 bytes")
    iv, ciphertext = envelope_seal(subkey, plaintext, aad, nonce=nonce)
    header = MAGIC + bytes([ALG_AES256GCM_V1]) + struct.pack(">I", dek_version)
    return header + iv + ciphertext


def envelope_dek_version(envelope: bytes) -> int:
    """Read the DEK version from an envelope header without decrypting (validates the header)."""
    if len(envelope) < OVERHEAD or envelope[: len(MAGIC)] != MAGIC:
        raise StreamRelayIntegrityError("not a stream-relay envelope")
    if envelope[len(MAGIC)] != ALG_AES256GCM_V1:
        raise StreamRelayIntegrityError("unsupported envelope algorithm")
    version: int = struct.unpack(">I", envelope[len(MAGIC) + 1 : HEADER_LENGTH])[0]
    return version


def open_envelope(subkey: bytes, envelope: bytes, aad: bytes) -> bytes:
    """Open an envelope under `subkey`/`aad`; any failure is :class:`StreamRelayIntegrityError`."""
    envelope_dek_version(envelope)
    if len(subkey) != KEY_LENGTH:
        raise StreamRelayKeyUnavailableError("stream-relay key has an unexpected length")
    iv = envelope[HEADER_LENGTH : HEADER_LENGTH + NONCE_LENGTH]
    try:
        return envelope_open_sealed(subkey, iv, envelope[HEADER_LENGTH + NONCE_LENGTH :], aad)
    except EnvelopeIntegrityError as exc:
        raise StreamRelayIntegrityError("stream-relay envelope failed authentication") from exc


def encode_wire(envelope: bytes) -> str:
    """Column text form of an envelope (standard base64, ASCII)."""
    return base64.b64encode(envelope).decode("ascii")


def decode_wire(wire: str) -> bytes:
    """Reverse :func:`encode_wire`; a non-base64 value is an integrity error."""
    try:
        return base64.b64decode(wire.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise StreamRelayIntegrityError("not a stream-relay envelope") from exc


class StreamRelayCrypto:
    """Seal/open destination secrets under a tenant's ``stream-relay`` subkey (OTel on every op)."""

    def __init__(self, keys: RelayKeySource) -> None:
        """Bind the ``stream-relay`` key source (the envelope runtime's ``relay_service``)."""
        self._keys = keys

    async def _key(self, tenant_id: int, version: int | None) -> tuple[int, bytes]:
        """Fetch the subkey, mapping every provider failure to a fail-closed error."""
        try:
            return await self._keys.data_key(tenant_id, version)
        except EnvelopeError as exc:
            raise StreamRelayKeyUnavailableError("stream-relay key unavailable") from exc

    async def seal(
        self, binding: SealBinding, *, server_url: str, stream_key: str
    ) -> SealedDestination:
        """Seal both secrets under the tenant's active DEK version (fresh nonce each)."""
        started = time.monotonic()
        outcome = "error"
        with _tracer.start_as_current_span("stream_relay.seal") as span:
            span.set_attribute("stream_relay.destination", binding.destination_uuid)
            try:
                version, subkey = await self._key(binding.tenant_id, None)
                sealed = SealedDestination(
                    dek_version=version,
                    server_url_enc=encode_wire(
                        seal_envelope(
                            subkey,
                            server_url.encode("utf-8"),
                            destination_aad(binding, FIELD_SERVER_URL, version),
                            version,
                        )
                    ),
                    stream_key_enc=encode_wire(
                        seal_envelope(
                            subkey,
                            stream_key.encode("utf-8"),
                            destination_aad(binding, FIELD_STREAM_KEY, version),
                            version,
                        )
                    ),
                )
                del subkey
                outcome = "ok"
                span.set_attribute("stream_relay.dek_version", version)
                logger.info(
                    "stream_relay.sealed",
                    extra={"destination_uuid": binding.destination_uuid, "dek_version": version},
                )
                return sealed
            except StreamRelayKeyUnavailableError as exc:
                outcome = "key_unavailable"
                self._log_failure("seal", binding, exc)
                raise
            except Exception as exc:
                self._log_failure("seal", binding, exc)
                raise
            finally:
                self._record("seal", outcome, started, span)

    async def open(self, binding: SealBinding, *, field: str, wire: str) -> str:
        """Open one format-2 secret (hub-api side: verification/tests; svc-streaming mirrors it)."""
        started = time.monotonic()
        outcome = "error"
        with _tracer.start_as_current_span("stream_relay.open") as span:
            span.set_attribute("stream_relay.destination", binding.destination_uuid)
            try:
                envelope = decode_wire(wire)
                version = envelope_dek_version(envelope)
                _, subkey = await self._key(binding.tenant_id, version)
                plaintext = open_envelope(
                    subkey, envelope, destination_aad(binding, field, version)
                ).decode("utf-8")
                del subkey
                outcome = "ok"
                return plaintext
            except StreamRelayKeyUnavailableError as exc:
                outcome = "key_unavailable"
                self._log_failure("open", binding, exc)
                raise
            except StreamRelayIntegrityError as exc:
                outcome = "integrity_failure"
                self._log_failure("open", binding, exc)
                raise
            except Exception as exc:
                self._log_failure("open", binding, exc)
                raise
            finally:
                self._record("open", outcome, started, span)

    @staticmethod
    def _log_failure(op: str, binding: SealBinding, exc: BaseException) -> None:
        """ERROR log naming the row and error type only (never key, plaintext or ciphertext)."""
        logger.error(
            "stream_relay.failed",
            extra={
                "op": op,
                "destination_uuid": binding.destination_uuid,
                "error": type(exc).__name__,
            },
        )

    @staticmethod
    def _record(op: str, outcome: str, started: float, span: Any) -> None:
        """Emit the op counter + latency histogram and tag the span with the outcome."""
        span.set_attribute("stream_relay.outcome", outcome)
        _ops.add(1, {"op": op, "outcome": outcome})
        _duration.record((time.monotonic() - started) * 1000.0, {"op": op, "outcome": outcome})


def open_legacy_secret(wire: str, *, config_id: int, public_id: str) -> str:
    """Open a seal_format 1 (platform-key) value -- hub-api only; such rows need owner re-entry.

    Counted and logged (destination UUID only) so legacy reads stay visible until re-entered.
    """
    _ops.add(1, {"op": "open_legacy", "outcome": "attempt"})
    logger.warning("stream_relay.legacy_open", extra={"destination_uuid": public_id})
    return open_secret(
        wire,
        aad=stream_destination_aad(config_id=config_id, public_id=public_id),
        seal_version=SEAL_AAD,
    )


def relay_crypto_from_config(config: Mapping[str, Any]) -> StreamRelayCrypto | None:
    """Build the sealer from app config (test override key first), or ``None`` when unwired."""
    override = config.get("stream_relay_keys")
    if override is not None:
        return StreamRelayCrypto(override)
    runtime = config.get("envelope_runtime")
    relay = getattr(runtime, "relay_service", None) if runtime is not None else None
    return StreamRelayCrypto(relay) if relay is not None else None
