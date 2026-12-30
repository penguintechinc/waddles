"""Per-tenant access policy: verified-user community self-create & registration restrictions.

Single source of truth for a tenant's:
* ``community_self_create_enabled`` (default ``True``): whether verified non-admin members may
  create communities in their own tenant. Tenant/global admins can always create.
* ``registration_mode`` (default :attr:`RegistrationMode.ALLOW_ALL` = ``1``):
  - ``ALLOW_ALL`` (1): anyone may register (subject to platform ``signup_enabled`` /
    ``email_configured`` / platform domain allowlist).
  - ``EMAIL_DOMAINS`` (2): new signups must match an allowed email domain (platform ∩ tenant).
  - ``DISCORD_MEMBERS`` (3): new signups must authenticate via Discord OAuth and belong to at
    least one configured Discord server (guild ID via ``users/@me/guilds``) OR carry an enabled
    configured Discord clan / server tag (``primary_guild.identity_guild_id`` with
    ``identity_enabled=true``).
  - ``DISABLED`` (4): no self-service registrations; users must be added manually by an admin.

Existing and manually-added users always remain able to log in under every registration mode.

Values are stored in ``tenant_settings`` under :data:`RESERVED_POLICY_KEYS` so generic key/value
settings routes never read or overwrite them. Logs, metrics, and errors never contain emails,
usernames, Discord user IDs, or OAuth tokens.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any, Final, Literal

from flask_core.auth import DEFAULT_TENANT_SLUG
from opentelemetry import metrics

from services import email_verification as ev
from services.errors import ApiError, bad_request
from services.schema import bind_auth_tables, bind_tenant_tables

logger = logging.getLogger(__name__)

_meter = metrics.get_meter("hub_api.tenant_access_policy")
registration_policy_checks = _meter.create_counter(
    "waddles_registration_policy_checks_total",
    description="Registration policy evaluations by flow, mode, and outcome",
)
registration_policy_duration = _meter.create_histogram(
    "waddles_registration_policy_check_duration_seconds",
    unit="s",
    description="Duration of registration policy evaluation",
)


class RegistrationMode(IntEnum):
    """Integer enum for tenant registration restriction modes (DB-stored as int strings)."""

    ALLOW_ALL = 1
    EMAIL_DOMAINS = 2
    DISCORD_MEMBERS = 3
    DISABLED = 4


MODE_TO_NAME: Final[dict[int, str]] = {
    int(RegistrationMode.ALLOW_ALL): "allow_all",
    int(RegistrationMode.EMAIL_DOMAINS): "email_domains",
    int(RegistrationMode.DISCORD_MEMBERS): "discord_members",
    int(RegistrationMode.DISABLED): "disabled",
}
NAME_TO_MODE: Final[dict[str, RegistrationMode]] = {
    name: RegistrationMode(code) for code, name in MODE_TO_NAME.items()
}

KEY_COMMUNITY_SELF_CREATE: Final = "community_self_create_enabled"
KEY_REGISTRATION_MODE: Final = "registration_mode"
KEY_SIGNUP_ALLOWED_DOMAINS: Final = ev.TENANT_SETTING_KEY
KEY_DISCORD_GUILD_IDS: Final = "registration_discord_guild_ids"
KEY_DISCORD_CLAN_IDS: Final = "registration_discord_clan_ids"

RESERVED_POLICY_KEYS: Final[frozenset[str]] = frozenset(
    {
        KEY_COMMUNITY_SELF_CREATE,
        KEY_REGISTRATION_MODE,
        KEY_SIGNUP_ALLOWED_DOMAINS,
        KEY_DISCORD_GUILD_IDS,
        KEY_DISCORD_CLAN_IDS,
    }
)

ERR_REGISTRATION_DISABLED: Final = "registration_disabled"
ERR_REGISTRATION_DISCORD_REQUIRED: Final = "registration_discord_required"
ERR_DISCORD_NOT_MEMBER: Final = "discord_membership_required"
ERR_DISCORD_CHECK_FAILED: Final = "discord_guild_check_failed"
ERR_SELF_CREATE_DISABLED: Final = "community_self_create_disabled"
ERR_USER_VERIFICATION_REQUIRED: Final = "user_verification_required"

_DISCORD_SNOWFLAKE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{17,20}$")
MAX_DISCORD_IDS: Final = 50


def parse_registration_mode_name(raw: str) -> RegistrationMode:
    """Map an API mode name to :class:`RegistrationMode`, or raise 400 on unknown values."""
    name = (raw or "").strip().lower()
    mode = NAME_TO_MODE.get(name)
    if mode is None:
        allowed = ", ".join(NAME_TO_MODE)
        raise ApiError(
            f"registrationMode must be one of: {allowed}",
            400,
            "VALIDATION_ERROR",
        )
    return mode


def _parse_stored_mode(raw: str | None) -> RegistrationMode:
    """Decode a stored integer mode code; absent/unrecognised values fall back to ALLOW_ALL."""
    if raw is None:
        return RegistrationMode.ALLOW_ALL
    stripped = str(raw).strip()
    if stripped.isdigit() and int(stripped) in MODE_TO_NAME:
        return RegistrationMode(int(stripped))
    if stripped:
        logger.warning("tenant_access_policy.invalid_stored_mode")
    return RegistrationMode.ALLOW_ALL


def parse_stored_snowflakes(raw: str | None) -> tuple[str, ...]:
    """Parse a stored comma-separated snowflake list, preserving order and dropping blanks."""
    seen: dict[str, None] = {}
    for part in (raw or "").split(","):
        cleaned = part.strip()
        if cleaned and _DISCORD_SNOWFLAKE_RE.fullmatch(cleaned):
            seen.setdefault(cleaned, None)
    return tuple(seen)


def normalize_discord_snowflakes(values: Iterable[str], *, field_label: str) -> list[str]:
    """Validate and deduplicate Discord snowflake IDs (17-20 digits, at most 50 entries)."""
    seen: dict[str, None] = {}
    for raw in values:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if not cleaned:
                continue
            if not _DISCORD_SNOWFLAKE_RE.fullmatch(cleaned):
                raise bad_request(f"Each {field_label} must be a numeric Discord ID (17-20 digits)")
            seen.setdefault(cleaned, None)
    if len(seen) > MAX_DISCORD_IDS:
        raise bad_request(f"At most {MAX_DISCORD_IDS} {field_label} entries are allowed")
    return list(seen)


@dataclass(slots=True, frozen=True)
class TenantAccessPolicy:
    """Resolved access and registration policy for one tenant."""

    allow_verified_community_creation: bool
    registration_mode: RegistrationMode
    allowed_domains: tuple[str, ...]
    platform_domains: tuple[str, ...]
    effective_domains: tuple[str, ...]
    discord_guild_ids: tuple[str, ...]
    discord_clan_ids: tuple[str, ...]

    @property
    def mode_name(self) -> str:
        """Stable wire-contract name for :attr:`registration_mode`."""
        return MODE_TO_NAME[int(self.registration_mode)]

    @property
    def requires_discord_guilds_scope(self) -> bool:
        """True when Discord OAuth must request ``guilds`` to verify server membership."""
        return self.registration_mode is RegistrationMode.DISCORD_MEMBERS and bool(
            self.discord_guild_ids
        )

    def discord_member_allowed(
        self,
        guild_ids: frozenset[str] | None,
        primary_guild_id: str | None,
    ) -> bool:
        """True when a Discord user matches any configured guild ID or clan/server-tag ID.

        Clan match is checked first when configured so a matching verified primary guild passes
        even if guild-list lookup was unavailable. If clan did not match and guild IDs are
        configured with ``guild_ids is None``, raises ``ERR_DISCORD_CHECK_FAILED`` (fail closed).
        """
        if self.discord_clan_ids and primary_guild_id and primary_guild_id in self.discord_clan_ids:
            return True
        if self.requires_discord_guilds_scope:
            if guild_ids is None:
                raise ApiError(
                    "Could not verify your Discord server membership. Please try again.",
                    403,
                    ERR_DISCORD_CHECK_FAILED,
                )
            return bool(guild_ids & set(self.discord_guild_ids))
        return False


async def _upsert_setting(
    async_dal: Any, dal: Any, *, tenant_id: int, key: str, value: str
) -> None:
    """Portable select-then-update/insert for ``tenant_settings`` (works on Postgres + SQLite)."""
    now = datetime.now(UTC)
    where = (dal.tenant_settings.tenant_id == tenant_id) & (dal.tenant_settings.key == key)
    if await async_dal.select_async(dal(where)):
        await async_dal.update_async(where, value=value, updated_at=now)
    else:
        await async_dal.insert_async(
            dal.tenant_settings,
            tenant_id=tenant_id,
            key=key,
            value=value,
            created_at=now,
            updated_at=now,
        )


async def get_tenant_access_policy(
    async_dal: Any, dal: Any, *, tenant_id: int
) -> TenantAccessPolicy:
    """Load the effective :class:`TenantAccessPolicy` for ``tenant_id``."""
    from services.auth_service import get_hub_settings_map  # lazy: auth_service imports us

    bind_tenant_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.tenant_settings.tenant_id == tenant_id)
            & dal.tenant_settings.key.belongs(sorted(RESERVED_POLICY_KEYS))
        )
    )
    stored = {str(r.key): str(r.value) if r.value is not None else "" for r in rows}

    raw_self_create = stored.get(KEY_COMMUNITY_SELF_CREATE, "true").strip().lower()
    allow_self_create = raw_self_create != "false"

    tenant_domains = ev.parse_domains(stored.get(KEY_SIGNUP_ALLOWED_DOMAINS, ""))
    platform_domains = ev.allowed_domains(await get_hub_settings_map(async_dal, dal))
    effective = ev.combine_allowlists(platform_domains, tenant_domains)

    mode = _parse_stored_mode(stored.get(KEY_REGISTRATION_MODE))
    # Backwards compatibility: a tenant that already populated signup_allowed_domains before
    # registration_mode existed stays in EMAIL_DOMAINS mode.
    if mode is RegistrationMode.ALLOW_ALL and tenant_domains:
        mode = RegistrationMode.EMAIL_DOMAINS

    guild_ids = parse_stored_snowflakes(stored.get(KEY_DISCORD_GUILD_IDS, ""))
    clan_ids = parse_stored_snowflakes(stored.get(KEY_DISCORD_CLAN_IDS, ""))

    return TenantAccessPolicy(
        allow_verified_community_creation=allow_self_create,
        registration_mode=mode,
        allowed_domains=tuple(tenant_domains),
        platform_domains=tuple(platform_domains),
        effective_domains=effective.domains,
        discord_guild_ids=guild_ids,
        discord_clan_ids=clan_ids,
    )


async def resolve_tenant_access_policy(
    async_dal: Any, dal: Any, *, tenant_slug: str = DEFAULT_TENANT_SLUG
) -> TenantAccessPolicy:
    """Resolve the policy for ``tenant_slug``, falling back to open defaults if tenant missing."""
    from services.auth_service import get_hub_settings_map  # lazy: auth_service imports us

    bind_tenant_tables(dal)
    rows = await async_dal.select_async(dal(dal.tenants.slug == tenant_slug))
    if rows:
        return await get_tenant_access_policy(async_dal, dal, tenant_id=int(rows.first().id))
    platform_domains = ev.allowed_domains(await get_hub_settings_map(async_dal, dal))
    return TenantAccessPolicy(
        allow_verified_community_creation=True,
        registration_mode=RegistrationMode.ALLOW_ALL,
        allowed_domains=(),
        platform_domains=tuple(platform_domains),
        effective_domains=tuple(platform_domains),
        discord_guild_ids=(),
        discord_clan_ids=(),
    )


async def is_community_self_create_enabled(async_dal: Any, dal: Any, *, tenant_id: int) -> bool:
    """True unless the tenant admin explicitly disabled member community creation."""
    bind_tenant_tables(dal)
    rows = await async_dal.select_async(
        dal(
            (dal.tenant_settings.tenant_id == tenant_id)
            & (dal.tenant_settings.key == KEY_COMMUNITY_SELF_CREATE)
        )
    )
    if not rows:
        return True
    raw = str(rows.first().value or "").strip().lower()
    return raw != "false"


async def update_tenant_access_policy(
    async_dal: Any,
    dal: Any,
    *,
    tenant_id: int,
    allow_verified_community_creation: bool | None = None,
    registration_mode: str | None = None,
    allowed_domains: list[str] | None = None,
    discord_guild_ids: list[str] | None = None,
    discord_clan_ids: list[str] | None = None,
) -> TenantAccessPolicy:
    """Validate and persist a tenant's access policy, returning the updated policy."""
    current = await get_tenant_access_policy(async_dal, dal, tenant_id=tenant_id)

    new_allow_self_create = (
        current.allow_verified_community_creation
        if allow_verified_community_creation is None
        else bool(allow_verified_community_creation)
    )
    new_mode = (
        current.registration_mode
        if registration_mode is None
        else parse_registration_mode_name(registration_mode)
    )
    new_domains = (
        list(current.allowed_domains)
        if allowed_domains is None
        else ev.normalize_tenant_domains(allowed_domains)
    )
    new_guild_ids = (
        list(current.discord_guild_ids)
        if discord_guild_ids is None
        else normalize_discord_snowflakes(discord_guild_ids, field_label="Discord server ID")
    )
    new_clan_ids = (
        list(current.discord_clan_ids)
        if discord_clan_ids is None
        else normalize_discord_snowflakes(discord_clan_ids, field_label="Discord clan ID")
    )

    if new_mode is RegistrationMode.EMAIL_DOMAINS and not new_domains:
        raise bad_request("Provide at least one allowed email domain for email_domains mode")
    if new_mode is RegistrationMode.DISCORD_MEMBERS and not (new_guild_ids or new_clan_ids):
        raise bad_request(
            "Provide at least one Discord server ID or clan ID for discord_members mode"
        )

    if new_mode is not RegistrationMode.EMAIL_DOMAINS:
        new_domains = []
    if new_mode is not RegistrationMode.DISCORD_MEMBERS:
        new_guild_ids = []
        new_clan_ids = []

    await _upsert_setting(
        async_dal,
        dal,
        tenant_id=tenant_id,
        key=KEY_COMMUNITY_SELF_CREATE,
        value="true" if new_allow_self_create else "false",
    )
    await _upsert_setting(
        async_dal,
        dal,
        tenant_id=tenant_id,
        key=KEY_REGISTRATION_MODE,
        value=str(int(new_mode)),
    )
    await _upsert_setting(
        async_dal,
        dal,
        tenant_id=tenant_id,
        key=KEY_SIGNUP_ALLOWED_DOMAINS,
        value=",".join(new_domains),
    )
    await _upsert_setting(
        async_dal,
        dal,
        tenant_id=tenant_id,
        key=KEY_DISCORD_GUILD_IDS,
        value=",".join(new_guild_ids),
    )
    await _upsert_setting(
        async_dal,
        dal,
        tenant_id=tenant_id,
        key=KEY_DISCORD_CLAN_IDS,
        value=",".join(new_clan_ids),
    )
    return await get_tenant_access_policy(async_dal, dal, tenant_id=tenant_id)


async def is_user_verified(
    async_dal: Any,
    dal: Any,
    *,
    user_id: int,
    install_dal: Any = None,
) -> bool:
    """True when the active user has a verified email OR a linked OAuth/SSO identity."""
    bind_auth_tables(dal)
    rows = await async_dal.select_async(
        dal(dal.hub_users.id == user_id),
        dal.hub_users.id,
        dal.hub_users.is_active,
        dal.hub_users.email_verified,
    )
    row = rows.first() if rows else None
    if row is None or row.is_active is False:
        return False
    if bool(row.email_verified):
        return True
    if "hub_user_identities" in dal.tables:
        linked = await async_dal.select_async(
            dal(dal.hub_user_identities.hub_user_id == user_id),
            dal.hub_user_identities.id,
            limitby=(0, 1),
        )
        if linked:
            return True
    if install_dal is not None:
        identities = getattr(install_dal, "sso_identities", None)
        if identities is not None:
            sso_rows = list(await install_dal(identities.hub_user_id == user_id).select())
            if sso_rows:
                return True
    return False


async def enforce_registration_allowed(
    async_dal: Any,
    dal: Any,
    *,
    flow: Literal["local", "oauth", "sso"],
    tenant_slug: str = DEFAULT_TENANT_SLUG,
    platform: str | None = None,
    discord_guild_ids: frozenset[str] | None = None,
    discord_primary_guild_id: str | None = None,
) -> TenantAccessPolicy:
    """Enforce the tenant's registration mode for a NEW account signup (never existing logins)."""
    started = time.monotonic()
    outcome = "allowed"
    mode_name = "allow_all"
    try:
        policy = await resolve_tenant_access_policy(async_dal, dal, tenant_slug=tenant_slug)
        mode_name = policy.mode_name
        if policy.registration_mode is RegistrationMode.DISABLED:
            outcome = ERR_REGISTRATION_DISABLED
            logger.info("registration_policy.rejected flow=%s mode=%s", flow, mode_name)
            raise ApiError(
                "New account registration is disabled for this tenant. "
                "Contact an administrator to be added manually.",
                403,
                ERR_REGISTRATION_DISABLED,
            )
        if policy.registration_mode is RegistrationMode.DISCORD_MEMBERS:
            if flow != "oauth" or platform != "discord":
                outcome = ERR_REGISTRATION_DISCORD_REQUIRED
                logger.info("registration_policy.rejected flow=%s mode=%s", flow, mode_name)
                raise ApiError(
                    "Registration for this tenant requires signing in with Discord.",
                    403,
                    ERR_REGISTRATION_DISCORD_REQUIRED,
                )
            try:
                allowed = policy.discord_member_allowed(discord_guild_ids, discord_primary_guild_id)
            except ApiError as exc:
                outcome = exc.code or ERR_DISCORD_CHECK_FAILED
                logger.warning("registration_policy.discord_check_failed flow=%s", flow)
                raise
            if not allowed:
                outcome = ERR_DISCORD_NOT_MEMBER
                logger.info("registration_policy.rejected flow=%s mode=%s", flow, mode_name)
                raise ApiError(
                    "Registration is restricted to members of an allowed Discord server or clan.",
                    403,
                    ERR_DISCORD_NOT_MEMBER,
                )
        return policy
    finally:
        elapsed = time.monotonic() - started
        attrs = {"flow": flow, "mode": mode_name, "outcome": outcome}
        registration_policy_checks.add(1, attrs)
        registration_policy_duration.record(elapsed, attrs)
