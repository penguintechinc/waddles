"""OAuth login/linking -- ported from `authController.js`'s OAuth functions.

Scoped to the three platforms `flask_core.auth.OAUTH_PROVIDERS` already
knows about (Discord, Twitch, Slack) -- Node's authController also
supports `youtube`/`kick`, which flask_core's OAuth config table doesn't
model yet. Deliberate scope reduction, not a silent gap: tracked in
`hub_api/PORTING.md` as a follow-up for whichever group needs those two
platforms next; `VALID_PLATFORMS` below is the single place that list
grows.

Node's `authController.js` tries an "Identity Core" service first
(`config.identity.apiUrl`) and falls back to exchanging the code directly
with the platform. No such Identity Core service is wired into hub-api's
own config (`HubAPIConfig` has no `identity_api_url`), so this port goes
straight to the direct-exchange path Node itself falls back to --
functionally the same end state, one fewer network hop, no Identity
Core dependency introduced.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from flask_core.auth import DEFAULT_TENANT_SLUG

from config import HubAPIConfig
from services import ban_suppression, identity_audit, login_providers, session_service
from services import email_verification as ev
from services import tenant_access_policy as tap
from services.auth_service import (
    SessionUser,
    _require_mfa_if_enrolled,
    create_session_token,
)
from services.errors import ApiError, bad_request, conflict, not_found
from services.global_identity import is_global_admin
from services.install_state_binding import (
    ERR_STATE,
    InstallStateError,
    bound_state,
    cookie_name,
    new_nonce,
    verify_state_binding,
)

logger = logging.getLogger(__name__)

#: Discord application ids are snowflakes (17-20 digit numerics); anything else is misconfig.
_DISCORD_CLIENT_ID_RE = re.compile(r"\d{17,20}")

VALID_PLATFORMS = ("discord", "twitch", "slack", "google")

#: TTL for the opaque OAuth exchange code minted by `oauth_callback` --
#: long enough for the frontend's own redirect+fetch round trip, short
#: enough that a leaked code (e.g. still visible in a browser history entry
#: for the split-second before it's consumed) is worthless shortly after.
EXCHANGE_CODE_TTL_SECONDS = 60

#: ``__Host-`` cookie binding an exchange code to the browser the login completed in.
EXCHANGE_BINDING_COOKIE = cookie_name("oauth_xchg")

_AUTHORIZE_URLS = {
    "discord": "https://discord.com/api/oauth2/authorize",
    "twitch": "https://id.twitch.tv/oauth2/authorize",
    "slack": "https://slack.com/oauth/v2/authorize",
    "google": "https://accounts.google.com/o/oauth2/v2/auth",
}
_TOKEN_URLS = {
    "discord": "https://discord.com/api/oauth2/token",
    "twitch": "https://id.twitch.tv/oauth2/token",
    "slack": "https://slack.com/api/oauth.v2.access",
    "google": "https://oauth2.googleapis.com/token",
}
_GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
_SCOPES = {
    "discord": "identify email",
    "twitch": "user:read:email",
    "slack": "identity.basic,identity.email,identity.avatar",
    "google": "openid email profile",
}
#: Extra authorize-URL params per provider (Google: no offline refresh token,
#: always show the account chooser).
_EXTRA_AUTHORIZE_PARAMS = {
    "google": {"access_type": "online", "prompt": "select_account"},
}


async def _get_platform_credentials(async_dal: Any, dal: Any, platform: str) -> dict[str, str]:
    """`platform_configs` row, falling back to `{PLATFORM}_CLIENT_ID`/`_SECRET` env vars."""
    # pydal query builder, not raw SQL -- see hub_api/PORTING.md Gotcha #1
    # (async_dal's raw-SQL helpers hardcode %s/psycopg2-only placeholders).
    rows = await async_dal.select_async(dal(dal.platform_configs.platform == platform))
    creds = {row.config_key: row.config_value for row in rows}
    prefix = platform.upper()
    if not creds.get("client_id"):
        creds["client_id"] = os.getenv(f"{prefix}_CLIENT_ID", "")
    if not creds.get("client_secret"):
        creds["client_secret"] = os.getenv(f"{prefix}_CLIENT_SECRET", "")
    # Stray whitespace/newlines from a secret store survive the (lenient) authorize redirect but
    # make Discord's token endpoint reject the client_id as "not snowflake".
    creds = {k: v.strip() if isinstance(v, str) else v for k, v in creds.items()}
    if (
        platform == "discord"
        and creds["client_id"]
        and not _DISCORD_CLIENT_ID_RE.fullmatch(creds["client_id"])
    ):
        logger.error("oauth.discord_client_id_not_snowflake len=%d", len(creds["client_id"]))
        raise bad_request("Discord OAuth client_id is misconfigured (must be the numeric App ID)")
    return creds


def _require_valid_platform(platform: str) -> None:
    if platform not in VALID_PLATFORMS:
        raise bad_request("Invalid platform")


def _generate_authorize_url(
    platform: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    *,
    scope_override: str | None = None,
) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope_override or _SCOPES[platform],
        "state": state,
        **_EXTRA_AUTHORIZE_PARAMS.get(platform, {}),
    }
    return f"{_AUTHORIZE_URLS[platform]}?{urlencode(params)}"


async def build_authorize_url(
    async_dal: Any, dal: Any, *, platform: str, redirect_uri: str, state: str
) -> str:
    """Public wrapper used by `identity_service.start_identity_link` (its own state scheme)."""
    _require_valid_platform(platform)
    await login_providers.require_enabled(platform)
    creds = await _get_platform_credentials(async_dal, dal, platform)
    if not creds["client_id"]:
        raise bad_request(f"No OAuth credentials configured for {platform}")
    return _generate_authorize_url(platform, creds["client_id"], redirect_uri, state)


async def exchange_code(
    async_dal: Any, dal: Any, *, platform: str, code: str, redirect_uri: str
) -> dict[str, Any]:
    """Public wrapper around `_exchange_code` for callers outside this module."""
    _require_valid_platform(platform)
    await login_providers.require_enabled(platform)
    creds = await _get_platform_credentials(async_dal, dal, platform)
    return await _exchange_code(platform, creds, code, redirect_uri)


DESKTOP_STATE_PREFIX = "desktop_"
DESKTOP_MODE_LOGIN = "desktop_login"

#: RFC 7636 S256 challenge: base64url(SHA-256(verifier)) without padding = exactly 43 chars.
_PKCE_CHALLENGE_RE = re.compile(r"[A-Za-z0-9_-]{43}")
#: RFC 7636 §4.1 verifier: 43-128 chars from the unreserved set.
_PKCE_VERIFIER_RE = re.compile(r"[A-Za-z0-9._~-]{43,128}")
ERR_PKCE_REQUIRED = "pkce_required"
ERR_PKCE_MISMATCH = "pkce_verifier_mismatch"


def validate_pkce_challenge(code_challenge: str | None, method: str | None) -> str:
    """Return a well-formed S256 `code_challenge` or raise 400 (`pkce_required`).

    Only S256 is supported -- `plain` (and any other method) is refused, so an omitted method is
    treated as S256 rather than RFC 7636's `plain` default.
    """
    if method is not None and method != "S256":
        raise ApiError("code_challenge_method must be S256", 400, ERR_PKCE_REQUIRED)
    if not code_challenge or not _PKCE_CHALLENGE_RE.fullmatch(code_challenge):
        raise ApiError("A valid S256 code_challenge is required", 400, ERR_PKCE_REQUIRED)
    return code_challenge


def pkce_s256(code_verifier: str) -> str:
    """RFC 7636 S256 transform: base64url(SHA-256(ascii(verifier))) without padding."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def desktop_code_challenge(async_dal: Any, dal: Any, *, state: str, platform: str) -> str:
    """Return the PKCE challenge stored on a live desktop OAuth state, or raise 400.

    Read BEFORE `oauth_callback` consumes the state row so the challenge can be carried onto the
    exchange-code row. A desktop state without a challenge is refused (fail closed).
    """
    rows = await async_dal.select_async(
        dal(
            (dal.hub_oauth_states.state == state)
            & (dal.hub_oauth_states.platform == platform)
            & (dal.hub_oauth_states.mode == DESKTOP_MODE_LOGIN)
            & (dal.hub_oauth_states.expires_at > datetime.now(UTC))
        )
    )
    row = rows.first() if rows else None
    challenge = getattr(row, "code_challenge", None) if row is not None else None
    if not challenge:
        raise ApiError("Invalid or expired OAuth state", 400, ERR_STATE)
    return str(challenge)


async def start_oauth(
    async_dal: Any,
    dal: Any,
    *,
    platform: str,
    mode: str,
    callback_base_url: str,
    binding_nonce: str,
    desktop: bool = False,
    code_challenge: str | None = None,
) -> tuple[str, str]:
    """Start an OAuth login/link flow. Returns `(authorize_url, state)`.

    The state embeds the SHA-256 of `binding_nonce` (the initiating browser's cookie),
    unless `desktop=True` (in which case the desktop client holds `state` directly
    across the system-browser hop and `mode="desktop_login"` is recorded server-side).
    A desktop flow has no browser binding, so it REQUIRES a PKCE S256 `code_challenge`
    (stored on the state row and carried onto the exchange code; see
    `redeem_oauth_exchange_code`).

    `hub_oauth_states` has no `metadata` column (see `schema.py`'s module
    docstring gap 2) -- the tenant-scoped `metadata` insert Node performs
    for login-mode state is not reproduced; OAuth login resolves against
    `DEFAULT_TENANT_SLUG` only, matching this deployment's actual
    default-tenant-only reality rather than a call that would 500 against
    the real schema.
    """
    _require_valid_platform(platform)
    await login_providers.require_enabled(platform)
    if desktop:
        code_challenge = validate_pkce_challenge(code_challenge, "S256")
        state = f"{DESKTOP_STATE_PREFIX}{secrets.token_hex(24)}"
        stored_mode = DESKTOP_MODE_LOGIN
    else:
        code_challenge = None
        state = bound_state(secrets.token_hex(16), binding_nonce)
        stored_mode = mode or "login"
    redirect_uri = f"{callback_base_url}/api/v1/auth/oauth/{platform}/callback"

    await async_dal.insert_async(
        dal.hub_oauth_states,
        state=state,
        mode=stored_mode,
        platform=platform,
        code_challenge=code_challenge,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        created_at=datetime.now(UTC),
    )

    creds = await _get_platform_credentials(async_dal, dal, platform)
    if not creds["client_id"]:
        raise bad_request(f"No OAuth credentials configured for {platform}")
    scope_override: str | None = None
    if platform == "discord":
        policy = await tap.resolve_tenant_access_policy(
            async_dal, dal, tenant_slug=DEFAULT_TENANT_SLUG
        )
        if policy.requires_discord_guilds_scope:
            scope_override = "identify email guilds"
    return (
        _generate_authorize_url(
            platform,
            creds["client_id"],
            redirect_uri,
            state,
            scope_override=scope_override,
        ),
        state,
    )


_DISCORD_GUILDS_PAGE_SIZE = 200
_DISCORD_GUILDS_MAX_PAGES = 5


def _extract_discord_primary_guild_id(user_payload: Mapping[str, Any]) -> str | None:
    """Return the user's enabled Discord clan / primary guild snowflake, or None."""
    pg = user_payload.get("primary_guild") or user_payload.get("clan")
    if isinstance(pg, Mapping) and pg.get("identity_enabled") is True:
        gid = pg.get("identity_guild_id")
        if gid:
            return str(gid)
    return None


async def _fetch_discord_user_guilds(
    client: httpx.AsyncClient, access_token: str
) -> frozenset[str] | None:
    """Fetch the user's Discord guild IDs (paginated, max 5 pages); None on any failure."""
    headers = {"Authorization": f"Bearer {access_token}"}
    guild_ids: set[str] = set()
    after: str | None = None
    try:
        for _ in range(_DISCORD_GUILDS_MAX_PAGES):
            params: dict[str, str | int] = {"limit": _DISCORD_GUILDS_PAGE_SIZE}
            if after is not None:
                params["after"] = after
            resp = await client.get(
                "https://discord.com/api/users/@me/guilds",
                headers=headers,
                params=params,
            )
            if resp.status_code != 200:
                logger.warning("oauth.discord_guilds_fetch_failed status=%d", resp.status_code)
                return None
            page = resp.json()
            if not isinstance(page, list):
                logger.warning("oauth.discord_guilds_fetch_failed reason=malformed_payload")
                return None
            for item in page:
                if isinstance(item, Mapping) and item.get("id"):
                    guild_ids.add(str(item["id"]))
            if len(page) < _DISCORD_GUILDS_PAGE_SIZE:
                break
            last_id = page[-1].get("id") if isinstance(page[-1], Mapping) else None
            if not last_id:
                break
            after = str(last_id)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("oauth.discord_guilds_fetch_failed error_type=%s", type(exc).__name__)
        return None
    return frozenset(guild_ids)


async def _exchange_code(
    platform: str,
    creds: dict[str, str],
    code: str,
    redirect_uri: str,
    *,
    fetch_discord_guilds: bool = False,
) -> dict[str, Any]:
    """Exchange an authorization code for platform user info. Discord/Twitch/Slack/Google only."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        if platform == "discord":
            token_resp = await client.post(
                _TOKEN_URLS["discord"],
                content=urlencode(
                    {
                        "client_id": creds["client_id"],
                        "client_secret": creds["client_secret"],
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri,
                    }
                ),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            token_resp.raise_for_status()
            token_json = token_resp.json()
            access_token = token_json["access_token"]
            granted_scope = str(token_json.get("scope") or "")
            user_resp = await client.get(
                "https://discord.com/api/users/@me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            user_resp.raise_for_status()
            u = user_resp.json()
            avatar = (
                f"https://cdn.discordapp.com/avatars/{u['id']}/{u['avatar']}.png"
                if u.get("avatar")
                else None
            )
            result: dict[str, Any] = {
                "id": u["id"],
                "username": u["username"],
                "email": u.get("email"),
                # Discord asserts address verification with `verified: true`.
                "email_verified": u.get("verified") is True,
                "avatar_url": avatar,
                "primary_guild_id": _extract_discord_primary_guild_id(u),
            }
            if fetch_discord_guilds:
                if granted_scope and "guilds" not in granted_scope.split():
                    logger.warning("oauth.discord_guilds_scope_missing")
                    result["guild_ids"] = None
                else:
                    result["guild_ids"] = await _fetch_discord_user_guilds(client, access_token)
            return result

        if platform == "twitch":
            token_resp = await client.post(
                _TOKEN_URLS["twitch"],
                content=urlencode(
                    {
                        "client_id": creds["client_id"],
                        "client_secret": creds["client_secret"],
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri,
                    }
                ),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            token_resp.raise_for_status()
            access_token = token_resp.json()["access_token"]
            user_resp = await client.get(
                "https://api.twitch.tv/helix/users",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Client-Id": creds["client_id"],
                },
            )
            user_resp.raise_for_status()
            u = user_resp.json()["data"][0]
            return {
                "id": u["id"],
                "username": u["login"],
                "email": u.get("email"),
                # Helix carries no explicit verification assertion: treated as unverified.
                "email_verified": False,
                "avatar_url": u.get("profile_image_url"),
            }

        if platform == "slack":
            token_resp = await client.post(
                _TOKEN_URLS["slack"],
                content=urlencode(
                    {
                        "client_id": creds["client_id"],
                        "client_secret": creds["client_secret"],
                        "code": code,
                        "redirect_uri": redirect_uri,
                    }
                ),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            token_resp.raise_for_status()
            data = token_resp.json()
            if not data.get("ok"):
                raise bad_request(f"Slack OAuth error: {data.get('error')}")
            identity_resp = await client.get(
                "https://slack.com/api/users.identity",
                headers={"Authorization": f"Bearer {data['authed_user']['access_token']}"},
            )
            identity_resp.raise_for_status()
            identity = identity_resp.json()["user"]
            return {
                "id": identity["id"],
                "username": identity["name"],
                "email": identity.get("email"),
                # users.identity carries no explicit verification assertion: unverified.
                "email_verified": False,
                "avatar_url": identity.get("image_192") or identity.get("image_72"),
            }

        if platform == "google":
            token_resp = await client.post(
                _TOKEN_URLS["google"],
                content=urlencode(
                    {
                        "client_id": creds["client_id"],
                        "client_secret": creds["client_secret"],
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri,
                    }
                ),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            token_resp.raise_for_status()
            access_token = token_resp.json()["access_token"]
            user_resp = await client.get(
                _GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            user_resp.raise_for_status()
            u = user_resp.json()
            # OIDC sends a boolean; some deployments send the string "true". An address Google
            # has not verified is dropped outright (caller falls back to a placeholder).
            verified = u.get("email_verified") in (True, "true")
            return {
                "id": u["sub"],
                "username": u.get("name") or (u.get("email") or u["sub"]).split("@")[0],
                "email": u.get("email") if verified else None,
                "email_verified": verified,
                "avatar_url": u.get("picture"),
            }

        raise bad_request(f"OAuth exchange not implemented for {platform}")


async def _find_or_create_user_from_oauth(
    async_dal: Any,
    dal: Any,
    *,
    platform: str,
    user_data: dict[str, Any],
    cfg: HubAPIConfig | None = None,
) -> Any:
    """Resolve the hub user for an OAuth login. Never adopts an existing row by email.

    SECURITY: only ever resolves an existing user via an EXISTING, already-
    linked `(platform, platform_user_id)` row -- never by matching the
    OAuth provider's claimed email against `hub_users.email`. The
    original port of this function did the latter (faithfully matching
    Node's `authController.js::findOrCreateUserFromOAuth`, which has the
    identical bug): an attacker who registers an OAuth account using a
    victim's email (providers vary in whether that email is verified, and
    some don't verify it at all) would be silently logged in AS the
    victim's existing hub account. Fixed: an email match with no existing
    identity link raises `conflict()` instead of merging -- intentional
    linking only happens through the AUTHENTICATED `/oauth/<platform>/
    link` flow (`start_link`/`link_callback` below), where the caller has
    already proven who they are via their own session. See
    `hub_api/PORTING.md` for the writeup; this is a real, exploitable gap
    in the current Node source, not just a hypothetical one.

    Signup-domain policy (`services/email_verification.py`; applied when `cfg` is passed, i.e. on
    the real login callback): while the signup allowlist is set, a NEW OAuth user must have a
    provider email in an allowed domain (else `email_domain_not_allowed`, nothing created), is
    created pending and mailed a "someone requested an account" link (with a "this wasn't me"
    cancel link), and gets no session
    (`email_verification_required`) until verified. An existing unverified user of a restricted
    tenant is held at login the same way (`ev.hold_unverified_external_login`).
    """
    identity_rows = await async_dal.select_async(
        dal(
            (dal.hub_user_identities.platform == platform)
            & (dal.hub_user_identities.platform_user_id == user_data["id"])
        ),
        dal.hub_users.ALL,
        left=dal.hub_users.on(dal.hub_users.id == dal.hub_user_identities.hub_user_id),
    )
    if identity_rows:
        await async_dal.update_async(
            (dal.hub_user_identities.platform == platform)
            & (dal.hub_user_identities.platform_user_id == user_data["id"]),
            platform_username=user_data["username"],
            avatar_url=user_data.get("avatar_url"),
            last_used=datetime.now(UTC),
        )
        # A single table's `.ALL` selected against a LEFT JOIN condition
        # returns a flat Row (fields accessed directly), not nested under
        # `.hub_users` -- nesting only happens when >1 table's fields are
        # requested together (confirmed empirically; see PORTING.md).
        u = identity_rows[0]
        if cfg is not None:
            # Restricted tenant + still-unverified email: mail a link and hold the login.
            await ev.hold_unverified_external_login(async_dal, dal, cfg, row=u)
        return SessionUser(
            id=u.id,
            email=u.email,
            username=u.username,
            avatar_url=u.avatar_url,
            is_super_admin=await is_global_admin(async_dal, dal, user_id=int(u.id)),
            is_vendor=bool(u.is_vendor),
            is_analytics_consumer=bool(u.is_analytics_consumer),
        )

    if cfg is not None:
        await tap.enforce_registration_allowed(
            async_dal,
            dal,
            flow="oauth",
            tenant_slug=DEFAULT_TENANT_SLUG,
            platform=platform,
            discord_guild_ids=user_data.get("guild_ids"),
            discord_primary_guild_id=user_data.get("primary_guild_id"),
        )
    provider_email = user_data.get("email") or None
    provider_verified = bool(provider_email) and user_data.get("email_verified") is True
    needs_verification = cfg is not None and await ev.external_signup_needs_verification(
        async_dal, dal, email=provider_email
    )
    # An address the provider did not verify is only ever attached when WE are about to verify
    # it (restricted tenant hold); otherwise the account gets a synthetic placeholder, so an
    # unverified claim can never squat or be linked to a real address.
    email = (
        provider_email
        if provider_email and (provider_verified or needs_verification)
        else f"{user_data['username']}@{platform}.local"
    )
    existing = await async_dal.select_async(dal(dal.hub_users.email == email.lower()))
    if existing:
        raise conflict(
            "An account with this email already exists. Log in and link this "
            "platform from your account settings instead."
        )

    new_id = await async_dal.insert_async(
        dal.hub_users,
        email=email.lower(),
        username=user_data["username"],
        avatar_url=user_data.get("avatar_url"),
        is_active=True,
        email_verified=bool(provider_verified and not needs_verification),
        created_at=datetime.now(UTC),
    )
    user = SessionUser(
        id=new_id,
        email=email.lower(),
        username=user_data["username"],
        avatar_url=user_data.get("avatar_url"),
    )
    from services.auth_service import add_user_to_global_community

    await add_user_to_global_community(async_dal, dal, user_id=new_id)

    await async_dal.insert_async(
        dal.hub_user_identities,
        hub_user_id=user.id,
        platform=platform,
        platform_user_id=user_data["id"],
        platform_username=user_data["username"],
        avatar_url=user_data.get("avatar_url"),
        linked_at=datetime.now(UTC),
    )
    # The global-community membership above was created before this identity existed, so
    # re-check suppression now that the platform id is known (ban-evasion: an erased, banned
    # user signing up again with the same platform account).
    await ban_suppression.reapply_for_hub_user_async(async_dal, dal, hub_user_id=user.id)
    if needs_verification and cfg is not None:
        await ev.send_external_hold(async_dal, dal, cfg, user_id=int(new_id), email=email.lower())
        raise ev.verification_required()
    return user


async def oauth_callback(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    *,
    platform: str,
    code: str,
    state: str,
    callback_base_url: str,
    binding_nonce: str | None,
) -> str:
    """Complete an OAuth login. Returns a minted session JWT.

    An account with an active local MFA factor gets NO session here: the shared password-path
    gate raises `auth_service.MfaRequiredError` (opaque single-use pending token, auth method
    `oauth_<platform>`), and the route redirects to the webui MFA step instead.

    A browser that cannot present the nonce the state was bound to is refused (typed `ApiError`
    code `state_binding_mismatch`) BEFORE the state is consumed; absent/expired/replayed state
    raises code `invalid_or_expired_state`.
    """
    await login_providers.require_enabled(platform)
    is_desktop = state.startswith(DESKTOP_STATE_PREFIX)
    if not is_desktop:
        try:
            verify_state_binding(state, binding_nonce)
        except InstallStateError as exc:
            raise ApiError("OAuth state is not bound to this browser", 400, exc.code) from exc
    state_query = (
        (dal.hub_oauth_states.state == state)
        & (dal.hub_oauth_states.platform == platform)
        & (dal.hub_oauth_states.expires_at > datetime.now(UTC))
    )
    if is_desktop:
        state_query = state_query & (dal.hub_oauth_states.mode == DESKTOP_MODE_LOGIN)
    state_rows = await async_dal.select_async(dal(state_query))
    if not state_rows:
        raise ApiError("Invalid or expired OAuth state", 400, ERR_STATE)
    await async_dal.delete_async(dal.hub_oauth_states.state == state)

    redirect_uri = f"{callback_base_url}/api/v1/auth/oauth/{platform}/callback"
    creds = await _get_platform_credentials(async_dal, dal, platform)
    fetch_discord_guilds = False
    if platform == "discord":
        policy = await tap.resolve_tenant_access_policy(
            async_dal, dal, tenant_slug=DEFAULT_TENANT_SLUG
        )
        fetch_discord_guilds = policy.requires_discord_guilds_scope
    try:
        # Keep the 4-positional-arg call when guilds are not needed so monkeypatched test stubs
        # with the legacy signature keep working.
        if fetch_discord_guilds:
            user_data = await _exchange_code(
                platform, creds, code, redirect_uri, fetch_discord_guilds=True
            )
        else:
            user_data = await _exchange_code(platform, creds, code, redirect_uri)
    except httpx.HTTPStatusError as exc:
        logger.error(
            "oauth.exchange_failed platform=%s status=%d body=%s",
            platform,
            exc.response.status_code,
            exc.response.text[:300],
        )
        raise bad_request("OAuth provider rejected the login") from exc
    user = await _find_or_create_user_from_oauth(
        async_dal, dal, platform=platform, user_data=user_data, cfg=cfg
    )
    auth_method = f"oauth_{platform}"
    await _require_mfa_if_enrolled(
        async_dal,
        dal,
        user_id=int(user.id),
        tenant_id=None,
        tenant_slug=DEFAULT_TENANT_SLUG,
        auth_method=auth_method,
    )
    return await create_session_token(async_dal, dal, cfg, user=user, auth_method=auth_method)


async def create_oauth_exchange_code(
    async_dal: Any,
    dal: Any,
    *,
    token: str,
    platform: str,
    desktop: bool = False,
    code_challenge: str | None = None,
) -> tuple[str, str]:
    """Mint a short-lived, single-use opaque code standing in for a just-issued session JWT.

    Used by `blueprints/v1/auth.py::oauth_callback` to hand the session off
    to the frontend via the OAuth redirect WITHOUT putting the JWT itself in
    the URL -- query strings leak into proxy/access logs, browser history,
    and the `Referer` header of any outbound request the callback page
    happens to make. The code is redeemed exactly once, server-side, via
    `redeem_oauth_exchange_code` (`POST /api/v1/auth/exchange`).

    Returns `(code, binding_nonce)`: the code embeds only SHA-256(nonce), and the caller MUST set
    the nonce as the `EXCHANGE_BINDING_COOKIE` on the redirect, so a code leaked or injected into
    another browser cannot be redeemed there (login CSRF / session fixation).
    """
    nonce = new_nonce()
    if desktop:
        # No browser binding on the desktop hop: the PKCE challenge IS the binding.
        code_challenge = validate_pkce_challenge(code_challenge, "S256")
        code = f"{DESKTOP_STATE_PREFIX}{secrets.token_urlsafe(32)}"
    else:
        code = bound_state(secrets.token_urlsafe(32), nonce)
    await async_dal.insert_async(
        dal.hub_oauth_exchange_codes,
        code=code,
        token=token,
        platform=platform,
        used=False,
        code_challenge=code_challenge if desktop else None,
        expires_at=datetime.now(UTC) + timedelta(seconds=EXCHANGE_CODE_TTL_SECONDS),
        created_at=datetime.now(UTC),
    )
    return code, nonce


async def _verify_desktop_pkce(
    async_dal: Any, dal: Any, *, code: str, code_verifier: str | None
) -> None:
    """Raise 400 unless `code_verifier` S256-matches the desktop exchange code's challenge."""
    if not code_verifier or not _PKCE_VERIFIER_RE.fullmatch(code_verifier):
        raise ApiError("code_verifier is required for desktop exchange", 400, ERR_PKCE_REQUIRED)
    rows = await async_dal.select_async(
        dal(
            (dal.hub_oauth_exchange_codes.code == code)
            & (dal.hub_oauth_exchange_codes.used == False)  # noqa: E712 - pydal Field comparison
            & (dal.hub_oauth_exchange_codes.expires_at > datetime.now(UTC))
        )
    )
    row = rows.first() if rows else None
    if row is None:
        raise ApiError("Invalid or expired exchange code", 400, ERR_STATE)
    stored = getattr(row, "code_challenge", None)
    if not stored or not secrets.compare_digest(str(stored), pkce_s256(code_verifier)):
        logger.warning("auth.exchange.pkce_mismatch")
        raise ApiError("code_verifier does not match", 400, ERR_PKCE_MISMATCH)


async def redeem_oauth_exchange_code(
    async_dal: Any,
    dal: Any,
    *,
    code: str,
    binding_nonce: str | None,
    code_verifier: str | None = None,
) -> str:
    """Redeem a single-use OAuth exchange code for the session JWT it stands in for.

    The `UPDATE ... WHERE used = FALSE AND expires_at > NOW()` clause is the
    atomic claim -- the database (not a separate app-level lock) decides
    which concurrent caller, if any, wins a race against the same code,
    mirroring `community_welcomed_users`'s `ON CONFLICT DO NOTHING` pattern
    (migration 068). A second redemption attempt against the same code
    updates zero rows and is rejected, same as an unknown or expired one. The browser binding is
    verified in constant time BEFORE the claim, so a foreign browser cannot burn the code
    (typed `ApiError`: `state_binding_mismatch` / `invalid_or_expired_state`). A desktop
    (`desktop_`) code has no browser binding; it instead requires the PKCE `code_verifier`
    whose S256 matches the challenge the client sent on `/oauth/<platform>` -- also checked
    BEFORE the claim (`pkce_required` / `pkce_verifier_mismatch`), so an intercepted code is
    useless and cannot be burned by a party without the verifier.
    """
    if code.startswith(DESKTOP_STATE_PREFIX):
        await _verify_desktop_pkce(async_dal, dal, code=code, code_verifier=code_verifier)
    else:
        try:
            verify_state_binding(code, binding_nonce)
        except InstallStateError as exc:
            raise ApiError("exchange code is not bound to this browser", 400, exc.code) from exc
    claimed = await async_dal.update_async(
        (dal.hub_oauth_exchange_codes.code == code)
        & (dal.hub_oauth_exchange_codes.used == False)  # noqa: E712 - pydal Field comparison
        & (dal.hub_oauth_exchange_codes.expires_at > datetime.now(UTC)),
        used=True,
        used_at=datetime.now(UTC),
    )
    if not claimed:
        raise ApiError("Invalid or expired exchange code", 400, ERR_STATE)

    rows = await async_dal.select_async(dal(dal.hub_oauth_exchange_codes.code == code))
    return str(rows.first().token)


async def start_link(
    async_dal: Any,
    dal: Any,
    *,
    platform: str,
    user_id: int,
    callback_base_url: str,
    binding_nonce: str,
) -> tuple[str, str]:
    """Start linking `platform` to the currently-authenticated user.

    `binding_nonce` is the initiating browser's cookie nonce; the state embeds only its hash.
    """
    _require_valid_platform(platform)
    await login_providers.require_enabled(platform)
    state = bound_state(secrets.token_hex(16), binding_nonce)
    redirect_uri = f"{callback_base_url}/api/v1/auth/oauth/{platform}/link-callback"

    await async_dal.insert_async(
        dal.hub_oauth_states,
        state=state,
        mode="link",
        platform=platform,
        user_id=user_id,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        created_at=datetime.now(UTC),
    )

    creds = await _get_platform_credentials(async_dal, dal, platform)
    if not creds["client_id"]:
        raise bad_request(f"No OAuth credentials configured for {platform}")
    return _generate_authorize_url(platform, creds["client_id"], redirect_uri, state), state


async def link_callback(
    async_dal: Any,
    dal: Any,
    *,
    platform: str,
    code: str,
    state: str,
    callback_base_url: str,
    binding_nonce: str | None,
) -> None:
    """Complete an OAuth account-link flow for an already-authenticated user.

    Refuses (typed `ApiError`, code `state_binding_mismatch`) any browser that cannot present the
    nonce the state was bound to, BEFORE the state is consumed.
    """
    await login_providers.require_enabled(platform)
    try:
        verify_state_binding(state, binding_nonce)
    except InstallStateError as exc:
        raise ApiError("OAuth state is not bound to this browser", 400, exc.code) from exc
    state_rows = await async_dal.select_async(
        dal(
            (dal.hub_oauth_states.state == state)
            & (dal.hub_oauth_states.platform == platform)
            & (dal.hub_oauth_states.mode == "link")
            & (dal.hub_oauth_states.expires_at > datetime.now(UTC))
        )
    )
    if not state_rows:
        raise ApiError("Invalid or expired OAuth state", 400, ERR_STATE)
    user_id = state_rows.first().user_id
    await async_dal.delete_async(dal.hub_oauth_states.state == state)

    redirect_uri = f"{callback_base_url}/api/v1/auth/oauth/{platform}/link-callback"
    creds = await _get_platform_credentials(async_dal, dal, platform)
    user_data = await _exchange_code(platform, creds, code, redirect_uri)

    existing = await async_dal.select_async(
        dal(
            (dal.hub_user_identities.platform == platform)
            & (dal.hub_user_identities.platform_user_id == user_data["id"])
        )
    )
    if existing and existing.first().hub_user_id != user_id:
        raise bad_request("Platform account already linked to another user")
    if existing:
        # Already linked to this same user -- but a previous attempt may have inserted the link and
        # then failed inside the suppression re-check (e.g. key outage): re-run it so a retry can
        # never leave a banned person's memberships un-flipped.
        await ban_suppression.reapply_for_hub_user_async(async_dal, dal, hub_user_id=user_id)
        return

    await async_dal.insert_async(
        dal.hub_user_identities,
        hub_user_id=user_id,
        platform=platform,
        platform_user_id=user_data["id"],
        platform_username=user_data["username"],
        avatar_url=user_data.get("avatar_url"),
        linked_at=datetime.now(UTC),
        last_used=datetime.now(UTC),
    )
    await identity_audit.record_identity_event(
        async_dal, dal, user_id=user_id, platform=platform, action="identity.linked", via="oauth"
    )
    # A banned person may join a community first and link the banned platform account later:
    # re-apply any matching suppression to this user's memberships now that the id is known.
    await ban_suppression.reapply_for_hub_user_async(async_dal, dal, hub_user_id=user_id)


async def unlink_account(
    async_dal: Any,
    dal: Any,
    *,
    user_id: int,
    platform: str,
    keep_session_id: int | None = None,
) -> None:
    """Unlink a linked platform identity and sign the user out everywhere else.

    A login method removed because it is compromised (a hijacked Discord account) must not leave
    the sessions that method opened alive, so every OTHER login session ends -- `keep_session_id`
    (the caller's own) stays signed in. A platform outside `VALID_PLATFORMS` is 400; a platform the
    caller has no link for is 404 (never a silent success).
    """
    if platform not in VALID_PLATFORMS:
        raise bad_request("Unsupported platform")
    linked = await async_dal.count_async(
        (dal.hub_user_identities.hub_user_id == user_id)
        & (dal.hub_user_identities.platform == platform)
    )
    if not linked:
        raise not_found("No linked account for this platform")

    user_rows = await async_dal.select_async(dal(dal.hub_users.id == user_id))
    has_password = bool(user_rows) and user_rows.first().password_hash

    if not has_password:
        count = await async_dal.count_async(dal.hub_user_identities.hub_user_id == user_id)
        if count <= 1:
            raise bad_request(
                "Cannot unlink last platform without a password. Please set a password first."
            )

    removed = await async_dal.delete_async(
        (dal.hub_user_identities.hub_user_id == user_id)
        & (dal.hub_user_identities.platform == platform)
    )
    if not removed:
        raise not_found("No linked account for this platform")
    await session_service.revoke_other_sessions(
        async_dal,
        dal,
        user_id=user_id,
        keep_session_id=keep_session_id,
        reason="identity_unlinked",
    )
    await identity_audit.record_identity_event(
        async_dal,
        dal,
        user_id=user_id,
        platform=platform,
        action="identity.unlinked",
        via="oauth",
    )
