"""Relay-destination policy: the feature flag, the per-tier destination cap and the SSRF guard.

One module so each rule has exactly one source of truth:

- **Flag** ``waddles.streaming.relay`` (PostHog, plain feature flag, default OFF; alpha turns it
  on through the ``FLAG_WADDLES_STREAMING_RELAY`` env baseline). OFF -> every destination route
  answers 403 ``FEATURE_DISABLED`` (kill-switch, not an upsell).
- **Cap** (owner decision 2026-12-03, paywall gates scale not features): a Free community may
  hold at most ``STREAM_RELAY_FREE_MAX_DESTINATIONS`` (default 3) ENABLED destinations; Premium
  is unlimited. Over the cap the NEW create/enable is refused with a 402 upsell body; existing
  rows are never stripped or disabled. Tier comes from the single community-tier resolver
  (``community_tier_service.resolve_effective_tier``, fails closed to Free). Every tier also has
  an absolute row ceiling (enabled or disabled, default 50 -> 409). The count + write run in ONE
  locked transaction (``stream_keys_service``), so concurrent creates cannot overshoot.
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
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlparse

from services.community_tier_service import TIER_NAME_PREMIUM, resolve_effective_tier
from services.errors import ApiError, bad_request, conflict

log = logging.getLogger(__name__)

FLAG_STREAMING_RELAY: Final[str] = "waddles.streaming.relay"
CAP_ERROR_CODE: Final[str] = "RELAY_DESTINATION_CAP_REACHED"
FEATURE_DISABLED_CODE: Final[str] = "FEATURE_DISABLED"
_DEFAULT_FREE_MAX: Final[int] = 3
_DEFAULT_TOTAL_MAX: Final[int] = 50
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


def _env_int(name: str, default: int) -> int:
    """A non-negative int from the environment; unparsable/negative fails loud (never uncaps)."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    value = int(raw)
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


def max_enabled_destinations(tier: str) -> int | None:
    """Max ENABLED destinations for a community tier; ``None`` = unlimited (Premium).

    The Free limit is deployment-configurable (``STREAM_RELAY_FREE_MAX_DESTINATIONS``, default 3).
    """
    if tier == TIER_NAME_PREMIUM:
        return None
    return _env_int("STREAM_RELAY_FREE_MAX_DESTINATIONS", _DEFAULT_FREE_MAX)


def max_total_destinations() -> int:
    """Absolute per-community row ceiling (enabled OR disabled), every tier -- abuse guard.

    Bounds stored rows so disabled destinations cannot pile up unbounded; deliberately far above
    any real relay fan-out so Premium stays effectively unlimited
    (``STREAM_RELAY_MAX_DESTINATIONS_PER_COMMUNITY``, default 50).
    """
    return _env_int("STREAM_RELAY_MAX_DESTINATIONS_PER_COMMUNITY", _DEFAULT_TOTAL_MAX)


@dataclass(slots=True, frozen=True)
class DestinationLimits:
    """Resolved caps for one community: tier name, enabled cap (None = unlimited), row ceiling."""

    tier: str
    max_enabled: int | None
    max_total: int
    community_uuid: str


async def resolve_destination_limits(
    async_dal: Any, dal: Any, *, tenant_id: int, community_id: int, community_uuid: str
) -> DestinationLimits:
    """Resolve the caps (awaits the tier resolver) BEFORE the locked count+write job starts."""
    tier = await resolve_effective_tier(async_dal, dal, tenant_id, community_id)
    return DestinationLimits(
        tier=tier,
        max_enabled=max_enabled_destinations(tier),
        max_total=max_total_destinations(),
        community_uuid=community_uuid,
    )


def check_total(limits: DestinationLimits, total_count: int) -> None:
    """409 when one more stored row would pass the absolute ceiling (sync; inside the lock)."""
    if total_count >= limits.max_total:
        raise conflict(f"At most {limits.max_total} destinations per community")


def check_enabled(limits: DestinationLimits, enabled_count: int) -> None:
    """402 upsell when one more ENABLED row would pass the tier cap (sync; inside the lock).

    ``enabled_count`` excludes the row being created/enabled. Never touches existing rows.
    """
    limit = limits.max_enabled
    if limit is None or enabled_count < limit:
        return
    log.info(
        "stream_destination_cap_blocked community_uuid=%s tier=%s limit=%d",
        limits.community_uuid,
        limits.tier,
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
            "currentTier": limits.tier,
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
