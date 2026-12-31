"""`KeyService.GetTenantDek(STREAM_RELAY)`: the relay-destination key lineage (svc-streaming only).

Real: the `StreamDekBroker`, three real `TenantEnvelopeService` lineages (at-rest, ingest-stream
and the derived `stream-relay` over the SAME at-rest key rows) with the real platform KEK, the
production `AuthInterceptor` + `KeyServicer` on a `grpc.aio` server, and the independent
`hpke_seal_open` client from `test_tenant_dek_broker.py`. Only the tenant-lookup and audit SQL
helpers are faked. Covers purpose separation both ways: no bundle/data-plane holder can obtain
the stream-relay key, svc-streaming can never obtain the at-rest (bundle-data) key, and the two
keys are disjoint so neither opens the other's ciphertext.
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass

import grpc
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from waddles.hub.internal.v1 import key_pb2, key_pb2_grpc

from services.envelope.kms_adapter import KmsProviderRegistry
from services.envelope.repository import PURPOSE_INGEST_STREAM, PURPOSE_STREAM_RELAY
from services.envelope.service import TenantEnvelopeService
from services.stream_dek_broker import (
    OUTCOME_DENIED_SERVICE,
    OUTCOME_ISSUED,
    PURPOSE_AT_REST,
    STREAM_RELAY_SERVICES,
    TENANT_DEK_SCOPE,
    StreamDekBroker,
    StreamDekServiceDeniedError,
    StreamDekUnavailableError,
    seal_context,
)
from services.stream_destination_crypto import (
    FIELD_STREAM_KEY,
    SealBinding,
    StreamRelayCrypto,
    StreamRelayIntegrityError,
    decode_wire,
    destination_aad,
    open_envelope,
)
from tests import test_tenant_dek_broker as base
from tests.envelope.fakes import CountingPlatformKek, FakeGate, InMemoryEnvelopeRepo
from tests.test_tenant_dek_broker import (  # shared real harness pieces
    TENANT_A,
    FakeDb,
    _issuer,
    _serve,
    pub,
    req,
    unseal,
)

#: Re-use the base module's fixtures (in-memory tenants/audit store, pinned SPIFFE_ENV).
db = base.db
spiffe_env = base.spiffe_env

ENV = "spiffe://penguintech.io/alpha"
STREAMING = f"{ENV}/svc-streaming"
BUNDLE_HOLDERS = [f"{ENV}/{s}" for s in ("svc-action", "svc-process", "svc-ingest", "svc-gateway")]
RELAY = key_pb2.TENANT_DEK_PURPOSE_STREAM_RELAY
AT_REST = key_pb2.TENANT_DEK_PURPOSE_AT_REST
BINDING = SealBinding(
    tenant_id=TENANT_A,
    tenant_uuid="11111111-1111-4111-8111-111111111111",
    community_uuid="22222222-2222-4222-8222-222222222222",
    destination_uuid="33333333-3333-4333-8333-333333333333",
)


@dataclass(slots=True)
class _Runtime:
    """The three lineages as `build_envelope_runtime` wires them (relay shares at-rest rows)."""

    service: TenantEnvelopeService
    stream_service: TenantEnvelopeService
    relay_service: TenantEnvelopeService


@pytest.fixture
def runtime() -> _Runtime:
    """Real services over one platform KEK; at-rest and relay read the SAME key rows."""
    kek = CountingPlatformKek(secrets.token_bytes(32))
    at_rest_repo, stream_repo = InMemoryEnvelopeRepo(), InMemoryEnvelopeRepo()

    def svc(repo: InMemoryEnvelopeRepo, lineage: str | None) -> TenantEnvelopeService:
        return TenantEnvelopeService(
            keys=repo,
            configs=repo,
            registry=KmsProviderRegistry(),
            platform_kek=lambda: kek,
            gate=FakeGate(),
            lineage=lineage,
        )

    return _Runtime(
        service=svc(at_rest_repo, None),
        stream_service=svc(stream_repo, PURPOSE_INGEST_STREAM),
        relay_service=svc(at_rest_repo, PURPOSE_STREAM_RELAY),
    )


@pytest.fixture
def broker(db: FakeDb, runtime: _Runtime) -> StreamDekBroker:
    """Broker serving all three lineages."""
    return StreamDekBroker(
        object(),  # type: ignore[arg-type]
        runtime.stream_service,
        at_rest_keys=runtime.service,
        relay_keys=runtime.relay_service,
        ttl_seconds=600,
    )


async def _key(broker: StreamDekBroker, *, sub: str, purpose: str) -> bytes:
    """Issue + independently unseal one key for `sub`/`purpose` (tenant A, system token)."""
    client = X25519PrivateKey.generate()
    issued = await broker.issue(req(client, sub=sub, purpose=purpose), lineage=purpose)
    ctx = seal_context(sub.rsplit("/", 1)[-1], TENANT_A, purpose, issued.version)
    return unseal(issued.sealed_dek[:32], issued.sealed_dek[32:], client, ctx)


class TestPurposeSeparation:
    """Holder allowlists are disjoint and the keys are disjoint."""

    def test_svc_streaming_is_the_only_relay_holder(self) -> None:
        assert frozenset({"svc-streaming"}) == STREAM_RELAY_SERVICES

    async def test_svc_streaming_gets_the_relay_key_audited(
        self,
        broker: StreamDekBroker,
        db: FakeDb,
        runtime: _Runtime,
    ) -> None:
        key = await _key(broker, sub=STREAMING, purpose=PURPOSE_STREAM_RELAY)
        assert key == (await runtime.relay_service.data_key(TENANT_A))[1]
        assert db.audit[-1] == {
            "tenant_id": TENANT_A,
            "purpose": PURPOSE_STREAM_RELAY,
            "dek_version": 1,
            "caller_service": "svc-streaming",
            "outcome": OUTCOME_ISSUED,
        }
        assert key.hex() not in repr(db.audit)

    @pytest.mark.parametrize("sub", BUNDLE_HOLDERS)
    async def test_bundle_holders_cannot_obtain_the_relay_key(
        self,
        broker: StreamDekBroker,
        db: FakeDb,
        sub: str,
    ) -> None:
        with pytest.raises(StreamDekServiceDeniedError):
            await _key(broker, sub=sub, purpose=PURPOSE_STREAM_RELAY)
        assert db.audit[-1]["outcome"] == OUTCOME_DENIED_SERVICE
        assert db.audit[-1]["purpose"] == PURPOSE_STREAM_RELAY

    @pytest.mark.parametrize("purpose", [PURPOSE_AT_REST, PURPOSE_INGEST_STREAM])
    async def test_svc_streaming_cannot_obtain_bundle_or_stream_keys(
        self,
        broker: StreamDekBroker,
        db: FakeDb,
        purpose: str,
    ) -> None:
        with pytest.raises(StreamDekServiceDeniedError):
            await _key(broker, sub=STREAMING, purpose=purpose)
        assert db.audit[-1]["outcome"] == OUTCOME_DENIED_SERVICE

    async def test_relay_and_bundle_keys_are_disjoint_and_cross_open_fails(
        self, broker: StreamDekBroker, runtime: _Runtime
    ) -> None:
        relay_key = await _key(broker, sub=STREAMING, purpose=PURPOSE_STREAM_RELAY)
        bundle_key = await _key(broker, sub=BUNDLE_HOLDERS[0], purpose=PURPOSE_AT_REST)
        assert relay_key != bundle_key
        sealed = await StreamRelayCrypto(runtime.relay_service).seal(
            BINDING, server_url="rtmp://live.twitch.tv/app", stream_key="live_SECRET"
        )
        aad = destination_aad(BINDING, FIELD_STREAM_KEY, sealed.dek_version)
        envelope = decode_wire(sealed.stream_key_enc)
        assert open_envelope(relay_key, envelope, aad) == b"live_SECRET"
        with pytest.raises(StreamRelayIntegrityError):
            open_envelope(bundle_key, envelope, aad)

    async def test_unwired_relay_lineage_is_unavailable_not_another_key(
        self,
        db: FakeDb,
        runtime: _Runtime,
    ) -> None:
        no_relay = StreamDekBroker(
            object(),  # type: ignore[arg-type]
            runtime.stream_service,
            at_rest_keys=runtime.service,
        )
        with pytest.raises(StreamDekUnavailableError):
            await _key(no_relay, sub=STREAMING, purpose=PURPOSE_STREAM_RELAY)


@dataclass(slots=True)
class Wire:
    """A running server plus the issuer for one caller identity."""

    address: str
    sub: str
    issuer: object


@pytest.fixture
async def streaming_wire(db: FakeDb, runtime: _Runtime) -> AsyncIterator[Wire]:
    """Real gRPC server; svc-streaming (system) holds keys:tenant-dek:read."""
    issuer = _issuer(STREAMING, frozenset({TENANT_DEK_SCOPE}))
    async for address in _serve(issuer, runtime):  # type: ignore[arg-type]
        yield Wire(address, STREAMING, issuer)


@pytest.fixture
async def action_wire(db: FakeDb, runtime: _Runtime) -> AsyncIterator[Wire]:
    """Real gRPC server; svc-action (system) holds keys:tenant-dek:read."""
    issuer = _issuer(BUNDLE_HOLDERS[0], frozenset({TENANT_DEK_SCOPE}))
    async for address in _serve(issuer, runtime):  # type: ignore[arg-type]
        yield Wire(address, BUNDLE_HOLDERS[0], issuer)


async def _get(wire: Wire, client: X25519PrivateKey, purpose: int) -> key_pb2.GetTenantDekResponse:
    """Call GetTenantDek over the wire as `wire.sub`."""
    async with grpc.aio.insecure_channel(wire.address) as channel:
        stub = key_pb2_grpc.KeyServiceStub(channel)
        bearer = wire.issuer.issue(wire.sub, TENANT_DEK_SCOPE)  # type: ignore[attr-defined]
        return await stub.GetTenantDek(  # type: ignore[no-any-return]
            key_pb2.GetTenantDekRequest(
                tenant_id=TENANT_A, purpose=purpose, caller_ephemeral_public_key=pub(client)
            ),
            metadata=(("authorization", f"Bearer {bearer}"),),
            timeout=3.0,
        )


class TestGrpc:
    """GetTenantDek(STREAM_RELAY) at the wire, behind the production auth interceptor."""

    async def test_svc_streaming_round_trip_opens_with_the_relay_context(
        self, streaming_wire: Wire, runtime: _Runtime
    ) -> None:
        client = X25519PrivateKey.generate()
        response = await _get(streaming_wire, client, RELAY)
        key = unseal(response.enc, response.ciphertext, client, b"svc-streaming|7|stream-relay|1")
        assert key == (await runtime.relay_service.data_key(TENANT_A))[1]
        with pytest.raises(Exception):  # noqa: B017 - cryptography InvalidTag
            unseal(response.enc, response.ciphertext, client, b"svc-streaming|7|at-rest|1")

    async def test_svc_streaming_cannot_get_at_rest(self, streaming_wire: Wire) -> None:
        with pytest.raises(grpc.aio.AioRpcError) as err:
            await _get(streaming_wire, X25519PrivateKey.generate(), AT_REST)
        assert err.value.code() == grpc.StatusCode.PERMISSION_DENIED

    async def test_bundle_holder_cannot_get_stream_relay(self, action_wire: Wire) -> None:
        with pytest.raises(grpc.aio.AioRpcError) as err:
            await _get(action_wire, X25519PrivateKey.generate(), RELAY)
        assert err.value.code() == grpc.StatusCode.PERMISSION_DENIED

    async def test_ingest_stream_purpose_still_refused_here(self, streaming_wire: Wire) -> None:
        with pytest.raises(grpc.aio.AioRpcError) as err:
            await _get(
                streaming_wire,
                X25519PrivateKey.generate(),
                key_pb2.TENANT_DEK_PURPOSE_INGEST_STREAM,
            )
        assert err.value.code() == grpc.StatusCode.INVALID_ARGUMENT
