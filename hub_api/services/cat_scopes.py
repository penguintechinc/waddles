"""Community Access Token (CAT) per-action scopes and the CAT-aware actor helpers.

A CAT (``wdl_c_...``) is a community-scoped MACHINE credential (see ``flask_core.cat_auth``): it
reaches only routes opted in with ``allow_cat``, each declaring ONE per-action scope from
:data:`CAT_GRANTABLE_SCOPES`. This module owns

* the scope names (registered in ``services.scope_registry`` so the admin-kind role holds them and
  the creator ceiling below can compute what a creator holds);
* :func:`check_cat_grant` -- the mint-time rule: a CAT may only receive grantable scopes its
  creator holds in that community;
* the handler helpers opted-in routes use instead of the user-only ``get_current_user_id``:
  :func:`request_cat`, :func:`require_cat_bound`, :func:`actor_user_id`.

A CAT never resolves to a user: "created_by"-style columns get ``None`` for a CAT actor and the
audit trail records ``actor_type=cat`` + ``cat_id`` (``services.audit_http``).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, Final

from flask_core.cat_auth import get_cat_principal
from flask_core.tenancy import CatPrincipal, get_tenant_context

from services.current_user import get_current_user_id
from services.errors import ApiError, forbidden
from services.scope_registry import (
    SCOPE_GLOBAL_ADMIN,
    SCOPE_MUSIC_STATION,
    all_scopes,
    register_scopes,
)

logger = logging.getLogger(__name__)

# Browser sources (OBS overlays).
CAT_BROWSER_SOURCES_READ: Final[str] = "overlay:browser_sources.read"
CAT_BROWSER_SOURCES_ROTATE: Final[str] = "overlay:browser_sources.rotate"
# Music station.
CAT_MUSIC_SETTINGS_READ: Final[str] = "music:settings.read"
CAT_MUSIC_SETTINGS_WRITE: Final[str] = SCOPE_MUSIC_STATION  # reused: "music:station.manage"
CAT_MUSIC_PROVIDERS_READ: Final[str] = "music:providers.read"
CAT_MUSIC_PROVIDERS_DISCONNECT: Final[str] = "music:providers.disconnect"
CAT_MUSIC_RADIO_READ: Final[str] = "music:radio.read"
CAT_MUSIC_RADIO_ADD: Final[str] = "music:radio.add"
CAT_MUSIC_RADIO_REMOVE: Final[str] = "music:radio.remove"
# Announcements (read scope reused from the user-route scope name).
CAT_ANNOUNCEMENTS_READ: Final[str] = "community.announcements:read"
CAT_ANNOUNCEMENTS_CREATE: Final[str] = "community.announcements:create"
CAT_ANNOUNCEMENTS_PUBLISH: Final[str] = "community.announcements:publish"
# Workflows.
CAT_WORKFLOWS_READ: Final[str] = "workflow:read"
CAT_WORKFLOWS_CREATE: Final[str] = "workflow:create"
CAT_WORKFLOWS_UPDATE: Final[str] = "workflow:update"
CAT_WORKFLOWS_DELETE: Final[str] = "workflow:delete"
# Loyalty config (both reused from the user-route scope names).
CAT_LOYALTY_READ: Final[str] = "community.loyalty:read"
CAT_LOYALTY_WRITE: Final[str] = "community.loyalty:write"

#: `{scope: description}` -- every scope a CAT may be minted with. Also the catalog rows
#: migration `0149_cat_admin_scopes` inserts into `permission_scopes`.
CAT_SCOPE_DESCRIPTIONS: Final[dict[str, str]] = {
    CAT_BROWSER_SOURCES_READ: "Read browser-source (overlay) URLs",
    CAT_BROWSER_SOURCES_ROTATE: "Regenerate browser-source keys",
    CAT_MUSIC_SETTINGS_READ: "Read music station settings",
    CAT_MUSIC_SETTINGS_WRITE: "Administer the community music station",
    CAT_MUSIC_PROVIDERS_READ: "List connected music providers",
    CAT_MUSIC_PROVIDERS_DISCONNECT: "Disconnect a music provider",
    CAT_MUSIC_RADIO_READ: "List radio stations",
    CAT_MUSIC_RADIO_ADD: "Add a radio station",
    CAT_MUSIC_RADIO_REMOVE: "Remove a radio station",
    CAT_ANNOUNCEMENTS_READ: "Read community announcements",
    CAT_ANNOUNCEMENTS_CREATE: "Create community announcements",
    CAT_ANNOUNCEMENTS_PUBLISH: "Publish community announcements",
    CAT_WORKFLOWS_READ: "Read community workflows",
    CAT_WORKFLOWS_CREATE: "Create community workflows",
    CAT_WORKFLOWS_UPDATE: "Update community workflows",
    CAT_WORKFLOWS_DELETE: "Delete community workflows",
    CAT_LOYALTY_READ: "Read loyalty configuration",
    CAT_LOYALTY_WRITE: "Update loyalty configuration",
}

#: The CAT mint allowlist. Anything else (token admin, member/role changes, balances...) is never
#: grantable to a machine credential.
CAT_GRANTABLE_SCOPES: Final[frozenset[str]] = frozenset(CAT_SCOPE_DESCRIPTIONS)

register_scopes(CAT_SCOPE_DESCRIPTIONS)


def request_cat(request: Any) -> CatPrincipal | None:
    """The verified CAT principal ``tenant_middleware`` published, or ``None`` for a user JWT."""
    return get_cat_principal(request)


def require_cat_bound(cat: CatPrincipal, community_id: int) -> None:
    """Raise 403 unless ``cat`` is bound to ``community_id`` (defence in depth over the policy)."""
    if cat.community_id != community_id:
        logger.warning(
            "cat handler: community mismatch cat_id=%s community_id=%s",
            cat.token_id,
            community_id,
            extra={"event_type": "AUTHZ", "action": "cat_bound", "result": "FORBIDDEN"},
        )
        raise forbidden("Token not authorized for this community")


async def authorize_cat_community(
    request: Any, cat: CatPrincipal, async_dal: Any, dal: Any, *, community_id: int
) -> None:
    """Handler-side CAT gate: bound to ``community_id`` AND that community is in the CAT's tenant.

    The per-action scope was already enforced by ``tenant_middleware`` from the route's
    ``allow_cat`` policy; this replaces the user membership/admin lookup (a CAT has none).
    """
    from services.community_authz import community_belongs_to_tenant

    require_cat_bound(cat, community_id)
    ctx = get_tenant_context(request)
    if ctx is None:
        raise forbidden("Tenant context not resolved")
    if not await community_belongs_to_tenant(
        async_dal, dal, community_id=community_id, tenant_id=ctx.tenant_id
    ):
        raise forbidden("Token not authorized for this community")


def actor_user_id(request: Any) -> int | None:
    """The acting user's id, or ``None`` when the actor is a CAT (never the CAT's creator)."""
    if request_cat(request) is not None:
        return None
    return get_current_user_id(request)


def _decode_creator(request: Any) -> tuple[int, frozenset[str]]:
    """The minting user's ``(id, token scopes)``; a CAT can never mint (401 via current_user)."""
    from services.community_authz import _decode_caller

    return _decode_caller(request)


def creator_community_scopes(request: Any, dal: Any, *, community_id: int) -> frozenset[str]:
    """Scopes the calling USER holds in ``community_id`` -- the CAT mint ceiling.

    Global admins (``users:admin``) and tenant admins of the community's tenant hold the full
    registry; anyone else holds exactly their community role's scopes. Unlike the role-editor
    resolver, the JWT's own ``scope`` bundle (e.g. the universal ``*:read``) is NOT counted: it is
    not a grant *in this community*.
    """
    from services.community_authz import member_scopes_sync

    ctx = get_tenant_context(request)
    if ctx is None:
        raise forbidden("Tenant context not resolved")
    user_id, token_scopes = _decode_creator(request)
    if SCOPE_GLOBAL_ADMIN in token_scopes:
        return all_scopes()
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
            return all_scopes()
    return member_scopes_sync(dal, community_id, user_id)


def check_cat_grant(requested: Iterable[str], held: frozenset[str]) -> None:
    """Raise 400/403 unless every requested scope is CAT-grantable AND held by the creator."""
    wanted = sorted(set(requested))
    not_grantable = [s for s in wanted if s not in CAT_GRANTABLE_SCOPES]
    if not_grantable:
        raise ApiError(
            f"Scopes not grantable to a community access token: {', '.join(not_grantable)}",
            400,
            "SCOPE_NOT_GRANTABLE",
        )
    missing = [s for s in wanted if s not in held]
    if missing:
        logger.warning(
            "cat mint refused: creator lacks %d requested scope(s)",
            len(missing),
            extra={"event_type": "AUTHZ", "action": "cat_mint", "result": "FORBIDDEN"},
        )
        raise ApiError(
            f"Cannot grant scopes you do not hold in this community: {', '.join(missing)}",
            403,
            "SCOPE_EXCEEDS_CREATOR",
        )
