"""Structured RTMP/RTMPS ingest-server preset catalog for live relay destinations.

Provides curated, OBS-style server presets for Twitch, YouTube, Facebook Live, Kick, and Custom:

- **Twitch**: fetches live PoPs from ``https://ingest.twitch.tv/ingests`` through the shared SSRF
  guard (``services.url_guard.validate_outbound_url``), caches them for 1 hour in memory, strips
  ``/{stream_key}``, and upgrades verified ``*.contribute.live-video.net`` / ``live.twitch.tv``
  endpoints to RTMPS on port 443. On any network, parse, or validation failure it falls back
  loudly (warning logged, ``source="fallback"``) to a static regional RTMPS PoP catalog.
- **YouTube**: primary & backup RTMPS/RTMP ingest servers (supports OAuth autofill).
- **Facebook Live**: primary & alternate RTMPS ingest servers.
- **Kick**: ``endpoint_mode="template_manual"`` because Kick assigns per-account Amazon IVS
  ingest URLs; exposes the placeholder RTMPS format plus the Creator Dashboard help URL.
- **Custom**: free-form ``rtmp://`` / ``rtmps://`` entry.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlparse

import httpx

from services.errors import ApiError
from services.stream_destination_crypto import PLATFORM_CODES
from services.url_guard import validate_outbound_url

logger = logging.getLogger(__name__)

TWITCH_INGESTS_URL: Final[str] = "https://ingest.twitch.tv/ingests"
CACHE_TTL_SECONDS: Final[float] = 3600.0
_FETCH_TIMEOUT: Final[httpx.Timeout] = httpx.Timeout(5.0, connect=3.0)
_MAX_RESPONSE_BYTES: Final[int] = 262_144
_TWITCH_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:live\.twitch\.tv|[a-z0-9-]+\.contribute\.live-video\.net)$"
)

#: Swappable HTTP transport for unit tests (keeps SSRF guard + parser running for real).
_transport: httpx.AsyncBaseTransport | None = None

_twitch_cache: tuple[float, list[IngestServerDTO]] | None = None


@dataclass(slots=True, frozen=True)
class IngestServerDTO:
    """One selectable ingest endpoint (never contains a stream key)."""

    id: str
    label: str
    region: str
    url: str
    recommended: bool = False
    protocol: str = "rtmps"


@dataclass(slots=True, frozen=True)
class StreamPlatformPresetDTO:
    """Preset descriptor for one destination platform."""

    platform: str
    platform_code: int
    display_name: str
    endpoint_mode: str
    oauth_autofill_supported: bool
    oauth_configured: bool
    recommended_url: str | None
    url_placeholder: str
    help_url: str | None
    notes: str | None
    source: str
    servers: list[IngestServerDTO]


_TWITCH_FALLBACK_SERVERS: Final[tuple[IngestServerDTO, ...]] = (
    IngestServerDTO(
        id="twitch-auto",
        label="Auto (Global Default)",
        region="Global",
        url="rtmps://live.twitch.tv:443/app",
        recommended=True,
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-us-east-iad",
        label="US East: Ashburn, VA",
        region="US East",
        url="rtmps://iad05.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-us-east-ord",
        label="US Central: Chicago, IL",
        region="US Central",
        url="rtmps://ord03.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-us-central-dfw",
        label="US Central: Dallas, TX",
        region="US Central",
        url="rtmps://dfw01.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-us-west-lax",
        label="US West: Los Angeles, CA",
        region="US West",
        url="rtmps://lax01.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-us-west-sea",
        label="US West: Seattle, WA",
        region="US West",
        url="rtmps://sea02.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-eu-fra",
        label="Europe: Frankfurt, Germany",
        region="Europe",
        url="rtmps://fra05.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-eu-lhr",
        label="Europe: London, UK",
        region="Europe",
        url="rtmps://lhr08.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-eu-ams",
        label="Europe: Amsterdam, NL",
        region="Europe",
        url="rtmps://ams03.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-apac-tyo",
        label="Asia: Tokyo, Japan",
        region="Asia",
        url="rtmps://tyo05.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-apac-sin",
        label="Asia: Singapore",
        region="Asia",
        url="rtmps://sin01.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-apac-syd",
        label="Australia: Sydney",
        region="Australia",
        url="rtmps://syd01.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="twitch-sa-sao",
        label="South America: Sao Paulo, Brazil",
        region="South America",
        url="rtmps://sao01.contribute.live-video.net:443/app",
        protocol="rtmps",
    ),
)

_YOUTUBE_SERVERS: Final[tuple[IngestServerDTO, ...]] = (
    IngestServerDTO(
        id="youtube-primary-rtmps",
        label="Primary YouTube Ingest (RTMPS)",
        region="Global",
        url="rtmps://a.rtmps.youtube.com:443/live2",
        recommended=True,
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="youtube-backup-rtmps",
        label="Backup YouTube Ingest (RTMPS)",
        region="Global",
        url="rtmps://b.rtmps.youtube.com:443/live2?backup=1",
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="youtube-primary-rtmp",
        label="Primary YouTube Ingest (RTMP)",
        region="Global",
        url="rtmp://a.rtmp.youtube.com/live2",
        protocol="rtmp",
    ),
    IngestServerDTO(
        id="youtube-backup-rtmp",
        label="Backup YouTube Ingest (RTMP)",
        region="Global",
        url="rtmp://b.rtmp.youtube.com/live2?backup=1",
        protocol="rtmp",
    ),
)

_FACEBOOK_SERVERS: Final[tuple[IngestServerDTO, ...]] = (
    IngestServerDTO(
        id="facebook-primary-rtmps",
        label="Primary Facebook Live (RTMPS)",
        region="Global",
        url="rtmps://live-api-s.facebook.com:443/rtmp/",
        recommended=True,
        protocol="rtmps",
    ),
    IngestServerDTO(
        id="facebook-alt-rtmps",
        label="Alternate Facebook Live (RTMPS)",
        region="Global",
        url="rtmps://rtmp-api.facebook.com:443/rtmp/",
        protocol="rtmps",
    ),
)


def clear_presets_cache() -> None:
    """Clear the cached Twitch ingest list (tests and explicit refreshes)."""
    global _twitch_cache
    _twitch_cache = None


def _normalize_twitch_url(raw_template: str) -> str | None:
    """Strip ``/{stream_key}`` and normalize an allowed Twitch host to RTMPS port 443."""
    cleaned = raw_template.strip().replace("/{stream_key}", "").rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("rtmp", "rtmps"):
        return None
    host = (parsed.hostname or "").lower()
    if not _TWITCH_HOST_RE.fullmatch(host):
        return None
    path = parsed.path if parsed.path.startswith("/app") else "/app"
    return f"rtmps://{host}:443{path}"


def _parse_twitch_ingests(payload: object) -> list[IngestServerDTO]:
    """Parse Twitch's ``/ingests`` JSON payload into validated RTMPS server entries."""
    if not isinstance(payload, dict):
        return []
    raw_items = payload.get("ingests")
    if not isinstance(raw_items, list):
        return []
    servers: list[IngestServerDTO] = []
    seen_urls: set[str] = set()
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        if item.get("availability") == 0:
            continue
        raw_url = item.get("url_template")
        raw_name = item.get("name")
        if not isinstance(raw_url, str) or not isinstance(raw_name, str):
            continue
        url = _normalize_twitch_url(raw_url)
        if url is None or url in seen_urls:
            continue
        seen_urls.add(url)
        label = raw_name.strip() or f"Twitch PoP {idx + 1}"
        region = label.split(":", 1)[0].strip() if ":" in label else "Global"
        slug_raw = item.get("_id")
        server_id = f"twitch-{slug_raw}" if isinstance(slug_raw, int) else f"twitch-{idx}"
        servers.append(
            IngestServerDTO(
                id=server_id,
                label=label,
                region=region,
                url=url,
                recommended=item.get("default") is True,
                protocol="rtmps",
            )
        )
    if servers and not any(s.recommended for s in servers):
        first = servers[0]
        servers[0] = IngestServerDTO(
            id=first.id,
            label=first.label,
            region=first.region,
            url=first.url,
            recommended=True,
            protocol=first.protocol,
        )
    return servers


async def fetch_twitch_servers() -> tuple[list[IngestServerDTO], str]:
    """Return ``(servers, source)`` with a 1-hour TTL cache and static RTMPS fallback."""
    global _twitch_cache
    now = time.monotonic()
    if _twitch_cache is not None:
        expires_at, cached_servers = _twitch_cache
        if now < expires_at and cached_servers:
            return list(cached_servers), "live"

    try:
        await validate_outbound_url(TWITCH_INGESTS_URL, allowed_schemes=("https",))
        async with httpx.AsyncClient(
            timeout=_FETCH_TIMEOUT, transport=_transport, follow_redirects=False
        ) as client:
            response = await client.get(
                TWITCH_INGESTS_URL,
                headers={"Accept": "application/json"},
            )
        if response.status_code != 200 or len(response.content) > _MAX_RESPONSE_BYTES:
            raise RuntimeError(f"unexpected HTTP status {response.status_code}")
        parsed = _parse_twitch_ingests(response.json())
        if not parsed:
            raise RuntimeError("no valid Twitch ingest servers returned")
    except (ApiError, httpx.HTTPError, ValueError, RuntimeError) as exc:
        logger.warning("stream_presets.twitch_fetch_fallback reason=%s", type(exc).__name__)
        return list(_TWITCH_FALLBACK_SERVERS), "fallback"

    _twitch_cache = (now + CACHE_TTL_SECONDS, parsed)
    return list(parsed), "live"


async def get_stream_presets(
    *,
    twitch_oauth_configured: bool,
    youtube_oauth_configured: bool,
) -> list[StreamPlatformPresetDTO]:
    """Return the full ordered catalog of streaming destination presets."""
    twitch_servers, twitch_source = await fetch_twitch_servers()
    twitch_default = next(
        (s.url for s in twitch_servers if s.recommended),
        twitch_servers[0].url if twitch_servers else "rtmps://live.twitch.tv:443/app",
    )
    return [
        StreamPlatformPresetDTO(
            platform="twitch",
            platform_code=PLATFORM_CODES["twitch"],
            display_name="Twitch",
            endpoint_mode="catalog",
            oauth_autofill_supported=True,
            oauth_configured=twitch_oauth_configured,
            recommended_url=twitch_default,
            url_placeholder="rtmps://live.twitch.tv:443/app",
            help_url="https://dashboard.twitch.tv/settings/stream",
            notes="Select the closest ingest server or connect Twitch to autofill your stream key.",
            source=twitch_source,
            servers=twitch_servers,
        ),
        StreamPlatformPresetDTO(
            platform="youtube",
            platform_code=PLATFORM_CODES["youtube"],
            display_name="YouTube",
            endpoint_mode="static",
            oauth_autofill_supported=True,
            oauth_configured=youtube_oauth_configured,
            recommended_url=_YOUTUBE_SERVERS[0].url,
            url_placeholder=_YOUTUBE_SERVERS[0].url,
            help_url="https://studio.youtube.com/",
            notes="Connect YouTube to import your reusable live stream key without pasting it.",
            source="static",
            servers=list(_YOUTUBE_SERVERS),
        ),
        StreamPlatformPresetDTO(
            platform="kick",
            platform_code=PLATFORM_CODES["kick"],
            display_name="Kick",
            endpoint_mode="template_manual",
            oauth_autofill_supported=False,
            oauth_configured=False,
            recommended_url=None,
            url_placeholder="rtmps://fa723fc1b171.global-contribute.live-video.net:443/app",
            help_url="https://kick.com/dashboard/settings/stream",
            notes=(
                "Kick assigns a unique RTMPS URL per account. Copy both the Stream URL and "
                "Stream Key from Kick Creator Dashboard."
            ),
            source="static",
            servers=[],
        ),
        StreamPlatformPresetDTO(
            platform="facebook",
            platform_code=PLATFORM_CODES["facebook"],
            display_name="Facebook Live",
            endpoint_mode="static",
            oauth_autofill_supported=False,
            oauth_configured=False,
            recommended_url=_FACEBOOK_SERVERS[0].url,
            url_placeholder=_FACEBOOK_SERVERS[0].url,
            help_url="https://www.facebook.com/live/producer/",
            notes="Use Facebook Live Producer to generate your persistent stream key.",
            source="static",
            servers=list(_FACEBOOK_SERVERS),
        ),
        StreamPlatformPresetDTO(
            platform="custom",
            platform_code=PLATFORM_CODES["custom"],
            display_name="Custom RTMP/RTMPS",
            endpoint_mode="custom",
            oauth_autofill_supported=False,
            oauth_configured=False,
            recommended_url=None,
            url_placeholder="rtmps://your-server.example:443/live",
            help_url=None,
            notes="Enter any publicly reachable rtmp:// or rtmps:// server URL and stream key.",
            source="static",
            servers=[],
        ),
    ]
