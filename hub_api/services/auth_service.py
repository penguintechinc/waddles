"""Auth business logic -- ported from `authController.js`.

Local email/password auth, legacy admin login, temp-password login,
session/JWT issuance, and account bookkeeping (email verification,
password changes, tenant login info). OAuth flows live in
`oauth_service.py`; passkey flows in `passkey_service.py` -- both call
back into this module's `create_session_token()` so every login path
mints an identical token shape.

JWT contract: minted via `flask_core.auth.create_jwt_token` --
`sub`/`tenant`/`scope`/`roles` claims only (security.md's mandatory JWT
claims), not Node's ad-hoc `{userId, isSuperAdmin, isVendor,
tenantScopes, ...}` payload. Node's booleans are translated into
`flask_core.auth.SCOPE_BUNDLES` scope strings (global admin bundle for a
system-tenant admin, `global_identity.is_global_admin`; tenant admin/maintainer bundle from
`tenant_admins.role`) rather than carried as custom claims -- security.md: "never
branch on role names", scopes are the only thing `require_scope` checks.
The response BODY (not the JWT) still carries `isSuperAdmin`/`isVendor`/
etc. for the frontend, read straight from the DB row -- the JWT is
opaque to the browser (`localStorage.getItem('token')`, sent as a Bearer
header only, never decoded client-side; see `AuthContext.jsx`).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, cast
from urllib.parse import urlencode

import bcrypt
import httpx
from flask_core.auth import (
    DEFAULT_TENANT_SLUG,
    JWT_CLOCK_SKEW_SECONDS,
    SCOPE_BUNDLES,
    SCOPE_COMMUNITIES_CREATE,
    create_jwt_token,
    verify_jwt_token,
)
from flask_core.token_revocation import get_token_revocation
from opentelemetry import metrics
from quart import current_app, has_app_context, has_request_context

from config import HubAPIConfig
from services import email_service, mfa_service, session_service
from services import email_verification as ev
from services import tenant_access_policy as tap
from services.audit_http import record_session_issued, record_session_revoked
from services.community_authz import member_role_scopes
from services.errors import ApiError, bad_request, forbidden, not_found, unauthorized
from services.global_identity import is_global_admin
from services.member_roles import COMMUNITY_MEMBER_ROLE, set_member_role_async
from services.membership_state import MembershipState
from services.scope_registry import all_scopes
from services.session_cookie import issue_refresh_cookie

logger = logging.getLogger(__name__)

SALT_ROUNDS = 12  # matches authController.js's SALT_ROUNDS


@dataclass(slots=True, frozen=True)
class SessionUser:
    """Row-shaped view of `hub_users` used to mint a session + build the response body."""

    id: int
    email: str | None
    username: str | None
    avatar_url: str | None = None
    is_super_admin: bool = False
    is_vendor: bool = False
    is_analytics_consumer: bool = False


@dataclass(slots=True, frozen=True)
class LoginResult:
    """Login result."""

    token: str
    user_id: int
    email: str | None
    username: str | None
    avatar_url: str | None
    is_super_admin: bool
    is_vendor: bool
    is_analytics_consumer: bool
    linked_platforms: list[str] = field(default_factory=list)


async def _hash_password(password: str, rounds: int = SALT_ROUNDS) -> str:
    def _hash() -> str:
        return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=rounds)).decode()

    return await asyncio.to_thread(_hash)


async def _verify_password(password: str, password_hash: str) -> bool:
    def _verify() -> bool:
        return bcrypt.checkpw(password.encode(), password_hash.encode())

    return await asyncio.to_thread(_verify)


async def get_hub_settings_map(async_dal: Any, dal: Any) -> dict[str, str]:
    """`hub_settings` key/value rows -> dict. Read-only reference table."""
    rows = await async_dal.select_async(dal(dal.hub_settings))
    return {row.setting_key: row.setting_value for row in rows}


_ALTCHA_MAX_NUMBER = 50_000
_ALTCHA_TTL_SECONDS = 300
_ALTCHA_EXPIRY_SLACK_SECONDS = 30
_ALTCHA_MAC_PERSON = b"login-altcha-v1"
_ALTCHA_USED_PREFIX = "hub_api:altcha:used:"
_ALTCHA_RATE_PREFIX = "hub_api:altcha:rl:"
ALTCHA_CHALLENGE_RATE_LIMIT = 20
ALTCHA_CHALLENGE_RATE_WINDOW_SECONDS = 60
#: `<24 hex>?expires=<digits>&` -- the `&` terminator makes the salt/number boundary
#: unambiguous, so digits cannot be shifted from the number into the signed expiry.
_ALTCHA_SALT_RE = re.compile(r"[0-9a-f]{24}\?expires=([0-9]{1,12})&", re.ASCII)
_ALTCHA_HEX64_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)


def _no_altcha_store() -> Any:
    """Default store provider before a blueprint registers one: no shared store (fail closed)."""
    return None


#: Resolver for the shared Valkey client; `blueprints/v1/auth.py` swaps in the real one.
altcha_store_provider: Any = _no_altcha_store


def altcha_unavailable() -> ApiError:
    """Uniform fail-closed 503 for a missing secret or an unavailable shared store."""
    return ApiError("CAPTCHA service unavailable", 503, "SERVICE_UNAVAILABLE")


def altcha_signature(secret: str, salt: str, challenge: str) -> str:
    """Keyed BLAKE2b-256 MAC over `salt` AND `challenge`, domain-separated for login ALTCHA.

    Fields are length-prefixed so the (salt, challenge) split is unambiguous. The secret is
    pre-hashed so any-length config values fit BLAKE2b's 64-byte key limit. Server-issued and
    server-verified; the widget treats the signature as opaque.
    """
    key = hashlib.blake2b(secret.encode(), digest_size=32, person=_ALTCHA_MAC_PERSON).digest()
    salt_b, challenge_b = salt.encode(), challenge.encode()
    message = len(salt_b).to_bytes(4, "big") + salt_b + len(challenge_b).to_bytes(4, "big")
    return hashlib.blake2b(
        message + challenge_b, digest_size=32, key=key, person=_ALTCHA_MAC_PERSON
    ).hexdigest()


def create_altcha_challenge(
    hmac_key: str,
    *,
    max_number: int = _ALTCHA_MAX_NUMBER,
    ttl_seconds: int = _ALTCHA_TTL_SECONDS,
) -> dict[str, Any]:
    """Build an ALTCHA SHA-256 proof-of-work challenge signed with `hmac_key` (503 if unset)."""
    if not hmac_key:
        raise altcha_unavailable()
    expires = int(time.time()) + ttl_seconds
    salt = f"{secrets.token_hex(12)}?expires={expires}&"
    secret_number = secrets.randbelow(max_number + 1)
    challenge = hashlib.sha256(f"{salt}{secret_number}".encode()).hexdigest()
    return {
        "algorithm": "SHA-256",
        "challenge": challenge,
        "maxnumber": max_number,
        "salt": salt,
        "signature": altcha_signature(hmac_key, salt, challenge),
    }


async def enforce_altcha_rate_limit(store: Any, client_ip: str) -> None:
    """Per-IP fixed-window limit on challenge issuance; 429 when exceeded, 503 on store error."""
    key = f"{_ALTCHA_RATE_PREFIX}{client_ip}"
    try:
        async with store.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, ALTCHA_CHALLENGE_RATE_WINDOW_SECONDS, nx=True)
            results = await pipe.execute()
    except Exception as exc:
        logger.error("altcha rate-limit store failure: %s", type(exc).__name__)
        raise altcha_unavailable() from exc
    if int(results[0]) > ALTCHA_CHALLENGE_RATE_LIMIT:
        raise ApiError("Rate limit exceeded. Please try again later.", 429, "RATE_LIMIT_EXCEEDED")


def _decode_altcha_payload(payload_b64: str) -> dict[str, Any] | None:
    """Decode the widget payload to a dict, or None if it is not well-formed."""
    try:
        data = json.loads(base64.b64decode(payload_b64, validate=True).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


async def verify_altcha_payload(payload_b64: str, hmac_key: str, store: Any) -> bool:
    """Verify and consume (single-use) a base64 ALTCHA widget payload.

    Returns False for any invalid payload. Raises a 503 `ApiError` when the dedicated secret is
    unset or the shared single-use store errors (fail closed, never open).
    """
    if not hmac_key:
        raise altcha_unavailable()
    if not payload_b64:
        return False
    data = _decode_altcha_payload(payload_b64)
    if data is None:
        return False

    challenge = data.get("challenge")
    salt = data.get("salt")
    signature = data.get("signature")
    number = data.get("number")
    if (
        data.get("algorithm") != "SHA-256"
        or not isinstance(challenge, str)
        or not isinstance(salt, str)
        or not isinstance(signature, str)
        or isinstance(number, bool)
        or not isinstance(number, int)
        or not 0 <= number <= _ALTCHA_MAX_NUMBER
        or not _ALTCHA_HEX64_RE.fullmatch(challenge)
    ):
        return False

    salt_match = _ALTCHA_SALT_RE.fullmatch(salt)
    if salt_match is None:
        return False
    now = int(time.time())
    expires = int(salt_match.group(1))
    if not now <= expires <= now + _ALTCHA_TTL_SECONDS + _ALTCHA_EXPIRY_SLACK_SECONDS:
        return False

    expected = altcha_signature(hmac_key, salt, challenge)
    if not secrets.compare_digest(signature.encode(), expected.encode()):
        return False
    computed = hashlib.sha256(f"{salt}{number}".encode()).hexdigest()
    if not secrets.compare_digest(computed.encode(), challenge.encode()):
        return False

    ttl = expires - now + _ALTCHA_EXPIRY_SLACK_SECONDS
    try:
        first_use = await store.set(f"{_ALTCHA_USED_PREFIX}{challenge}", "1", nx=True, ex=ttl)
    except Exception as exc:
        logger.error("altcha single-use store failure: %s", type(exc).__name__)
        raise altcha_unavailable() from exc
    return bool(first_use)


async def validate_captcha(
    provider: str, secret_key: str, token: str, remote_ip: str | None, store: Any = None
) -> bool:
    """Validate a CAPTCHA token (ALTCHA, Turnstile, or reCAPTCHA). Fails closed on any error."""
    if provider == "altcha":
        if store is None:
            raise altcha_unavailable()
        return await verify_altcha_payload(token, secret_key, store)
    url = (
        "https://challenges.cloudflare.com/turnstile/v0/siteverify"
        if provider == "turnstile"
        else "https://www.google.com/recaptcha/api/siteverify"
    )
    params = {"secret": secret_key, "response": token}
    if remote_ip:
        params["remoteip"] = remote_ip
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                content=urlencode(params),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            return bool(resp.json().get("success") is True)
    except (httpx.HTTPError, ValueError):
        return False


def _current_install_dal() -> Any:
    """Return the app's ``install_dal`` when inside a Quart app context, else None."""
    if not has_app_context():
        return None
    return current_app.config.get("install_dal")


async def _scopes_for(
    async_dal: Any,
    dal: Any,
    *,
    user: SessionUser | None,
    tenant_id: int | None,
    install_dal: Any = None,
) -> tuple[list[str], set[str]]:
    """Derive a session's `roles` (audit-only) and OIDC scopes from DB flags + tenant role.

    The one place scope bundles are expanded, shared by the login mint and the refresh mint so a
    refreshed token reflects the user's CURRENT roles (a demotion lands within one refresh).
    """
    roles: list[str] = []
    scopes: set[str] = set(SCOPE_BUNDLES["global"]["viewer"])  # every session gets *:read
    if user is None:
        return roles, scopes
    if await is_global_admin(async_dal, dal, user_id=user.id):
        roles.extend(["admin", "super_admin"])
        scopes.update(SCOPE_BUNDLES["global"]["admin"])
    if user.is_vendor:
        roles.append("vendor")
        # `vendor:onboard` gates `POST /apps/{app_id}/versions`'s vendor path
        # (`services/vendor_bundle_authz.py`) -- a boolean flag on `hub_users` needs a real
        # scope grant at mint time, not just an audit-only `roles` entry (security.md: scopes
        # only, never role names).
        scopes.add("vendor:onboard")
    if user.is_analytics_consumer:
        # Analytics-module port (M9): `analytics:read` is the pre-existing scope name from
        # security.md's own SCOPE_BUNDLES table; `hub_users.is_analytics_consumer` (M1,
        # `060_analytics_consumer_role.sql`) needs a scope grant at mint time to satisfy
        # `blueprints/v1/analytics.py`'s platform-overview gate.
        scopes.add("analytics:read")

    if tenant_id is not None:
        ta_rows = await async_dal.select_async(
            dal((dal.tenant_admins.tenant_id == tenant_id) & (dal.tenant_admins.user_id == user.id))
        )
        if ta_rows:
            role = ta_rows.first().role
            if role == "tenant-owner":
                scopes.update(SCOPE_BUNDLES["tenant"]["admin"])
            elif role == "tenant-admin":
                scopes.update(SCOPE_BUNDLES["tenant"]["maintainer"])
    if SCOPE_COMMUNITIES_CREATE not in scopes and await tap.is_user_verified(
        async_dal, dal, user_id=user.id, install_dal=install_dal
    ):
        scopes.add(SCOPE_COMMUNITIES_CREATE)
    return roles, scopes


async def _issued_at_after_revocations(user: SessionUser | None) -> int | None:
    """An `iat` that no earlier revoke-all of `user` can sweep, or `None` to mint with "now".

    `iat` has one-second resolution and a per-user revocation rejects `iat <= cutoff`, so a
    login in the very second a password changed (or an admin revoked) would be rejected on its
    first use. When such a cutoff exists the new token is stamped one second past it -- never
    more than the verifier's clock-skew allowance ahead of now.
    """
    if user is None:
        return None
    floor: int | None = await get_token_revocation().aissue_floor(str(user.id))
    if floor is None:
        return None
    now = int(time.time())
    if floor + 1 <= now:
        return None
    return int(min(floor + 1, now + int(JWT_CLOCK_SKEW_SECONDS)))


def _mint_access_token(
    cfg: HubAPIConfig,
    *,
    user: SessionUser | None,
    username_override: str | None,
    roles: list[str],
    scopes: set[str],
    tenant: str,
    session_id: int | None,
    issued_at: int | None = None,
    amr: list[str] | None = None,
    auth_time: int | None = None,
) -> str:
    """Mint the short-lived (15 min) access JWT: `jti` always, `sid` when in a session.

    `amr` / `auth_time` (OIDC) describe the authentication EVENT that opened this token; a
    refresh re-mints without them, so a step-up never outlives its own 5-minute window.
    """
    # flask_core is `follow_imports = "skip"` -- create_jwt_token() is typed Any from mypy's
    # perspective; cast to the real, stable return type.
    return cast(
        str,
        create_jwt_token(
            user_id=str(user.id if user is not None else 0),
            username=(user.username if user is not None else username_override) or "",
            email=(user.email if user is not None else None) or "",
            roles=roles,
            tenant=tenant,
            scope=" ".join(sorted(scopes)),
            session_id=str(session_id) if session_id is not None else None,
            issued_at=issued_at,
            amr=amr,
            auth_time=auth_time,
        ),
    )


async def create_session_token(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    *,
    user: SessionUser | None,
    username_override: str | None = None,
    tenant_id: int | None = None,
    tenant_slug: str | None = None,
    requires_oauth_link: bool = False,
    auth_method: str = "unspecified",
    amr: list[str] | None = None,
) -> str:
    """Open a login session and mint its first access JWT (`flask_core.auth.create_jwt_token`).

    `user` is `None` for the temp-password pending-link flow (Node's
    `createSession({userId: null, ...})`) -- `sub` becomes `"0"` in that
    case (flask_core's `create_jwt_token` requires a `user_id`; there is
    no "no subject" JWT) and no refresh token is issued: a pending-link session lives only its
    short access TTL. `tenant` is always set -- `DEFAULT_TENANT_SLUG`
    ("default") when the caller has no tenant context, per security.md
    Tenant Isolation ("there is no untenanted token").

    For a real user this also opens the `hub_sessions` row (`services/session_service.py`) and,
    inside a request, registers the HttpOnly refresh cookie -- so every login path (password /
    OAuth-SSO / passkey / registration) delivers the rotating refresh token without each route
    having to remember to. The returned access token carries that session's `sid`.

    Every login path funnels through here, so this is also the one place session issuance
    (password / OAuth-SSO / passkey) is written to the tamper-evident audit log;
    `auth_method` names the path (an identifier, never user input). The audit write happens
    BEFORE the session row is persisted and raises `AuditWriteError` on failure, so a
    session the audit log cannot account for is never issued (entitled tenants only).
    """
    roles, scopes = await _scopes_for(
        async_dal,
        dal,
        user=user,
        tenant_id=tenant_id,
        install_dal=_current_install_dal(),
    )
    resolved_tenant = tenant_slug or DEFAULT_TENANT_SLUG

    await record_session_issued(
        user_id=user.id if user is not None else None,
        tenant_id=tenant_id,
        tenant_slug=resolved_tenant,
        auth_method=auth_method,
        pending_link=requires_oauth_link,
    )

    session_id: int | None = None
    if user is not None:
        opened = await session_service.open_session(
            async_dal,
            dal,
            cfg,
            user_id=user.id,
            tenant_slug=resolved_tenant,
            username=user.username,
            avatar_url=user.avatar_url,
        )
        session_id = opened.session_id
        if has_request_context():
            issue_refresh_cookie(opened.refresh_token, max_age=cfg.refresh_token_ttl_seconds)
        else:
            logger.debug("no request context: refresh token not delivered via cookie")

    return _mint_access_token(
        cfg,
        user=user,
        username_override=username_override,
        roles=roles,
        scopes=scopes,
        tenant=resolved_tenant,
        session_id=session_id,
        issued_at=await _issued_at_after_revocations(user),
        amr=amr,
        auth_time=int(time.time()) if amr is not None else None,
    )


async def add_user_to_global_community(async_dal: Any, dal: Any, *, user_id: int) -> None:
    """Auto-add a new user to the global community. Never fails registration -- logs and returns.

    Node reads `config->>'is_global' = 'true'` (JSONB), not the `is_global`
    boolean column also present on `communities` -- two competing signals
    that predate this port; preserved as-is (no behavior change), not
    silently "fixed" to use the boolean column.
    """
    try:
        rows = await async_dal.executesql_async(
            "SELECT id FROM communities WHERE config->>'is_global' = 'true' "
            "AND is_active = true LIMIT 1"
        )
        if not rows:
            return
        community_id = rows[0][0]
        # Linked to the seeded `member` role (scopes resolve through `community_role_id`); an
        # existing membership is left as is (joining never demotes).
        await set_member_role_async(
            async_dal,
            dal,
            community_id=community_id,
            role=COMMUNITY_MEMBER_ROLE,
            user_id=user_id,
            add=True,
        )
        await async_dal.executesql_async(
            "UPDATE communities SET member_count = ("
            "  SELECT COUNT(*) FROM community_members "
            "  WHERE community_id = %s AND is_active = true"
            ") WHERE id = %s",
            [community_id, community_id],
        )
    except Exception as exc:  # noqa: BLE001 - must never fail registration, matches Node's try/catch
        logger.error(
            "CRITICAL: failed to add user to global community",
            extra={"user_id": user_id, "error": str(exc)},
        )


async def _register_pending_job(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    *,
    email: str,
    password_hash: str,
    username: str | None,
) -> None:
    """Background half of a verification-required signup (everything that depends on existence).

    Existing address: mail its owner a "someone tried to register" notice, create nothing.
    New address: create the pending account and mail the verification + "not me" links.
    """
    existing = await async_dal.select_async(dal(dal.hub_users.email == email))
    if existing:
        ev.verification_events.add(1, {"event": "register", "outcome": "existing_notified"})
        await ev.send_existing_account_notice(cfg, to_email=email)
        return
    user_id = await async_dal.insert_async(
        dal.hub_users,
        email=email,
        password_hash=password_hash,
        username=username or email,
        is_active=True,
        email_verified=False,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    # add_user_to_global_community() never raises -- it logs internally and returns.
    await add_user_to_global_community(async_dal, dal, user_id=int(user_id))
    ev.verification_events.add(1, {"event": "register", "outcome": "pending_created"})
    await ev.issue_and_send(async_dal, dal, cfg, user_id=int(user_id), email=email)


async def register(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    *,
    email: str,
    password: str,
    username: str | None,
    captcha_token: str | None,
    remote_ip: str | None,
    altcha_store: Any = None,
    tenant_slug: str = DEFAULT_TENANT_SLUG,
) -> tuple[bool, LoginResult | None]:
    """Register a local user. Returns `(requires_verification, result)`.

    With verification enforced the answer is ALWAYS `(True, None)` (the route's fixed 202) for
    new and already-registered addresses alike: the existence-dependent work (lookup, insert,
    mail) runs in a background job so neither the body nor the latency reveals the account.
    """
    if not email or not password:
        raise bad_request("Email and password required")

    settings = await get_hub_settings_map(async_dal, dal)
    if settings.get("signup_enabled") != "true" or settings.get("email_configured") != "true":
        raise forbidden("Registration is currently disabled")

    captcha_provider = settings.get("captcha_provider", "none")
    captcha_secret = settings.get("captcha_secret_key", "")
    if captcha_provider == "altcha" or (captcha_provider != "none" and captcha_secret):
        # ALTCHA uses the DEDICATED `ALTCHA_HMAC_KEY` (never hub_settings / the app secret).
        secret_for_check = cfg.altcha_hmac_key if captcha_provider == "altcha" else captcha_secret
        if not captcha_token:
            raise bad_request("CAPTCHA verification required")
        if not await validate_captcha(
            captcha_provider,
            secret_for_check,
            captcha_token,
            remote_ip,
            altcha_store if altcha_store is not None else altcha_store_provider(),
        ):
            raise bad_request("CAPTCHA verification failed")

    await tap.enforce_registration_allowed(async_dal, dal, flow="local", tenant_slug=tenant_slug)

    email_lower = ev.normalize_email(email)
    if not email_lower or "@" not in email_lower:
        raise bad_request("A valid email address is required")
    policy = await ev.resolve_signup_policy(async_dal, dal, tenant_slug=tenant_slug)
    if not policy.allows(email_lower):
        raise ApiError("Registration is restricted to specific email domains", 403, ev.ERR_DOMAIN)

    # Local signups are always pending until verified (services/email_verification.py); only
    # the platform-wide `waddles.disable-email-verification` kill switch restores the legacy
    # opt-in setting.
    require_verification = (
        await ev.enforced() or settings.get("signup_require_email_verification") == "true"
    )
    if require_verification:
        ev.require_configured()  # global config, not account-dependent: fail loud up front
        # Hashed for EVERY request so the expensive step costs the same for known addresses.
        password_hash = await _hash_password(password)
        if await ev.charge_send_budget(cfg):
            ev.schedule(
                _register_pending_job(
                    async_dal,
                    dal,
                    cfg,
                    email=email_lower,
                    password_hash=password_hash,
                    username=username,
                ),
                name="register",
            )
        return True, None

    # Legacy path (kill switch ON and opt-in setting OFF): an immediate session for a new
    # account. An existing address still gets the uniform 202 and its owner a notice.
    existing = await async_dal.select_async(dal(dal.hub_users.email == email_lower))
    if existing:
        if email_service.is_configured() and await ev.charge_send_budget(cfg):
            ev.schedule(
                ev.send_existing_account_notice(cfg, to_email=email_lower), name="register_notice"
            )
        return True, None
    password_hash = await _hash_password(password)
    user_id = await async_dal.insert_async(
        dal.hub_users,
        email=email_lower,
        password_hash=password_hash,
        username=username or email_lower,
        is_active=True,
        email_verified=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    await add_user_to_global_community(async_dal, dal, user_id=user_id)

    user = SessionUser(id=user_id, email=email_lower, username=username or email_lower)
    token = await create_session_token(async_dal, dal, cfg, user=user, auth_method="register")
    return False, LoginResult(
        token=token,
        user_id=user.id,
        email=user.email,
        username=user.username,
        avatar_url=None,
        is_super_admin=False,
        is_vendor=False,
        is_analytics_consumer=False,
    )


async def _row_for_token(async_dal: Any, dal: Any, token: str) -> Any:
    """Resolve a live (unexpired, constant-time-matched) verification token to its user row.

    Tampered, reused and oversize tokens all raise the same 400; expiry has its own message.
    """
    if not token:
        raise bad_request("Verification token required")
    invalid = bad_request("Invalid or expired verification token")
    if len(token) > 256:
        raise invalid
    rows = await async_dal.select_async(
        dal(dal.hub_users.email_verification_token == ev.hash_token(token))
    )
    row = rows.first() if rows else None
    if row is None or not ev.token_matches(token, row.email_verification_token):
        ev.verification_events.add(1, {"event": "verify", "outcome": "invalid"})
        raise invalid
    expires = row.email_verification_expires
    if expires is not None:
        expires_utc = expires if expires.tzinfo else expires.replace(tzinfo=UTC)
        if datetime.now(UTC) > expires_utc:
            ev.verification_events.add(1, {"event": "verify", "outcome": "expired"})
            raise bad_request("Verification token has expired")
    return row


async def verify_email(
    async_dal: Any,
    dal: Any,
    *,
    token: str,
    install_dal: Any = None,
) -> None:
    """Consume a single-use verification token. Confirms the address only -- NO session.

    The token is looked up by its SHA-256 digest (never stored raw) and re-checked in constant
    time; expired, reused or tampered tokens fail, and so does an inactive account (same 400).
    The address must still satisfy the effective signup policy (platform ∩ tenant) of the
    tenant the account signed up into: the SSO connection's tenant for an SSO-provisioned
    account (resolved through `install_dal`), else the default tenant. The user then logs in.
    """
    row = await _row_for_token(async_dal, dal, token)
    if not row.is_active:
        ev.verification_events.add(1, {"event": "verify", "outcome": "inactive"})
        raise bad_request("Invalid or expired verification token")

    tenant_slug = DEFAULT_TENANT_SLUG
    if install_dal is not None:
        from services.sso_service import signup_tenant_slug  # lazy: sso_service imports us

        tenant_slug = (
            await signup_tenant_slug(install_dal, async_dal, dal, user_id=int(row.id))
            or DEFAULT_TENANT_SLUG
        )
    policy = await ev.resolve_signup_policy(async_dal, dal, tenant_slug=tenant_slug)
    if not policy.allows(row.email):
        ev.verification_events.add(1, {"event": "verify", "outcome": "domain_refused"})
        raise ApiError("This email domain is not allowed to sign up", 403, ev.ERR_DOMAIN)

    await async_dal.update_async(
        dal.hub_users.id == row.id,
        email_verified=True,
        email_verification_token=None,
        email_verification_expires=None,
        updated_at=datetime.now(UTC),
    )
    ev.verification_events.add(1, {"event": "verify", "outcome": "verified"})


async def cancel_signup(async_dal: Any, dal: Any, *, token: str) -> None:
    """The "this wasn't me" link: cancel and DELETE a still-unverified pending account.

    Same token rules as `verify_email`. A verified account is never deleted here (its token was
    cleared on verification, so the link reads as invalid).
    """
    row = await _row_for_token(async_dal, dal, token)
    if bool(row.email_verified):
        raise bad_request("Invalid or expired verification token")
    await delete_pending_account(async_dal, dal, user_id=int(row.id))
    ev.verification_events.add(1, {"event": "cancel", "outcome": "deleted"})
    logger.info("email_verification.pending_account_cancelled")


async def delete_pending_account(async_dal: Any, dal: Any, *, user_id: int) -> None:
    """Remove an unverified pending account and every row its signup created.

    Postgres also cascades `sso_identities`/`hub_user_identities` on the FK; the explicit deletes
    keep the guarantee on every backend. Affected communities get their member count recomputed.
    """
    member_rows = await async_dal.select_async(
        dal(dal.community_members.user_id == str(user_id)), dal.community_members.community_id
    )
    community_ids = {int(r.community_id) for r in member_rows if r.community_id is not None}
    await async_dal.delete_async(dal.community_members.user_id == str(user_id))
    await async_dal.delete_async(dal.hub_user_identities.hub_user_id == user_id)
    await async_dal.delete_async(dal.hub_sessions.user_id == user_id)
    await async_dal.delete_async(dal.tenant_members.user_id == user_id)
    await async_dal.delete_async(dal.hub_user_profiles.hub_user_id == user_id)
    await async_dal.delete_async(dal.hub_users.id == user_id)
    if "communities" in dal.tables:
        for community_id in community_ids:
            count = await async_dal.count_async(
                (dal.community_members.community_id == community_id)
                & (dal.community_members.is_active == True)  # noqa: E712
            )
            await async_dal.update_async(dal.communities.id == community_id, member_count=count)


async def _resend_job(async_dal: Any, dal: Any, cfg: HubAPIConfig, *, email: str) -> None:
    """Background half of resend: lookup, silent cooldown, rotate + mail."""
    rows = await async_dal.select_async(dal(dal.hub_users.email == email))
    row = rows.first() if rows else None
    if row is None or row.email_verified or not row.is_active:
        ev.verification_events.add(1, {"event": "resend", "outcome": "no_pending_account"})
        return
    if ev.resend_wait_seconds(row.email_verification_expires) > 0:
        ev.verification_events.add(1, {"event": "resend", "outcome": "cooldown"})
        return
    await ev.issue_and_send(async_dal, dal, cfg, user_id=int(row.id), email=str(row.email))


async def resend_verification(async_dal: Any, dal: Any, cfg: HubAPIConfig, *, email: str) -> None:
    """Queue a fresh verification link (old one invalidated) for a pending account.

    Returns normally with the same answer for known, unknown, verified and cooled-down
    addresses: the per-user cooldown is enforced silently inside the background job, and the
    mail goes out off the request path. SMTP unset fails loud (`email_not_configured`).
    """
    if not email:
        raise bad_request("Email required")
    ev.require_configured()
    normalized = ev.normalize_email(email)
    if not normalized or not await ev.charge_send_budget(cfg):
        return
    ev.schedule(_resend_job(async_dal, dal, cfg, email=normalized), name="resend")


class RequiresVerificationError(Exception):
    """Sentinel for login()'s 403 requiresVerification branch (distinct JSON shape)."""


async def _resolve_login_tenant(async_dal: Any, dal: Any, tenant_slug: str) -> int | None:
    """`tenants.id` for a login's requested tenant; unknown or inactive slugs are rejected.

    Runs before the password and any MFA decision, so a request can never steer login (or a
    tenant-scoped flag lookup) with a tenant that does not exist. The reserved catch-all
    ``default`` tenant is the one exception when it has no row at all (fresh installs, tests):
    the session is then minted untenanted-to-default as before; an INACTIVE ``default`` row is
    still refused.
    """
    rows = await async_dal.select_async(dal(dal.tenants.slug == tenant_slug))
    row = rows.first() if rows else None
    if row is None:
        if tenant_slug == DEFAULT_TENANT_SLUG:
            return None
        logger.info("login refused: unknown tenant slug")
        raise unauthorized("Invalid credentials")
    if not row.is_active:
        logger.info("login refused: inactive tenant tenant_id=%s", row.id)
        raise unauthorized("Invalid credentials")
    return int(row.id)


async def login(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    *,
    email: str,
    password: str,
    tenant_slug: str = DEFAULT_TENANT_SLUG,
) -> LoginResult:
    """Login."""
    if not email or not password:
        raise bad_request("Email and password required")

    tenant_id = await _resolve_login_tenant(async_dal, dal, tenant_slug)

    rows = await async_dal.select_async(
        dal(dal.hub_users.email == (ev.normalize_email(email) or email.lower()))
    )
    if not rows:
        raise unauthorized("Invalid credentials")
    row = rows.first()

    if not row.is_active:
        raise unauthorized("Account is inactive")

    if not row.password_hash or not await _verify_password(password, row.password_hash):
        raise unauthorized("Invalid credentials")
    # After the password check, so verification state never leaks to a wrong-password caller.
    if row.email_verified is False:
        raise RequiresVerificationError()

    await _require_mfa_if_enrolled(
        async_dal,
        dal,
        user_id=row.id,
        tenant_id=tenant_id,
        tenant_slug=tenant_slug,
        auth_method="password",
    )
    return await _finish_login(
        async_dal,
        dal,
        cfg,
        row=row,
        tenant_id=tenant_id,
        tenant_slug=tenant_slug,
        auth_method="password",
        amr=["pwd"],
    )


class MfaRequiredError(Exception):
    """Primary auth succeeded but a second factor is enrolled: answer with the MFA-pending state."""

    def __init__(self, challenge: mfa_service.LoginChallenge) -> None:
        """Carry the opaque challenge (token + methods) to the route."""
        super().__init__("mfa required")
        self.challenge = challenge


#: Webui route that finishes a federated (OAuth / SSO) sign-in held at the MFA step.
MFA_STEP_PATH: Final = "/auth/mfa"


def mfa_pending_redirect_url(frontend_origin: str, challenge: mfa_service.LoginChallenge) -> str:
    """Webui MFA-step URL for a federated sign-in, the pending token in the URL FRAGMENT.

    A fragment is never sent to a server, so the token stays out of access/proxy logs and the
    `Referer` header (a query string would leak into both). `methods` is non-secret UI state
    (which factor tabs to offer); `expiresIn` lets the page show the expiry without a round trip.
    """
    fragment = urlencode(
        {
            "pending": challenge.token,
            "methods": ",".join(challenge.methods),
            "expiresIn": str(challenge.expires_in),
        }
    )
    return f"{frontend_origin.rstrip('/')}{MFA_STEP_PATH}#{fragment}"


async def _require_mfa_if_enrolled(
    async_dal: Any,
    dal: Any,
    *,
    user_id: int,
    tenant_id: int | None,
    tenant_slug: str,
    auth_method: str,
) -> None:
    """Raise :class:`MfaRequiredError` (no session minted) when the user has an active factor.

    The MFA decision itself takes no tenant input (kill switches are global); `tenant_slug` /
    `tenant_id` are only carried on the challenge so the post-MFA session gets the tenant the
    first factor already validated (:func:`_resolve_login_tenant`).
    """
    methods = await mfa_service.login_methods(async_dal, dal, user_id=user_id)
    if not methods:
        return
    challenge = await mfa_service.start_login_challenge(
        async_dal,
        dal,
        user_id=user_id,
        methods=methods,
        tenant_id=tenant_id,
        tenant_slug=tenant_slug,
        auth_method=auth_method,
    )
    raise MfaRequiredError(challenge)


async def _finish_login(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    *,
    row: Any,
    tenant_id: int | None,
    tenant_slug: str | None,
    auth_method: str,
    amr: list[str] | None,
) -> LoginResult:
    """Mint the session for a fully authenticated `hub_users` row (shared by every password path).

    Runs only once every required factor passed: directly after the password when no MFA is
    enrolled, or from :func:`complete_mfa_login` after the second factor.
    """
    await async_dal.update_async(dal.hub_users.id == row.id, last_login=datetime.now(UTC))

    linked_rows = await async_dal.select_async(
        dal(dal.hub_user_identities.hub_user_id == row.id),
        dal.hub_user_identities.platform,
        distinct=True,
    )
    linked_platforms = [r.platform for r in linked_rows]

    user = SessionUser(
        id=row.id,
        email=row.email,
        username=row.username,
        avatar_url=row.avatar_url,
        is_super_admin=await is_global_admin(async_dal, dal, user_id=row.id),
        is_vendor=bool(row.is_vendor),
        is_analytics_consumer=bool(row.is_analytics_consumer),
    )
    token = await create_session_token(
        async_dal,
        dal,
        cfg,
        user=user,
        tenant_id=tenant_id,
        tenant_slug=tenant_slug,
        auth_method=auth_method,
        amr=amr,
    )
    return LoginResult(
        token=token,
        user_id=user.id,
        email=user.email,
        username=user.username,
        avatar_url=user.avatar_url,
        is_super_admin=user.is_super_admin,
        is_vendor=user.is_vendor,
        is_analytics_consumer=user.is_analytics_consumer,
        linked_platforms=linked_platforms,
    )


async def complete_mfa_login(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    envelope_runtime: Any | None,
    *,
    token: str,
    method: str,
    code: str,
) -> LoginResult:
    """Second step of an MFA login: verify the factor, then mint the real session.

    The session carries the same tenant the password step resolved, and `amr` records both
    factors (`pwd` + `otp`/`mfa`) with `auth_time` = now.
    """
    done = await mfa_service.complete_login(
        async_dal, dal, envelope_runtime, token=token, method=method, code=code
    )
    rows = await async_dal.select_async(dal(dal.hub_users.id == done.user_id))
    if not rows or not rows.first().is_active:
        raise unauthorized("Account is inactive")
    if done.auth_method in (TEMP_PASSWORD, TEMP_PASSWORD_LINK):
        # Same pending-link session the temp password alone would have opened (no `sub`, no
        # refresh token) -- MFA never upgrades a temp password into the user's full session.
        ident = _temp_identifier(rows.first())
        temp_token = await create_session_token(
            async_dal,
            dal,
            cfg,
            user=None,
            username_override=ident,
            requires_oauth_link=done.auth_method == TEMP_PASSWORD_LINK,
            auth_method="temp_password_mfa",
            amr=done.amr,
        )
        return LoginResult(
            token=temp_token,
            user_id=0,
            email=None,
            username=ident,
            avatar_url=None,
            is_super_admin=False,
            is_vendor=False,
            is_analytics_consumer=False,
        )
    return await _finish_login(
        async_dal,
        dal,
        cfg,
        row=rows.first(),
        tenant_id=done.tenant_id,
        tenant_slug=done.tenant_slug,
        auth_method=f"{done.auth_method}_mfa",
        amr=done.amr,
    )


async def admin_login(
    async_dal: Any, dal: Any, cfg: HubAPIConfig, *, username: str, password: str
) -> LoginResult:
    """Admin login."""
    if not username or not password:
        raise bad_request("Username and password required")

    rows = await async_dal.select_async(
        dal(
            ((dal.hub_users.username == username) | (dal.hub_users.email == username))
            & (dal.hub_users.is_active == True)  # noqa: E712
        )
    )
    if not rows:
        raise unauthorized("Invalid credentials")
    row = rows.first()

    if not row.password_hash or not await _verify_password(password, row.password_hash):
        raise unauthorized("Invalid credentials")

    await _require_mfa_if_enrolled(
        async_dal,
        dal,
        user_id=row.id,
        tenant_id=None,
        tenant_slug=DEFAULT_TENANT_SLUG,
        auth_method="admin_password",
    )
    return await _finish_login(
        async_dal,
        dal,
        cfg,
        row=row,
        tenant_id=None,
        tenant_slug=None,
        auth_method="admin_password",
        amr=None,
    )


@dataclass(slots=True, frozen=True)
class TempLoginResult:
    """Temp login result."""

    token: str
    requires_oauth_link: bool


async def _temp_password_bound_username(async_dal: Any, dal: Any, row: Any) -> str | None:
    """The bound user's username, or None (the login then fails closed).

    Requires the user active AND an active, unbanned member of the row's community.
    """
    users = await async_dal.select_async(
        dal((dal.hub_users.id == int(row.hub_user_id)) & (dal.hub_users.is_active == True))  # noqa: E712
    )
    if not users or row.community_id is None:
        return None
    cm = dal.community_members
    state = cm.membership_state
    members = await async_dal.select_async(
        dal(
            (cm.community_id == int(row.community_id))
            & (cm.user_id == str(int(row.hub_user_id)))
            & (cm.is_active == True)  # noqa: E712
            & ((state == None) | (state != MembershipState.BANNED))  # noqa: E711
        ),
        cm.id,
    )
    return str(users.first().username) if members else None


async def temp_password_login(
    async_dal: Any, dal: Any, cfg: HubAPIConfig, *, identifier: str, password: str
) -> TempLoginResult:
    """Temp password login -- honors the row's binding to ONE hub user (alembic 0147).

    Only a row bound to a hub user is accepted (legacy unbound rows fail closed), and only while
    that user is still active and an active, non-banned member of the row's community; the
    session names that user's own username, never the caller-supplied identifier.
    """
    if not identifier or not password:
        raise bad_request("Identifier and password required")

    rows = await async_dal.select_async(
        dal(
            (dal.hub_temp_passwords.user_identifier == identifier)
            & (dal.hub_temp_passwords.is_used == False)  # noqa: E712
            & (dal.hub_temp_passwords.hub_user_id != None)  # noqa: E711
            & (dal.hub_temp_passwords.expires_at > datetime.now(UTC))
        )
    )
    if not rows:
        raise unauthorized("Invalid credentials or expired")
    row = rows.first()

    if not await _verify_password(password, row.password_hash):
        raise unauthorized("Invalid credentials")

    bound_username = await _temp_password_bound_username(async_dal, dal, row)
    if bound_username is None:
        raise unauthorized("Invalid credentials or expired")

    await async_dal.update_async(
        dal.hub_temp_passwords.id == row.id, is_used=True, used_at=datetime.now(UTC)
    )

    account = await _temp_password_account(async_dal, dal, identifier)
    if account is not None:
        # A temp password must not bypass the account's own second factor.
        await _require_mfa_if_enrolled(
            async_dal,
            dal,
            user_id=int(account.id),
            tenant_id=None,
            tenant_slug=DEFAULT_TENANT_SLUG,
            auth_method=TEMP_PASSWORD_LINK if row.force_oauth_link else TEMP_PASSWORD,
        )

    token = await create_session_token(
        async_dal,
        dal,
        cfg,
        user=None,
        username_override=bound_username,
        requires_oauth_link=bool(row.force_oauth_link),
        auth_method="temp_password",
    )
    return TempLoginResult(token=token, requires_oauth_link=bool(row.force_oauth_link))


#: `hub_mfa_challenges.auth_method` for an MFA-gated temp-password login (pending-link variant).
TEMP_PASSWORD: Final = "temp_password"  # noqa: S105 -- an auth-method identifier
TEMP_PASSWORD_LINK: Final = "temp_password_link"  # noqa: S105 -- an auth-method identifier


async def _temp_password_account(async_dal: Any, dal: Any, identifier: str) -> Any | None:
    """The `hub_users` row a temp-password identifier names (email or username), if any."""
    t = dal.hub_users
    rows = await async_dal.select_async(
        dal((t.email == identifier.lower()) | (t.username == identifier))
    )
    return rows.first() if rows else None


def _temp_identifier(user_row: Any) -> str:
    """Display identifier re-minted into a post-MFA temp session (email, else username)."""
    return str(user_row.email or user_row.username or "")


@dataclass(slots=True, frozen=True)
class RefreshedSession:
    """A renewed session: the new access token and (usually) the rotated refresh token.

    `refresh_token` is `None` for a grace-window replay (a parallel request that presented the
    token another request had rotated a moment earlier): the browser already holds the rotated
    cookie from that other response, so only a fresh access token is handed out.
    """

    access_token: str
    refresh_token: str | None
    user_id: int


async def refresh_session(
    async_dal: Any, dal: Any, cfg: HubAPIConfig, *, refresh_token: str
) -> RefreshedSession:
    """Renew a login session from its rotating refresh token (no forced logout).

    Authenticates the refresh token, re-reads the user and tenant (so a deactivated user or a
    changed role takes effect within one refresh), rotates the refresh token and mints a fresh
    short-lived access token under the same `sid`. A refresh token that was already rotated
    away -- outside the short parallel-request grace window -- revokes the whole session
    (`services/session_service.py`). Token renewals are not individually audited: the session's
    issuance, its revocations and any reuse detection are.
    """
    if not refresh_token:
        raise bad_request("Refresh token required")

    ctx = await session_service.authenticate_refresh_token(async_dal, dal, cfg, refresh_token)

    user_rows = await async_dal.select_async(dal(dal.hub_users.id == ctx.user_id))
    if not user_rows or not user_rows.first().is_active:
        await session_service.revoke_session(
            async_dal, dal, session_id=ctx.session_id, reason="user_unavailable"
        )
        raise unauthorized("Invalid session")
    row = user_rows.first()

    tenant_rows = await async_dal.select_async(
        dal((dal.tenants.slug == ctx.tenant_slug) & (dal.tenants.is_active == True))  # noqa: E712
    )
    tenant_id = tenant_rows.first().id if tenant_rows else None

    rotated = await session_service.complete_refresh(async_dal, dal, cfg, ctx)

    user = SessionUser(
        id=row.id,
        email=row.email,
        username=row.username,
        avatar_url=row.avatar_url,
        is_super_admin=await is_global_admin(async_dal, dal, user_id=row.id),
        is_vendor=bool(row.is_vendor),
        is_analytics_consumer=bool(row.is_analytics_consumer),
    )
    roles, scopes = await _scopes_for(
        async_dal,
        dal,
        user=user,
        tenant_id=tenant_id,
        install_dal=_current_install_dal(),
    )
    access_token = _mint_access_token(
        cfg,
        user=user,
        username_override=None,
        roles=roles,
        scopes=scopes,
        tenant=ctx.tenant_slug,
        session_id=rotated.session_id,
        issued_at=await _issued_at_after_revocations(user),
    )
    return RefreshedSession(
        access_token=access_token, refresh_token=rotated.refresh_token, user_id=user.id
    )


async def logout(
    async_dal: Any,
    dal: Any,
    cfg: HubAPIConfig,
    *,
    access_token: str | None,
    refresh_token: str | None,
) -> None:
    """End the caller's login session and kill the access token they presented.

    Either credential proves the session is theirs (the access token by signature, the refresh
    token by its HMAC tag); neither present is a harmless no-op, matching the old contract.
    Revokes: the session's `sid` (every access token it ever minted, immediately), its refresh
    capability (database), and the presented access token's `jti` (covers a token with no
    session, e.g. temp-password). Never raises for a revocation-store outage -- the database half
    already stopped refresh, and the worst case is the access token's remaining <= 15 minutes.
    """
    session_ids: set[int] = set()
    tenant_slug: str | None = None

    parsed = session_service.parse_refresh_token(cfg.secret_key, refresh_token)
    if parsed is not None:
        session_ids.add(parsed.session_id)
        tenant_slug = parsed.tenant_slug

    if access_token:
        payload = verify_jwt_token(access_token)
        if payload is not None:
            jti = payload.get("jti")
            if isinstance(jti, str):
                await session_service.revoke_access_token(jti, payload.get("exp"))
            sid = payload.get("sid")
            if isinstance(sid, str) and sid.isdigit():
                session_ids.add(int(sid))
            tenant_slug = tenant_slug or payload.get("tenant")

    for session_id in sorted(session_ids):
        owner = await session_service.get_session_owner(async_dal, dal, session_id=session_id)
        outcome = await session_service.revoke_session(
            async_dal, dal, session_id=session_id, reason="logout"
        )
        if owner is not None:
            await record_session_revoked(
                user_id=owner,
                tenant_slug=tenant_slug,
                reason="logout",
                kind="session",
                sessions=outcome.sessions_revoked,
                session_id=session_id,
            )


async def logout_all(
    async_dal: Any, dal: Any, *, user_id: int
) -> session_service.RevocationOutcome:
    """Sign `user_id` out everywhere: all sessions end, all access tokens issued so far die."""
    outcome = await session_service.revoke_user_sessions(
        async_dal, dal, user_id=user_id, reason="logout_all"
    )
    await record_session_revoked(
        user_id=user_id,
        tenant_slug=None,
        reason="logout_all",
        kind="user",
        sessions=outcome.sessions_revoked,
    )
    return outcome


def _require_public_id(value: Any) -> str:
    """`communities.public_id` as text; NOT NULL since alembic 0084, so absent is a bug."""
    if not value:
        raise RuntimeError("communities row has no public_id (alembic 0084 not applied?)")
    return str(value)


@dataclass(slots=True, frozen=True)
class CommunityMembership:
    """Community membership."""

    id: int
    name: str
    display_name: str
    role: str
    license_tier: int = 1
    #: `communities.public_id` UUID: the only community id that crosses the API boundary.
    public_id: str = ""
    #: `community_roles.public_id` of the member's role (None when the member has no role row).
    role_id: str | None = None
    #: Effective scopes (sorted): full registry for global/tenant admins, else the role's scopes.
    scopes: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class LinkedIdentitySummary:
    """One linked platform identity, as surfaced on `GET /auth/me`."""

    platform: str
    username: str | None
    avatar: str | None


@dataclass(slots=True, frozen=True)
class CurrentUserResult:
    """Current user result."""

    id: int
    email: str | None
    username: str | None
    avatar_url: str | None
    is_super_admin: bool
    is_vendor: bool
    is_analytics_consumer: bool
    has_password: bool
    linked_platforms: list[LinkedIdentitySummary]
    communities: list[CommunityMembership]
    is_verified: bool = False


_TIER_LOOKUP_CHUNK = 500
_TIER_LOOKUP_FAILED = metrics.get_meter("waddles.hub_api.auth").create_counter(
    "waddles.auth.me.tier_lookup_failed",
    unit="1",
    description="/auth/me community-tier lookups that failed (display falls back to Free).",
)


#: Community tier codes `/auth/me` reports: 1 Free, 2 Premium (anything else displays as Free).
_TIER_CODE_FREE = 1
_KNOWN_TIER_CODES = frozenset({1, 2})


async def _community_tier_codes(
    async_dal: Any,
    dal: Any,
    community_ids: list[int],
    *,
    tenant_by_community: dict[int, int] | None = None,
) -> dict[int, int]:
    """Map community id -> active allocated tier code (1 Free / 2 Premium), chunked + batched.

    Callers pass only the CALLER'S OWN community ids (their memberships). When
    `tenant_by_community` is given, an allocation whose `tenant_id` differs from the community's
    own tenant is ignored (same rule as `resolve_effective_tier`). Communities with no active
    allocation are absent (callers treat that as Free = 1); any other stored code is
    coerced to 1 with a DEBUG log. Fails safe for display: any lookup
    error logs ERROR (exception type only), bumps `waddles_auth_me_tier_lookup_failed_total` and
    returns ``{}`` so ``/auth/me`` never fails on it -- never silently.
    """
    if not community_ids:
        return {}
    try:
        from services.schema import bind_community_tier_tables  # noqa: PLC0415 - avoid import cycle

        bind_community_tier_tables(dal)
        t = dal.community_tier_allocations
        out: dict[int, int] = {}
        for start in range(0, len(community_ids), _TIER_LOOKUP_CHUNK):
            chunk = community_ids[start : start + _TIER_LOOKUP_CHUNK]
            rows = await async_dal.select_async(
                dal(t.community_id.belongs(chunk) & (t.released_at == None)),  # noqa: E711
                t.community_id,
                t.tier_code,
                t.tenant_id,
            )
            for r in rows:
                cid = int(r.community_id)
                if tenant_by_community is not None and tenant_by_community.get(cid) != int(
                    r.tenant_id
                ):
                    continue
                code = int(r.tier_code)
                if code not in _KNOWN_TIER_CODES:
                    logger.debug("community_tier_code_unknown community_id=%d code=%d", cid, code)
                    code = _TIER_CODE_FREE
                out[cid] = code
        return out
    except Exception as exc:  # noqa: BLE001 - display hint only; never fail /auth/me
        logger.error("community_tier_lookup_failed error_type=%s", type(exc).__name__)
        _TIER_LOOKUP_FAILED.add(1, {"error_type": type(exc).__name__})
        return {}


async def get_current_user(
    async_dal: Any, dal: Any, *, user_id: int | None
) -> CurrentUserResult | None:
    """Get current user."""
    if user_id is None:
        return None

    rows = await async_dal.select_async(dal(dal.hub_users.id == user_id))
    if not rows:
        return None
    row = rows.first()

    identity_rows = await async_dal.select_async(
        dal(dal.hub_user_identities.hub_user_id == user_id)
    )
    linked = [
        LinkedIdentitySummary(
            platform=r.platform, username=r.platform_username, avatar=r.avatar_url
        )
        for r in identity_rows
    ]

    is_global = await is_global_admin(async_dal, dal, user_id=row.id)
    admin_tenants = {
        int(r.tenant_id)
        for r in await async_dal.select_async(dal(dal.tenant_admins.user_id == user_id))
    }
    state = dal.community_members.membership_state
    community_rows = await async_dal.select_async(
        dal(
            (dal.community_members.user_id == str(user_id))
            & (dal.community_members.is_active == True)  # noqa: E712 - pydal Field comparison
            & ((state == None) | (state != MembershipState.BANNED))  # noqa: E711
            & (dal.communities.id == dal.community_members.community_id)
            & (dal.communities.is_active == True)  # noqa: E712 - pydal Field comparison
        ),
        dal.communities.id,
        dal.communities.public_id,
        dal.communities.name,
        dal.communities.display_name,
        dal.communities.tenant_id,
        dal.community_members.ALL,
        dal.community_roles.ALL,
        left=dal.community_roles.on(
            dal.community_members.community_role_id == dal.community_roles.id
        ),
    )
    tiers = await _community_tier_codes(
        async_dal,
        dal,
        [int(r.communities.id) for r in community_rows],
        tenant_by_community={
            int(r.communities.id): int(r.communities.tenant_id)
            for r in community_rows
            if r.communities.tenant_id is not None
        },
    )

    def _role(r: Any) -> Any:
        """The joined `community_roles` row, or None when the member has no role row."""
        role_row = r.community_roles
        return role_row if role_row is not None and role_row.id else None

    def _scopes(r: Any) -> tuple[str, ...]:
        """Effective scopes of one membership row (admins hold the full registry)."""
        tenant_id = r.communities.tenant_id
        if is_global or (tenant_id is not None and int(tenant_id) in admin_tenants):
            return tuple(sorted(all_scopes()))
        return tuple(sorted(member_role_scopes(r.community_members, _role(r))))

    communities = [
        CommunityMembership(
            id=r.communities.id,
            name=r.communities.name,
            display_name=r.communities.display_name or r.communities.name,
            role=(_role(r).name if _role(r) else None) or "member",
            license_tier=tiers.get(int(r.communities.id), 1),
            public_id=_require_public_id(r.communities.public_id),
            role_id=str(_role(r).public_id) if _role(r) else None,
            scopes=_scopes(r),
        )
        for r in community_rows
    ]

    is_verified = await tap.is_user_verified(
        async_dal, dal, user_id=int(row.id), install_dal=_current_install_dal()
    )
    return CurrentUserResult(
        id=row.id,
        email=row.email,
        username=row.username,
        avatar_url=row.avatar_url,
        is_super_admin=is_global,
        is_vendor=bool(row.is_vendor),
        is_analytics_consumer=bool(row.is_analytics_consumer),
        has_password=row.password_hash is not None,
        linked_platforms=linked,
        communities=communities,
        is_verified=is_verified,
    )


async def set_password(
    async_dal: Any, dal: Any, *, user_id: int, current_password: str | None, new_password: str
) -> None:
    """Set password."""
    if not new_password or len(new_password) < 8:
        raise bad_request("Password must be at least 8 characters")

    rows = await async_dal.select_async(dal(dal.hub_users.id == user_id))
    if not rows:
        raise not_found("User not found")
    row = rows.first()

    if row.password_hash:
        if not current_password:
            raise bad_request("Current password required")
        if not await _verify_password(current_password, row.password_hash):
            raise unauthorized("Current password is incorrect")

    new_hash = await _hash_password(new_password)
    await async_dal.update_async(dal.hub_users.id == user_id, password_hash=new_hash)

    # A credential change ends every session that was opened with the old one -- including this
    # one: the caller signs in again with the new password. Access tokens die via the per-user
    # `iat` cutoff, refresh via the database (`services/session_service.py`).
    outcome = await session_service.revoke_user_sessions(
        async_dal, dal, user_id=user_id, reason="password_changed"
    )
    await record_session_revoked(
        user_id=user_id,
        tenant_slug=None,
        reason="password_changed",
        kind="user",
        sessions=outcome.sessions_revoked,
    )


@dataclass(slots=True, frozen=True)
class TenantLoginInfo:
    """Tenant login info."""

    slug: str
    display_name: str
    logo_url: str | None
    is_global: bool
    enabled_platforms: list[str]
    theme: Any
    welcome_message: Any


async def get_tenant_login_info(async_dal: Any, dal: Any, *, slug: str) -> TenantLoginInfo:
    """Get tenant login info."""
    rows = await async_dal.select_async(dal(dal.tenants.slug == slug))
    if not rows:
        raise not_found("Tenant not found")
    tenant = rows.first()
    if not tenant.is_active:
        raise forbidden("This tenant is currently inactive")

    pc_rows = await async_dal.select_async(
        dal(
            (dal.platform_configs.tenant_id == tenant.id) & (dal.platform_configs.enabled == True)  # noqa: E712 - pydal Field comparison
        ),
        dal.platform_configs.platform,
        distinct=True,
    )
    tenant_config = tenant.config or {}
    return TenantLoginInfo(
        slug=tenant.slug,
        display_name=tenant.display_name,
        logo_url=tenant.logo_url,
        is_global=bool(tenant.is_global),
        enabled_platforms=[r.platform for r in pc_rows],
        theme=tenant_config.get("theme"),
        welcome_message=tenant_config.get("welcomeMessage"),
    )
