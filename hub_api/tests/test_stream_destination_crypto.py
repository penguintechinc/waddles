"""`services/stream_destination_crypto.py` -- per-tenant relay-destination seal (seal_format 2).

Real primitives throughout (AES-256-GCM, HKDF via a real `TenantEnvelopeService` relay lineage
over in-memory key rows with the real platform KEK). Covers: round trip, AAD binding to
tenant/community/destination/field/version, tamper detection, fail-loud key unavailability, the
Python->Rust golden vector svc-streaming (WP3) must reproduce, OTel emission, and the regression
that no key, plaintext or ciphertext ever reaches captured logs.
"""

from __future__ import annotations

import json
import logging
import secrets
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from services.envelope.errors import TenantKeyUnavailableError
from services.envelope.kms_adapter import KmsProviderRegistry
from services.envelope.repository import PURPOSE_STREAM_RELAY
from services.envelope.service import TenantEnvelopeService
from services.stream_destination_crypto import (
    FIELD_SERVER_URL,
    FIELD_STREAM_KEY,
    SealBinding,
    StreamRelayCrypto,
    StreamRelayCryptoError,
    StreamRelayIntegrityError,
    StreamRelayKeyUnavailableError,
    build_aad,
    decode_wire,
    destination_aad,
    encode_wire,
    envelope_dek_version,
    open_envelope,
    open_legacy_secret,
    relay_crypto_from_config,
    seal_envelope,
)
from tests.envelope.fakes import CountingPlatformKek, FakeGate, InMemoryEnvelopeRepo

_FIXTURE = Path(__file__).parent / "fixtures" / "stream_relay_golden_vector.json"
_KEY = "live_SUPERSECRET_relay_key_9f2c"
_URL = "rtmps://live-api-s.facebook.com:443/rtmp/"
BINDING = SealBinding(
    tenant_id=7,
    tenant_uuid="11111111-1111-4111-8111-111111111111",
    community_uuid="22222222-2222-4222-8222-222222222222",
    destination_uuid="33333333-3333-4333-8333-333333333333",
)


class _Keys:
    """Fixed key source; `fail` makes it raise like a revoked/unreachable KMS."""

    def __init__(self, key: bytes = bytes(range(32)), *, fail: bool = False) -> None:
        """Hold the fixed key and the failure switch."""
        self.key = key
        self.fail = fail

    async def data_key(self, tenant_id: int, version: int | None = None) -> tuple[int, bytes]:
        """Return version 3 (or the requested one) with the fixed key, or raise."""
        if self.fail:
            raise TenantKeyUnavailableError("kms down", reason="kms_unavailable")
        return (version or 3), self.key


def _relay_service(repo: InMemoryEnvelopeRepo, kek: CountingPlatformKek) -> TenantEnvelopeService:
    """The production relay lineage: at-rest rows, `stream-relay` HKDF label."""
    return TenantEnvelopeService(
        keys=repo,
        configs=repo,
        registry=KmsProviderRegistry(),
        platform_kek=lambda: kek,
        gate=FakeGate(),
        lineage=PURPOSE_STREAM_RELAY,
    )


class TestEnvelope:
    """Byte-level contract shared with core/bundle_host_crypto/src/envelope.rs."""

    def test_aad_is_length_prefixed_and_version_last(self) -> None:
        assert build_aad(["ab", ""], 3) == (
            b"\x00\x00\x00\x02ab" + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x013"
        )
        # Delimiter-free: shifting bytes between parts changes the AAD.
        assert build_aad(["a", "bc"], 1) != build_aad(["ab", "c"], 1)

    def test_golden_vector_matches_the_committed_fixture(self) -> None:
        """WP3 (Rust) opens this fixture with `open_with_subkey` + `build_aad`; drift fails here."""
        vector = json.loads(_FIXTURE.read_text())
        key = bytes.fromhex(vector["subkey_hex"])
        aad = build_aad(vector["aad_parts"], vector["dek_version"])
        assert aad.hex() == vector["aad_hex"]
        envelope = seal_envelope(
            key,
            bytes.fromhex(vector["plaintext_hex"]),
            aad,
            vector["dek_version"],
            nonce=bytes.fromhex(vector["nonce_hex"]),
        )
        assert envelope.hex() == vector["envelope_hex"]
        assert encode_wire(envelope) == vector["wire"]
        assert open_envelope(key, envelope, aad) == bytes.fromhex(vector["plaintext_hex"])
        binding = SealBinding(7, *vector["aad_parts"][1:4])
        assert destination_aad(binding, vector["aad_parts"][4], vector["dek_version"]) == aad

    def test_header_is_validated(self) -> None:
        env = seal_envelope(bytes(32), b"x", b"a", 9)
        assert envelope_dek_version(env) == 9
        with pytest.raises(StreamRelayIntegrityError):
            envelope_dek_version(b"WPS" + env[3:])
        with pytest.raises(StreamRelayIntegrityError):
            envelope_dek_version(env[:4] + b"\x02" + env[5:])
        with pytest.raises(StreamRelayIntegrityError):
            envelope_dek_version(env[:20])
        with pytest.raises(StreamRelayIntegrityError):
            decode_wire("not base64 !!")

    @pytest.mark.parametrize("version", [0, -1, 2**32, True])
    def test_dek_version_bounds(self, version: int) -> None:
        with pytest.raises(StreamRelayCryptoError):
            seal_envelope(bytes(32), b"x", b"a", version)

    def test_bad_key_length_is_key_unavailable(self) -> None:
        with pytest.raises(StreamRelayKeyUnavailableError):
            seal_envelope(bytes(31), b"x", b"a", 1)


class TestSealOpen:
    """`StreamRelayCrypto` round trip and binding."""

    async def test_round_trip_both_fields(self) -> None:
        relay = StreamRelayCrypto(_Keys())
        sealed = await relay.seal(BINDING, server_url=_URL, stream_key=_KEY)
        assert sealed.dek_version == 3
        assert sealed.server_url_enc != sealed.stream_key_enc
        assert await relay.open(BINDING, field=FIELD_STREAM_KEY, wire=sealed.stream_key_enc) == _KEY
        assert await relay.open(BINDING, field=FIELD_SERVER_URL, wire=sealed.server_url_enc) == _URL

    async def test_fresh_nonce_per_seal(self) -> None:
        relay = StreamRelayCrypto(_Keys())
        a = await relay.seal(BINDING, server_url=_URL, stream_key=_KEY)
        b = await relay.seal(BINDING, server_url=_URL, stream_key=_KEY)
        assert a.stream_key_enc != b.stream_key_enc

    @pytest.mark.parametrize(
        "other",
        [
            SealBinding(7, BINDING.tenant_uuid, BINDING.community_uuid, BINDING.tenant_uuid),
            SealBinding(
                7, BINDING.community_uuid, BINDING.community_uuid, BINDING.destination_uuid
            ),
            SealBinding(7, BINDING.tenant_uuid, BINDING.tenant_uuid, BINDING.destination_uuid),
        ],
        ids=["other-destination", "other-tenant", "other-community"],
    )
    async def test_ciphertext_moved_to_another_row_fails(self, other: SealBinding) -> None:
        relay = StreamRelayCrypto(_Keys())
        sealed = await relay.seal(BINDING, server_url=_URL, stream_key=_KEY)
        with pytest.raises(StreamRelayIntegrityError):
            await relay.open(other, field=FIELD_STREAM_KEY, wire=sealed.stream_key_enc)

    async def test_field_swap_and_tamper_fail(self) -> None:
        relay = StreamRelayCrypto(_Keys())
        sealed = await relay.seal(BINDING, server_url=_URL, stream_key=_KEY)
        with pytest.raises(StreamRelayIntegrityError):
            await relay.open(BINDING, field=FIELD_STREAM_KEY, wire=sealed.server_url_enc)
        raw = bytearray(decode_wire(sealed.stream_key_enc))
        raw[-1] ^= 1
        with pytest.raises(StreamRelayIntegrityError):
            await relay.open(BINDING, field=FIELD_STREAM_KEY, wire=encode_wire(bytes(raw)))

    async def test_other_key_cannot_open(self) -> None:
        sealed = await StreamRelayCrypto(_Keys()).seal(BINDING, server_url=_URL, stream_key=_KEY)
        with pytest.raises(StreamRelayIntegrityError):
            await StreamRelayCrypto(_Keys(bytes(32))).open(
                BINDING, field=FIELD_STREAM_KEY, wire=sealed.stream_key_enc
            )

    async def test_unknown_field_and_non_uuid_binding_refused(self) -> None:
        with pytest.raises(StreamRelayCryptoError):
            destination_aad(BINDING, "rtmp_url", 1)
        with pytest.raises(StreamRelayCryptoError):
            destination_aad(SealBinding(7, "acme", BINDING.community_uuid, "x"), "stream_key", 1)

    async def test_key_unavailable_fails_loud_with_no_fallback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        relay = StreamRelayCrypto(_Keys(fail=True))
        with pytest.raises(StreamRelayKeyUnavailableError):
            await relay.seal(BINDING, server_url=_URL, stream_key=_KEY)
        failures = [r for r in caplog.records if r.getMessage() == "stream_relay.failed"]
        assert len(failures) == 1 and failures[0].levelno == logging.ERROR
        assert failures[0].__dict__["destination_uuid"] == BINDING.destination_uuid
        assert _KEY not in caplog.text


class TestRelayLineage:
    """The real relay `TenantEnvelopeService` lineage behind the sealer."""

    async def test_relay_subkey_is_hkdf_of_the_at_rest_dek_under_its_own_label(self) -> None:
        kek = CountingPlatformKek(secrets.token_bytes(32))
        repo = InMemoryEnvelopeRepo()
        at_rest = TenantEnvelopeService(
            keys=repo,
            configs=repo,
            registry=KmsProviderRegistry(),
            platform_kek=lambda: kek,
            gate=FakeGate(),
        )
        relay = _relay_service(repo, kek)
        v_at_rest, k_at_rest = await at_rest.data_key(7)
        v_relay, k_relay = await relay.data_key(7)
        # Same DEK row (no new key rows), disjoint subkeys.
        assert v_at_rest == v_relay == 1
        assert len(await repo.list_keys(7)) == 1
        assert k_relay != k_at_rest
        # Bundle-data key cannot open a relay-sealed destination.
        sealed = await StreamRelayCrypto(relay).seal(BINDING, server_url=_URL, stream_key=_KEY)
        with pytest.raises(StreamRelayIntegrityError):
            open_envelope(
                k_at_rest,
                decode_wire(sealed.stream_key_enc),
                destination_aad(BINDING, FIELD_STREAM_KEY, sealed.dek_version),
            )
        assert (
            await StreamRelayCrypto(relay).open(
                BINDING, field=FIELD_STREAM_KEY, wire=sealed.stream_key_enc
            )
            == _KEY
        )

    async def test_relay_key_matches_the_documented_derivation(self) -> None:
        """Pin the HKDF info string svc-streaming relies on (via the broker-issued key)."""
        dek = bytes(range(32))
        expected = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"waddles-envelope-v1",
            info=b"waddles-envelope-data-v1|tenant:7|lineage:stream-relay",
        ).derive(dek)
        from services.envelope.crypto import derive_data_subkey

        assert derive_data_subkey(dek, 7, lineage=PURPOSE_STREAM_RELAY) == expected
        assert derive_data_subkey(dek, 7) != expected


class TestNoSecretsInTelemetry:
    """REGRESSION: the raw relay key / stream key / URL never appear in logs or span attributes."""

    async def test_logs_and_spans_carry_no_secret_material(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import services.stream_destination_crypto as mod

        attributes: list[Any] = []

        class _Span:
            def __enter__(self) -> _Span:
                return self

            def __exit__(self, *exc: object) -> None:
                return None

            def set_attribute(self, key: str, value: Any) -> None:
                attributes.append((key, value))

        class _Tracer:
            def start_as_current_span(self, _name: str) -> _Span:
                return _Span()

        monkeypatch.setattr(mod, "_tracer", _Tracer())
        caplog.set_level(logging.DEBUG)
        keys = _Keys(secrets.token_bytes(32))
        relay = StreamRelayCrypto(keys)
        sealed = await relay.seal(BINDING, server_url=_URL, stream_key=_KEY)
        await relay.open(BINDING, field=FIELD_STREAM_KEY, wire=sealed.stream_key_enc)
        with pytest.raises(StreamRelayIntegrityError):
            await relay.open(BINDING, field=FIELD_SERVER_URL, wire=sealed.stream_key_enc)
        keys.fail = True
        with pytest.raises(StreamRelayKeyUnavailableError):
            await relay.seal(BINDING, server_url=_URL, stream_key=_KEY)

        examined = caplog.text + repr([r.__dict__ for r in caplog.records]) + repr(attributes)
        assert len(caplog.records) >= 3 and len(attributes) >= 6  # denominator: it really ran
        for secret in (
            _KEY,
            _URL,
            "SUPERSECRET",
            keys.key.hex(),
            repr(keys.key),
            sealed.stream_key_enc,
            sealed.server_url_enc,
        ):
            assert secret not in examined


def test_relay_crypto_from_config_is_none_when_unwired() -> None:
    assert relay_crypto_from_config({}) is None
    assert relay_crypto_from_config({"envelope_runtime": object()}) is None
    assert isinstance(relay_crypto_from_config({"stream_relay_keys": _Keys()}), StreamRelayCrypto)


def test_legacy_rows_open_for_hub_api_only_and_log_no_secret(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from services.platform_integrations_crypto import stream_destination_aad
    from services.provider_connections.vault import seal_secret

    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "11" * 32)
    caplog.set_level(logging.DEBUG)
    dest = BINDING.destination_uuid
    wire = seal_secret(_KEY, aad=stream_destination_aad(config_id=4, public_id=dest))
    assert open_legacy_secret(wire, config_id=4, public_id=dest) == _KEY
    assert "stream_relay.legacy_open" in caplog.text and _KEY not in caplog.text
    with pytest.raises(Exception, match="decrypt"):
        open_legacy_secret(wire, config_id=5, public_id=dest)
