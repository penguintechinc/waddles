"""gRPC client from hub-api to svc-streaming's `RelayService` (relay-destination test).

Contract: `proto/waddles/streaming/internal/v1/relay.proto`. Same listener, mTLS material and
ES256 machine-JWT pattern as `services.calls_proxy.RoomsClient` (config from the shared
`STREAMING_RTC_GRPC_*` env via `RoomsClientConfig.from_env`); the per-call JWT carries the single
scope `streaming.relay:test`.

Fail closed: ANY failure to obtain a result -- target/mTLS not configured, no JWT issuer, an
unreachable/unimplemented/erroring service -- raises `RelayUnavailableError`, which the route
renders as 503. Nothing secret crosses the wire (svc-streaming opens the sealed row itself), and
the downstream `message` is never relayed: hub-api maps `result_code` to its own closed string,
so a misbehaving peer cannot inject a URL or key into a response or log.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

import grpc
from flask_core.service_jwt import ServiceJwtError, ServiceJwtIssuer, spiffe_id
from opentelemetry import metrics

# isort: split
import grpc_internal  # noqa: F401  (puts the generated pb/ tree on sys.path)

# isort: split
from waddles.streaming.internal.v1 import relay_pb2, relay_pb2_grpc

from services.calls_proxy import (
    API_VERSION,
    HUB_API_SERVICE,
    RoomsClientConfig,
    StreamingTargetNotConfiguredError,
)

logger = logging.getLogger(__name__)

SCOPE_RELAY_TEST: Final[str] = "streaming.relay:test"
_TOKEN_TTL_SECONDS: Final[int] = 60
_DEFAULT_TIMEOUT_SECONDS: Final[float] = 15.0

#: `TestDestinationResult` int code -> hub-api's own closed, key-free message.
RESULT_MESSAGES: Final[dict[int, str]] = {
    relay_pb2.TEST_DESTINATION_RESULT_OK: "Destination accepted the connection",
    relay_pb2.TEST_DESTINATION_RESULT_UNREACHABLE: "Destination host is unreachable",
    relay_pb2.TEST_DESTINATION_RESULT_AUTH_REJECTED: "Destination rejected the stream key",
    relay_pb2.TEST_DESTINATION_RESULT_KEY_UNAVAILABLE: "Relay key temporarily unavailable",
    relay_pb2.TEST_DESTINATION_RESULT_TIMEOUT: "Destination did not respond in time",
    relay_pb2.TEST_DESTINATION_RESULT_NOT_FOUND: "Destination not found",
    relay_pb2.TEST_DESTINATION_RESULT_BLOCKED: "Destination address is not allowed",
    relay_pb2.TEST_DESTINATION_RESULT_KEY_REENTRY_REQUIRED: "Re-enter the stream key",
}

_meter = metrics.get_meter("waddles.hub_api.stream_relay_client")
_test_results = _meter.create_counter(
    "waddles_stream_relay_test_total",
    description=(
        "hub-api -> svc-streaming TestDestination calls by outcome "
        "(closed label set: result code name or upstream failure class; no ids/URLs)."
    ),
)


class RelayUnavailableError(Exception):
    """svc-streaming's RelayService could not produce a result (rendered as 503)."""


@dataclass(slots=True, frozen=True)
class DestinationTestOutcome:
    """A destination test result: the int enum code and hub-api's closed message."""

    result_code: int
    message: str


IssuerProvider = Callable[[], ServiceJwtIssuer | None]


class RelayClient:
    """`RelayService` client; channel/config resolve lazily (injectable `stub` for tests)."""

    def __init__(
        self,
        *,
        issuer_provider: IssuerProvider | None = None,
        deployment_env: Callable[[], str] | None = None,
        stub: relay_pb2_grpc.RelayServiceStub | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        """Store lazy hooks; no connection is made until the first call."""
        self._issuer_provider = issuer_provider
        self._deployment_env = deployment_env or (lambda: os.getenv("DEPLOYMENT_ENV", "alpha"))
        self._stub = stub
        self._timeout = timeout_seconds

    def _get_stub(self) -> tuple[relay_pb2_grpc.RelayServiceStub, float]:
        """Build (once) the mTLS channel + stub; raises when the target is not configured."""
        if self._stub is None:
            config = RoomsClientConfig.from_env()
            creds = grpc.ssl_channel_credentials(
                root_certificates=config.ca_pem,
                private_key=config.client_key_pem,
                certificate_chain=config.client_cert_pem,
            )
            options = []
            if config.server_name:
                options.append(("grpc.ssl_target_name_override", config.server_name))
            channel = grpc.aio.secure_channel(config.target, creds, options=options)
            self._stub = relay_pb2_grpc.RelayServiceStub(channel)
            if self._timeout is None:
                self._timeout = config.timeout_seconds
        return self._stub, self._timeout or _DEFAULT_TIMEOUT_SECONDS

    def _token(self) -> str:
        """Mint hub-api's short-lived machine JWT for `streaming.relay:test`."""
        issuer = self._issuer_provider() if self._issuer_provider else None
        if issuer is None:
            raise RelayUnavailableError("service JWT issuer not configured")
        service_id = os.getenv("STREAMING_RTC_SERVICE_ID", "").strip() or spiffe_id(
            self._deployment_env(), HUB_API_SERVICE
        )
        return str(issuer.issue(service_id, SCOPE_RELAY_TEST, ttl_seconds=_TOKEN_TTL_SECONDS))

    @staticmethod
    def _fail(kind: str, exc: BaseException) -> RelayUnavailableError:
        """Log (class names only) + count one upstream failure and build the 503 error."""
        logger.error(
            "stream_relay_test_unavailable kind=%s error_type=%s", kind, type(exc).__name__
        )
        _test_results.add(1, {"outcome": kind})
        return RelayUnavailableError(kind)

    async def test_destination(
        self, *, community_uuid: str, destination_uuid: str
    ) -> DestinationTestOutcome:
        """Run `TestDestination`; any failure to get a result raises `RelayUnavailableError`."""
        try:
            stub, timeout = self._get_stub()
            token = self._token()
        except (StreamingTargetNotConfiguredError, OSError) as exc:
            raise self._fail("NOT_CONFIGURED", exc) from exc
        except (RelayUnavailableError, ServiceJwtError) as exc:
            raise self._fail("AUTH_NOT_CONFIGURED", exc) from exc
        request = relay_pb2.TestDestinationRequest(
            api_version=API_VERSION,
            community_uuid=community_uuid,
            destination_uuid=destination_uuid,
        )
        try:
            response = await stub.TestDestination(
                request, timeout=timeout, metadata=(("authorization", f"Bearer {token}"),)
            )
        except grpc.aio.AioRpcError as exc:
            raise self._fail(exc.code().name, exc) from exc
        code = int(response.result_code)
        message = RESULT_MESSAGES.get(code)
        if message is None:  # UNSPECIFIED or a code this hub-api build does not know
            raise self._fail("UNKNOWN_RESULT", ValueError("unknown result_code"))
        _test_results.add(1, {"outcome": relay_pb2.TestDestinationResult.Name(code)})
        return DestinationTestOutcome(result_code=code, message=message)
