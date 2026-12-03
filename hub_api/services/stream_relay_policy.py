"""Relay-destination policy: the feature flag, the per-tier destination cap and the SSRF guard.

One module so each rule has exactly one source of truth:

- **Flag** ``waddles.streaming.relay`` (PostHog, plain feature flag, default OFF; alpha turns it
  on through the ``FLAG_WADDLES_STREAMING_RELAY`` env baseline). OFF -> every destination route
  answers 403 ``FEATURE_DISABLED`` (kill-switch, not an upsell).
- **Cap** (owner decision 2026-12-03, paywall gates scale not features): a Free community may
  hold at most ``STREAM_RELAY_FREE_MAX_DESTINATIONS`` (default 3) ENABLED destinations; Premium
  is unlimited. Over the cap the NEW create/enable is refused with a 402 upsell body; existing
  rows are never stripped or disabled. Tier comes from the single community-tier resolver
  (``community_tier_service.resolve_effective_tier``, fails closed to Free).
- **SSRF guard** for owner-entered server URLs: ``rtmp://`` / ``rtmps://`` only, and the host
  (IP literal or every address it resolves to) must be a globally routable address -- private,
  loopback, link-local, CGNAT/cluster ranges, reserved and cluster-internal DNS names are refused.
  svc-streaming re-checks at dial time (DNS rebinding); this is the write-time gate.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
from typing import Any, Final
from urllib.parse import urlparse

from flask_core.feature_flags import feature_enabled

from services.community_tier_service import TIER_NAME_PREMIUM, resolve_effective_tier
from services.errors import ApiError, bad_request

log = logging.getLogger(__name__)

FLAG_STREAMING_RELAY: Final[str] = "waddles.streaming.relay"
CAP_ERROR_CODE: Final[str] = "RELAY_DESTINATION_CAP_REACHED"
FEATURE_DISABLED_CODE: Final[str] = "FEATURE_DISABLED"
_DEFAULT_FREE_MAX: Final[int] = 3
RELAY_SCHEMES: Final[tuple[str, ...]] = ("rtmp", "rtmps")
#: Host names that never leave the cluster/host, whatever they resolve to.
_BLOCKED_HOSTS: Final[frozenset[str]] = frozenset(
    {"localhost", "metadata.google.internal", "kubernetes", "kubernetes.default"}
)
_BLOCKED_SUFFIXES: Final[tuple[str, ...]] = (
    ".localhost",
    ".local",
    ".internal",
    ".svc",
    ".cluster.local",
    ".svc.cluster.local",
    ".home.arpa",
)


async def require_relay_enabled(tenant_slug: str) -> None:
    """Raise 403 ``FEATURE_DISABLED`` unless the relay flag is ON for the caller's tenant."""
    if not await feature_enabled(FLAG_STREAMING_RELAY, tenant=tenant_slug):
        raise ApiError("Stream relay destinations are not enabled", 403, FEATURE_DISABLED_CODE)


def max_enabled_destinations(tier: str) -> int | None:
    """Max ENABLED destinations for a community tier; ``None`` = unlimited (Premium).

    The Free limit is deployment-configurable (``STREAM_RELAY_FREE_MAX_DESTINATIONS``, default 3);
    an unparsable or negative value fails loud rather than silently lifting the cap.
    """
    if tier == TIER_NAME_PREMIUM:
        return None
    raw = os.getenv("STREAM_RELAY_FREE_MAX_DESTINATIONS", "").strip()
    if not raw:
        return _DEFAULT_FREE_MAX
    value = int(raw)
    if value < 0:
        raise ValueError("STREAM_RELAY_FREE_MAX_DESTINATIONS must be >= 0")
    return value


async def enforce_destination_cap(
    async_dal: Any,
    dal: Any,
    *,
    tenant_id: int,
    community_id: int,
    community_uuid: str,
    enabled_count: int,
) -> None:
    """Refuse (402 upsell) one more ENABLED destination when the community is at its tier cap.

    ``enabled_count`` is the community's current enabled-destination count, excluding the row
    being created/enabled. Never touches existing rows.
    """
    tier = await resolve_effective_tier(async_dal, dal, tenant_id, community_id)
    limit = max_enabled_destinations(tier)
    if limit is None or enabled_count < limit:
        return
    log.info(
        "stream_destination_cap_blocked community_uuid=%s tier=%s limit=%d",
        community_uuid,
        tier,
        limit,
    )
    raise ApiError(
        message=(
            f"Free communities can relay to at most {limit} enabled destinations. "
            "Upgrade the community to Premium for unlimited destinations."
        ),
        status_code=402,
        code=CAP_ERROR_CODE,
        details={
            "cap": "stream_relay_destinations",
            "limit": limit,
            "currentTier": tier,
            "requiredTier": TIER_NAME_PREMIUM,
            "upgrade": True,
        },
    )


_NAT64_NETS: Final[tuple[ipaddress.IPv6Network, ...]] = (
    ipaddress.IPv6Network("64:ff9b::/96"),  # RFC 6052 well-known prefix
    ipaddress.IPv6Network("64:ff9b:1::/48"),  # RFC 8215 local-use prefix
)
_IPV4_COMPAT_NET: Final[ipaddress.IPv6Network] = ipaddress.IPv6Network("::/96")


def _ipv4_global(ip: ipaddress.IPv4Address) -> bool:
    """A globally routable, non-multicast IPv4 address."""
    return ip.is_global and not ip.is_multicast


def _ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Only globally routable unicast addresses, including any IPv4 embedded in an IPv6 form.

    Python's `is_global` is True for NAT64 (`64:ff9b::/96`), so `64:ff9b::a9fe:a9fe` (=
    169.254.169.254) would pass a naive check. Every IPv4-carrying IPv6 form is unwrapped and the
    embedded IPv4 judged: IPv4-mapped, NAT64 (both prefixes, last 32 bits), Teredo (server AND
    client), 6to4. IPv4-compatible `::/96` (incl. `::`) is refused outright.
    """
    if isinstance(ip, ipaddress.IPv4Address):
        return _ipv4_global(ip)
    if ip in _IPV4_COMPAT_NET:
        return False
    if ip.ipv4_mapped is not None:
        return _ipv4_global(ip.ipv4_mapped)
    if any(ip in net for net in _NAT64_NETS):
        return _ipv4_global(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if ip.teredo is not None:
        server, client = ip.teredo
        return _ipv4_global(server) and _ipv4_global(client)
    if ip.sixtofour is not None:
        return _ipv4_global(ip.sixtofour)
    return ip.is_global and not ip.is_multicast


def _resolve_sync(hostname: str) -> list[str]:
    """Blocking resolution of every address for ``hostname`` (run via ``asyncio.to_thread``)."""
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError as exc:
        raise bad_request("Destination host could not be resolved") from exc
    return [str(info[4][0]) for info in infos]


async def validate_relay_url(url: str) -> None:
    """SSRF guard for a destination server URL; raises 400 with a constant, URL-free message."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in RELAY_SCHEMES or not parsed.hostname:
        raise bad_request("Destination URL must be rtmp:// or rtmps:// with a host")
    if parsed.username or parsed.password:
        raise bad_request("Destination URL must not carry credentials; use stream_key")
    host = parsed.hostname.lower().rstrip(".")
    single_label = "." not in host and ":" not in host  # bare in-cluster Service names
    if host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_SUFFIXES) or single_label:
        raise bad_request("Destination host is not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    addresses = (
        [str(literal)] if literal is not None else await asyncio.to_thread(_resolve_sync, host)
    )
    if not addresses:
        raise bad_request("Destination host could not be resolved")
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(raw.split("%", 1)[0])
        except ValueError:
            raise bad_request("Destination host is not allowed") from None
        if not _ip_allowed(ip):
            raise bad_request("Destination host resolves to a disallowed network address")
