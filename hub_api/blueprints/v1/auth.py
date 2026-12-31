"""v1 `auth` group -- ported from `authController.js` (migration plan phase M1).

Full port of `routes/auth.js`'s contract: local email/password auth,
legacy admin login, temp-password login, OAuth login/link/unlink
(Discord/Twitch/Slack), session refresh/logout, `/me`, and password
changes. Copy-me pattern (route -> `tenant_middleware` where the
endpoint is tenant-scoped -> `require_scope` -> `@validate_request`/
`@validate_response` DTOs) matches `blueprints/v2/platform.py`; every
path below is IDENTICAL to `admin/hub_module/backend/src/routes/auth.js`
mounted at `/api/v1/auth` (verified against `frontend/src/services/
api.js` and `contexts/AuthContext.jsx` -- see `hub_api/PORTING.md`).

Pre-auth endpoints (login, register, oauth start/callback, refresh,
tenant lookup) carry NO `tenant_middleware`/`require_scope` -- there is
no JWT yet to resolve a tenant from, matching Node's `requireAuth`-free
routes in `routes/auth.js`. Endpoints requiring an existing session
(set-password, oauth link/unlink) resolve the caller via
`services.current_user.get_current_user_id` -- see that module's
docstring for why `tenant_middleware`/`require_scope` alone don't expose
`sub`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Annotated, Any, cast

from flask_core.api_utils import error_response
from flask_core.auth import DEFAULT_TENANT_SLUG, verify_jwt_token
from flask_core.authz import has_required_scopes, parse_scope_claim
from flask_core.feature_flags import feature_enabled
from pydantic import Field as PydanticField
from quart import Blueprint, Response, after_this_request, current_app, redirect, request
from quart_schema import validate_request, validate_response

from config import HubAPIConfig
from services import (
    auth_service,
    branding_service,
    community_self_service,
    login_providers,
    oauth_service,
    passkey_service,
)
from services import install_state_binding as binding
from services import tenant_access_policy as access_policy_svc
from services.current_user import (
    get_current_session_id,
    get_current_user_id,
    get_optional_current_user_id,
)
from services.dto_response import jsonify_dto
from services.email_verification import (
    ERR_DOMAIN,
    ERR_NOT_CONFIGURED,
    ERR_REQUIRED,
    ERR_SEND_FAILED,
)
from services.errors import ApiError
from services.login_providers import ERR_PROVIDER_DISABLED
from services.rate_limiting import RATE_LIMITER_CONFIG_KEY, _client_ip
from services.session_cookie import (
    clear_session_cookie_after_request,
    issue_refresh_cookie,
    issue_session_cookie,
    refresh_token_from_cookie,
    set_session_cookie,
)

auth_bp = Blueprint("v1_auth", __name__, url_prefix="/api/v1/auth")
captcha_bp = Blueprint("v1_captcha", __name__, url_prefix="/api/v1/captcha")


@auth_bp.errorhandler(ApiError)
async def _auth_api_error(exc: ApiError) -> tuple[dict[str, object], int]:
    """Render any service-layer `ApiError` as the standard error envelope."""
    return _err(exc)


#: ``__Host-`` cookie binding an account-link `state` to the initiating browser.
LINK_BINDING_COOKIE = binding.cookie_name("oauth_link")
LINK_STATE_TTL_S = binding.LINK_STATE_TTL_S
#: ``__Host-`` cookie binding a social-login `state` to the initiating browser.
LOGIN_BINDING_COOKIE = binding.cookie_name("oauth_login")

logger = logging.getLogger(__name__)


def _cfg() -> HubAPIConfig:
    """Return the app's `HubAPIConfig` (cast -- Quart's config storage is Any-typed)."""
    return cast(HubAPIConfig, current_app.config["HUB_API_CONFIG"])


def _dal() -> tuple[Any, Any]:
    """Return `(async_dal, dal)` from app config."""
    return current_app.config["async_dal"], current_app.config["dal"]


def _callback_base_url() -> str:
    """Return hub-api's own externally-reachable base URL for OAuth redirects."""
    return _cfg().identity_callback_base_url


#: Typed OAuth-login failures the webui login page renders specifically (bounded codes only).
_LOGIN_REDIRECT_ERRORS = (
    binding.ERR_BINDING,
    binding.ERR_STATE,
    ERR_PROVIDER_DISABLED,
    ERR_REQUIRED,
    ERR_DOMAIN,
    ERR_SEND_FAILED,
    ERR_NOT_CONFIGURED,
    access_policy_svc.ERR_REGISTRATION_DISABLED,
    access_policy_svc.ERR_REGISTRATION_DISCORD_REQUIRED,
    access_policy_svc.ERR_DISCORD_NOT_MEMBER,
    access_policy_svc.ERR_DISCORD_CHECK_FAILED,
)


def _err(exc: ApiError) -> tuple[dict[str, object], int]:
    """Convert an `ApiError` into the flask_core `error_response()` JSON envelope."""
    # flask_core is `follow_imports = "skip"` (pyproject.toml) -- error_response()
    # is typed Any from mypy's perspective, cast to the real, stable shape.
    return cast(
        tuple[dict[str, object], int],
        error_response(exc.message, exc.status_code, exc.code, exc.details),
    )


# ---------------------------------------------------------------------------
# DTOs -- camelCase field names deliberately break PEP8 snake_case
# convention: these are wire contracts pinned to `frontend/src/services/
# api.js` (migration plan D2, security.md Output Validation), and quart-
# schema serializes a plain dataclass field name as the JSON key verbatim
# with no alias mechanism in this codebase's established pattern
# (`blueprints/v2/platform.py` has no camelCase fields to demonstrate
# this, but the rule is the same either way).
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class LoginUserDTO:
    """Login user DTO."""

    id: int
    email: str | None
    username: str | None
    avatarUrl: str | None
    isSuperAdmin: bool
    isVendor: bool
    isAnalyticsConsumer: bool
    linkedPlatforms: list[str] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class LoginResponse:
    """Response DTO for login endpoints."""

    success: bool
    token: str
    user: LoginUserDTO


@dataclass(slots=True, frozen=True)
class MfaRequiredResponse:
    """202 body after a correct password when a second factor is enrolled (no session yet).

    `mfaToken` is an opaque, single-use, 10-minute MFA-pending value -- not a JWT, carries no
    scope and is accepted only by `POST /api/v1/auth/mfa/login/*`. `methods` lists the usable
    factors, preferred (TOTP) first; `recovery` is always last.
    """

    success: bool
    mfaRequired: bool
    mfaToken: str
    methods: list[str]
    expiresIn: int


def _mfa_required(exc: auth_service.MfaRequiredError) -> tuple[MfaRequiredResponse, int]:
    """Render the MFA-pending state (no Set-Cookie: no session exists yet)."""
    challenge = exc.challenge
    return (
        MfaRequiredResponse(
            success=True,
            mfaRequired=True,
            mfaToken=challenge.token,
            methods=challenge.methods,
            expiresIn=challenge.expires_in,
        ),
        202,
    )


@dataclass(slots=True, frozen=True)
class VerificationRequiredResponse:
    """Response DTO for verification required endpoints."""

    success: bool
    requiresVerification: bool
    message: str


@dataclass(slots=True, frozen=True)
class RegisterSuccessResponse:
    """Response DTO for `POST /register` and `POST /verify-email`'s full-success branch."""

    success: bool
    token: str
    user: LoginUserDTO
    message: str | None = None


@dataclass(slots=True, frozen=True)
class VerificationPendingResponse:
    """Response DTO for `POST /register`'s email-verification-required branch.

    Deliberately its OWN status code (202, not 200) rather than a union
    DTO with `Optional[LoginUserDTO]` sharing `RegisterSuccessResponse`'s
    200 -- an `Optional[<nested dataclass>]` field on a response model
    reliably crashed quart-schema's app-wide response-conversion hook
    (`pydantic.TypeAdapter(...).dump_python()` raising `TypeError: 'None'
    is not an instance of 'SchemaSerializer'`) once this blueprint's full
    set of DTOs was registered together -- reproduced, isolated, and
    confirmed NOT to reproduce with only 1-2 DTOs registered (a pydantic-
    core / quart-schema interaction under many co-registered dataclasses,
    not a bug in this DTO's own shape). Splitting into two required-only-
    fields DTOs at two distinct 2xx status codes (both still `response.
    data.success`-readable by `AuthContext.jsx`, which never branches on
    the exact status code) sidesteps it entirely. See `hub_api/PORTING.md`.
    """

    success: bool
    requiresVerification: bool
    message: str


@dataclass(slots=True, frozen=True)
class RegisterRequest:
    """Request DTO for register endpoints."""

    email: str
    password: str
    username: str | None = None
    captcha_token: str | None = None


@dataclass(slots=True, frozen=True)
class LoginRequest:
    """Request DTO for login endpoints."""

    email: str
    password: str
    tenantSlug: str | None = None


@dataclass(slots=True, frozen=True)
class AdminLoginRequest:
    """Request DTO for admin login endpoints."""

    username: str
    password: str


@dataclass(slots=True, frozen=True)
class AdminLoginUserDTO:
    """Admin login user DTO."""

    id: int
    email: str | None
    username: str | None
    avatarUrl: str | None
    isAdmin: bool
    isSuperAdmin: bool


@dataclass(slots=True, frozen=True)
class AdminLoginResponse:
    """Response DTO for admin login endpoints."""

    success: bool
    token: str
    user: AdminLoginUserDTO


@dataclass(slots=True, frozen=True)
class TempPasswordLoginRequest:
    """Request DTO for temp password login endpoints."""

    identifier: str
    password: str


@dataclass(slots=True, frozen=True)
class TempPasswordLoginResponse:
    """Response DTO for temp password login endpoints."""

    success: bool
    token: str
    requiresOAuthLink: bool


@dataclass(slots=True, frozen=True)
class RefreshResponse:
    """Response DTO for refresh endpoints."""

    success: bool
    token: str
    access_token: str | None = None
    refresh_token: str | None = None


ALLOWED_DESKTOP_OAUTH_REDIRECT_URIS: frozenset[str] = frozenset({"waddles://oauth/callback"})


@dataclass(slots=True, frozen=True)
class SimpleSuccessResponse:
    """Response DTO for simple success endpoints."""

    success: bool


@dataclass(slots=True, frozen=True)
class MessageResponse:
    """Response DTO for `{success, message}` endpoints (resend-verification)."""

    success: bool
    message: str


@dataclass(slots=True, frozen=True)
class LinkedPlatformDTO:
    """Linked platform DTO."""

    platform: str
    username: str | None
    avatar: str | None


@dataclass(slots=True, frozen=True)
class CommunityMembershipDTO:
    """Community membership DTO.

    `id` is the community's PUBLIC UUID (`communities.public_id`), the only community
    identifier that crosses the API boundary; use it verbatim in `/community/<id>/...` URLs.
    """

    id: str
    name: str
    displayName: str
    role: str
    roleId: str | None
    scopes: list[str]
    licenseTier: Annotated[
        int,
        PydanticField(
            description=(
                "The community's own tier: 1 Free, 2 Premium (no active allocation = 1; the "
                "tenant's own tier never uplifts a community). Treat this as a display/UX hint "
                "only, never an authorization decision: backend gates remain authoritative."
            )
        ),
    ] = 1


@dataclass(slots=True, frozen=True)
class MeUserDTO:
    """Me user DTO."""

    id: int
    email: str | None
    username: str | None
    avatarUrl: str | None
    isSuperAdmin: bool
    isVendor: bool
    isAnalyticsConsumer: bool
    hasPassword: bool
    linkedPlatforms: list[LinkedPlatformDTO]
    roles: list[str]
    communities: list[CommunityMembershipDTO]
    scopes: list[str]
    tenantSlug: str | None
    isVerified: bool = False
    canCreateCommunity: bool = False


@dataclass(slots=True, frozen=True)
class MeResponse:
    """Response DTO for me endpoints."""

    success: bool
    user: MeUserDTO | None


@dataclass(slots=True, frozen=True)
class SetPasswordRequest:
    """Request DTO for set password endpoints."""

    newPassword: str
    currentPassword: str | None = None


@dataclass(slots=True, frozen=True)
class AuthProviderDTO:
    """One enabled login/link provider."""

    platform: str
    displayName: str


@dataclass(slots=True, frozen=True)
class AuthProvidersResponse:
    """Response DTO for the enabled-providers endpoint."""

    success: bool
    providers: list[AuthProviderDTO]


@dataclass(slots=True, frozen=True)
class OAuthStartResponse:
    """Response DTO for o auth start endpoints."""

    success: bool
    authorizeUrl: str
    state: str


@dataclass(slots=True, frozen=True)
class ExchangeCodeRequest:
    """Request DTO for the OAuth exchange-code handoff endpoint."""

    code: str
    #: PKCE (RFC 7636) verifier -- REQUIRED for desktop (`desktop_`) codes, ignored otherwise.
    code_verifier: str | None = None


@dataclass(slots=True, frozen=True)
class ExchangeCodeResponse:
    """Response DTO for the OAuth exchange-code handoff endpoint."""

    success: bool
    token: str


@dataclass(slots=True, frozen=True)
class TenantConfigDTO:
    """Tenant config DTO."""

    theme: str | None
    welcomeMessage: str | None


@dataclass(slots=True, frozen=True)
class TenantLoginInfoDTO:
    """Tenant login info DTO."""

    slug: str
    displayName: str
    logoUrl: str | None
    isGlobal: bool
    enabledPlatforms: list[str]
    config: TenantConfigDTO
    #: True only when CUSTOM branding (logo/theme/welcome message) is being
    #: served -- i.e. the tenant is entitled to `tenancy.whitelabel`
    #: (Professional+) AND has configured some. See `services/branding_service.py`.
    whitelabeled: bool = False


@dataclass(slots=True, frozen=True)
class TenantLoginInfoResponse:
    """Response DTO for tenant login info endpoints."""

    success: bool
    tenant: TenantLoginInfoDTO


@dataclass(slots=True, frozen=True)
class PasskeyOptionsResponse:
    """Response DTO for passkey options endpoints."""

    success: bool
    options: dict[str, Any]


@dataclass(slots=True, frozen=True)
class PasskeyLoginFinishRequest:
    """Request DTO for passkey login finish endpoints."""

    credential: dict[str, Any]


@dataclass(slots=True, frozen=True)
class PasskeyLoginFinishResponse:
    """Response DTO for passkey login finish endpoints."""

    success: bool
    token: str
    user: LoginUserDTO


def _login_user_dto(result: auth_service.LoginResult) -> LoginUserDTO:
    return LoginUserDTO(
        id=result.user_id,
        email=result.email,
        username=result.username,
        avatarUrl=result.avatar_url,
        isSuperAdmin=result.is_super_admin,
        isVendor=result.is_vendor,
        isAnalyticsConsumer=result.is_analytics_consumer,
        linkedPlatforms=result.linked_platforms,
    )


# ---------------------------------------------------------------------------
# Local auth (email/password)
# ---------------------------------------------------------------------------


@auth_bp.route("/register", methods=["POST"])
@validate_request(RegisterRequest)
# NOT @validate_response -- register() inserts into hub_users, which hits
# the crash documented in services/dto_response.py's module docstring.
# jsonify_dto() below is the equivalent-safety workaround.
async def register(data: RegisterRequest) -> tuple[Any, int]:
    """Register."""
    async_dal, dal = _dal()
    try:
        requires_verification, result = await auth_service.register(
            async_dal,
            dal,
            _cfg(),
            email=data.email,
            password=data.password,
            username=data.username,
            captcha_token=data.captcha_token,
            remote_ip=request.remote_addr,
        )
    except ApiError as exc:
        return _err(exc)

    if requires_verification:
        return jsonify_dto(
            VerificationPendingResponse(
                success=True,
                requiresVerification=True,
                message="Please check your email to verify your account",
            ),
            202,
        )
    assert result is not None  # nosec B101 - register() always returns a result when not requiring verification
    response, status = jsonify_dto(
        RegisterSuccessResponse(success=True, token=result.token, user=_login_user_dto(result))
    )
    return set_session_cookie(response, result.token), status


@dataclass(slots=True, frozen=True)
class VerifyEmailRequest:
    """Request DTO for `POST /verify-email` and `POST /cancel-signup` (token in the body only)."""

    token: str


#: Fixed answers: verification never signs anyone in; resend never reveals the account.
VERIFIED_MESSAGE = "Email verified. You can now sign in."
CANCELLED_MESSAGE = "The sign-up request was cancelled and the pending account deleted."
RESEND_MESSAGE = (
    "If an account with that address is waiting for verification, a new link is on its way."
)


@auth_bp.route("/verify-email", methods=["POST"])
@validate_request(VerifyEmailRequest)
# NOT @validate_response -- auth_service.verify_email()'s update_async chain hits the crash
# documented in services/dto_response.py; jsonify_dto() is the equivalent-safety workaround.
async def verify_email(data: VerifyEmailRequest) -> tuple[Any, int]:
    """Confirm the address behind the emailed single-use token. Mints NO session.

    The user signs in normally afterwards (password, OAuth or SSO), so a victim tricked into
    clicking someone else's link is never logged into that account.
    """
    async_dal, dal = _dal()
    await auth_service.verify_email(
        async_dal, dal, token=data.token, install_dal=current_app.config.get("install_dal")
    )
    return jsonify_dto(MessageResponse(success=True, message=VERIFIED_MESSAGE))


@auth_bp.route("/cancel-signup", methods=["POST"])
@validate_request(VerifyEmailRequest)
# NOT @validate_response -- delete_async chain, same crash class as verify_email above.
async def cancel_signup(data: VerifyEmailRequest) -> tuple[Any, int]:
    """The emailed "this wasn't me" link: cancel and delete the still-unverified account."""
    async_dal, dal = _dal()
    await auth_service.cancel_signup(async_dal, dal, token=data.token)
    return jsonify_dto(MessageResponse(success=True, message=CANCELLED_MESSAGE))


@dataclass(slots=True, frozen=True)
class ResendVerificationRequest:
    """Request DTO for resend verification endpoints."""

    email: str


@auth_bp.route("/resend-verification", methods=["POST"])
@validate_request(ResendVerificationRequest)
@validate_response(MessageResponse)
async def resend_verification(
    data: ResendVerificationRequest,
) -> MessageResponse | tuple[dict[str, object], int]:
    """Queue a fresh link; one fixed 200 answer for known, unknown and cooled-down addresses."""
    async_dal, dal = _dal()
    await auth_service.resend_verification(async_dal, dal, _cfg(), email=data.email)
    return MessageResponse(success=True, message=RESEND_MESSAGE)


@auth_bp.route("/login", methods=["POST"])
@validate_request(LoginRequest)
@validate_response(LoginResponse, 200)
@validate_response(MfaRequiredResponse, 202)
@validate_response(VerificationRequiredResponse, 403)
async def login(
    data: LoginRequest,
) -> (
    LoginResponse
    | tuple[MfaRequiredResponse, int]
    | tuple[VerificationRequiredResponse, int]
    | tuple[dict[str, object], int]
):
    """Password login; answers 202 + MFA-pending state when a second factor is enrolled."""
    async_dal, dal = _dal()
    try:
        result = await auth_service.login(
            async_dal,
            dal,
            _cfg(),
            email=data.email,
            password=data.password,
            tenant_slug=data.tenantSlug or DEFAULT_TENANT_SLUG,
        )
    except auth_service.MfaRequiredError as mfa:
        logger.info("login: password accepted, second factor required")
        return _mfa_required(mfa)
    except auth_service.RequiresVerificationError:
        logger.info("login blocked: email verification required")
        return (
            VerificationRequiredResponse(
                success=False,
                requiresVerification=True,
                message="Please verify your email address before logging in",
            ),
            403,
        )
    except ApiError as exc:
        logger.warning("login rejected: code=%s status=%s", exc.code, exc.status_code)
        return _err(exc)
    issue_session_cookie(result.token)
    return LoginResponse(success=True, token=result.token, user=_login_user_dto(result))


@auth_bp.route("/admin", methods=["POST"])
@validate_request(AdminLoginRequest)
@validate_response(AdminLoginResponse, 200)
@validate_response(MfaRequiredResponse, 202)
async def admin_login(
    data: AdminLoginRequest,
) -> AdminLoginResponse | tuple[MfaRequiredResponse, int] | tuple[dict[str, object], int]:
    """Legacy admin login; same MFA step as `/login` when a second factor is enrolled."""
    async_dal, dal = _dal()
    try:
        result = await auth_service.admin_login(
            async_dal, dal, _cfg(), username=data.username, password=data.password
        )
    except auth_service.MfaRequiredError as mfa:
        logger.info("admin-login: second factor required")
        return _mfa_required(mfa)
    issue_session_cookie(result.token)
    return AdminLoginResponse(
        success=True,
        token=result.token,
        user=AdminLoginUserDTO(
            id=result.user_id,
            email=result.email,
            username=result.username,
            avatarUrl=result.avatar_url,
            isAdmin=result.is_super_admin,  # legacy compatibility, matches Node
            isSuperAdmin=result.is_super_admin,
        ),
    )


@auth_bp.route("/temp-password", methods=["POST"])
@validate_request(TempPasswordLoginRequest)
@validate_response(TempPasswordLoginResponse, 200)
@validate_response(MfaRequiredResponse, 202)
async def temp_password_login(
    data: TempPasswordLoginRequest,
) -> TempPasswordLoginResponse | tuple[MfaRequiredResponse, int] | tuple[dict[str, object], int]:
    """Temp password login; 202 + MFA-pending state when the named account has a factor."""
    async_dal, dal = _dal()
    try:
        result = await auth_service.temp_password_login(
            async_dal, dal, _cfg(), identifier=data.identifier, password=data.password
        )
    except auth_service.MfaRequiredError as mfa:
        logger.info("temp-password: accepted, second factor required")
        return _mfa_required(mfa)
    issue_session_cookie(result.token)
    return TempPasswordLoginResponse(
        success=True, token=result.token, requiresOAuthLink=result.requires_oauth_link
    )


@auth_bp.route("/link-oauth", methods=["POST"])
async def link_oauth_legacy() -> tuple[dict[str, object], int]:
    """Legacy temp-password OAuth-linking flow -- dead in the current session model.

    Node's `linkOAuth()` writes `req.user.platformUserId` into
    `hub_temp_passwords`, a field the unified `createSession()` JWT
    payload (`authController.js` itself, since the unified-auth
    refactor) never sets -- this route has been non-functional in Node
    for as long as the unified session model has existed. Faithfully
    porting "always writes NULL/undefined into a WHERE clause" would
    just hide the same dead code behind a Python traceback instead of a
    JS one; returning a clear 501 is more honest than either. Flagged in
    `hub_api/PORTING.md` -- confirm with product whether this route can
    be retired from the v1 contract entirely.
    """
    return cast(
        tuple[dict[str, object], int],
        error_response(
            "Legacy temp-password OAuth linking is not supported under the unified session model",
            501,
            "NOT_IMPLEMENTED",
        ),
    )


@auth_bp.route("/refresh", methods=["POST"])
@validate_response(RefreshResponse)
async def refresh() -> RefreshResponse | tuple[dict[str, object], int]:
    """Renew the session from the HttpOnly refresh cookie or JSON `refresh_token` body.

    The refresh token rotates on every use (the browser takes the new `Set-Cookie`); presenting
    one that was already rotated away revokes the whole session. Non-browser desktop clients
    without a cookie jar may pass `{"refresh_token": "..."}` in the JSON body and read
    `token` / `access_token` + `refresh_token` from the response.
    """
    async_dal, dal = _dal()
    cfg = _cfg()
    raw_refresh_token = refresh_token_from_cookie(request)
    if not raw_refresh_token:
        body = await request.get_json(silent=True)
        if isinstance(body, dict) and isinstance(body.get("refresh_token"), str):
            raw_refresh_token = body["refresh_token"]
    try:
        renewed = await auth_service.refresh_session(
            async_dal, dal, cfg, refresh_token=raw_refresh_token or ""
        )
    except ApiError as exc:
        logger.info("%s refused: status=%s code=%s", "refresh", exc.status_code, exc.code)
        return _err(exc)
    issue_session_cookie(renewed.access_token)
    if renewed.refresh_token is not None:
        issue_refresh_cookie(renewed.refresh_token, max_age=cfg.refresh_token_ttl_seconds)
    return RefreshResponse(
        success=True,
        token=renewed.access_token,
        access_token=renewed.access_token,
        refresh_token=renewed.refresh_token,
    )


@auth_bp.route("/logout", methods=["POST"])
@validate_response(SimpleSuccessResponse)
async def logout() -> SimpleSuccessResponse:
    """End this login session: its refresh token, its access tokens, and both cookies."""
    async_dal, dal = _dal()
    auth_header = request.headers.get("Authorization", "")
    access_token = auth_header[7:] if auth_header.startswith("Bearer ") else None
    await auth_service.logout(
        async_dal,
        dal,
        _cfg(),
        access_token=access_token,
        refresh_token=refresh_token_from_cookie(request),
    )
    clear_session_cookie_after_request()
    return SimpleSuccessResponse(success=True)


@auth_bp.route("/logout-all", methods=["POST"])
@validate_response(SimpleSuccessResponse)
async def logout_all() -> SimpleSuccessResponse | tuple[dict[str, object], int]:
    """Sign out everywhere: every login session of the caller ends and every token issued dies."""
    async_dal, dal = _dal()
    try:
        user_id = get_current_user_id(request)
        await auth_service.logout_all(async_dal, dal, user_id=user_id)
    except ApiError as exc:
        logger.info("%s refused: status=%s code=%s", "logout_all", exc.status_code, exc.code)
        return _err(exc)
    clear_session_cookie_after_request()
    return SimpleSuccessResponse(success=True)


async def _renew_from_refresh_cookie(async_dal: Any, dal: Any) -> tuple[int, str] | None:
    """Silently renew an expired access token from the refresh cookie (SPA load after 15 minutes).

    `/me` answers "not logged in" (200, `user: null`) rather than 401 for a missing/expired
    access token, so the SPA's 401 interceptor never fires for it -- without this a user would
    look signed out every 15 minutes while holding a perfectly good refresh cookie. Any refusal
    (no cookie, revoked, expired, reused) is simply "not logged in".
    """
    cookie = refresh_token_from_cookie(request)
    if not cookie:
        return None
    cfg = _cfg()
    try:
        renewed = await auth_service.refresh_session(async_dal, dal, cfg, refresh_token=cookie)
    except ApiError as exc:
        logger.debug("silent renewal declined: status=%s code=%s", exc.status_code, exc.code)
        return None
    issue_session_cookie(renewed.access_token)
    if renewed.refresh_token is not None:
        issue_refresh_cookie(renewed.refresh_token, max_age=cfg.refresh_token_ttl_seconds)
    return renewed.user_id, renewed.access_token


async def _me_token_context(
    async_dal: Any, dal: Any, token: str | None
) -> tuple[list[str], str | None]:
    """Derive `(scopes, tenantSlug)` for `/me` from a server-validated JWT.

    Scopes come from the verified `scope` claim; the tenant slug is re-read from the `tenants`
    table (active rows only) using the verified `tenant` claim, never from request input. No
    token, an invalid token or an unresolvable/inactive tenant yields `([], None)` -- the SPA
    then simply hides the tenant-admin section.
    """
    payload = verify_jwt_token(token) if token else None
    if payload is None:
        return [], None
    scopes = sorted(parse_scope_claim(payload.get("scope")))
    claim = payload.get("tenant")
    if not isinstance(claim, str) or not claim:
        return scopes, None
    rows = await async_dal.select_async(
        dal((dal.tenants.slug == claim) & (dal.tenants.is_active == True))  # noqa: E712 - pydal Field comparison
    )
    tenant = rows.first() if rows else None
    return scopes, (str(tenant.slug) if tenant is not None else None)


@auth_bp.route("/me", methods=["GET"])
@validate_response(MeResponse)
async def me() -> MeResponse:
    """Me."""
    async_dal, dal = _dal()
    user_id = get_optional_current_user_id(request)
    auth_header = request.headers.get("Authorization") or ""
    token = auth_header[7:] if user_id is not None and auth_header.startswith("Bearer ") else None
    if user_id is None:
        renewed = await _renew_from_refresh_cookie(async_dal, dal)
        if renewed is not None:
            user_id, token = renewed
    result = await auth_service.get_current_user(async_dal, dal, user_id=user_id)
    if result is None:
        return MeResponse(success=True, user=None)
    scopes, tenant_slug = await _me_token_context(async_dal, dal, token)
    resolved_slug = tenant_slug or DEFAULT_TENANT_SLUG
    flag_disabled = await feature_enabled(
        community_self_service.FLAG_DISABLE_COMMUNITY_SELF_CREATE,
        tenant=resolved_slug,
        default=False,
    )
    if flag_disabled:
        can_create = False
    else:
        granted = frozenset(scopes)
        is_admin = (
            has_required_scopes(granted, ("tenant:admin",))
            or has_required_scopes(granted, ("tenant:write",))
            or has_required_scopes(granted, ("communities:admin",))
        )
        if is_admin:
            can_create = True
        elif result.is_verified:
            tenant_rows = await async_dal.select_async(dal(dal.tenants.slug == resolved_slug))
            tenant_id = int(tenant_rows.first().id) if tenant_rows else None
            if tenant_id is not None:
                can_create = await access_policy_svc.is_community_self_create_enabled(
                    async_dal, dal, tenant_id=tenant_id
                )
            else:
                can_create = True
        else:
            can_create = False
    return MeResponse(
        success=True,
        user=MeUserDTO(
            id=result.id,
            email=result.email,
            username=result.username,
            avatarUrl=result.avatar_url,
            isSuperAdmin=result.is_super_admin,
            isVendor=result.is_vendor,
            isAnalyticsConsumer=result.is_analytics_consumer,
            hasPassword=result.has_password,
            linkedPlatforms=[
                LinkedPlatformDTO(platform=p.platform, username=p.username, avatar=p.avatar)
                for p in result.linked_platforms
            ],
            roles=(["admin", "super_admin"] if result.is_super_admin else [])
            + (["vendor"] if result.is_vendor else []),
            communities=[
                CommunityMembershipDTO(
                    id=c.public_id,
                    name=c.name,
                    displayName=c.display_name,
                    role=c.role,
                    roleId=c.role_id,
                    scopes=list(c.scopes),
                    licenseTier=c.license_tier,
                )
                for c in result.communities
            ],
            scopes=scopes,
            tenantSlug=tenant_slug,
            isVerified=result.is_verified,
            canCreateCommunity=can_create,
        ),
    )


@auth_bp.route("/password", methods=["POST"])
@validate_request(SetPasswordRequest)
@validate_response(SimpleSuccessResponse)
async def set_password(
    data: SetPasswordRequest,
) -> SimpleSuccessResponse | tuple[dict[str, object], int]:
    """Set password."""
    async_dal, dal = _dal()
    try:
        user_id = get_current_user_id(request)
        await auth_service.set_password(
            async_dal,
            dal,
            user_id=user_id,
            current_password=data.currentPassword,
            new_password=data.newPassword,
        )
    except ApiError as exc:
        return _err(exc)
    # Every session -- this one included -- ended with the old password; the caller signs in again.
    clear_session_cookie_after_request()
    return SimpleSuccessResponse(success=True)


@auth_bp.route("/tenant/<slug>", methods=["GET"])
@validate_response(TenantLoginInfoResponse)
async def tenant_login_info(slug: str) -> TenantLoginInfoResponse | tuple[dict[str, object], int]:
    """Tenant login info."""
    async_dal, dal = _dal()
    try:
        info = await auth_service.get_tenant_login_info(async_dal, dal, slug=slug)
    except ApiError as exc:
        return _err(exc)
    # Whitelabel gate (Professional, `tenancy.whitelabel`): a tenant that is
    # not entitled is served DEFAULT branding, never its stored custom
    # branding. Fail-closed -- see `services/branding_service.py`.
    branding, whitelabeled = await branding_service.resolve_login_branding(
        info.slug,
        branding_service.LoginBranding(
            logo_url=info.logo_url, theme=info.theme, welcome_message=info.welcome_message
        ),
    )
    return TenantLoginInfoResponse(
        success=True,
        tenant=TenantLoginInfoDTO(
            slug=info.slug,
            displayName=info.display_name,
            logoUrl=branding.logo_url,
            isGlobal=info.is_global,
            enabledPlatforms=info.enabled_platforms,
            config=TenantConfigDTO(theme=branding.theme, welcomeMessage=branding.welcome_message),
            whitelabeled=whitelabeled,
        ),
    )


# ---------------------------------------------------------------------------
# OAuth login flow (Discord/Twitch/Slack -- see oauth_service.py's docstring
# for the youtube/kick scope reduction)
# ---------------------------------------------------------------------------


@auth_bp.route("/providers", methods=["GET"])
@validate_response(AuthProvidersResponse)
async def list_auth_providers() -> AuthProvidersResponse:
    """Public list of enabled login/link providers -- the only list the webui renders from."""
    providers = await login_providers.enabled_providers()
    return AuthProvidersResponse(
        success=True,
        providers=[
            AuthProviderDTO(platform=p.platform, displayName=p.display_name) for p in providers
        ],
    )


@auth_bp.route("/oauth/<platform>", methods=["GET"])
@validate_response(OAuthStartResponse)
async def oauth_start(platform: str) -> OAuthStartResponse | tuple[dict[str, object], int]:
    """Start an OAuth login. `redirect_uri=waddles://oauth/callback` selects the desktop flow.

    The desktop flow has no browser-binding cookie, so it REQUIRES PKCE: the client sends
    `code_challenge` (base64url SHA-256 of its verifier) + `code_challenge_method=S256` and later
    proves possession with `code_verifier` on `POST /exchange`.
    """
    async_dal, dal = _dal()
    mode = request.args.get("mode", "login")
    redirect_uri = request.args.get("redirect_uri")
    is_desktop = False
    if redirect_uri is not None:
        if redirect_uri not in ALLOWED_DESKTOP_OAUTH_REDIRECT_URIS:
            return cast(
                tuple[dict[str, object], int],
                error_response("Invalid redirect_uri", 400, "INVALID_REDIRECT_URI"),
            )
        is_desktop = True
        try:
            oauth_service.validate_pkce_challenge(
                request.args.get("code_challenge"),
                request.args.get("code_challenge_method"),
            )
        except ApiError as exc:
            logger.warning("auth.oauth_start.refused code=%s", exc.code)
            return _err(exc)

    try:
        nonce = binding.new_nonce()
        authorize_url, state = await oauth_service.start_oauth(
            async_dal,
            dal,
            platform=platform,
            mode=mode,
            callback_base_url=_callback_base_url(),
            binding_nonce=nonce,
            desktop=is_desktop,
            code_challenge=request.args.get("code_challenge") if is_desktop else None,
        )
    except ApiError as exc:
        logger.warning("auth.oauth_start.refused type=%s code=%s", type(exc).__name__, exc.code)
        return _err(exc)

    if not is_desktop:

        @after_this_request
        def _bind_browser(response: Any) -> Any:
            """Bind the login state to THIS browser (``__Host-`` HttpOnly Secure SameSite=Lax)."""
            binding.set_binding_cookie(response, LOGIN_BINDING_COOKIE, nonce, LINK_STATE_TTL_S)
            return response

    return OAuthStartResponse(success=True, authorizeUrl=authorize_url, state=state)


@auth_bp.route("/oauth/<platform>/callback", methods=["GET"])
async def oauth_callback(platform: str):  # type: ignore[no-untyped-def]
    """Oauth callback.

    SECURITY: does NOT put the session JWT in the redirect URL/query string
    -- query strings leak into proxy/access logs, browser history, and the
    `Referer` header of any outbound request the callback page happens to
    make. Instead mints a short-lived (60s), single-use opaque exchange code
    (`oauth_service.create_oauth_exchange_code`) and redirects with THAT in
    the URL; the frontend immediately redeems it for the real JWT via
    `POST /exchange` (`exchange_oauth_code` below), delivered over the
    response BODY, never the URL. See `hub_api/PORTING.md` Gotcha #8.

    Account MFA: when the user has an active local factor, no session and no exchange code are
    minted; the redirect goes to the webui MFA step (`/auth/mfa#pending=...`) with the opaque
    single-use pending token in the URL fragment, completed via `/api/v1/auth/mfa/login/verify`.
    """
    async_dal, dal = _dal()
    code = request.args.get("code")
    state = request.args.get("state")
    oauth_error = request.args.get("error")
    frontend_origin = _cfg().frontend_origin

    if oauth_error:
        return redirect(f"{frontend_origin}/login?error=oauth_denied")
    if not code or not state:
        return redirect(f"{frontend_origin}/login?error=oauth_failed")

    is_desktop = state.startswith(oauth_service.DESKTOP_STATE_PREFIX)
    code_challenge: str | None = None
    try:
        if is_desktop:
            # Read the PKCE challenge before `oauth_callback` consumes the state row.
            code_challenge = await oauth_service.desktop_code_challenge(
                async_dal, dal, state=state, platform=platform
            )
        token = await oauth_service.oauth_callback(
            async_dal,
            dal,
            _cfg(),
            platform=platform,
            code=code,
            state=state,
            callback_base_url=_callback_base_url(),
            binding_nonce=request.cookies.get(LOGIN_BINDING_COOKIE),
        )
    except ApiError as exc:
        logger.warning("auth.oauth_callback.refused type=%s code=%s", type(exc).__name__, exc.code)
        error = exc.code if exc.code in _LOGIN_REDIRECT_ERRORS else "oauth_failed"
        return redirect(f"{frontend_origin}/login?error={error}")
    except auth_service.MfaRequiredError as mfa:
        # Enrolled account: no session, no exchange code -- hand off to the webui MFA step.
        logger.info("auth.oauth_callback.mfa_required platform=%s", platform)
        return _mfa_pending_redirect(frontend_origin, mfa, LOGIN_BINDING_COOKIE)

    exchange_code, exchange_nonce = await oauth_service.create_oauth_exchange_code(
        async_dal,
        dal,
        token=token,
        platform=platform,
        desktop=is_desktop,
        code_challenge=code_challenge,
    )
    if is_desktop:
        return redirect(f"waddles://oauth/callback?code={exchange_code}&state={state}")

    page = redirect(f"{frontend_origin}/auth/callback?code={exchange_code}")
    binding.clear_binding_cookie(page, LOGIN_BINDING_COOKIE)
    binding.set_binding_cookie(
        page,
        oauth_service.EXCHANGE_BINDING_COOKIE,
        exchange_nonce,
        oauth_service.EXCHANGE_CODE_TTL_SECONDS,
    )
    return page


def _mfa_pending_redirect(
    frontend_origin: str, mfa: auth_service.MfaRequiredError, binding_cookie: str
) -> Response:
    """302 to the webui MFA step for a federated sign-in held at the second factor.

    The pending token rides in the URL fragment only (`auth_service.mfa_pending_redirect_url`);
    `no-store` + `no-referrer` keep the redirect out of caches and outbound `Referer` headers.
    The SSO callbacks do the same with their path-scoped binder cookie (`blueprints/v1/sso.py`).
    """
    page = cast(
        Response, redirect(auth_service.mfa_pending_redirect_url(frontend_origin, mfa.challenge))
    )
    binding.clear_binding_cookie(page, binding_cookie)
    page.headers["Cache-Control"] = "no-store"
    page.headers["Referrer-Policy"] = "no-referrer"
    return page


@auth_bp.route("/exchange", methods=["POST"])
@validate_request(ExchangeCodeRequest)
@validate_response(ExchangeCodeResponse)
async def exchange_oauth_code(
    data: ExchangeCodeRequest,
) -> ExchangeCodeResponse | tuple[dict[str, object], int]:
    """Exchange a short-lived, single-use OAuth callback code for the session JWT.

    Completes the exchange-code handoff `oauth_callback` starts -- see that
    route's docstring. No `tenant_middleware`/`require_scope`: like `login`/
    `refresh`, there is no session yet at this point -- only the opaque code
    the callback redirect just handed the frontend via the URL.
    """
    async_dal, dal = _dal()
    try:
        token = await oauth_service.redeem_oauth_exchange_code(
            async_dal,
            dal,
            code=data.code,
            binding_nonce=request.cookies.get(oauth_service.EXCHANGE_BINDING_COOKIE),
            code_verifier=data.code_verifier,
        )
    except ApiError as exc:
        logger.warning("auth.exchange.refused type=%s code=%s", type(exc).__name__, exc.code)
        return _err(exc)

    @after_this_request
    def _clear_exchange_binding(response: Any) -> Any:
        """Redeemed: the binding cookie has done its job."""
        binding.clear_binding_cookie(response, oauth_service.EXCHANGE_BINDING_COOKIE)
        return response

    issue_session_cookie(token)
    return ExchangeCodeResponse(success=True, token=token)


@auth_bp.route("/oauth/<platform>/link", methods=["GET"])
@validate_response(OAuthStartResponse)
async def oauth_link_start(platform: str) -> OAuthStartResponse | tuple[dict[str, object], int]:
    """Oauth link start."""
    async_dal, dal = _dal()
    try:
        user_id = get_current_user_id(request)
        nonce = binding.new_nonce()
        authorize_url, state = await oauth_service.start_link(
            async_dal,
            dal,
            platform=platform,
            user_id=user_id,
            callback_base_url=_callback_base_url(),
            binding_nonce=nonce,
        )
    except ApiError as exc:
        logger.warning(
            "auth.oauth_link_start.refused type=%s code=%s", type(exc).__name__, exc.code
        )
        return _err(exc)

    @after_this_request
    def _bind_browser(response: Any) -> Any:
        """Bind the link state to THIS browser (``__Host-`` HttpOnly Secure SameSite=Lax)."""
        binding.set_binding_cookie(response, LINK_BINDING_COOKIE, nonce, LINK_STATE_TTL_S)
        return response

    return OAuthStartResponse(success=True, authorizeUrl=authorize_url, state=state)


@auth_bp.route("/oauth/<platform>/link-callback", methods=["GET"])
async def oauth_link_callback(platform: str):  # type: ignore[no-untyped-def]
    """Oauth link callback."""
    async_dal, dal = _dal()
    code = request.args.get("code")
    state = request.args.get("state")
    oauth_error = request.args.get("error")
    frontend_origin = _cfg().frontend_origin

    if oauth_error:
        return redirect(f"{frontend_origin}/dashboard/settings?error=link_denied")
    try:
        await oauth_service.link_callback(
            async_dal,
            dal,
            platform=platform,
            code=code or "",
            state=state or "",
            callback_base_url=_callback_base_url(),
            binding_nonce=request.cookies.get(LINK_BINDING_COOKIE),
        )
    except ApiError as exc:
        logger.warning(
            "auth.oauth_link_callback.refused type=%s code=%s", type(exc).__name__, exc.code
        )
        error = (
            exc.code
            if exc.code in (binding.ERR_BINDING, binding.ERR_STATE, ERR_PROVIDER_DISABLED)
            else "link_failed"
        )
        return redirect(f"{frontend_origin}/dashboard/settings?error={error}")
    page = redirect(f"{frontend_origin}/dashboard/settings?linked={platform}")
    binding.clear_binding_cookie(page, LINK_BINDING_COOKIE)
    return page


@auth_bp.route("/oauth/<platform>", methods=["DELETE"])
@validate_response(SimpleSuccessResponse)
async def oauth_unlink(platform: str) -> SimpleSuccessResponse | tuple[dict[str, object], int]:
    """Oauth unlink."""
    async_dal, dal = _dal()
    try:
        user_id = get_current_user_id(request)
        await oauth_service.unlink_account(
            async_dal,
            dal,
            user_id=user_id,
            platform=platform,
            keep_session_id=get_current_session_id(request),
        )
    except ApiError as exc:
        logger.info("%s refused: status=%s code=%s", "oauth_unlink", exc.status_code, exc.code)
        return _err(exc)
    return SimpleSuccessResponse(success=True)


# ---------------------------------------------------------------------------
# Passkey login (owned by passkeyController.js, mounted under /auth/passkey/*
# in Node's routes/passkeys.js -- ported here, not blueprints/v1/passkey.py,
# to keep the exact Node route->file mapping the recipe every other group
# copies)
# ---------------------------------------------------------------------------


@auth_bp.route("/passkey/login/start", methods=["POST"])
@validate_response(PasskeyOptionsResponse)
async def passkey_login_start() -> PasskeyOptionsResponse:
    """Passkey login start."""
    options = await passkey_service.start_login()
    return PasskeyOptionsResponse(success=True, options=options)


@auth_bp.route("/passkey/login/finish", methods=["POST"])
@validate_request(PasskeyLoginFinishRequest)
@validate_response(PasskeyLoginFinishResponse)
async def passkey_login_finish(
    data: PasskeyLoginFinishRequest,
) -> PasskeyLoginFinishResponse | tuple[dict[str, object], int]:
    """Passkey login finish."""
    async_dal, dal = _dal()
    try:
        token, user = await passkey_service.finish_login(
            async_dal, dal, _cfg(), credential=data.credential
        )
    except ApiError as exc:
        return _err(exc)
    issue_session_cookie(token)
    return PasskeyLoginFinishResponse(
        success=True,
        token=token,
        user=LoginUserDTO(
            id=user.id,
            email=user.email,
            username=user.username,
            avatarUrl=user.avatar_url,
            isSuperAdmin=user.is_super_admin,
            isVendor=user.is_vendor,
            isAnalyticsConsumer=user.is_analytics_consumer,
        ),
    )


@dataclass(slots=True, frozen=True)
class AltchaChallengeResponse:
    """Self-hosted ALTCHA proof-of-work challenge DTO."""

    algorithm: str
    challenge: str
    maxnumber: int
    salt: str
    signature: str


#: `app.config` key under which the shared Valkey client for ALTCHA single-use/rate-limit
#: state is cached (tests inject a fake here).
ALTCHA_STORE_CONFIG_KEY = "altcha_redis"


def _altcha_store() -> Any:
    """Shared Valkey client for ALTCHA state: injected, else the rate limiter's, else lazily opened.

    Returns None when no real shared client exists (the limiter fell back to in-memory); callers
    then fail closed with 503 -- per-replica memory can never provide single-use semantics.
    """
    injected = current_app.config.get(ALTCHA_STORE_CONFIG_KEY)
    if injected is not None:
        return injected
    limiter = current_app.config.get(RATE_LIMITER_CONFIG_KEY)
    return getattr(limiter, "_redis", None) if limiter is not None else None


@captcha_bp.errorhandler(ApiError)
async def _captcha_api_error(exc: ApiError) -> tuple[dict[str, object], int]:
    """Render the service layer's fail-closed 429/503 as the standard error envelope."""
    return _err(exc)


@captcha_bp.route("/challenge", methods=["GET"])
@validate_response(AltchaChallengeResponse)
async def get_captcha_challenge() -> AltchaChallengeResponse:
    """Issue a self-hosted ALTCHA proof-of-work challenge (per-IP limited, fail closed)."""
    cfg = _cfg()
    store = _altcha_store()
    if not cfg.altcha_hmac_key or store is None:
        raise auth_service.altcha_unavailable()
    await auth_service.enforce_altcha_rate_limit(store, _client_ip(cfg.trusted_proxy_hops))
    return AltchaChallengeResponse(**auth_service.create_altcha_challenge(cfg.altcha_hmac_key))


#: Register the shared-store resolver so `auth_service.register` (whose route is unchanged)
#: can verify single-use ALTCHA payloads against the same Valkey client.
auth_service.altcha_store_provider = _altcha_store


BLUEPRINTS: list[Blueprint] = [auth_bp, captcha_bp]
