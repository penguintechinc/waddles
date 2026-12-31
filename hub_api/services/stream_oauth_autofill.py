"""OBS-style one-shot OAuth autofill for Twitch & YouTube relay destinations.

Security model:

- Works on Free tier (not gated by Pro connection features; only the relay kill-switch flag and
  per-community enabled-destination cap apply when sealing the row).
- OAuth access tokens are strictly ephemeral: fetched during the callback/import request, used to
  read the stream key (Twitch ``channel:read:stream_key`` or YouTube ``youtube.readonly``), and
  immediately discarded. No OAuth token is ever persisted or logged.
- Stream keys never reach the browser. Single-stream platforms (Twitch, or YouTube with 1 reusable
  stream) seal directly via ``stream_keys_service.add_destination``. When YouTube returns multiple
  reusable streams, candidates are encrypted with ``provider_connections.vault.seal_secret`` and
  cached in Redis/Valkey under a short-TTL opaque selection token; only non-secret labels and
  redacted ``scheme://host[:port]`` previews are posted to ``window.opener``.
- Callback CSRF defence mirrors ``community_connections.py`` / ``youtube_install.py``: single-use
  ``state`` stored in Valkey/Redis, bound to a ``__Host-`` HttpOnly/Secure/SameSite=Lax cookie
  compared in constant time BEFORE atomic ``GETDEL``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast
from urllib.parse import urlencode

import httpx
from flask_core.auth import DEFAULT_TENANT_SLUG
from quart import current_app

from config import HubAPIConfig
from services import community_connections as conn_svc
from services import install_state_binding as binding
from services import oauth_providers as providers_svc
from services import stream_keys_service as stream_svc
from services.credential_resolver import DefaultCredentialResolver, TransportUnavailable
from services.errors import ApiError, bad_request, forbidden, not_found
from services.oauth_connection_state import _redis_client
from services.platform_integrations_crypto import PlatformCredentialCryptoError
from services.provider_connections.vault import SEAL_AAD, open_secret, seal_secret
from services.stream_destination_crypto import StreamRelayCrypto
from services.stream_relay_policy import validate_relay_url
from services.url_guard import validate_outbound_url

logger = logging.getLogger(__name__)

SUPPORTED_AUTOFILL_PLATFORMS: Final[frozenset[str]] = frozenset({"twitch", "youtube"})
_STATE_PREFIX: Final[str] = "stream:oauth:state:"
_YT_SELECT_PREFIX: Final[str] = "stream:oauth:yt_select:"
_MAX_TTL_S: Final[int] = 600
_YT_SELECT_TTL_S: Final[int] = 300
_REFRESH_SKEW_S: Final[int] = 60
_TIMEOUT: Final[httpx.Timeout] = httpx.Timeout(15.0, connect=5.0)
_MAX_RESPONSE_BYTES: Final[int] = 524_288

TWITCH_AUTHORIZE_URL: Final[str] = "https://id.twitch.tv/oauth2/authorize"
TWITCH_TOKEN_URL: Final[str] = "https://id.twitch.tv/oauth2/token"  # noqa: S105
TWITCH_USERS_URL: Final[str] = "https://api.twitch.tv/helix/users"
TWITCH_STREAM_KEY_URL: Final[str] = "https://api.twitch.tv/helix/streams/key"
TWITCH_SCOPE: Final[str] = "channel:read:stream_key"
TWITCH_DEFAULT_INGEST: Final[str] = "rtmps://live.twitch.tv:443/app"

GOOGLE_AUTHORIZE_URL: Final[str] = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL: Final[str] = "https://oauth2.googleapis.com/token"  # noqa: S105
YOUTUBE_LIVE_STREAMS_URL: Final[str] = "https://www.googleapis.com/youtube/v3/liveStreams"
YOUTUBE_SCOPE: Final[str] = "https://www.googleapis.com/auth/youtube.readonly"
YOUTUBE_DEFAULT_INGEST: Final[str] = "rtmps://a.rtmps.youtube.com:443/live2"

#: Fixed, safe machine error codes posted to `window.opener` (never provider raw text/tokens).
ERR_STATE: Final[str] = binding.ERR_STATE
ERR_DENIED: Final[str] = "access_denied"
ERR_NO_CODE: Final[str] = "missing_code"
ERR_NOT_CONFIGURED: Final[str] = "oauth_not_configured"
ERR_EXCHANGE: Final[str] = "exchange_failed"
ERR_FETCH_KEY: Final[str] = "stream_key_fetch_failed"
ERR_NO_YT_STREAMS: Final[str] = "no_youtube_streams"
ERR_SAVE: Final[str] = "save_failed"
ERR_CAP: Final[str] = "cap_reached"

#: Swappable HTTP transport for unit tests (SSRF guard, redirect off, size bound still run).
_transport: httpx.AsyncBaseTransport | None = None


class AutofillError(Exception):
    """Typed autofill failure carrying a safe constant `code` for the popup callback."""

    def __init__(self, code: str) -> None:
        """Store the safe machine `code`."""
        super().__init__(code)
        self.code = code


@dataclass(slots=True, frozen=True)
class YoutubeCandidateDTO:
    """Non-secret YouTube reusable live stream choice sent to the browser picker."""

    id: str
    title: str
    server_preview: str


@dataclass(slots=True, frozen=True)
class AutofillState:
    """Decoded single-use state payload consumed by the public OAuth callback."""

    community_id: int
    tenant_id: int
    user_id: int
    platform: str
    redirect_uri: str
    ingest_url: str
    max_resolution: str
    code_verifier: str | None


@dataclass(slots=True, frozen=True)
class AutofillOutcome:
    """Result of the public callback: either sealed immediately or awaiting YouTube selection."""

    platform: str
    destination_id: str | None = None
    selection_token: str | None = None
    candidates: list[YoutubeCandidateDTO] | None = None


def _cfg() -> HubAPIConfig:
    return cast(HubAPIConfig, current_app.config["HUB_API_CONFIG"])


def ttl_seconds() -> int:
    """Bounded state lifetime (<= 10 min)."""
    return min(int(getattr(_cfg(), "connections_state_ttl_s", _MAX_TTL_S)), _MAX_TTL_S)


def binding_cookie(platform: str) -> str:
    """Per-platform ``__Host-`` cookie binding the state token to the initiating browser."""
    if platform not in SUPPORTED_AUTOFILL_PLATFORMS:
        raise ValueError("unsupported autofill platform")
    return binding.cookie_name("stream_oauth", platform)


def callback_redirect_uri(platform: str) -> str:
    """Fixed server-configured redirect URI (never accepted from the client)."""
    base = _cfg().connections_callback_base_url.rstrip("/")
    return f"{base}/api/v1/streams/destinations/oauth/{platform}/callback"


def _is_default_tenant(dal: Any, tenant_id: int) -> bool:
    row = dal(dal.tenants.id == tenant_id).select(dal.tenants.slug).first()
    return row is not None and row.slug == DEFAULT_TENANT_SLUG


async def is_platform_oauth_configured(dal: Any, *, tenant_id: int, platform: str) -> bool:
    """Return True if the tenant (or global env for default tenant) has OAuth app credentials."""
    try:
        await resolve_oauth_credentials(dal, tenant_id=tenant_id, platform=platform)
    except TransportUnavailable as exc:
        logger.debug(
            "stream oauth not configured for platform=%s: %s", platform, type(exc).__name__
        )
        return False
    return True


async def resolve_oauth_credentials(dal: Any, *, tenant_id: int, platform: str) -> tuple[str, str]:
    """Resolve ``(client_id, client_secret)`` for ``platform`` scoped to ``tenant_id``."""
    resolved = await DefaultCredentialResolver().resolve(
        dal,
        tenant_id=tenant_id,
        is_global_tenant=_is_default_tenant(dal, tenant_id),
        platform=platform,
    )
    client_id = resolved.payload.get("client_id")
    client_secret = resolved.payload.get("client_secret")
    if not (
        isinstance(client_id, str)
        and client_id
        and isinstance(client_secret, str)
        and client_secret
    ):
        raise TransportUnavailable(f"incomplete OAuth credentials for '{platform}'")
    return client_id, client_secret


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _select_aad(*, tenant_id: int, community_id: int, user_id: int) -> bytes:
    return f"stream_oauth_yt_select|{tenant_id}|{community_id}|{user_id}".encode()


def _default_ingest(platform: str) -> str:
    return TWITCH_DEFAULT_INGEST if platform == "twitch" else YOUTUBE_DEFAULT_INGEST


async def begin_autofill(
    dal: Any,
    *,
    platform: str,
    tenant_id: int,
    community_id: int,
    user_id: int,
    ingest_url: str | None,
    max_resolution: str | None,
) -> tuple[str, str]:
    """Create a single-use browser-bound OAuth state and return ``(authorize_url, nonce)``."""
    if platform not in SUPPORTED_AUTOFILL_PLATFORMS:
        raise bad_request("Unsupported OAuth autofill platform")

    chosen_resolution = max_resolution or "1080p"
    if chosen_resolution not in stream_svc.VALID_RESOLUTIONS:
        raise bad_request("Invalid max_resolution")

    chosen_url = (ingest_url or "").strip() or _default_ingest(platform)
    await validate_relay_url(chosen_url)

    # Fail early before opening a popup if the community has not created a stream config yet.
    cfg_row = (
        dal(dal.streaming_configs.community_id == community_id)
        .select(dal.streaming_configs.id)
        .first()
    )
    if cfg_row is None:
        raise not_found("Stream configuration not found; create one before connecting a platform")

    try:
        client_id, _ = await resolve_oauth_credentials(dal, tenant_id=tenant_id, platform=platform)
    except TransportUnavailable as exc:
        raise ApiError(
            f"{platform.title()} OAuth is not configured for this tenant",
            503,
            "OAUTH_NOT_CONFIGURED",
        ) from exc

    redirect_uri = callback_redirect_uri(platform)
    state_token = secrets.token_urlsafe(32)
    nonce = binding.new_nonce()
    code_verifier: str | None = None
    code_challenge: str | None = None
    if platform == "youtube":
        code_verifier, code_challenge = _pkce_pair()

    payload = {
        "community_id": community_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "platform": platform,
        "redirect_uri": redirect_uri,
        "ingest_url": chosen_url,
        "max_resolution": chosen_resolution,
        "code_verifier": code_verifier,
        "binding": binding.nonce_hash(nonce),
    }
    await _redis_client().set(
        f"{_STATE_PREFIX}{state_token}", json.dumps(payload), ex=ttl_seconds()
    )

    if platform == "twitch":
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": TWITCH_SCOPE,
            "state": state_token,
            "force_verify": "true",
        }
        return f"{TWITCH_AUTHORIZE_URL}?{urlencode(params)}", nonce

    if code_challenge is None:
        raise RuntimeError("PKCE code_challenge missing for YouTube OAuth")
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": YOUTUBE_SCOPE,
        "state": state_token,
        "access_type": "online",
        "prompt": "consent",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{GOOGLE_AUTHORIZE_URL}?{urlencode(params)}", nonce


async def _consume_state(platform: str, state: str, binding_nonce: str | None) -> AutofillState:
    if not state or len(state) > 128:
        raise AutofillError(ERR_STATE)
    try:
        raw = await binding.consume_bound(_redis_client(), f"{_STATE_PREFIX}{state}", binding_nonce)
    except binding.InstallStateError as exc:
        raise AutofillError(exc.code) from exc
    except Exception as exc:  # noqa: BLE001 - Valkey error fails the flow loudly
        logger.warning("stream_oauth.state_consume_failed error=%s", type(exc).__name__)
        raise AutofillError(ERR_STATE) from exc

    try:
        data = json.loads(raw)
        if str(data["platform"]) != platform:
            raise AutofillError(ERR_STATE)
        return AutofillState(
            community_id=int(data["community_id"]),
            tenant_id=int(data["tenant_id"]),
            user_id=int(data["user_id"]),
            platform=platform,
            redirect_uri=str(data["redirect_uri"]),
            ingest_url=str(data["ingest_url"]),
            max_resolution=str(data["max_resolution"]),
            code_verifier=data.get("code_verifier"),
        )
    except AutofillError:
        raise
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise AutofillError(ERR_STATE) from exc


async def _guarded_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
) -> httpx.Response:
    await validate_outbound_url(url, allowed_schemes=("https",))
    async with httpx.AsyncClient(
        timeout=_TIMEOUT, transport=_transport, follow_redirects=False
    ) as client:
        response = await client.request(method, url, headers=headers, params=params, data=data)
    if len(response.content) > _MAX_RESPONSE_BYTES:
        raise AutofillError(ERR_FETCH_KEY)
    return response


async def _exchange_code(
    *,
    platform: str,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str | None,
) -> str:
    token_url = TWITCH_TOKEN_URL if platform == "twitch" else GOOGLE_TOKEN_URL
    form: dict[str, str] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }
    if platform == "youtube" and code_verifier:
        form["code_verifier"] = code_verifier
    try:
        response = await _guarded_request(
            "POST", token_url, data=form, headers={"Accept": "application/json"}
        )
    except (ApiError, httpx.HTTPError) as exc:
        logger.warning("stream_oauth.exchange_failed platform=%s", platform)
        raise AutofillError(ERR_EXCHANGE) from exc
    if response.status_code != 200:
        logger.warning(
            "stream_oauth.exchange_non_200 platform=%s status=%d", platform, response.status_code
        )
        raise AutofillError(ERR_EXCHANGE)
    try:
        payload: Any = response.json()
    except ValueError as exc:
        raise AutofillError(ERR_EXCHANGE) from exc
    access_token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise AutofillError(ERR_EXCHANGE)
    return access_token


async def _fetch_twitch_stream_key(*, access_token: str, client_id: str) -> str:
    headers = {"Authorization": f"Bearer {access_token}", "Client-Id": client_id}
    try:
        users_resp = await _guarded_request("GET", TWITCH_USERS_URL, headers=headers)
        if users_resp.status_code != 200:
            raise AutofillError(ERR_FETCH_KEY)
        users_data = users_resp.json().get("data")
        first_user = users_data[0] if isinstance(users_data, list) and users_data else None
        broadcaster_id = first_user.get("id") if isinstance(first_user, dict) else None
        if not isinstance(broadcaster_id, str) or not broadcaster_id:
            raise AutofillError(ERR_FETCH_KEY)

        key_resp = await _guarded_request(
            "GET",
            TWITCH_STREAM_KEY_URL,
            headers=headers,
            params={"broadcaster_id": broadcaster_id},
        )
        if key_resp.status_code != 200:
            raise AutofillError(ERR_FETCH_KEY)
        key_data = key_resp.json().get("data")
        first_key = key_data[0] if isinstance(key_data, list) and key_data else None
        stream_key = first_key.get("stream_key") if isinstance(first_key, dict) else None
        if not isinstance(stream_key, str) or not stream_key:
            raise AutofillError(ERR_FETCH_KEY)
        return stream_key
    except AutofillError:
        raise
    except (ApiError, httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.warning("stream_oauth.twitch_key_fetch_failed error=%s", type(exc).__name__)
        raise AutofillError(ERR_FETCH_KEY) from exc


@dataclass(slots=True, frozen=True)
class _YoutubeStreamCandidate:
    id: str
    title: str
    ingestion_url: str
    stream_key: str


async def _fetch_youtube_streams(
    *, access_token: str, fallback_ingest_url: str
) -> list[_YoutubeStreamCandidate]:
    try:
        resp = await _guarded_request(
            "GET",
            YOUTUBE_LIVE_STREAMS_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            params={"part": "cdn,snippet", "mine": "true", "maxResults": "25"},
        )
    except (ApiError, httpx.HTTPError) as exc:
        logger.warning("stream_oauth.youtube_streams_failed error=%s", type(exc).__name__)
        raise AutofillError(ERR_FETCH_KEY) from exc
    if resp.status_code != 200:
        logger.warning("stream_oauth.youtube_streams_non_200 status=%d", resp.status_code)
        raise AutofillError(ERR_FETCH_KEY)
    try:
        payload: Any = resp.json()
    except ValueError as exc:
        raise AutofillError(ERR_FETCH_KEY) from exc
    items = payload.get("items") if isinstance(payload, dict) else None
    candidates: list[_YoutubeStreamCandidate] = []
    for idx, item in enumerate(items if isinstance(items, list) else []):
        if not isinstance(item, dict):
            continue
        cdn = item.get("cdn")
        if not isinstance(cdn, dict):
            continue
        ingestion_type = cdn.get("ingestionType")
        if ingestion_type not in (None, "rtmp"):
            continue
        info = cdn.get("ingestionInfo")
        if not isinstance(info, dict):
            continue
        stream_key = info.get("streamName")
        if not isinstance(stream_key, str) or not stream_key.strip():
            continue
        raw_url = (
            info.get("rtmpsIngestionAddress") or info.get("ingestionAddress") or fallback_ingest_url
        )
        if not isinstance(raw_url, str) or not raw_url.strip():
            continue
        snippet = item.get("snippet")
        raw_title = snippet.get("title") if isinstance(snippet, dict) else None
        title = (
            str(raw_title).strip()[:120]
            if isinstance(raw_title, str) and raw_title.strip()
            else f"YouTube Stream {idx + 1}"
        )
        stream_id = item.get("id")
        cid = str(stream_id)[:128] if isinstance(stream_id, str) and stream_id else f"yt-{idx + 1}"
        candidates.append(
            _YoutubeStreamCandidate(
                id=cid,
                title=title,
                ingestion_url=raw_url.strip(),
                stream_key=stream_key.strip(),
            )
        )
    return candidates


async def _seal_candidate_selection(
    *,
    tenant_id: int,
    community_id: int,
    user_id: int,
    max_resolution: str,
    candidates: list[_YoutubeStreamCandidate],
) -> tuple[str, list[YoutubeCandidateDTO]]:
    token = secrets.token_urlsafe(32)
    secret_payload = json.dumps(
        {
            "max_resolution": max_resolution,
            "candidates": [
                {
                    "id": c.id,
                    "title": c.title,
                    "ingestion_url": c.ingestion_url,
                    "stream_key": c.stream_key,
                }
                for c in candidates
            ],
        }
    )
    sealed = seal_secret(
        secret_payload,
        aad=_select_aad(tenant_id=tenant_id, community_id=community_id, user_id=user_id),
    )
    envelope = json.dumps(
        {
            "tenant_id": tenant_id,
            "community_id": community_id,
            "user_id": user_id,
            "sealed": sealed,
        }
    )
    await _redis_client().set(f"{_YT_SELECT_PREFIX}{token}", envelope, ex=_YT_SELECT_TTL_S)
    public_list = [
        YoutubeCandidateDTO(
            id=c.id,
            title=c.title,
            server_preview=stream_svc.redact_rtmp_url(c.ingestion_url),
        )
        for c in candidates
    ]
    return token, public_list


async def _seal_destination(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    platform: str,
    rtmp_url: str,
    stream_key: str,
    max_resolution: str,
    relay: StreamRelayCrypto,
) -> stream_svc.StreamDestinationDTO:
    data = stream_svc.validate_destination_input(
        {
            "platform": platform,
            "rtmp_url": rtmp_url,
            "stream_key": stream_key,
            "max_resolution": max_resolution,
            "enabled": True,
        }
    )
    await validate_relay_url(data.rtmp_url)
    return await stream_svc.add_destination(
        async_dal, dal, community_id=community_id, data=data, relay=relay
    )


async def complete_autofill(
    async_dal: Any,
    dal: Any,
    *,
    platform: str,
    state: str,
    binding_nonce: str | None,
    code: str | None,
    provider_error: str | None,
    relay: StreamRelayCrypto,
) -> AutofillOutcome:
    """Finish the public OAuth callback, sealing the destination or returning safe candidates."""
    if platform not in SUPPORTED_AUTOFILL_PLATFORMS:
        raise AutofillError(ERR_STATE)
    pending = await _consume_state(platform, state, binding_nonce)
    if provider_error:
        raise AutofillError(ERR_DENIED)
    if not code:
        raise AutofillError(ERR_NO_CODE)

    try:
        client_id, client_secret = await resolve_oauth_credentials(
            dal, tenant_id=pending.tenant_id, platform=platform
        )
    except TransportUnavailable as exc:
        raise AutofillError(ERR_NOT_CONFIGURED) from exc

    access_token = await _exchange_code(
        platform=platform,
        client_id=client_id,
        client_secret=client_secret,
        code=code,
        redirect_uri=pending.redirect_uri,
        code_verifier=pending.code_verifier,
    )

    try:
        if platform == "twitch":
            stream_key = await _fetch_twitch_stream_key(
                access_token=access_token, client_id=client_id
            )
            dest = await _seal_destination(
                async_dal,
                dal,
                community_id=pending.community_id,
                platform="twitch",
                rtmp_url=pending.ingest_url,
                stream_key=stream_key,
                max_resolution=pending.max_resolution,
                relay=relay,
            )
            return AutofillOutcome(platform="twitch", destination_id=dest.id)

        candidates = await _fetch_youtube_streams(
            access_token=access_token, fallback_ingest_url=pending.ingest_url
        )
        if not candidates:
            raise AutofillError(ERR_NO_YT_STREAMS)
        if len(candidates) == 1:
            only = candidates[0]
            dest = await _seal_destination(
                async_dal,
                dal,
                community_id=pending.community_id,
                platform="youtube",
                rtmp_url=only.ingestion_url,
                stream_key=only.stream_key,
                max_resolution=pending.max_resolution,
                relay=relay,
            )
            return AutofillOutcome(platform="youtube", destination_id=dest.id)
        token, public_candidates = await _seal_candidate_selection(
            tenant_id=pending.tenant_id,
            community_id=pending.community_id,
            user_id=pending.user_id,
            max_resolution=pending.max_resolution,
            candidates=candidates,
        )
        return AutofillOutcome(
            platform="youtube",
            selection_token=token,
            candidates=public_candidates,
        )
    except ApiError as exc:
        if exc.status_code == 402:
            raise AutofillError(ERR_CAP) from exc
        logger.warning("stream_oauth.save_failed platform=%s status=%d", platform, exc.status_code)
        raise AutofillError(ERR_SAVE) from exc
    finally:
        # Clear local binding explicitly; the token is never persisted or returned.
        del access_token


async def select_youtube_candidate(
    async_dal: Any,
    dal: Any,
    *,
    tenant_id: int,
    community_id: int,
    user_id: int,
    selection_token: str,
    candidate_id: str,
    max_resolution: str | None,
    relay: StreamRelayCrypto,
) -> stream_svc.StreamDestinationDTO:
    """Seal the admin-chosen YouTube candidate from an opaque short-TTL selection token."""
    if not selection_token or len(selection_token) > 128 or not candidate_id:
        raise bad_request("Invalid selection token or candidate id")
    key = f"{_YT_SELECT_PREFIX}{selection_token}"
    client = _redis_client()
    peeked = await client.get(key)
    if peeked is None:
        raise not_found("YouTube stream selection expired; please reconnect YouTube")
    try:
        envelope = json.loads(peeked)
        owner_tenant = int(envelope["tenant_id"])
        owner_community = int(envelope["community_id"])
        owner_user = int(envelope["user_id"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise not_found("YouTube stream selection expired; please reconnect YouTube") from exc
    if owner_tenant != tenant_id or owner_community != community_id or owner_user != user_id:
        raise forbidden("YouTube stream selection belongs to another session")

    raw = await client.getdel(key)
    if raw is None:
        raise not_found("YouTube stream selection expired; please reconnect YouTube")
    try:
        env2 = json.loads(raw)
        opened = json.loads(
            open_secret(
                str(env2["sealed"]),
                aad=_select_aad(tenant_id=tenant_id, community_id=community_id, user_id=user_id),
                seal_version=SEAL_AAD,
            )
        )
        candidates = opened["candidates"]
        stored_resolution = str(opened.get("max_resolution") or "1080p")
    except (KeyError, TypeError, ValueError, PlatformCredentialCryptoError) as exc:
        raise ApiError("Failed to open YouTube stream selection", 500, "INTERNAL_ERROR") from exc

    chosen = next((c for c in candidates if c.get("id") == candidate_id), None)
    if chosen is None:
        raise not_found("Selected YouTube stream not found")

    return await _seal_destination(
        async_dal,
        dal,
        community_id=community_id,
        platform="youtube",
        rtmp_url=str(chosen["ingestion_url"]),
        stream_key=str(chosen["stream_key"]),
        max_resolution=max_resolution or stored_resolution,
        relay=relay,
    )


async def has_connected_youtube(
    async_dal: Any,
    *,
    tenant_id: int,
    community_id: int,
    provider_service: Any = None,
) -> bool:
    """True when this community already has an active YouTube connection to import from."""
    try:
        status = await conn_svc.get_connection(
            async_dal, community_id, "youtube", tenant_id=tenant_id
        )
        if status is not None and status.connected:
            return True
    except Exception as exc:  # noqa: BLE001 - optional UI hint; never break presets route
        logger.debug("stream_oauth.youtube_import_check_failed error=%s", type(exc).__name__)
    if provider_service is not None:
        try:
            views = await provider_service.list(tenant_id=tenant_id, community_id=community_id)
            if any(
                v.binding.connection.platform == "youtube" and bool(v.binding.connection.enabled)
                for v in views
            ):
                return True
        except Exception as exc:  # noqa: BLE001 - optional UI hint; never break presets route
            logger.debug("stream_oauth.provider_youtube_check_failed error=%s", type(exc).__name__)
    return False


async def _connected_youtube_access_token(
    async_dal: Any,
    *,
    tenant_id: int,
    community_id: int,
    provider_service: Any = None,
) -> str:
    """Resolve an access token from community OAuth connections, falling back to provider conn."""
    tokens = await conn_svc.get_decrypted_tokens(
        async_dal, community_id, "youtube", tenant_id=tenant_id
    )
    if tokens is not None:
        access_token = tokens.access_token
        if (
            tokens.refresh_token is not None
            and tokens.expires_at is not None
            and tokens.expires_at <= datetime.now(UTC) + timedelta(seconds=_REFRESH_SKEW_S)
        ):
            try:
                refreshed = await providers_svc.refresh_access_token(
                    "youtube", refresh_token=tokens.refresh_token
                )
                access_token = refreshed.access_token
            except (
                ValueError,
                providers_svc.ProviderNotConfigured,
                providers_svc.OAuthExchangeError,
            ) as exc:
                raise ApiError(
                    "Connected YouTube token expired; reconnect YouTube to import",
                    422,
                    "YOUTUBE_TOKEN_EXPIRED",
                ) from exc
        return access_token

    if provider_service is not None:
        views = await provider_service.list(tenant_id=tenant_id, community_id=community_id)
        for view in views:
            conn = view.binding.connection
            if conn.platform == "youtube" and bool(conn.enabled):
                try:
                    resolved = await provider_service.resolve(
                        community_id=community_id,
                        connection_id=conn.id,
                        only_provider="youtube",
                    )
                    return str(resolved.access_token)
                except Exception as exc:
                    raise ApiError(
                        "Connected YouTube provider connection could not be used; "
                        "reconnect YouTube to import",
                        422,
                        "YOUTUBE_TOKEN_EXPIRED",
                    ) from exc

    raise not_found("No connected YouTube account found for this community")


async def import_from_connected_youtube(
    async_dal: Any,
    dal: Any,
    *,
    tenant_id: int,
    community_id: int,
    user_id: int,
    ingest_url: str | None,
    max_resolution: str | None,
    relay: StreamRelayCrypto,
    provider_service: Any = None,
) -> tuple[stream_svc.StreamDestinationDTO | None, str | None, list[YoutubeCandidateDTO]]:
    """Import YouTube ingest key(s) from the community's existing YouTube OAuth connection."""
    chosen_resolution = max_resolution or "1080p"
    if chosen_resolution not in stream_svc.VALID_RESOLUTIONS:
        raise bad_request("Invalid max_resolution")
    fallback_url = (ingest_url or "").strip() or YOUTUBE_DEFAULT_INGEST
    await validate_relay_url(fallback_url)

    access_token = await _connected_youtube_access_token(
        async_dal,
        tenant_id=tenant_id,
        community_id=community_id,
        provider_service=provider_service,
    )

    try:
        candidates = await _fetch_youtube_streams(
            access_token=access_token, fallback_ingest_url=fallback_url
        )
    except AutofillError as exc:
        raise ApiError(
            "Could not read live streams from the connected YouTube account",
            502,
            "YOUTUBE_IMPORT_FAILED",
        ) from exc
    finally:
        del access_token

    if not candidates:
        raise ApiError(
            "No reusable YouTube live streams found on the connected channel",
            422,
            "NO_YOUTUBE_STREAMS",
        )
    if len(candidates) == 1:
        only = candidates[0]
        dest = await _seal_destination(
            async_dal,
            dal,
            community_id=community_id,
            platform="youtube",
            rtmp_url=only.ingestion_url,
            stream_key=only.stream_key,
            max_resolution=chosen_resolution,
            relay=relay,
        )
        return dest, None, []

    token, public_candidates = await _seal_candidate_selection(
        tenant_id=tenant_id,
        community_id=community_id,
        user_id=user_id,
        max_resolution=chosen_resolution,
        candidates=candidates,
    )
    return None, token, public_candidates
