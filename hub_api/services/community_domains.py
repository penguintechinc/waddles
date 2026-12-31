"""Custom domain management and DNS TXT ownership verification.

Schema: `community_domains` (`config/postgres/migrations/004_add_missing_tables.sql`).
DNS verification uses a bounded, pure-stdlib RFC 1035 TXT resolver reading
`/etc/resolv.conf` (UDP with TCP fallback when truncated) so hub-api needs no new
third-party dependency; tests inject a fake `TxtResolver` callable. Verification
never reports `verified=True` on lookup failure, timeout, or token mismatch.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import secrets
import socket
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from services.errors import bad_request, conflict, not_found
from services.schema import bind_community_domains_table

logger = logging.getLogger(__name__)

VERIFICATION_PREFIX: Final = "_waddles-verify"
TOKEN_PREFIX: Final = "waddles-verify="  # noqa: S105 - DNS TXT label prefix, not a secret
DNS_TIMEOUT_SECONDS: Final = 3.0
_MAX_DNS_POINTER_HOPS: Final = 16
_DNS_TYPE_TXT: Final = 16
_DNS_CLASS_IN: Final = 1
_DNS_PORT: Final = 53
_DNS_FLAG_TC: Final = 0x0200
_DNS_FLAG_RD: Final = 0x0100
_DNS_RCODE_MASK: Final = 0x000F
_DOMAIN_LABEL_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

TxtResolver = Callable[[str], Awaitable[list[str]]]


class DnsLookupError(Exception):
    """Raised when a DNS TXT lookup cannot complete cleanly (timeout, network, malformed)."""


@dataclass(slots=True, frozen=True)
class CommunityDomainDTO:
    """Wire DTO for a `community_domains` row (`id` scoped to its community)."""

    id: int
    communityId: str
    domain: str
    isVerified: bool
    verificationToken: str | None
    verificationHost: str
    verifiedAt: str | None
    createdAt: str | None


@dataclass(slots=True, frozen=True)
class DomainVerificationResult:
    """Outcome of one DNS TXT verification attempt."""

    verified: bool
    message: str
    domain: CommunityDomainDTO


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def normalize_and_validate_domain(raw: str) -> str:
    """Validate and normalize a custom domain hostname (rejects IPs, URLs, wildcards)."""
    candidate = (raw or "").strip().lower().rstrip(".")
    if not candidate:
        raise bad_request("Domain is required")
    if "://" in candidate or "/" in candidate or ":" in candidate or "*" in candidate:
        raise bad_request("Enter a bare hostname such as community.example.com")
    if len(candidate) > 253:
        raise bad_request("Domain name exceeds 253 characters")
    if candidate == "localhost" or candidate.endswith(".localhost"):
        raise bad_request("localhost is not allowed as a custom domain")
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        pass
    else:
        raise bad_request("IP addresses are not allowed as custom domains")
    labels = candidate.split(".")
    if len(labels) < 2:
        raise bad_request("Domain must include a top-level domain (for example example.com)")
    for label in labels:
        if not _DOMAIN_LABEL_RE.fullmatch(label):
            raise bad_request(f"Invalid domain label: {label!r}")
    return candidate


def verification_host(domain: str) -> str:
    """Return the TXT verification hostname (`_waddles-verify.<domain>`)."""
    return f"{VERIFICATION_PREFIX}.{domain}"


def generate_verification_token() -> str:
    """Mint a fresh unpredictable TXT verification value."""
    return f"{TOKEN_PREFIX}{secrets.token_urlsafe(24)}"


def _read_nameservers(resolv_path: Path = Path("/etc/resolv.conf")) -> list[str]:
    """Read configured DNS resolver IPs from `/etc/resolv.conf`."""
    servers: list[str] = []
    try:
        content = resolv_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DnsLookupError(
            f"Unable to read resolver configuration: {type(exc).__name__}"
        ) from exc
    for line in content.splitlines():
        stripped = line.split("#", 1)[0].split(";", 1)[0].strip()
        if not stripped.startswith("nameserver "):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            continue
        addr = parts[1]
        try:
            ipaddress.ip_address(addr)
        except ValueError:
            continue
        servers.append(addr)
    if not servers:
        raise DnsLookupError("No DNS nameserver configured")
    return servers


def _encode_qname(host: str) -> bytes:
    """Encode a dotted hostname in RFC 1035 wire label format."""
    parts = host.rstrip(".").split(".")
    out = bytearray()
    for part in parts:
        raw = part.encode("ascii")
        if not (1 <= len(raw) <= 63):
            raise DnsLookupError("Invalid DNS query label length")
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def _skip_dns_name(packet: bytes, offset: int) -> int:
    """Advance `offset` past an RFC 1035 name (handles compression pointers safely)."""
    jumps = 0
    size = len(packet)
    while offset < size:
        length = packet[offset]
        if length == 0:
            return offset + 1
        if (length & 0xC0) == 0xC0:
            if offset + 1 >= size:
                raise DnsLookupError("Truncated DNS compression pointer")
            jumps += 1
            if jumps > _MAX_DNS_POINTER_HOPS:
                raise DnsLookupError("DNS compression pointer loop")
            return offset + 2
        if (length & 0xC0) != 0:
            raise DnsLookupError("Invalid DNS label flag")
        offset += 1 + length
    raise DnsLookupError("Truncated DNS name")


def parse_txt_response(packet: bytes, expected_txid: int) -> tuple[bool, list[str]]:
    """Parse an RFC 1035 DNS response; returns `(truncated, txt_records)`."""
    if len(packet) < 12:
        raise DnsLookupError("Truncated DNS header")
    txid, flags, qdcount, ancount, _nscount, _arcount = struct.unpack("!HHHHHH", packet[:12])
    if txid != expected_txid:
        raise DnsLookupError("DNS transaction ID mismatch")
    truncated = bool(flags & _DNS_FLAG_TC)
    rcode = flags & _DNS_RCODE_MASK
    if rcode == 3:  # NXDOMAIN
        return truncated, []
    if rcode != 0:
        raise DnsLookupError(f"DNS server returned error code {rcode}")

    offset = 12
    for _ in range(qdcount):
        offset = _skip_dns_name(packet, offset)
        if offset + 4 > len(packet):
            raise DnsLookupError("Truncated DNS question")
        offset += 4

    records: list[str] = []
    for _ in range(ancount):
        offset = _skip_dns_name(packet, offset)
        if offset + 10 > len(packet):
            raise DnsLookupError("Truncated DNS answer header")
        rtype, rclass, _ttl, rdlength = struct.unpack("!HHIH", packet[offset : offset + 10])
        offset += 10
        rdata_end = offset + rdlength
        if rdata_end > len(packet):
            raise DnsLookupError("Truncated DNS answer data")
        if rtype == _DNS_TYPE_TXT and rclass == _DNS_CLASS_IN:
            chunks: list[bytes] = []
            cursor = offset
            while cursor < rdata_end:
                chunk_len = packet[cursor]
                cursor += 1
                if cursor + chunk_len > rdata_end:
                    raise DnsLookupError("Truncated TXT string chunk")
                chunks.append(packet[cursor : cursor + chunk_len])
                cursor += chunk_len
            records.append(b"".join(chunks).decode("utf-8", errors="replace"))
        offset = rdata_end
    return truncated, records


def _build_txt_query(host: str) -> tuple[int, bytes]:
    txid = secrets.randbelow(65535)
    header = struct.pack("!HHHHHH", txid, _DNS_FLAG_RD, 1, 0, 0, 0)
    question = _encode_qname(host) + struct.pack("!HH", _DNS_TYPE_TXT, _DNS_CLASS_IN)
    return txid, header + question


def _query_udp_or_tcp(server: str, host: str, timeout: float) -> list[str]:
    txid, query = _build_txt_query(host)
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(query, (server, _DNS_PORT))
        resp, _ = sock.recvfrom(4096)
    truncated, records = parse_txt_response(resp, txid)
    if not truncated:
        return records
    with socket.create_connection((server, _DNS_PORT), timeout=timeout) as tcp:
        tcp.settimeout(timeout)
        tcp.sendall(struct.pack("!H", len(query)) + query)
        length_bytes = _recv_exact(tcp, 2)
        (msg_len,) = struct.unpack("!H", length_bytes)
        tcp_resp = _recv_exact(tcp, msg_len)
    _, tcp_records = parse_txt_response(tcp_resp, txid)
    return tcp_records


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise DnsLookupError("DNS TCP connection closed early")
        buf.extend(chunk)
    return bytes(buf)


async def resolve_txt_records(host: str, *, dns_timeout: float = DNS_TIMEOUT_SECONDS) -> list[str]:
    """Resolve TXT records for `host` via system resolvers with bounded timeout."""
    servers = _read_nameservers()
    last_error: Exception | None = None
    for server in servers:
        try:
            async with asyncio.timeout(dns_timeout + 0.5):
                return await asyncio.to_thread(_query_udp_or_tcp, server, host, dns_timeout)
        except (TimeoutError, OSError, DnsLookupError) as exc:
            last_error = exc
            logger.warning(
                "domain_dns_lookup_failed server_family=%s error_type=%s",
                "ipv6" if ":" in server else "ipv4",
                type(exc).__name__,
            )
    raise DnsLookupError(f"DNS lookup failed ({type(last_error).__name__})")


def _to_dto(row: Any, public_community_id: str) -> CommunityDomainDTO:
    domain = str(row.domain)
    return CommunityDomainDTO(
        id=int(row.id),
        communityId=public_community_id,
        domain=domain,
        isVerified=bool(row.is_verified),
        verificationToken=row.verification_token,
        verificationHost=verification_host(domain),
        verifiedAt=_iso(row.verified_at),
        createdAt=_iso(row.created_at),
    )


def _list_domains_sync(dal: Any, community_id: int) -> list[Any]:
    bind_community_domains_table(dal)
    rows = dal(dal.community_domains.community_id == community_id).select(
        orderby=dal.community_domains.created_at | dal.community_domains.id
    )
    return list(rows)


async def list_domains(
    dal: Any, *, community_id: int, public_community_id: str
) -> list[CommunityDomainDTO]:
    """List every custom domain registered to `community_id`."""
    rows = await asyncio.to_thread(_list_domains_sync, dal, community_id)
    return [_to_dto(row, public_community_id) for row in rows]


def _add_domain_sync(dal: Any, community_id: int, domain: str, token: str) -> Any:
    bind_community_domains_table(dal)
    existing = (
        dal(
            (dal.community_domains.community_id == community_id)
            & (dal.community_domains.domain == domain)
        )
        .select()
        .first()
    )
    if existing is not None:
        raise conflict("This domain is already configured for this community")
    now = datetime.now(UTC)
    new_id = dal.community_domains.insert(
        community_id=community_id,
        domain=domain,
        is_verified=False,
        verification_token=token,
        verified_at=None,
        created_at=now,
    )
    dal.commit()
    return dal.community_domains[new_id]


async def add_domain(
    dal: Any, *, community_id: int, public_community_id: str, raw_domain: str
) -> CommunityDomainDTO:
    """Validate and insert a pending custom domain with a fresh TXT verification token."""
    domain = normalize_and_validate_domain(raw_domain)
    token = generate_verification_token()
    row = await asyncio.to_thread(_add_domain_sync, dal, community_id, domain, token)
    return _to_dto(row, public_community_id)


def _get_domain_sync(dal: Any, community_id: int, domain_id: int) -> Any:
    bind_community_domains_table(dal)
    return (
        dal(
            (dal.community_domains.id == domain_id)
            & (dal.community_domains.community_id == community_id)
        )
        .select()
        .first()
    )


def _mark_verified_sync(dal: Any, domain_id: int, community_id: int) -> Any:
    now = datetime.now(UTC)
    dal(
        (dal.community_domains.id == domain_id)
        & (dal.community_domains.community_id == community_id)
    ).update(is_verified=True, verified_at=now)
    dal.commit()
    return dal.community_domains[domain_id]


async def verify_domain(
    dal: Any,
    *,
    community_id: int,
    public_community_id: str,
    domain_id: int,
    resolver: TxtResolver | None = None,
) -> DomainVerificationResult:
    """Verify domain ownership via `_waddles-verify.<domain>` TXT lookup (never faked)."""
    row = await asyncio.to_thread(_get_domain_sync, dal, community_id, domain_id)
    if row is None:
        raise not_found("Domain not found")
    if bool(row.is_verified):
        return DomainVerificationResult(
            verified=True,
            message="Domain is already verified",
            domain=_to_dto(row, public_community_id),
        )
    expected = str(row.verification_token or "").strip()
    if not expected:
        raise bad_request("Domain has no verification token; remove and re-add it")
    lookup_host = verification_host(str(row.domain))
    txt_resolver = resolver or resolve_txt_records
    try:
        values = await txt_resolver(lookup_host)
    except DnsLookupError as exc:
        logger.warning(
            "domain_verify_dns_error community_id=%s domain_id=%s error_type=%s",
            community_id,
            domain_id,
            type(exc).__name__,
        )
        return DomainVerificationResult(
            verified=False,
            message=f"DNS TXT lookup failed for {lookup_host}: {exc}",
            domain=_to_dto(row, public_community_id),
        )
    matched = any(v.strip() == expected for v in values)
    if not matched:
        return DomainVerificationResult(
            verified=False,
            message=f"TXT record matching verification token not found at {lookup_host}",
            domain=_to_dto(row, public_community_id),
        )
    updated = await asyncio.to_thread(_mark_verified_sync, dal, domain_id, community_id)
    return DomainVerificationResult(
        verified=True,
        message="Domain verified successfully",
        domain=_to_dto(updated, public_community_id),
    )


def _delete_domain_sync(dal: Any, community_id: int, domain_id: int) -> bool:
    bind_community_domains_table(dal)
    deleted = int(
        dal(
            (dal.community_domains.id == domain_id)
            & (dal.community_domains.community_id == community_id)
        ).delete()
    )
    dal.commit()
    return deleted > 0


async def delete_domain(dal: Any, *, community_id: int, domain_id: int) -> None:
    """Remove a domain belonging to `community_id` (404 when absent or foreign)."""
    deleted = await asyncio.to_thread(_delete_domain_sync, dal, community_id, domain_id)
    if not deleted:
        raise not_found("Domain not found")
