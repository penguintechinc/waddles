"""Per-community authorization -- DB-backed, mirrors Node's `requireCommunityAdmin`.

`flask_core.authz.require_scope` checks a flat JWT `scope` claim -- correct
for tenant-level gates, but wrong here: `flask_core.auth.SCOPE_BUNDLES
["community"]["admin"]` is never granted at JWT-issuance time anywhere in
this port (`auth_service.create_session_token` only ever grants the
`global`/`tenant` bundles), and even if it were, a flat scope claim can't
answer "admin of *which* community" -- using it alone for a `communityId`
URL path param would let any caller holding a broad community-shaped scope
act on a community they don't actually belong to. That is the exact IDOR
class this module exists to prevent (see `hub_api/PORTING.md`'s "SECURITY"
note on this port: "IDOR from request-param community_id instead of JWT").

Node's real authorization for these routes
(`middleware/auth.js::requireCommunityAdmin`/`requireMember`) is a live DB
lookup -- `community_members` JOIN `community_roles` on
`(community_id, user_id)`, `is_active = true` -- never the JWT scope claim
alone. This module ports that check faithfully: `community_id` always
comes from the URL (as Node's own routes take it), but the caller's
*membership and role in that specific community* is resolved from the
database using `user_id` sourced from the validated JWT
(`services.current_user.get_current_user_id`), never trusted from the
request itself. A caller with no active membership row for that exact
`community_id`, or an active membership whose role doesn't carry one of
the required scopes, is rejected -- regardless of what scope claims their
JWT carries for *other* communities or the tenant at large.

Scope strings (`community:manage_members`, `community:manage_channels`,
...) come from `community_roles.base_claims.scopes`
(`config/postgres/migrations/058_tenants_and_claims.sql`'s
`seed_community_system_roles()`), not from `flask_core.auth.SCOPE_BUNDLES`
-- a different, DB-seeded vocabulary Node's own controllers already use,
kept as-is rather than remapped to the (unrelated, unwired-for-community)
JWT bundle names.

The M2 Core Tenancy-Misc group's own scope this module originally shipped
under explicitly did NOT cover Node's tenant-admin/platform-admin bypasses
in `requireCommunityAdmin` (`req.isTenantAdmin`, `req.user.roles.includes
('platform-admin')`) -- only the global `hub_users.is_super_admin` bypass
(`is_super_admin`/`require_community_scope` below). The M-automation group
(workflow/github_sync port) needs the FULL set of bypasses
`routes/workflow.js`/`routes/githubSync.js` actually ship with in Node, so
`require_community_admin`/`require_valid_community_id` below port those
remaining two bypasses (tenant-admin via `tenant_admins`, platform-admin via
the JWT `roles` claim) faithfully, as a second, independent entry point
rather than reworking `require_community_scope`'s own (still relied upon by
`community_profile_service.py`/`join_request_service.py`) narrower
contract. `roles` is an audit/display claim per security.md, but these are
Node's ALREADY-SHIPPED authz decisions, not a new role-based check invented
by this port; flagged here rather than silently dropped or silently kept
without comment.

The M7 Streaming group needed a THIRD variant for `blueprints/v1/music.py`/
`streaming.py`: same bypass chain as `require_community_admin` above
(super-admin/platform-admin/tenant-admin), but ALSO re-validates that the
target `community_id` actually belongs to the caller's own tenant
(`communities.tenant_id`) before ever checking membership -- Node's model
never re-validated this, but per security.md Tenant Isolation this port
closes that gap for the music/streaming write paths specifically. Rather
than change `require_community_admin`'s already-relied-upon (`workflow.py`/
`github_sync.py`) contract, this group's own entry points are suffixed
`_scoped` throughout (`require_community_admin_scoped`, its `requireMember`
counterpart `require_community_member_scoped`, and the `resolve_
community_membership_scoped()`/`authorize_community()` machinery backing
both) -- same "second, independent entry point" precedent the M-automation
paragraph above already established, not a third overlapping implementation
invented for its own sake.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from flask_core.auth import verify_jwt_token
from flask_core.tenancy import TenantContext, get_tenant_context
from quart import Request

from services.current_user import get_current_user_id
from services.errors import ApiError, conflict, forbidden, not_found, unauthorized
from services.global_identity import is_global_admin
from services.member_roles import COMMUNITY_OWNER_ROLE, is_owner_role, role_by_name_query
from services.membership_state import is_banned, not_banned
from services.schema import bind_community_authz_tables
from services.scope_registry import (
    KIND_ADMIN,
    SCOPE_GLOBAL_ADMIN,
    all_scopes,
    effective_scopes,
)


@dataclass(slots=True, frozen=True)
class CommunityRole:
    """The caller's resolved role + granted scopes for one specific community.

    ``name`` is display-only (None when the member links no role row); authz uses ``scopes``.
    """

    name: str | None
    priority: int
    scopes: frozenset[str]


async def is_super_admin(async_dal: Any, dal: Any, *, user_id: int) -> bool:
    """True iff `user_id` is a tenant admin of the reserved `system` tenant (global admin).

    THE canonical super-admin check -- DB-authoritative, per security.md's
    "authz decisions on scope [or, here, a dedicated DB flag], never role
    names/claims" (the JWT `roles` claim is audit/display only). Public
    (no leading underscore) because `services/community_access.py` also
    needs this exact check for its own `require_community_admin`/
    `require_community_member` super-admin bypass -- that module
    previously carried its own independent reimplementation that decoded
    the bearer JWT's `roles` claim directly (`"super_admin" in roles`), a
    security.md violation this consolidation also fixes: a claim can go
    stale relative to a since-revoked `hub_users.is_super_admin` flag
    within the token's validity window, where this DB lookup cannot.
    """
    return await is_global_admin(async_dal, dal, user_id=user_id)


def _row_kind(role_row: Any) -> int | None:
    """`community_roles.role_kind` of a joined role row (None when the member has no role row)."""
    return getattr(role_row, "role_kind", None) if role_row is not None else None


async def get_caller_community_role(
    async_dal: Any, dal: Any, *, community_id: int, user_id: int
) -> CommunityRole | None:
    """Resolve the caller's active `community_members` row + its `community_roles` scopes.

    Mirrors `middleware/auth.js`'s `requireCommunityAdmin`/`requireMember`
    query (LEFT JOIN on `community_role_id`, `is_active = true`).
    `community_members.user_id` is a legacy VARCHAR column (see
    `services/schema.py`'s own note on that field) -- compared as a string
    here to match how Node's pg driver serializes it and how every other
    `community_members.user_id` query in this port already does.

    Returns `None` if the caller has no active membership row for this
    community at all (never raises -- callers decide whether "no role" is
    an error).
    """
    rows = await async_dal.select_async(
        dal(
            (dal.community_members.community_id == community_id)
            & (dal.community_members.user_id == str(user_id))
            & (dal.community_members.is_active == True)  # noqa: E712
        ),
        dal.community_members.ALL,
        dal.community_roles.ALL,
        left=dal.community_roles.on(
            dal.community_members.community_role_id == dal.community_roles.id
        ),
    )
    if not rows:
        return None
    cm, cr = rows[0].community_members, rows[0].community_roles
    scopes = member_role_scopes(cm, cr)
    # Display name of the LINKED role row only; an unlinked legacy `role` string names nothing.
    role_name = cr.name if cr is not None and cr.name else None
    priority = (cr.priority if cr is not None and cr.priority is not None else 0) or 0
    return CommunityRole(name=role_name, priority=priority, scopes=frozenset(scopes))


async def require_community_scope(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    user_id: int,
    any_of: tuple[str, ...],
) -> CommunityRole:
    """Require the caller hold at least one of `any_of` scopes for `community_id`.

    Global super admins bypass (`hub_users.is_super_admin`, DB-authoritative
    -- mirrors Node's `req.user?.isSuperAdmin` bypass). Fails closed: no
    active membership, or a membership whose role grants none of the
    required scopes, is a 403 (`forbidden()`) -- never a silent pass. This
    is the ONLY place `community_id` from a URL param is trusted to mean
    anything -- it is always cross-checked against a real
    `community_members` row for the caller's own `user_id`, never assumed.
    """
    if await is_super_admin(async_dal, dal, user_id=user_id):
        return CommunityRole(name="super-admin", priority=999, scopes=frozenset(any_of))

    role = await get_caller_community_role(
        async_dal, dal, community_id=community_id, user_id=user_id
    )
    if role is None or not (role.scopes & set(any_of)):
        raise forbidden("Community admin access required")
    return role


#: Node's `requireCommunityAdmin` accepts either scope (`community:manage_members`
#: OR `community:manage_channels`) as sufficient for "community admin".
_ADMIN_SCOPES = frozenset({"community:manage_members", "community:manage_channels"})


async def require_community_admin(
    async_dal: Any, dal: Any, request: Request, *, community_id: int, scope: str | None = None
) -> None:
    """Raise :class:`ApiError` (401/403) unless the caller admins `community_id`.

    Must run after `tenant_middleware` (needs `request.tenant_context` for
    the tenant-admin bypass) -- matches the M-automation group's own Auth
    pattern entry in `hub_api/PORTING.md` ("Admin/elevated action":
    `tenant_middleware` + a scope/authz check). Unlike `require_community_scope`
    above (M2's narrower, still-in-use contract), this entry point also
    ports Node's tenant-admin and platform-admin bypasses -- see this
    module's own top-of-file docstring for why the two coexist.

    SECURITY: the tenant-admin bypass additionally cross-checks that
    `community_id` actually belongs to `ctx.tenant_id` via
    `community_belongs_to_tenant()` -- a `tenant_admins` row only proves
    the caller administers their own tenant, never that the *target*
    `community_id` in the URL also belongs to it. Without this check a
    tenant-A admin passing a tenant-B `community_id` would pass the bypass
    (cross-tenant IDOR). A cross-tenant match falls through to the
    platform-admin check and then the real per-community role lookup below
    -- same "not authorized for this community" `forbidden()` either path
    produces, never a distinct error that would leak the community exists
    under another tenant.
    """
    bind_community_authz_tables(dal)

    user_id = get_current_user_id(request)  # raises 401 if missing/invalid

    if await is_super_admin(async_dal, dal, user_id=user_id):
        return

    ctx: TenantContext | None = get_tenant_context(request)
    if ctx is not None:
        ta_rows = await async_dal.select_async(
            dal(
                (dal.tenant_admins.tenant_id == ctx.tenant_id)
                & (dal.tenant_admins.user_id == user_id)
            )
        )
        if ta_rows and await community_belongs_to_tenant(
            async_dal, dal, community_id=community_id, tenant_id=ctx.tenant_id
        ):
            return

    if SCOPE_GLOBAL_ADMIN in _jwt_scopes(request):
        return

    role = await get_caller_community_role(
        async_dal, dal, community_id=community_id, user_id=user_id
    )
    # A dedicated per-action `scope` replaces the broad multi-purpose OR-set.
    allowed = (
        (scope in role.scopes)
        if (role is not None and scope)
        else bool(role is not None and role.scopes & _ADMIN_SCOPES)
    )
    if not allowed:
        raise forbidden("Community admin access required")


def _jwt_scopes(request: Request) -> frozenset[str]:
    """Return the bearer JWT's `scope` claim as a set -- empty if absent/malformed."""
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return frozenset()
    payload = verify_jwt_token(auth_header[7:])
    if payload is None:
        return frozenset()
    raw = payload.get("scope")
    return frozenset(raw.split()) if isinstance(raw, str) else frozenset()


def require_valid_community_id(raw: str) -> int:
    """Parse a path-param community id, raising 400 (matching Node's `isNaN` guard) on failure."""
    try:
        community_id = int(raw)
    except (TypeError, ValueError) as exc:
        raise ApiError("Invalid community ID", 400, "BAD_REQUEST") from exc
    return community_id


@dataclass(slots=True)
class CommunityMembership:
    """The caller's resolved role/scopes for one specific community (M7 `_scoped` variant).

    ``role`` is display-only (None when the member links no role row); authz uses ``scopes``.
    """

    role: str | None
    scopes: frozenset[str]
    is_admin: bool
    bypass: bool


def _parse_claims_scopes(raw: Any) -> frozenset[str]:
    """Port of Node's claims_cache/base_claims parsing (array or `{scopes: [...]}` shape)."""
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return frozenset()
    if isinstance(raw, list):
        return frozenset(str(s) for s in raw)
    if isinstance(raw, dict):
        return frozenset(str(s) for s in raw.get("scopes", []))
    return frozenset()


async def _is_tenant_admin(async_dal: Any, dal: Any, *, user_id: int, tenant_id: int) -> bool:
    """Port of Node's `req.isTenantAdmin` -- a `tenant_admins` row for this tenant."""
    rows = await async_dal.select_async(
        dal((dal.tenant_admins.user_id == user_id) & (dal.tenant_admins.tenant_id == tenant_id))
    )
    return bool(rows)


async def community_belongs_to_tenant(
    async_dal: Any, dal: Any, *, community_id: int, tenant_id: int
) -> bool:
    """True if `community_id` exists and belongs to `tenant_id`.

    THE canonical tenant<->community cross-check (hotfix PR #226,
    `aa360dd1`: "fix cross-tenant IDOR in community_authz tenant-admin
    bypass") -- shared IDOR guard for every tenant-scoped bypass in this
    module (the tenant-admin bypass in both `require_community_admin`
    above and `resolve_community_membership_scoped` below) -- a
    `tenant_admins` row proves the caller administers `tenant_id`, never
    that the *target* `community_id` from the request also belongs to
    that tenant. Without this check a tenant-A admin passing a tenant-B
    `community_id` would pass the bypass and act cross-tenant.

    Public (no leading underscore) because `services/community_access.py`
    also needs this exact check for its own `require_community_admin`/
    `require_community_member` tenant pre-check -- both modules previously
    carried their own independent reimplementation of "does this
    community_id belong to this tenant_id" (this function here, and a
    separate `tenant_scoped()`-based query in `community_access.py`); this
    is now the single shared implementation. `community_access.py` never
    had the #226 IDOR gap itself (its tenant pre-check always ran
    unconditionally before either bypass, not gated behind a tenant-admin
    shortcut), so consolidating onto this function is a pure dedup, not a
    behavior change for that module's callers.
    """
    rows = await async_dal.select_async(
        dal((dal.communities.id == community_id) & (dal.communities.tenant_id == tenant_id))
    )
    return bool(rows)


async def resolve_community_membership_scoped(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    user_id: int,
    tenant_id: int,
    scopes_claim: frozenset[str],
) -> CommunityMembership | None:
    """Resolve the caller's role/scopes for `community_id`, or `None` if not a member.

    Bypass chain first (super-admin / platform-admin / tenant-admin), then
    a tenant-ownership check (security.md Tenant Isolation -- IDOR
    hardening beyond Node's own model, which never re-validated that the
    path's `:communityId` actually belongs to the caller's tenant), then a
    `community_members` LEFT JOIN `community_roles` lookup scoped to
    `(community_id, user_id, is_active=True)` -- `community_members.
    user_id` is a legacy VARCHAR column (see `services/schema.py`), so
    `user_id` is compared as `str(user_id)`, matching how Node's pg driver
    serializes the JWT `sub` claim into that column.
    """
    if SCOPE_GLOBAL_ADMIN in scopes_claim:
        return CommunityMembership(
            role="super-admin", scopes=frozenset(), is_admin=True, bypass=True
        )

    if not await community_belongs_to_tenant(
        async_dal, dal, community_id=community_id, tenant_id=tenant_id
    ):
        # Either the community doesn't exist, or it belongs to a different
        # tenant than the caller's JWT -- both collapse to the same "not a
        # member" outcome Node's own DB-not-found path produces, never
        # leaking whether the community exists under another tenant.
        # SECURITY: this check must run BEFORE the tenant-admin bypass
        # below, not just before the membership lookup -- a `tenant_admins`
        # row only proves the caller administers their own tenant, never
        # that this `community_id` belongs to it (cross-tenant IDOR fix).
        return None

    if await _is_tenant_admin(async_dal, dal, user_id=user_id, tenant_id=tenant_id):
        return CommunityMembership(
            role="tenant-admin", scopes=frozenset(), is_admin=True, bypass=True
        )

    rows = await async_dal.select_async(
        dal(
            (dal.community_members.community_id == community_id)
            & (dal.community_members.user_id == str(user_id))
            & (dal.community_members.is_active == True)  # noqa: E712
        ),
        dal.community_members.ALL,
        dal.community_roles.ALL,
        left=dal.community_roles.on(
            dal.community_members.community_role_id == dal.community_roles.id
        ),
    )
    if not rows:
        return None

    row = rows[0]
    member, role_row = row.community_members, row.community_roles
    scopes = member_role_scopes(member, role_row)
    # Display name of the LINKED role row only; an unlinked legacy `role` string names nothing.
    role_name = role_row.name if role_row is not None and role_row.name else None
    return CommunityMembership(
        role=role_name, scopes=scopes, is_admin=bool(scopes & ADMIN_SCOPES), bypass=False
    )


async def require_community_member_scoped(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    user_id: int,
    tenant_id: int,
    scopes_claim: frozenset[str],
) -> CommunityMembership:
    """Port of `requireMember` -- raise 403 unless the caller is an active member."""
    membership = await resolve_community_membership_scoped(
        async_dal,
        dal,
        community_id=community_id,
        user_id=user_id,
        tenant_id=tenant_id,
        scopes_claim=scopes_claim,
    )
    if membership is None:
        raise forbidden("Community membership required")
    return membership


#: Node's `requireCommunityAdmin` treats either of these two scopes as
#: sufficient for an admin-gated action (`middleware/auth.js`). Per
#: `058_tenants_and_claims.sql`'s seeded system roles, the `moderator`
#: role bundle already carries `community:manage_channels` -- so a
#: community moderator (not just a full community-admin) satisfies this
#: gate, matching the M7 port instruction's "moderator scope" requirement
#: for music-station admin actions.
ADMIN_SCOPES: frozenset[str] = frozenset({"community:manage_members", "community:manage_channels"})


async def require_community_admin_scoped(
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    user_id: int,
    tenant_id: int,
    scopes_claim: frozenset[str],
    scope: str | None = None,
) -> CommunityMembership:
    """Port of `requireCommunityAdmin` -- raise 403 unless bypass or an admin/moderator scope."""
    membership = await resolve_community_membership_scoped(
        async_dal,
        dal,
        community_id=community_id,
        user_id=user_id,
        tenant_id=tenant_id,
        scopes_claim=scopes_claim,
    )
    # A dedicated per-action `scope` replaces the broad multi-purpose admin OR-set.
    held = membership is not None and (
        membership.bypass or ((scope in membership.scopes) if scope else membership.is_admin)
    )
    if not held:
        raise forbidden("Community admin access required")
    return membership


def _decode_caller(request: Any) -> tuple[int, frozenset[str]]:
    """Re-decode the bearer JWT for `(user_id, scopes)`.

    Same self-contained, independent-of-`tenant_middleware`-state pattern
    `services.current_user`/`flask_core.authz.require_scope` already use
    (see their own docstrings) -- kept local here rather than importing
    `services.current_user.get_current_user_id` so this module also
    recovers the `scope` claim in the same decode, without a second
    round-trip through the token.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise unauthorized("Authentication required")
    payload = verify_jwt_token(auth_header[7:])
    if payload is None:
        raise unauthorized("Invalid or expired token")
    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError) as exc:
        raise unauthorized("Token missing subject claim") from exc
    raw_scope = payload.get("scope")
    scopes = frozenset(raw_scope.split()) if isinstance(raw_scope, str) else frozenset()
    return user_id, scopes


async def authorize_community(
    request: Any,
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    admin: bool,
    scope: str | None = None,
) -> CommunityMembership:
    """One-call authz gate for a `:communityId`-scoped route (M7 `_scoped` variant).

    Must run after `tenant_middleware` (reads `request.tenant_context`,
    published by that decorator -- security.md ordering contract: tenant
    before scope/resource checks). `admin=True` runs the
    `require_community_admin_scoped` port; `admin=False` runs the
    `require_community_member_scoped` port.
    """
    ctx = get_tenant_context(request)
    if ctx is None:
        raise forbidden("Tenant context not resolved")
    user_id, scopes = _decode_caller(request)
    if admin:
        return await require_community_admin_scoped(
            async_dal,
            dal,
            community_id=community_id,
            user_id=user_id,
            tenant_id=ctx.tenant_id,
            scopes_claim=scopes,
            scope=scope,
        )
    return await require_community_member_scoped(
        async_dal,
        dal,
        community_id=community_id,
        user_id=user_id,
        tenant_id=ctx.tenant_id,
        scopes_claim=scopes,
    )


def resolve_editor_scopes(request: Any, dal: Any, *, community_id: int) -> frozenset[str]:
    """The caller's effective community scopes, for role-management guards (sync DAL).

    A global admin (`users:admin` on the token) or a tenant admin of the community's tenant holds
    every registered scope; anyone else holds the scopes of their own community role (admin-kind
    computed). The token's own `scope` claim is unioned in, so a token-level grant also counts.
    A caller that is not a member simply holds the token scopes only -- never raises for that.
    """
    ctx = get_tenant_context(request)
    if ctx is None:
        raise forbidden("Tenant context not resolved")
    user_id, token_scopes = _decode_caller(request)
    if SCOPE_GLOBAL_ADMIN in token_scopes:
        return all_scopes()
    if "tenant_admins" in dal.tables:
        is_tenant_admin = (
            dal(
                (dal.tenant_admins.user_id == user_id)
                & (dal.tenant_admins.tenant_id == ctx.tenant_id)
            )
            .select()
            .first()
            is not None
        )
        if is_tenant_admin:
            return all_scopes()
    return frozenset(member_scopes_sync(dal, community_id, user_id) | token_scopes)


async def resolve_editor_scopes_async(
    request: Any, async_dal: Any, dal: Any, *, community_id: int
) -> frozenset[str]:
    """Async twin of :func:`resolve_editor_scopes` for handlers that already hold the async DAL.

    Goes through `resolve_community_membership_scoped` (tenant ownership check first, then the
    global/tenant-admin bypass, then the member's role scopes), unioned with the token scopes.
    """
    scopes, _bypass = await resolve_editor_async(request, async_dal, dal, community_id=community_id)
    return scopes


async def resolve_editor_async(
    request: Any, async_dal: Any, dal: Any, *, community_id: int
) -> tuple[frozenset[str], bool]:
    """Resolve the caller's ``(editor scopes, bypass)`` for one community.

    Scopes as :func:`resolve_editor_scopes_async`; ``bypass`` is True only for a global admin or a
    tenant admin of this community's tenant (whose scopes are then the full registry).
    """
    ctx = get_tenant_context(request)
    if ctx is None:
        raise forbidden("Tenant context not resolved")
    user_id, token_scopes = _decode_caller(request)
    membership = await resolve_community_membership_scoped(
        async_dal,
        dal,
        community_id=community_id,
        user_id=user_id,
        tenant_id=ctx.tenant_id,
        scopes_claim=token_scopes,
    )
    if membership is not None and membership.bypass:
        return all_scopes(), True
    held = membership.scopes if membership is not None else frozenset()
    return frozenset(held | token_scopes), False


async def guard_target_member(
    request: Any,
    async_dal: Any,
    dal: Any,
    *,
    community_id: int,
    target_user_id: int,
    owner_message: str = "Cannot act on the community owner",
) -> None:
    """THE gate for every admin action that targets another member (read-only form).

    Resolves the caller's editor scopes/bypass, then applies :func:`check_target_member` to the
    target's active membership: 403 for the owner unless the caller is a global/tenant admin, 403
    unless the caller holds every scope the target holds. A target that is not an active member has
    nothing to protect (the action itself decides). Writes that change the member row use
    :func:`lock_member_for_change`, which applies the very same check under a row lock.
    """
    editor_scopes, editor_bypass = await resolve_editor_async(
        request, async_dal, dal, community_id=community_id
    )
    cm = dal.community_members
    member = (
        dal(
            (cm.community_id == community_id)
            & (cm.user_id == str(target_user_id))
            & (cm.is_active == True)  # noqa: E712
        )
        .select()
        .first()
    )
    if member is not None:
        check_target_member(
            dal,
            member,
            editor_scopes=editor_scopes,
            editor_bypass=editor_bypass,
            owner_message=owner_message,
        )


def check_target_member(
    dal: Any,
    member: Any,
    *,
    editor_scopes: frozenset[str],
    editor_bypass: bool,
    owner_message: str,
) -> None:
    """The single owner/escalation rule for acting on ``member`` (never a role-name check).

    Decided on the member's LINKED role row (`community_role_id`):

    * 403 ``owner_message`` -- the member links the seeded system owner role and the editor is not
      a global or tenant admin (``editor_bypass``);
    * 403 -- a non-bypass editor does not hold every scope the member's role grants (ban state
      ignored, so a BANNED admin-kind target is still out of a moderator's reach).
    """
    if editor_bypass:
        return
    role_row = _linked_role_row(dal, member)
    if is_owner_role(role_row):
        raise forbidden(owner_message)
    # The target's ROLE scopes, ban state ignored: a BANNED target holds no live scopes, but
    # acting on it (ban changes, reputation) must still be bounded by what its role grants.
    if not member_role_scopes(member, role_row, ignore_ban=True) <= editor_scopes:
        raise forbidden("Cannot modify a member holding scopes you do not hold")


def member_scopes_sync(dal: Any, community_id: int, user_id: int) -> frozenset[str]:
    """Sync twin of the membership scope lookup: scopes of the caller's active community role.

    Admin-kind roles resolve to the full registry; a member with no role row, or no active
    membership, holds no scopes (fail closed). Replaces ad-hoc `member.role in (...)` name checks.
    """
    member = (
        dal(
            (dal.community_members.community_id == community_id)
            & (dal.community_members.user_id == str(user_id))
            & (dal.community_members.is_active == True)  # noqa: E712
        )
        .select()
        .first()
    )
    if member is None:
        return frozenset()
    return member_role_scopes(member, _linked_role_row(dal, member))


def _linked_role_row(dal: Any, member: Any) -> Any | None:
    """The `community_roles` row ``member`` links via `community_role_id` (None when unlinked)."""
    if not member.community_role_id:
        return None
    return dal(dal.community_roles.id == member.community_role_id).select().first()


def member_role_scopes(member: Any, role_row: Any, *, ignore_ban: bool = False) -> frozenset[str]:
    """THE scope resolution for one membership row + its joined `community_roles` row (pure).

    Admin-kind roles resolve to the full registry; otherwise the member's `claims_cache`, falling
    back to the role's `base_claims`. No linked role row (also a LEFT JOIN miss), or a BANNED
    membership, holds no scopes (fail closed). Every effective-scope reader (authz gates,
    `/auth/me`) goes through this one helper.

    ``ignore_ban=True`` resolves the scopes the linked ROLE carries regardless of ban state --
    only for the escalation check on a TARGET (:func:`check_target_member`), where an empty
    banned set would let any editor act on a banned admin.
    """
    if (
        member is None
        or role_row is None
        or getattr(role_row, "id", None) is None
        or (is_banned(member) and not ignore_ban)
    ):
        return frozenset()
    if _row_kind(role_row) == KIND_ADMIN:
        return effective_scopes(KIND_ADMIN, None)
    return _parse_claims_scopes(getattr(member, "claims_cache", None)) or _parse_claims_scopes(
        role_row.base_claims
    )


#: 409 code + message when a change would leave a community with no active owner.
LAST_OWNER_CODE = "LAST_OWNER"
LAST_OWNER_MESSAGE = (
    "Cannot demote or remove the community's last owner; transfer ownership to another member first"
)


def _lock_owner_rows(dal: Any, community_id: int) -> tuple[int | None, list[Any]]:
    """Lock the community's active owner member rows (``FOR UPDATE``, id order); return them.

    Returns ``(owner_role_id, rows)``. Owners are members LINKED to the seeded system owner role.
    Taken BEFORE the target row in a fixed (id) order, so concurrent owner changes in one
    community serialize without deadlocking; after a wait, Postgres re-checks the WHERE against
    the committed row, so an owner demoted meanwhile drops out of the set. Rows changed earlier
    in the SAME transaction (e.g. a transfer's promote) are visible, so promote-then-demote counts.
    """
    role = (
        dal(role_by_name_query(dal, community_id, COMMUNITY_OWNER_ROLE))
        .select(dal.community_roles.id)
        .first()
    )
    if role is None:
        return None, []
    cm = dal.community_members
    rows = dal(
        (cm.community_id == community_id)
        & (cm.community_role_id == role.id)
        & (cm.is_active == True)  # noqa: E712
    ).select(cm.id, orderby=cm.id, for_update=dal._adapter.dbengine != "sqlite")
    return int(role.id), list(rows)


def lock_member_for_change(
    dal: Any,
    *,
    community_id: int,
    user_id: int,
    editor_scopes: frozenset[str],
    editor_bypass: bool,
    owner_message: str,
    active_only: bool = True,
    removes_ownership: bool = True,
) -> Any:
    """THE owner/escalation/last-owner guard for demoting or removing a member; returns the row.

    ``active_only=False`` also locks and checks an inactive (e.g. BANNED) row -- for writes such as
    reputation or ban changes that legitimately target one -- so the owner/scope rule is never
    skipped for a non-active target (fail closed); only a missing row is a 404.

    Runs inside the caller's write transaction: the community's owner rows, then the target's
    `community_members` row, are read ``SELECT ... FOR UPDATE`` (sqlite serializes writers
    instead), so the checks and the caller's write see one consistent state and a concurrent
    demote/remove waits, then re-checks.
    """
    for_update = dal._adapter.dbengine != "sqlite"
    owner_role_id, owners = _lock_owner_rows(dal, community_id)
    cm = dal.community_members
    query = (cm.community_id == community_id) & (cm.user_id == str(user_id))
    if active_only:
        query &= cm.is_active == True  # noqa: E712
    member = dal(query).select(for_update=for_update).first()
    if member is None:
        raise not_found("Member not found")
    target_is_owner = owner_role_id is not None and member.community_role_id == owner_role_id
    if target_is_owner and not editor_bypass:
        raise forbidden(owner_message)
    if target_is_owner and removes_ownership and not any(r.id != member.id for r in owners):
        raise ApiError(LAST_OWNER_MESSAGE, 409, LAST_OWNER_CODE)
    check_target_member(
        dal,
        member,
        editor_scopes=editor_scopes,
        editor_bypass=editor_bypass,
        owner_message=owner_message,
    )
    return member


async def community_owner_member(async_dal: Any, dal: Any, *, community_id: int) -> Any | None:
    """THE community owner: the first active member LINKED to the seeded system owner role.

    Resolved through `community_role_id` -> the `is_system` owner row, never the legacy
    `community_members.role` string nor `communities.owner_id`. Every owner display goes here.
    """
    bind_community_authz_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.community_members.community_id == community_id)
            & (dal.community_members.is_active == True)  # noqa: E712
            & (dal.community_members.community_role_id == dal.community_roles.id)
            & role_by_name_query(dal, community_id, COMMUNITY_OWNER_ROLE)
        ),
        dal.community_members.ALL,
        orderby=dal.community_members.id,
        limitby=(0, 1),
    )
    return rows.first() if rows else None


async def community_owner_username(async_dal: Any, dal: Any, *, community_id: int) -> str | None:
    """The owner's `hub_users.username` (display only), or None when no owner member resolves."""
    owner = await community_owner_member(async_dal, dal, community_id=community_id)
    if owner is None or not owner.user_id or not str(owner.user_id).isdigit():
        return None
    rows = await async_dal.select_async(dal(dal.hub_users.id == int(owner.user_id)))
    return rows.first().username if rows else None


def guard_last_admin(dal: Any, *, community_id: int, member: Any, action: str) -> None:
    """409 when ``member`` (locked by :func:`lock_member_for_change`) is the last active admin.

    Admin-kind is decided on the linked role row's kind (the owner role is admin-kind), never a
    role name. Call inside the same transaction as the write, after the community lock.
    """
    if _row_kind(_linked_role_row(dal, member)) != KIND_ADMIN:
        return
    roles, members = dal.community_roles, dal.community_members
    admin_role_ids = [
        r.id
        for r in dal((roles.community_id == community_id) & (roles.role_kind == KIND_ADMIN)).select(
            roles.id
        )
    ]
    admins = dal(
        (members.community_id == community_id)
        & (members.is_active == True)  # noqa: E712 - pydal Field comparison
        & not_banned(dal)
        & members.community_role_id.belongs(admin_role_ids)
    ).count()
    if admins <= 1:
        raise conflict(f"Cannot {action} the last community admin")


@dataclass(slots=True, frozen=True)
class CallerStanding:
    """The caller's standing in one community: `is_member`, `is_admin`, and bypass origin."""

    is_member: bool
    is_admin: bool
    bypass: bool


def _soft_banned(dal: Any, community_id: int, user_uuid: str | None) -> bool:
    """True iff the member has an unexpired soft-ban (`bundle_reputation_soft_bans`) here.

    Same rule as the inventory authz (#1469); skipped when the table is not bound.
    """
    if not user_uuid or "bundle_reputation_soft_bans" not in dal.tables:
        return False
    bans = dal.bundle_reputation_soft_bans
    now = datetime.now(UTC)  # expires_at is TIMESTAMPTZ: compare aware, never naive
    return bool(
        dal(
            (bans.community_id == community_id)
            & (bans.user_uuid == user_uuid)
            & ((bans.expires_at == None) | (bans.expires_at > now))  # noqa: E711 - pydal idiom
        ).count()
    )


def resolve_caller_standing_sync(request: Any, dal: Any, *, community_id: int) -> CallerStanding:
    """Resolve the caller's membership/admin standing in `community_id` (sync DAL).

    Backs the read-route guards in `services.route_guards`. Global admins (`users:admin` on the
    token) and tenant admins of the community's tenant are admin-equivalent. Everyone else is a
    member only with an ACTIVE `community_members` row that is not in the BANNED state; they are
    admin only when that role carries an admin scope (admin kind computed from the registry).
    The token's own `scope` claim never counts -- viewer's universal `*:read` is exactly what
    the guarded routes must not trust. The caller must have already proven the community
    belongs to the caller's tenant.
    """
    ctx = get_tenant_context(request)
    if ctx is None:
        raise forbidden("Tenant context not resolved")
    user_id, token_scopes = _decode_caller(request)
    if SCOPE_GLOBAL_ADMIN in token_scopes:
        return CallerStanding(is_member=True, is_admin=True, bypass=True)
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
            return CallerStanding(is_member=True, is_admin=True, bypass=True)
    member = (
        dal(
            (dal.community_members.community_id == community_id)
            & (dal.community_members.user_id == str(user_id))
            & (dal.community_members.is_active == True)  # noqa: E712
        )
        .select()
        .first()
    )
    if member is None:
        return CallerStanding(is_member=False, is_admin=False, bypass=False)
    if is_banned(member):
        return CallerStanding(is_member=False, is_admin=False, bypass=False)
    if _soft_banned(dal, community_id, getattr(member, "user_uuid", None)):
        return CallerStanding(is_member=False, is_admin=False, bypass=False)
    scopes = member_scopes_sync(dal, community_id, user_id)
    return CallerStanding(
        is_member=True, is_admin=bool(scopes & (ADMIN_SCOPES | {"community:admin"})), bypass=False
    )


def caller_token_scopes(request: Any) -> frozenset[str]:
    """The bearer JWT's literal `scope` claim (401 when absent/invalid) -- no wildcard expansion.

    Unlike `_decode_caller` it does not require a numeric `sub`: service tokens carry a
    non-numeric subject.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise unauthorized("Authentication required")
    payload = verify_jwt_token(auth_header[7:])
    if payload is None:
        raise unauthorized("Invalid or expired token")
    return _parse_scope_claim(payload.get("scope"))


def _parse_scope_claim(raw: Any) -> frozenset[str]:
    return frozenset(raw.split()) if isinstance(raw, str) else frozenset()
