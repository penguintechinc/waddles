"""Unit and integration tests for `caller_class` on `hub_api.grpc_internal.interceptors`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import grpc
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from flask_core.service_jwt import ServiceIdentity, ServiceJwtIssuer, SigningKey
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from waddles.hub.internal.v1 import identity_pb2, identity_pb2_grpc, service_auth_pb2, service_auth_pb2_grpc

from grpc_internal.interceptors import (
    AuthInterceptor,
    DeadlineInterceptor,
    OTelInterceptor,
    RateLimitInterceptor,
    caller_class_from_sub,
)
from grpc_internal.service_auth_servicer import BOOTSTRAP_METHODS, ServiceAuthServicer
from grpc_internal.servicers import REQUIRED_SCOPES, IdentityServicer

MINT_SCOPE = "identity:ephemeral:mint"
DISPLAY_SCOPE = "identity:displayname:read"
PROCESS_ID = "spiffe://penguintech.io/alpha/svc-process"
INGEST_ID = "spiffe://penguintech.io/alpha/svc-ingest"
ACTION_ID = "spiffe://penguintech.io/alpha/svc-action"
UNKNOWN_SVC_ID = "spiffe://penguintech.io/alpha/custom-tool"


def test_caller_class_from_sub_bounds_cardinality_and_strips_pii() -> None:
    """Only bounded service names or closed enum labels are returned."""
    assert caller_class_from_sub(PROCESS_ID) == "svc-process"
    assert caller_class_from_sub(INGEST_ID) == "svc-ingest"
    assert caller_class_from_sub(ACTION_ID) == "svc-action"
    assert caller_class_from_sub(UNKNOWN_SVC_ID) == "other"
    assert caller_class_from_sub("spiffe://evil.example/alice@handle", is_bootstrap=True) == "bootstrap"
    assert caller_class_from_sub("ipv4:10.0.0.5:1234") == "unauthenticated"
    assert caller_class_from_sub(None) == "unauthenticated"


@pytest.fixture
def issuer() -> ServiceJwtIssuer:
    """Issuer with svc-process, svc-ingest, and an unknown custom service."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    signing_key = SigningKey(
        kid="test-kid", private_key=private_key, public_key=private_key.public_key()
    )
    return ServiceJwtIssuer(
        keys={"test-kid": signing_key},
        active_kid="test-kid",
        identities={
            PROCESS_ID: ServiceIdentity(
                service_id=PROCESS_ID,
                k8s_namespace="waddlebot",
                k8s_service_account="svc-process",
                allowed_scopes=frozenset({MINT_SCOPE}),
                tenant="system",
            ),
            INGEST_ID: ServiceIdentity(
                service_id=INGEST_ID,
                k8s_namespace="waddlebot",
                k8s_service_account="svc-ingest",
                allowed_scopes=frozenset({DISPLAY_SCOPE}),
                tenant="system",
            ),
            UNKNOWN_SVC_ID: ServiceIdentity(
                service_id=UNKNOWN_SVC_ID,
                k8s_namespace="waddlebot",
                k8s_service_account="custom-tool",
                allowed_scopes=frozenset({MINT_SCOPE}),
                tenant="system",
            ),
        },
    )


@pytest.fixture
async def server_with_metrics(
    issuer: ServiceJwtIssuer,
) -> AsyncIterator[tuple[str, InMemoryMetricReader]]:
    """Starts the full interceptor chain (`OTel -> Deadline -> Auth -> RateLimit`)."""
    trace.set_tracer_provider(TracerProvider())
    reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))

    server = grpc.aio.server(
        interceptors=[
            OTelInterceptor(),
            DeadlineInterceptor(),
            AuthInterceptor(
                verifier=issuer.as_verifier(),
                required_scopes=REQUIRED_SCOPES,
                public_methods=BOOTSTRAP_METHODS,
            ),
            RateLimitInterceptor(requests_per_second=1.0, burst=1.0),
        ]
    )
    identity_pb2_grpc.add_IdentityServiceServicer_to_server(IdentityServicer(), server)
    service_auth_pb2_grpc.add_ServiceAuthServiceServicer_to_server(
        ServiceAuthServicer(issuer), server
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        yield f"127.0.0.1:{port}", reader
    finally:
        await server.stop(grace=None)


def _handled_counts(reader: InMemoryMetricReader) -> dict[tuple[str, str, str], float]:
    data = reader.get_metrics_data()
    assert data is not None
    out: dict[tuple[str, str, str], float] = {}
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == "grpc_server_handled":
                    for dp in m.data.data_points:
                        key = (
                            str(dp.attributes["rpc.method"]),
                            str(dp.attributes["rpc.grpc.status_code"]),
                            str(dp.attributes["caller_class"]),
                        )
                        out[key] = float(dp.value)
    return out


def _latency_callers(reader: InMemoryMetricReader) -> set[str]:
    data = reader.get_metrics_data()
    assert data is not None
    callers: set[str] = set()
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == "grpc_server_request_duration_seconds":
                    for dp in m.data.data_points:
                        callers.add(str(dp.attributes["caller_class"]))
    return callers


@pytest.mark.asyncio
async def test_grpc_server_handled_records_caller_class_across_outcomes(
    issuer: ServiceJwtIssuer,
    server_with_metrics: tuple[str, InMemoryMetricReader],
) -> None:
    """`grpc_server_handled` and latency histogram record method, status, and bounded caller_class."""
    addr, reader = server_with_metrics
    mint_method = "/waddles.hub.internal.v1.IdentityService/MintEphemeralPseudonyms"
    disp_method = "/waddles.hub.internal.v1.IdentityService/ResolveDisplayNames"
    jwks_method = "/waddles.hub.internal.v1.ServiceAuthService/GetServiceJwks"

    async with grpc.aio.insecure_channel(addr) as channel:
        id_stub = identity_pb2_grpc.IdentityServiceStub(channel)
        auth_stub = service_auth_pb2_grpc.ServiceAuthServiceStub(channel)

        # 1. Bootstrap public RPC -> caller_class="bootstrap", status="OK"
        await auth_stub.GetServiceJwks(
            service_auth_pb2.GetServiceJwksRequest(), timeout=2.0
        )

        # 2. Missing token -> caller_class="unauthenticated", status="UNAUTHENTICATED"
        with pytest.raises(grpc.aio.AioRpcError):
            await id_stub.MintEphemeralPseudonyms(
                identity_pb2.MintEphemeralPseudonymsRequest(items=[]), timeout=2.0
            )

        # 3. Missing deadline -> caller_class="unauthenticated", status="INVALID_ARGUMENT"
        proc_tok = issuer.issue(PROCESS_ID, MINT_SCOPE)
        with pytest.raises(grpc.aio.AioRpcError):
            await id_stub.MintEphemeralPseudonyms(
                identity_pb2.MintEphemeralPseudonymsRequest(items=[]),
                metadata=(("authorization", f"Bearer {proc_tok}"),),
                timeout=None,
            )

        # 4. Authenticated svc-process (1st call reaches servicer -> UNAVAILABLE; 2nd -> RESOURCE_EXHAUSTED)
        req = identity_pb2.MintEphemeralPseudonymsRequest(
            items=[
                identity_pb2.MintEphemeralPseudonymRequest(
                    tenant_id="t1", platform="discord", platform_user_id="u1", handle="h"
                )
            ]
        )
        with pytest.raises(grpc.aio.AioRpcError) as e1:
            await id_stub.MintEphemeralPseudonyms(
                req, metadata=(("authorization", f"Bearer {proc_tok}"),), timeout=2.0
            )
        assert e1.value.code() == grpc.StatusCode.UNAVAILABLE
        with pytest.raises(grpc.aio.AioRpcError) as e2:
            await id_stub.MintEphemeralPseudonyms(
                req, metadata=(("authorization", f"Bearer {proc_tok}"),), timeout=2.0
            )
        assert e2.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED

        # 5. Authenticated svc-ingest -> caller_class="svc-ingest"
        ing_tok = issuer.issue(INGEST_ID, DISPLAY_SCOPE)
        with pytest.raises(grpc.aio.AioRpcError):
            await id_stub.ResolveDisplayNames(
                identity_pb2.ResolveDisplayNamesRequest(tenant_id="t1", uuids=["u1"]),
                metadata=(("authorization", f"Bearer {ing_tok}"),),
                timeout=2.0,
            )

        # 6. Unknown SPIFFE service -> bounded to caller_class="other" (no raw sub leaked)
        unk_tok = issuer.issue(UNKNOWN_SVC_ID, MINT_SCOPE)
        with pytest.raises(grpc.aio.AioRpcError):
            await id_stub.MintEphemeralPseudonyms(
                req, metadata=(("authorization", f"Bearer {unk_tok}"),), timeout=2.0
            )

    counts = _handled_counts(reader)
    assert counts[(jwks_method, "OK", "bootstrap")] == 1.0
    assert counts[(mint_method, "UNAUTHENTICATED", "unauthenticated")] == 1.0
    assert counts[(mint_method, "INVALID_ARGUMENT", "unauthenticated")] == 1.0
    assert counts[(mint_method, "UNAVAILABLE", "svc-process")] == 1.0
    assert counts[(mint_method, "RESOURCE_EXHAUSTED", "svc-process")] == 1.0
    assert counts[(disp_method, "UNAVAILABLE", "svc-ingest")] == 1.0
    assert counts[(mint_method, "UNAVAILABLE", "other")] == 1.0
    assert _latency_callers(reader) == {
        "bootstrap",
        "unauthenticated",
        "svc-process",
        "svc-ingest",
        "other",
    }
