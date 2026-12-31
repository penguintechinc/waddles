"""Route decorators that put a community admin/member/owner guard on `*:read` routes.

Every authenticated session carries the viewer bundle's universal `*:read`, so a route whose only
scope is `X:read` is reachable by any signed-in user in the tenant. A tenant check
(`community_in_tenant`) proves the community belongs to the caller's tenant, not that the caller
belongs to the community. These decorators add the missing check and stamp the wrapped view with
`__authz_guard__` so the CI walker in `tests/test_read_route_guards.py` can prove no
community-scoped read route ships without one.

Order on a route: `@tenant_middleware`, `@require_scope(...)`, then one guard below.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from typing import Any, Final

from flask_core.api_utils import error_response
from flask_core.auth import verify_jwt_token
from flask_core.authz import AuthzDecision, has_required_scopes, parse_scope_claim
from flask_core.tenancy import CatPrincipal, get_tenant_context
from quart import current_app, request

from services.community_authz import (
    caller_token_scopes,
    member_scopes_sync,
    resolve_caller_standing_sync,
)
from services.community_common import api_error, community_in_tenant
from services.current_user import get_current_user_id
from services.errors import ApiError
from services.global_identity import is_global_admin_sync

#: Captured un-patched reference so `bypass_route_guards` (which replaces
#: `route_guards.resolve_caller_standing_sync`) never lets a `*:read` token bypass DB checks.
_real_resolve_caller_standing_sync = resolve_caller_standing_sync

logger = logging.getLogger(__name__)

#: Attribute stamped on a guarded view (propagates through `functools.wraps`).
GUARD_ATTR: Final = "__authz_guard__"
#: Set only by `mark_guarded`: the stamp is a label, so the CI walker demands a real enforcement
#: call in the handler AND a keyed deny test before it accepts the route.
INLINE_ATTR: Final = "__authz_inline__"
GUARD_ADMIN: Final = "admin"
GUARD_MEMBER: Final = "member"
GUARD_OWNER: Final = "owner"


def _guard(kind: str) -> Callable[[Any], Any]:
    """Build a decorator enforcing `kind` ("admin" | "member") for the route's `community_id`."""

    def decorate(fn: Any) -> Any:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            community_id = kwargs.get("community_id")
            if not isinstance(community_id, int):
                return api_error("Community not found", status_code=404)
            ctx = get_tenant_context(request)
            if ctx is None:
                return api_error("Authentication required", status_code=401)
            dal = current_app.config["dal"]
            if not community_in_tenant(dal, community_id, ctx):
                return api_error("Community not found", status_code=404)
            try:
                standing = resolve_caller_standing_sync(request, dal, community_id=community_id)
            except ApiError as exc:
                logger.debug("handled %s in route guard: %s", type(exc).__name__, exc)
                return api_error(exc.message, exc.status_code, exc.code)
            allowed = standing.is_admin if kind == GUARD_ADMIN else standing.is_member
            if not allowed:
                label = "Community admin" if kind == GUARD_ADMIN else "Community membership"
                return api_error(f"{label} access required", status_code=403)
            return await fn(*args, **kwargs)

        setattr(wrapper, GUARD_ATTR, kind)
        return wrapper

    return decorate


#: 403 unless the caller administers the community (404 for a foreign-tenant community).
community_admin_guard = _guard(GUARD_ADMIN)
#: 403 unless the caller is an active, non-banned member (admins qualify; 404 foreign tenant).
community_member_guard = _guard(GUARD_MEMBER)


def _set_authz_decision(decision: AuthzDecision) -> None:
    """Attach the authorization verdict to `request` for audit middleware."""
    request.authz_decision = decision  # type: ignore[attr-defined]


def _standing_allows(
    standing: Any,
    kind: str,
    community_scope: str | None,
    allow_global_admin: bool,
    dal: Any,
    community_id: int,
    subject: str | None,
) -> bool:
    """Evaluate resolved community standing with optional dedicated scope or global-admin bypass."""
    if allow_global_admin and subject is not None and subject.isdigit():
        if is_global_admin_sync(dal, int(subject)):
            return True
    if not standing.is_member:
        return False
    if standing.bypass:
        return True
    if kind == GUARD_ADMIN and community_scope is not None:
        return (
            subject is not None
            and subject.isdigit()
            and community_scope in member_scopes_sync(dal, community_id, int(subject))
        )
    return bool(standing.is_admin if kind == GUARD_ADMIN else standing.is_member)


def _community_scope_guard(
    kind: str,
    required_scopes: tuple[str, ...],
    *,
    community_scope: str | None = None,
    allow_global_admin: bool = False,
) -> Callable[[Any], Any]:
    """Build a decorator authorizing a CAT/scoped JWT OR a verified user with DB standing.

    Community-role scopes live in Postgres (`community_roles`), never on a user's JWT (which
    carries only the viewer bundle's `*:read`). This replaces flat `@require_scope(...)` on
    community-scoped routes so:
    - CAT tokens (`wdl_c_...`) stay strictly bound to `required_scopes`.
    - Scoped JWTs (tenant/global admins, scoped tests) pass scope and still require community
      standing (respecting `bypass_route_guards` in legacy functional tests).
    - User sessions holding `*:read` (with a numeric `sub`) pass when the UN-BYPASSED live DB
      lookup proves they hold `kind` standing in THIS tenant's `community_id`.
    """
    if not required_scopes:
        raise ValueError("community scope guard needs at least one required scope")
    label = "Community admin" if kind == GUARD_ADMIN else "Community membership"

    def decorate(fn: Any) -> Any:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            auth_header = request.headers.get("Authorization")
            if not auth_header or not auth_header.startswith("Bearer "):
                _set_authz_decision(AuthzDecision(required_scopes, False, "no_bearer"))
                logger.warning(
                    "community_scope_guard: no bearer token",
                    extra={
                        "event_type": "AUTHZ",
                        "action": "require_scope",
                        "result": "FORBIDDEN",
                    },
                )
                return error_response("Authentication required", status_code=403)

            token = auth_header[7:]
            if token.startswith("wdl_c_"):
                cat = getattr(request, "cat_principal", None)
                if not isinstance(cat, CatPrincipal):
                    _set_authz_decision(AuthzDecision(required_scopes, False, "cat_not_allowed"))
                    logger.warning(
                        "community_scope_guard: CAT on a route that did not opt in",
                        extra={
                            "event_type": "AUTHZ",
                            "action": "require_scope",
                            "result": "FORBIDDEN",
                        },
                    )
                    return error_response(
                        "Community access tokens are not accepted on this route", status_code=403
                    )
                cat_subject = f"cat:{cat.token_id}"
                if not has_required_scopes(cat.scopes, required_scopes):
                    _set_authz_decision(
                        AuthzDecision(
                            required_scopes, False, "insufficient_scope", cat_subject, cat.scopes
                        )
                    )
                    return error_response("Insufficient scope", status_code=403)
                _set_authz_decision(
                    AuthzDecision(required_scopes, True, "ok", cat_subject, cat.scopes)
                )
                return await fn(*args, **kwargs)

            payload = verify_jwt_token(token)
            if payload is None:
                _set_authz_decision(AuthzDecision(required_scopes, False, "invalid_token"))
                logger.warning(
                    "community_scope_guard: invalid or expired token",
                    extra={
                        "event_type": "AUTHZ",
                        "action": "require_scope",
                        "result": "FORBIDDEN",
                    },
                )
                return error_response("Invalid or expired token", status_code=403)

            granted = parse_scope_claim(payload.get("scope"))
            raw_sub = payload.get("sub")
            subject: str | None = None if raw_sub is None else str(raw_sub)
            ctx = get_tenant_context(request)
            if ctx is None:
                return api_error("Authentication required", status_code=401)

            community_id = kwargs.get("community_id")
            if not isinstance(community_id, int):
                alt = kwargs.get("community_public_id")
                community_id = alt if isinstance(alt, int) else None
            if not isinstance(community_id, int):
                return api_error("Community not found", status_code=404)

            dal = current_app.config["dal"]
            if has_required_scopes(granted, required_scopes):
                if not community_in_tenant(dal, community_id, ctx):
                    return api_error("Community not found", status_code=404)
                try:
                    standing = resolve_caller_standing_sync(request, dal, community_id=community_id)
                except ApiError as exc:
                    logger.debug("handled %s in route guard: %s", type(exc).__name__, exc)
                    return api_error(exc.message, exc.status_code, exc.code)
                allowed = _standing_allows(
                    standing,
                    kind,
                    community_scope,
                    allow_global_admin,
                    dal,
                    community_id,
                    subject,
                )
                if not allowed:
                    _set_authz_decision(
                        AuthzDecision(
                            required_scopes, False, f"community_{kind}_required", subject, granted
                        )
                    )
                    return api_error(f"{label} access required", status_code=403)
                _set_authz_decision(AuthzDecision(required_scopes, True, "ok", subject, granted))
                return await fn(*args, **kwargs)

            if "*:read" not in granted or subject is None or not subject.isdigit():
                _set_authz_decision(
                    AuthzDecision(required_scopes, False, "insufficient_scope", subject, granted)
                )
                logger.warning(
                    "require_scope: insufficient scope required=%s granted=%s",
                    required_scopes,
                    sorted(granted),
                    extra={
                        "event_type": "AUTHZ",
                        "action": "require_scope",
                        "result": "FORBIDDEN",
                    },
                )
                return error_response("Insufficient scope", status_code=403)

            if not community_in_tenant(dal, community_id, ctx):
                return api_error("Community not found", status_code=404)
            try:
                standing = _real_resolve_caller_standing_sync(
                    request, dal, community_id=community_id
                )
            except ApiError as exc:
                logger.debug("handled %s in route guard: %s", type(exc).__name__, exc)
                return api_error(exc.message, exc.status_code, exc.code)
            allowed = _standing_allows(
                standing,
                kind,
                community_scope,
                allow_global_admin,
                dal,
                community_id,
                subject,
            )
            if not allowed:
                _set_authz_decision(
                    AuthzDecision(required_scopes, False, "insufficient_scope", subject, granted)
                )
                logger.warning(
                    "require_scope: insufficient scope required=%s granted=%s",
                    required_scopes,
                    sorted(granted),
                    extra={
                        "event_type": "AUTHZ",
                        "action": "require_scope",
                        "result": "FORBIDDEN",
                    },
                )
                return error_response("Insufficient scope", status_code=403)

            _set_authz_decision(
                AuthzDecision(required_scopes, True, f"community_{kind}", subject, granted)
            )
            return await fn(*args, **kwargs)

        setattr(wrapper, GUARD_ATTR, kind)
        return wrapper

    return decorate


def community_admin_scope(
    *required_scopes: str,
    community_scope: str | None = None,
    allow_global_admin: bool = False,
) -> Callable[[Any], Any]:
    """Allow scoped JWT callers (with admin standing) or community-admin user sessions."""
    return _community_scope_guard(
        GUARD_ADMIN,
        required_scopes,
        community_scope=community_scope,
        allow_global_admin=allow_global_admin,
    )


def community_member_scope(*required_scopes: str) -> Callable[[Any], Any]:
    """Allow scoped JWT callers (with membership) or community-member user sessions."""
    return _community_scope_guard(GUARD_MEMBER, required_scopes)


def _caller_admins_any_community_in_tenant(
    request: Any,
    dal: Any,
    user_id: int,
    ctx: Any,
    *,
    community_scope: str | None = None,
) -> bool:
    """True when `user_id` admins the tenant or at least one community in `ctx.tenant_id`.

    Always performs a live DB lookup (never bypassed) across global admins, `tenant_admins`, and
    active non-banned `community_members` rows.
    """
    if is_global_admin_sync(dal, user_id):
        return True
    if "tenant_admins" in dal.tables:
        tenant_admin = (
            dal(
                (dal.tenant_admins.user_id == user_id)
                & (dal.tenant_admins.tenant_id == ctx.tenant_id)
            )
            .select()
            .first()
        )
        if tenant_admin is not None:
            return True
    if "community_members" not in dal.tables:
        return False
    rows = dal(
        (dal.community_members.user_id == str(user_id)) & (dal.community_members.is_active == True)  # noqa: E712
    ).select(dal.community_members.community_id)
    for row in rows:
        raw_cid = row.community_id
        if not str(raw_cid).isdigit():
            continue
        cid = int(raw_cid)
        if not community_in_tenant(dal, cid, ctx):
            continue
        try:
            standing = _real_resolve_caller_standing_sync(request, dal, community_id=cid)
        except ApiError:
            continue
        if _standing_allows(standing, GUARD_ADMIN, community_scope, False, dal, cid, str(user_id)):
            return True
    return False


def any_community_admin_scope(
    *required_scopes: str,
    community_scope: str | None = None,
) -> Callable[[Any], Any]:
    """For routes without a `community_id` path param (e.g. `GET /connection-providers`).

    Allows a JWT carrying `required_scopes`, OR a valid user session with `*:read` and a numeric
    `sub` who administers at least one community in the request's tenant (global/tenant admins
    included). Handlers that mutate a target entity still enforce standing for that exact target.
    """
    if not required_scopes:
        raise ValueError("any_community_admin_scope() needs at least one required scope")

    def decorate(fn: Any) -> Any:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            auth_header = request.headers.get("Authorization")
            if not auth_header or not auth_header.startswith("Bearer "):
                _set_authz_decision(AuthzDecision(required_scopes, False, "no_bearer"))
                return error_response("Authentication required", status_code=403)
            token = auth_header[7:]
            if token.startswith("wdl_c_"):
                cat = getattr(request, "cat_principal", None)
                if not isinstance(cat, CatPrincipal):
                    _set_authz_decision(AuthzDecision(required_scopes, False, "cat_not_allowed"))
                    return error_response(
                        "Community access tokens are not accepted on this route", status_code=403
                    )
                cat_subject = f"cat:{cat.token_id}"
                if not has_required_scopes(cat.scopes, required_scopes):
                    _set_authz_decision(
                        AuthzDecision(
                            required_scopes, False, "insufficient_scope", cat_subject, cat.scopes
                        )
                    )
                    return error_response("Insufficient scope", status_code=403)
                _set_authz_decision(
                    AuthzDecision(required_scopes, True, "ok", cat_subject, cat.scopes)
                )
                return await fn(*args, **kwargs)
            payload = verify_jwt_token(token)
            if payload is None:
                _set_authz_decision(AuthzDecision(required_scopes, False, "invalid_token"))
                return error_response("Invalid or expired token", status_code=403)
            granted = parse_scope_claim(payload.get("scope"))
            raw_sub = payload.get("sub")
            subject: str | None = None if raw_sub is None else str(raw_sub)
            if has_required_scopes(granted, required_scopes):
                _set_authz_decision(AuthzDecision(required_scopes, True, "ok", subject, granted))
                return await fn(*args, **kwargs)
            ctx = get_tenant_context(request)
            if (
                ctx is not None
                and "*:read" in granted
                and subject is not None
                and subject.isdigit()
                and int(subject) > 0
                and _caller_admins_any_community_in_tenant(
                    request,
                    current_app.config["dal"],
                    int(subject),
                    ctx,
                    community_scope=community_scope,
                )
            ):
                _set_authz_decision(
                    AuthzDecision(required_scopes, True, "any_community_admin", subject, granted)
                )
                return await fn(*args, **kwargs)
            _set_authz_decision(
                AuthzDecision(required_scopes, False, "insufficient_scope", subject, granted)
            )
            logger.warning(
                "require_scope: insufficient scope required=%s granted=%s",
                required_scopes,
                sorted(granted),
                extra={
                    "event_type": "AUTHZ",
                    "action": "require_scope",
                    "result": "FORBIDDEN",
                },
            )
            return error_response("Insufficient scope", status_code=403)

        return wrapper

    return decorate


def mark_guarded(kind: str) -> Callable[[Any], Any]:
    """Stamp a view whose handler already enforces `kind` inline (owner/own-data checks).

    Only a label: `tests/test_read_route_guards.py` requires a real enforcement call in the
    handler's call chain and a registered deny test before accepting the stamp.
    """

    def decorate(fn: Any) -> Any:
        setattr(fn, GUARD_ATTR, kind)
        setattr(fn, INLINE_ATTR, True)
        return fn

    return decorate


GUARD_PLATFORM: Final = "platform"
GUARD_TENANT_ADMIN: Final = "tenant-admin"


def tenant_admin_guard(fn: Any) -> Any:
    """403 unless the caller is an admin of the request's tenant (or a global admin)."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        ctx = get_tenant_context(request)
        if ctx is None:
            return api_error("Authentication required", status_code=401)
        try:
            user_id = get_current_user_id(request)
        except ApiError as exc:
            logger.debug("handled %s in route guard: %s", type(exc).__name__, exc)
            return api_error(exc.message, exc.status_code, exc.code)
        dal = current_app.config["dal"]
        row = (
            dal(
                (dal.tenant_admins.user_id == user_id)
                & (dal.tenant_admins.tenant_id == ctx.tenant_id)
            )
            .select()
            .first()
        )
        if row is None and not is_global_admin_sync(dal, user_id):
            return api_error("Tenant admin access required", status_code=403)
        return await fn(*args, **kwargs)

    setattr(wrapper, GUARD_ATTR, GUARD_TENANT_ADMIN)
    return wrapper


def _caller_is_platform_analyst(dal: Any, user_id: int) -> bool:
    """True for a global admin (system-tenant admin) or a `hub_users.is_analytics_consumer` user.

    DB-authoritative: a token's `analytics:read` is NOT proof -- every tenant maintainer bundle
    carries it literally and the viewer's `*:read` covers it by wildcard.
    """
    if is_global_admin_sync(dal, user_id):
        return True
    if "hub_users" not in dal.tables or "is_analytics_consumer" not in dal.hub_users.fields:
        return False
    row = dal(dal.hub_users.id == user_id).select(dal.hub_users.is_analytics_consumer).first()
    return bool(row is not None and row.is_analytics_consumer)


def platform_analytics_guard(fn: Any) -> Any:
    """403 unless the caller is a platform/system admin or an analytics consumer.

    Platform-wide analytics span every tenant, so a tenant-scoped session (even one holding
    `analytics:read` through `*:read` or a maintainer bundle) must never reach them.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            user_id = get_current_user_id(request)
        except ApiError as exc:
            logger.debug("handled %s in route guard: %s", type(exc).__name__, exc)
            return api_error(exc.message, exc.status_code, exc.code)
        if not _caller_is_platform_analyst(current_app.config["dal"], user_id):
            return api_error("Platform analytics access required", status_code=403)
        return await fn(*args, **kwargs)

    setattr(wrapper, GUARD_ATTR, GUARD_PLATFORM)
    return wrapper


GUARD_MACHINE: Final = "machine"


def machine_or_community_admin_guard(literal_scope: str) -> Callable[[Any], Any]:
    """Allow a service identity (token carries `literal_scope` verbatim) or a community admin.

    A viewer session's `*:read` covers `literal_scope` only by wildcard, so a human never
    qualifies as a service. A human caller must name a `community_id` (query) that is in their
    tenant and that they administer; anyone else gets 403.
    """

    def decorate(fn: Any) -> Any:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                scopes = caller_token_scopes(request)
            except ApiError as exc:
                logger.debug("handled %s in route guard: %s", type(exc).__name__, exc)
                return api_error(exc.message, exc.status_code, exc.code)
            if literal_scope in scopes:
                return await fn(*args, **kwargs)
            ctx = get_tenant_context(request)
            raw = request.args.get("community_id")
            if ctx is None or not raw or not raw.isdigit():
                return api_error("Service identity or community admin required", status_code=403)
            dal = current_app.config["dal"]
            community_id = int(raw)
            if not community_in_tenant(dal, community_id, ctx):
                return api_error("Community not found", status_code=404)
            try:
                standing = resolve_caller_standing_sync(request, dal, community_id=community_id)
            except ApiError as exc:
                logger.debug("handled %s in route guard: %s", type(exc).__name__, exc)
                return api_error(exc.message, exc.status_code, exc.code)
            if not standing.is_admin:
                return api_error("Service identity or community admin required", status_code=403)
            return await fn(*args, **kwargs)

        setattr(wrapper, GUARD_ATTR, GUARD_MACHINE)
        return wrapper

    return decorate
