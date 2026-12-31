"""Parse + validate `bundle.yaml` v2 against hub-api's own pure-YAML rule subset.

Covers spec Sec6.4.4's pure-YAML rules -- everything checkable without a
compiled component (schema shape, stage/consumes rules, egress/limits/
data-table bounds, prebuilt gating). The two artifact-based rules (WIT
export presence and the per-language import allowlist) are checkable
only against a compiled component and are the M2 bundle-compiler's own
scope, not hub-api's -- this module never claims to check them.

This is hub-api's pre-Job pure-YAML pre-check (spec Sec9.2: "400 with a
reason code for a manifest that fails a pure-YAML rule") -- run before
any compiler Job would be created.
"""

from __future__ import annotations

import enum
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from flask_core.app_manifest import KNOWN_MODULES
from flask_core.bundle_attribution import (
    MARKETPLACE_CATEGORIES,
    collection_attribution_problem,
    is_https_url,
    is_known_spdx,
    license_requires_review,
    valid_alternative_to_entry,
    valid_collection_slug,
    valid_notice,
)
from flask_core.bundle_author import AuthorError, canonical_author

from services.bundle_access_grants import is_access_grant_id
from services.bundle_app_id import is_valid_app_id
from services.bundle_permission_catalog import (
    NET_HTTP_IP_PREFIXES,
    NET_HTTP_PREFIXES,
    is_valid_egress_host,
    resolve_risk,
)
from services.bundle_storage_access import (
    StorageAccessError,
    StorageAccessRequest,
    parse_storage_access,
    storage_access_permission_ids,
)
from services.bundle_table_access import (
    TableAccessError,
    TableAccessRequest,
    parse_table_access,
    table_access_permission_ids,
)

logger = logging.getLogger(__name__)

#: `feature` is descriptive only (optional): dotted lowercase tokens, no relation to `app_id`.
_FEATURE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)*$")
_FEATURE_MAX_LEN = 128
_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)
_EGRESS_HOST_RE = re.compile(
    r"^(\*\.)?[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_TABLE_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
_RESERVED_TABLES = frozenset(
    {"users", "tenants", "communities", "app_catalog", "app_activations", "app_tenant_availability"}
)
_ALLOWED_LANGUAGES = frozenset({"python", "rust", "javascript", "typescript", "csharp", "other"})
_ALLOWED_STAGES = frozenset({"process", "action", "presentation"})
_MAX_TIMEOUT_MS = 10000
_MAX_MEMORY_MB = 256
_MAX_EGRESS_RPS = 10
#: First-party ingest/chat platforms a bundle may name in `supported_platforms`
#: (a `custom:<name>` entry is additionally validated against the tenant's
#: registered custom platforms, same as `consumes[].platform`).
KNOWN_SUPPORTED_PLATFORMS = frozenset({"discord", "twitch", "slack", "youtube", "kick"})


class ManifestV2Error(ValueError):
    """Raised when a bundle.yaml v2 dict fails a pure-YAML rule. `reason` is machine-checkable."""

    def __init__(self, reason: str, detail: str) -> None:
        """Store the machine-checkable `reason` code alongside the human-readable `detail`."""
        self.reason = reason
        super().__init__(f"{reason}: {detail}")


@dataclass(slots=True, frozen=True)
class ConsumeRule:
    """One `consumes` rule (spec Sec6.4.3) -- what ingest platform/events a process stage reads."""

    platform: str
    source_id: str | None
    event_types: tuple[str, ...]
    filters: dict[str, Any] = field(default_factory=dict)


#: Slash-command declaration constants (`commands:` manifest field). Values mirror
#: the `app_commands` table (migration 0062): `command_types` bitmask 1..3 and the
#: command-name CHECK regex.
COMMAND_WILDCARD = "*"
COMMAND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_MAX_COMMAND_DESCRIPTION_LEN = 100


class CommandType(enum.IntFlag):
    """Delivery kinds a declared command supports; values equal the DB `command_types` bitmask."""

    STANDARD = 1
    WEBHOOK = 2


_COMMAND_TYPE_BY_NAME = {"standard": CommandType.STANDARD, "webhook": CommandType.WEBHOOK}


@dataclass(slots=True, frozen=True)
class CommandDeclaration:
    """One `commands:` entry -- a command name this bundle serves, its types and platforms.

    `platforms` of `None` means unrestricted (resolved against the bundle's
    `supported_platforms` by the registry); `*` is the standard-only catch-all.
    """

    name: str
    types: CommandType
    platforms: tuple[str, ...] | None
    description: str | None


@dataclass(slots=True, frozen=True)
class EgressRule:
    """One `egress` entry -- an allowed outbound host and its permitted HTTP methods."""

    host: str
    methods: tuple[str, ...]


@dataclass(slots=True, frozen=True)
class Limits:
    """The `limits` block, with hub-api's own defaults applied when a field is omitted."""

    timeout_ms: int
    memory_mb: int
    egress_rps: int


@dataclass(slots=True, frozen=True)
class PermissionDeclaration:
    """One structured `permissions:` entry (spec Sec2.1) -- id, justification, per-id params.

    Replaces the dead free-form `permissions: []` string-list parsing
    (spec Sec2.4) -- `id` is a catalog member (`bundle_permission_catalog.
    resolve_risk`), `justification` is mandatory 1-280 chars of plain text,
    `params` is the permission-specific dict validated per Sec2.2.
    """

    id: str
    risk: str
    justification: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class OverlayWidgetDeclaration:
    """One declared overlay widget for composite or standalone overlay display."""

    widget_id: str
    display_name: str
    description: str
    category: str
    output_kind: str
    surface_id: str | None
    allow_standalone_output: bool
    default_x: int
    default_y: int
    default_width: int
    default_height: int
    default_z_index: int
    props_schema: dict[str, Any]


@dataclass(slots=True, frozen=True)
class ExportedTool:
    """One MCP tool a service bundle exports (spec Sec5.1): name, JSON schemas, access, risk."""

    name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    access: str
    risk: str
    # Host-verified actor scope the CALLER must hold (enforced by the stage
    # gate before dispatch; see `bundle_tool_call::scopes_for_role`). `None` =
    # unrestricted. Must be one of `TOOL_REQUIRED_SCOPES`.
    required_scope: str | None = None
    # Host-side execution declaration (platform service bundles): tool name -> registered
    # producer op + argument mapping, normalized to the consent-summary (`hostOp`) shape. `None`
    # = an ordinary guest-served tool. See `parse_host_op`.
    host_op: dict[str, Any] | None = None


@dataclass(slots=True, frozen=True)
class RequestedTool:
    """One MCP tool a bundle requests to call on another bundle (spec Sec5.2)."""

    target_app_id: str
    tool: str
    access: str


#: Host bounds for `schedule` -- mirror `core/svc_ingest/src/connector/reconcile_hook.rs`
#: (`MIN_RECONCILE_INTERVAL`, `MAX_RECONCILE_INTERVAL`, `MAX_JITTER_FRACTION`).
SCHEDULE_MIN_INTERVAL_S = 30
SCHEDULE_MAX_INTERVAL_S = 24 * 60 * 60
SCHEDULE_MAX_JITTER = 0.5
SCHEDULE_DEFAULT_JITTER = 0.2


@dataclass(slots=True, frozen=True)
class ScheduleDeclaration:
    """A validated manifest `schedule:` block: the host delivers `bundle.reconcile` this often."""

    interval_s: int
    jitter: float = SCHEDULE_DEFAULT_JITTER


def parse_schedule(raw: Any) -> ScheduleDeclaration | None:
    """Validate the optional `schedule: {interval_s, jitter}` block; absent (`None`) is `None`.

    `interval_s` is an integer within 30s..=24h (a bool is not an integer); `jitter` is an
    optional finite fraction within 0.0..=0.5 (default 0.2). Unknown keys are refused so a typo
    cannot silently disable the schedule. Raises `ManifestV2Error` (`invalid_schedule`).
    """
    if raw is None:
        return None
    _require(isinstance(raw, dict), "invalid_schedule", "schedule must be a mapping")
    unknown = sorted(set(raw) - {"interval_s", "jitter"})
    names = ", ".join(map(str, unknown))
    _require(not unknown, "invalid_schedule", f"unknown schedule keys: {names}")
    interval = raw.get("interval_s")
    _require(
        isinstance(interval, int) and not isinstance(interval, bool),
        "invalid_schedule",
        "schedule.interval_s must be an integer",
    )
    _require(
        SCHEDULE_MIN_INTERVAL_S <= interval <= SCHEDULE_MAX_INTERVAL_S,
        "invalid_schedule",
        f"schedule.interval_s must be within {SCHEDULE_MIN_INTERVAL_S}..{SCHEDULE_MAX_INTERVAL_S}",
    )
    jitter = raw.get("jitter", SCHEDULE_DEFAULT_JITTER)
    _require(
        isinstance(jitter, int | float)
        and not isinstance(jitter, bool)
        and 0.0 <= float(jitter) <= SCHEDULE_MAX_JITTER,
        "invalid_schedule",
        f"schedule.jitter must be a fraction within 0..{SCHEDULE_MAX_JITTER}",
    )
    return ScheduleDeclaration(interval_s=interval, jitter=float(jitter))


#: The `hub` source platform + event the host delivers on a bundle's schedule; mirrors
#: `core/svc_ingest/src/connector/bundle_schedule.rs` (`SCHEDULE_PLATFORM`, `RECONCILE_EVENT_TYPE`).
SCHEDULE_PLATFORM = "hub"
SCHEDULE_EVENT_TYPE = "bundle.reconcile"


def app_id_slug(raw: str) -> str:
    """Python mirror of `core/svc_ingest/src/publish.rs::app_id_slug` (the `hub` source id).

    Lowercases, maps every char outside `[a-z0-9_-]` to `-`, strips leading non-alphanumerics and
    falls back to `x` -- byte-identical to the Rust publisher so hub-api's binding names the very
    stream svc-ingest publishes the scheduled `bundle.reconcile` onto.
    """
    out = "".join(
        c if ("a" <= c <= "z") or ("0" <= c <= "9") or c in "_-" else "-" for c in raw.lower()
    )
    out = out.lstrip("_-")
    return out or "x"


def scheduled_consume_rule_ok(app_id: str, consumes: tuple[ConsumeRule, ...]) -> bool:
    """True when `consumes` has a `hub`/`bundle.reconcile` rule on this app's own source id.

    The rule's `source_id` must be absent or exactly `app_id_slug(app_id)`: the stream only this
    bundle consumes. Any other source id would never receive the scheduled event.
    """
    slug = app_id_slug(app_id)
    return any(
        rule.platform == SCHEDULE_PLATFORM
        and SCHEDULE_EVENT_TYPE in rule.event_types
        and rule.source_id in (None, slug)
        for rule in consumes
    )


@dataclass(slots=True, frozen=True)
class AdminTool:
    """One tool the community admin UI may invoke through the generic bundle-admin gateway.

    `name` is the stable gateway handle (URL segment); `tool` is the exported-tool name on
    `target_app_id`; `kind` is `action` (any access, audited write path) or `read` (paginated
    data view, target tool must be `access: read`); `scope` is the community scope the caller
    must hold (`community:moderate` or `community:admin`).
    """

    name: str
    tool: str
    kind: str
    scope: str
    target_app_id: str


@dataclass(slots=True, frozen=True)
class UserTool:
    """One member-safe tool the community module page may invoke through the member gateway.

    `name` is the stable gateway handle (URL segment); `tool` is the exported-tool name on
    `target_app_id`; `kind` is `action` or `read`; `description` is optional member-facing copy.
    """

    name: str
    tool: str
    kind: str
    target_app_id: str
    description: str | None = None


@dataclass(slots=True, frozen=True)
class UserPageMetadata:
    """Optional metadata for `/community/:communityId/modules/:appId` and sidebar discovery."""

    title: str
    description: str | None = None
    icon: str | None = None
    category: str | None = None


@dataclass(slots=True, frozen=True)
class BundleManifestV2:
    """A validated `bundle.yaml` v2 manifest -- the shape every downstream reader consumes."""

    schema_version: int
    app_id: str
    name: str
    version: str
    feature: str
    module: str
    provider: str
    language: str
    artifact: str
    execution_model: str
    is_default: bool
    stages: dict[str, Any]
    egress: tuple[EgressRule, ...]
    data_tables: tuple[str, ...]
    limits: Limits
    permissions: tuple[str, ...]
    routes_to: tuple[str, ...]
    consumes: tuple[ConsumeRule, ...]
    # Attribution/marketplace metadata (migration 0026) -- defaulted so
    # every pre-existing direct `BundleManifestV2(...)` construction site
    # (test fixtures building one by hand, not through `parse_bundle_
    # manifest_v2`) keeps working unchanged; `parse_bundle_manifest_v2` and
    # `bundle_approval_service._reparse_trusted` both always pass these
    # explicitly.
    author: str | None = None
    license: str | None = None
    license_requires_review: bool = False
    source_url: str | None = None
    alternative_to: tuple[str, ...] = ()
    homepage_url: str | None = None
    notice: str | None = None
    category: str | None = None
    # Publisher/collection designation (e.g. "superpenguintv") so ported bundles list apart
    # from internal ones. Optional closed set; defaulted for hand-built fixtures.
    collection: str | None = None
    # spec Sec2.1 -- the structured permission-catalog block, replacing the
    # dead `permissions: []` string-list parsing above. Defaulted so every
    # pre-existing direct `BundleManifestV2(...)` construction site (test
    # fixtures, `bundle_approval_service._reparse_trusted`) keeps working
    # unchanged; `parse_bundle_manifest_v2` always passes it explicitly.
    permission_declarations: tuple[PermissionDeclaration, ...] = ()
    # Issue #685 -- platforms this bundle may run on. `None` (field absent)
    # means ALL platforms (back-compat for every pre-existing bundle). Rides
    # in the stored `manifest_json` blob; no DB column.
    supported_platforms: tuple[str, ...] | None = None
    # Slash-command registry (phase 1) -- the validated `commands:` block.
    # Defaulted last so hand-built manifests in existing fixtures keep working.
    command_declarations: tuple[CommandDeclaration, ...] = ()
    # Bundle-MCP-tools framework (spec Sec5.1) -- "app" (user-facing) or
    # "service" (platform plumbing). Optional additive field on schema v2;
    # absent in the manifest -> inferred by `_infer_kind`. Defaulted last.
    kind: str = ""
    # Exported MCP tools (service bundles only; `app_cannot_export_tools`).
    exported_tools: tuple[ExportedTool, ...] = ()
    # Tools this bundle requests from other bundles (app AND service kinds).
    requested_tools: tuple[RequestedTool, ...] = ()
    # Server-side trust decision made by the install path (never read from the
    # manifest): True only for the core seeder / trusted reparse. Gates the
    # service-only `mcp.tools` capability.
    trusted_source: bool = False
    # Platform-table access requests (spec 2026-11-06-bundle-table-access-grants):
    # each (op, table, column) is ALSO folded into `permission_declarations`
    # as a dangerous `platform.table.*` id; this keeps the consent-screen shape
    # (table/columns/ops/reason). Defaulted last for hand-built fixtures.
    table_access: tuple[TableAccessRequest, ...] = ()
    # Cross-prefix object-storage requests (spec 2026-11-06-bundle-object-storage); each
    # (op, owner) is ALSO folded into `permission_declarations` as a dangerous
    # `storage.<op>:<owner>` id. Defaulted last for hand-built fixtures.
    storage_access: tuple[StorageAccessRequest, ...] = ()
    # `stages.presentation.overlay_widgets`: widgets the Overlay Designer offers for this bundle.
    overlay_widgets: tuple[OverlayWidgetDeclaration, ...] = ()
    # Periodic host-delivered `hub`/`bundle.reconcile` event (APP and SERVICE bundles); `None`
    # = the host never schedules one. Defaulted last for hand-built fixtures.
    schedule: ScheduleDeclaration | None = None
    # Generic bundle-admin gateway (docs/BUNDLE_ADMIN_GATEWAY.md): the per-community config JSON
    # Schema and the tools the admin UI may invoke. Both optional; defaulted last.
    community_config_schema: dict[str, Any] | None = None
    admin_tools: tuple[AdminTool, ...] = ()
    # Standardized member module page (`/community/:communityId/modules/:appId`): member-safe
    # tool subset and optional header/sidebar metadata. Both optional; defaulted last.
    user_tools: tuple[UserTool, ...] = ()
    user_page: UserPageMetadata | None = None

    def supports_platform(self, platform: str) -> bool:
        """Return True when this bundle may run on `platform` (absent field = every platform)."""
        return self.supported_platforms is None or platform in self.supported_platforms


def _parse_supported_platforms(
    raw_value: Any, *, known_custom_platforms: frozenset[str]
) -> tuple[str, ...] | None:
    """Validate the optional `supported_platforms` list; `None` when absent (all platforms)."""
    if raw_value is None:
        return None
    _require(
        isinstance(raw_value, list) and bool(raw_value),
        "invalid_supported_platforms",
        "supported_platforms must be a non-empty list when present",
    )
    seen: list[str] = []
    for entry in raw_value:
        _require(
            isinstance(entry, str), "invalid_supported_platforms", f"{entry!r} is not a string"
        )
        if entry.startswith("custom:"):
            _require(
                entry.removeprefix("custom:") in known_custom_platforms,
                "invalid_supported_platforms",
                f"{entry!r} is not registered for this tenant",
            )
        else:
            _require(
                entry in KNOWN_SUPPORTED_PLATFORMS,
                "invalid_supported_platforms",
                f"{entry!r} is not one of {sorted(KNOWN_SUPPORTED_PLATFORMS)}",
            )
        if entry not in seen:
            seen.append(entry)
    return tuple(seen)


_VALID_KINDS = ("app", "service")


def _infer_kind(app_id: str, module: str) -> str:
    """Return the default `kind` ("app") when absent.

    Inference NEVER grants "service": service authority is reachable only via an explicit
    `kind: service` from a trusted source, so a forged namespace/module cannot escalate.
    """
    del app_id, module
    return "app"


def _require(condition: bool, reason: str, detail: str) -> None:
    """Raise `ManifestV2Error(reason, detail)` when `condition` is false."""
    if not condition:
        raise ManifestV2Error(reason, detail)


def _parse_command_types(raw_types: Any, *, name: str) -> CommandType:
    """Validate one command's `types` list (default `[standard]`) into a `CommandType` mask."""
    if raw_types is None:
        raw_types = ["standard"]
    _require(
        isinstance(raw_types, list) and bool(raw_types),
        "invalid_command_type",
        f"command {name!r}: types must be a non-empty list",
    )
    mask = CommandType(0)
    for entry in raw_types:
        _require(
            isinstance(entry, str) and entry in _COMMAND_TYPE_BY_NAME,
            "invalid_command_type",
            f"command {name!r}: types entries must be one of {sorted(_COMMAND_TYPE_BY_NAME)}",
        )
        mask |= _COMMAND_TYPE_BY_NAME[entry]
    _require(
        name != COMMAND_WILDCARD or mask == CommandType.STANDARD,
        "invalid_command_type",
        "the '*' wildcard command is standard-only",
    )
    return mask


def _parse_command_platforms(
    raw_platforms: Any,
    *,
    name: str,
    known_custom_platforms: frozenset[str],
    supported_platforms: tuple[str, ...] | None,
) -> tuple[str, ...] | None:
    """Validate one command's optional `platforms` list; `None` when absent (unrestricted)."""
    if raw_platforms is None:
        return None
    _require(
        isinstance(raw_platforms, list) and bool(raw_platforms),
        "invalid_command_platforms",
        f"command {name!r}: platforms must be a non-empty list when present",
    )
    seen: list[str] = []
    for entry in raw_platforms:
        _require(
            isinstance(entry, str),
            "invalid_command_platforms",
            f"command {name!r}: platforms entries must be strings",
        )
        if entry.startswith("custom:"):
            _require(
                entry.removeprefix("custom:") in known_custom_platforms,
                "invalid_command_platforms",
                f"command {name!r}: {entry!r} is not registered for this tenant",
            )
        else:
            _require(
                entry in KNOWN_SUPPORTED_PLATFORMS,
                "invalid_command_platforms",
                f"command {name!r}: {entry!r} is not one of {sorted(KNOWN_SUPPORTED_PLATFORMS)}",
            )
        _require(
            supported_platforms is None or entry in supported_platforms,
            "command_platform_unsupported",
            f"command {name!r}: platform {entry!r} is not in supported_platforms",
        )
        if entry not in seen:
            seen.append(entry)
    return tuple(seen)


def parse_command_declarations(
    raw_entries: Any,
    *,
    known_custom_platforms: frozenset[str],
    supported_platforms: tuple[str, ...] | None,
) -> tuple[CommandDeclaration, ...]:
    """Validate the optional `commands:` list; absent (`None`) parses to no declarations.

    Each entry is `{name, types?, platforms?, description?}`. Raises
    `ManifestV2Error` with a command-specific reason code on any violation.
    """
    if raw_entries is None:
        return ()
    _require(isinstance(raw_entries, list), "invalid_commands", "commands must be a list")
    declarations: list[CommandDeclaration] = []
    seen_names: set[str] = set()
    for entry in raw_entries:
        _require(
            isinstance(entry, dict), "invalid_commands", "each commands entry must be a mapping"
        )
        name = entry.get("name")
        _require(
            isinstance(name, str)
            and (name == COMMAND_WILDCARD or bool(COMMAND_NAME_RE.fullmatch(name))),
            "invalid_command_name",
            "command name must be '*' or match [a-z0-9][a-z0-9_-]{0,31}",
        )
        assert isinstance(name, str)  # narrowed by _require above, for mypy
        _require(name not in seen_names, "duplicate_command", f"command {name!r} declared twice")
        seen_names.add(name)
        types = _parse_command_types(entry.get("types"), name=name)
        platforms = _parse_command_platforms(
            entry.get("platforms"),
            name=name,
            known_custom_platforms=known_custom_platforms,
            supported_platforms=supported_platforms,
        )
        description = entry.get("description")
        if description is not None:
            _require(
                isinstance(description, str)
                and 1 <= len(description) <= _MAX_COMMAND_DESCRIPTION_LEN,
                "invalid_command_description",
                f"command {name!r}: description must be 1-{_MAX_COMMAND_DESCRIPTION_LEN} chars",
            )
        declarations.append(
            CommandDeclaration(name=name, types=types, platforms=platforms, description=description)
        )
    return tuple(declarations)


_TOOL_ACCESS = frozenset({"read", "write"})
_TOOL_RISK = frozenset({"normal", "dangerous"})
# Closed vocabulary of actor scopes a tool may require; mirrors the host-side
# role->scope map in `core/bundle_tool_call` (`scopes_for_role`).
TOOL_REQUIRED_SCOPES = frozenset(
    {
        "community:member",
        "community:vip",
        "community:moderate",
        "community:ban",
        "community:timeout",
        "community:admin",
        "community:owner",
        # Dedicated room-management scopes (admin/owner bundles carry them; a moderator
        # does not yet) -- mirrors `scopes_for_role` in `core/bundle_tool_call`.
        "rooms:create",
        "rooms:update",
        "rooms:close",
        "rooms:guests",
        "rooms:kick",
        "rooms:mute",
        "rooms:lock",
        "rooms:hands",
        # penguintechinc.waddles.music-requests (see `docs/music-requests-service.md`);
        # mirrors the music entries in `core/bundle_tool_call::scopes_for_role`.
        "music:requests.read",
        "music:history.read",
        "music:requests.write",
        "music:requests.manage",
        "music:dj.manage",
        "music:stats.read",
        "music:settings.write",
    }
)
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_HOST_OP_PLATFORMS = frozenset({"twitch", "discord", "youtube", "kick"})
_HOST_OP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,2}$")
_HOST_OP_ARG_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_HOST_OP_ORIGINS = frozenset({"channel", "guild_scope", "none"})
_HOST_OP_USER_WIRES = frozenset({"platform_id", "placeholder"})
_HOST_OP_KEYS = frozenset(
    {
        "platform",
        "op",
        "user",
        "user_wire",
        "message_id",
        "text",
        "text_object",
        "text_list",
        "required",
        "origin",
        "returns",
    }
)


def parse_host_op(raw: Any, *, tool: str) -> dict[str, Any] | None:
    """Validate an exported tool's optional `host_op:` block into its consent-summary shape.

    `host_op` declares that the HOST (not the guest) executes the tool by translating the call
    into a registered platform producer op (`platform` + `op`, checked against the host op
    table at execution time -- an unregistered op fails loud there). Argument mapping keys:
    `user` (tokenized-UUID arg -> wire user id), `message_id`, `text` or `text_object`
    (json key -> arg), `required` args, `origin` (channel | guild_scope | none), `user_wire`
    (platform_id | placeholder) and `returns` (response keys surfaced to the caller). Every
    argument name is a plain identifier; unknown keys are rejected (fail closed). Output keys
    are camelCase to match the rest of the summary.
    """
    if raw is None:
        return None
    where = f"tool {tool!r}: host_op"
    _require(isinstance(raw, dict), "invalid_tool_host_op", f"{where} must be a mapping")
    unknown = sorted(set(raw) - _HOST_OP_KEYS)
    _require(not unknown, "invalid_tool_host_op", f"{where} has unknown keys {unknown}")
    platform, op = raw.get("platform"), raw.get("op")
    _require(
        platform in _HOST_OP_PLATFORMS,
        "invalid_tool_host_op",
        f"{where}.platform must be one of {sorted(_HOST_OP_PLATFORMS)}",
    )
    _require(
        isinstance(op, str) and bool(_HOST_OP_NAME_RE.fullmatch(op)),
        "invalid_tool_host_op",
        f"{where}.op must be a dotted op name such as mod.ban",
    )

    def arg(key: str) -> str | None:
        value = raw.get(key)
        if value is None:
            return None
        _require(
            isinstance(value, str) and bool(_HOST_OP_ARG_RE.fullmatch(value)),
            "invalid_tool_host_op",
            f"{where}.{key} must be a tool argument name",
        )
        return value

    out: dict[str, Any] = {"platform": platform, "op": op}
    for key, summary_key in (
        ("user", "user"),
        ("message_id", "messageId"),
        ("text", "text"),
        ("text_list", "textList"),
    ):
        value = arg(key)
        if value is not None:
            out[summary_key] = value
    _require(
        not ("text" in out and "textList" in out),
        "invalid_tool_host_op",
        f"{where}: text, text_list and text_object are mutually exclusive",
    )
    for key, summary_key, vocab in (
        ("user_wire", "userWire", _HOST_OP_USER_WIRES),
        ("origin", "origin", _HOST_OP_ORIGINS),
    ):
        value = raw.get(key)
        if value is not None:
            _require(
                value in vocab,
                "invalid_tool_host_op",
                f"{where}.{key} must be one of {sorted(vocab)}",
            )
            out[summary_key] = value
    for key in ("required", "returns"):
        names = raw.get(key)
        if names is not None:
            _require(
                isinstance(names, list)
                and all(isinstance(n, str) and _HOST_OP_ARG_RE.fullmatch(n) for n in names),
                "invalid_tool_host_op",
                f"{where}.{key} must be a list of argument names",
            )
            out[key] = sorted(set(names))
    text_object = raw.get("text_object")
    if text_object is not None:
        _require(
            isinstance(text_object, dict)
            and bool(text_object)
            and all(
                isinstance(k, str)
                and isinstance(v, str)
                and _HOST_OP_ARG_RE.fullmatch(k)
                and _HOST_OP_ARG_RE.fullmatch(v)
                for k, v in text_object.items()
            ),
            "invalid_tool_host_op",
            f"{where}.text_object must map json keys to argument names",
        )
        _require(
            "text" not in out and "textList" not in out,
            "invalid_tool_host_op",
            f"{where}: text, text_list and text_object are mutually exclusive",
        )
        out["textObject"] = dict(sorted(text_object.items()))
    return out


def parse_exported_tools(raw_entries: Any) -> tuple[ExportedTool, ...]:
    """Validate the optional `exported_tools:` list; absent (`None`) parses to no tools.

    Each entry is `{name, input_schema, output_schema, access, risk}` with
    `access` and `risk` both REQUIRED (no default -- a defaulted access would
    mislabel a write tool read-only and fail-open the access gate); optional
    `required_scope` restricts the tool to callers whose host-verified role
    carries that scope. Raises
    `ManifestV2Error` with a tool-specific reason code on any violation.
    """
    if raw_entries is None:
        return ()
    _require(
        isinstance(raw_entries, list), "invalid_exported_tools", "exported_tools must be a list"
    )
    tools: list[ExportedTool] = []
    seen: set[str] = set()
    for entry in raw_entries:
        _require(
            isinstance(entry, dict),
            "invalid_exported_tools",
            "each exported_tools entry must be a mapping",
        )
        name = entry.get("name")
        _require(
            isinstance(name, str) and bool(_TOOL_NAME_RE.fullmatch(name)),
            "invalid_tool_name",
            "tool name must match [a-z][a-z0-9_.]{0,63}",
        )
        assert isinstance(name, str)  # narrowed by _require above, for mypy
        _require(name not in seen, "duplicate_exported_tool", f"tool {name!r} declared twice")
        seen.add(name)
        access = entry.get("access")
        _require(
            access in _TOOL_ACCESS,
            "invalid_tool_access",
            f"tool {name!r}: access must be one of {sorted(_TOOL_ACCESS)}",
        )
        risk = entry.get("risk")
        _require(
            risk in _TOOL_RISK,
            "invalid_tool_risk",
            f"tool {name!r}: risk must be one of {sorted(_TOOL_RISK)}",
        )
        required_scope = entry.get("required_scope")
        _require(
            required_scope is None
            or (isinstance(required_scope, str) and required_scope in TOOL_REQUIRED_SCOPES),
            "invalid_tool_required_scope",
            f"tool {name!r}: required_scope must be one of {sorted(TOOL_REQUIRED_SCOPES)}",
        )
        input_schema = entry.get("input_schema")
        output_schema = entry.get("output_schema")
        _require(
            isinstance(input_schema, dict) and isinstance(output_schema, dict),
            "invalid_tool_schema",
            f"tool {name!r}: input_schema and output_schema must both be mappings",
        )
        tools.append(
            ExportedTool(
                name=name,
                input_schema=dict(input_schema),
                output_schema=dict(output_schema),
                access=access,
                risk=risk,
                required_scope=required_scope,
                host_op=parse_host_op(entry.get("host_op"), tool=name),
            )
        )
    return tuple(tools)


def parse_requested_tools(raw_entries: Any, *, own_app_id: str) -> tuple[RequestedTool, ...]:
    """Validate the optional `requested_tools:` list; absent (`None`) parses to none.

    Each entry is `{target_app_id, tool, access}`; both bundle kinds may request.
    Rejects self-reference (when `own_app_id` is given), duplicate `(target, tool)`
    and a non-read/write `access`. Raises `ManifestV2Error` with a block-specific code.
    """
    if raw_entries is None:
        return ()
    _require(
        isinstance(raw_entries, list), "invalid_requested_tools", "requested_tools must be a list"
    )
    out: list[RequestedTool] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw_entries:
        _require(
            isinstance(entry, dict),
            "invalid_requested_tools",
            "each requested_tools entry must be a mapping",
        )
        target = entry.get("target_app_id")
        _require(
            is_valid_app_id(target),
            "invalid_requested_tools",
            "requested tool target_app_id must be a valid app_id",
        )
        tool = entry.get("tool")
        _require(
            isinstance(tool, str) and bool(_TOOL_NAME_RE.fullmatch(tool)),
            "invalid_requested_tools",
            "requested tool name must match [a-z][a-z0-9_.]{0,63}",
        )
        assert isinstance(target, str) and isinstance(tool, str)  # narrowed, for mypy
        _require(
            target != own_app_id,
            "tool_self_reference",
            f"bundle requests its own tool {tool!r}",
        )
        _require(
            (target, tool) not in seen,
            "duplicate_requested_tool",
            f"tool {target}:{tool} requested twice",
        )
        seen.add((target, tool))
        access = entry.get("access")
        _require(
            access in _TOOL_ACCESS,
            "invalid_tool_access",
            f"requested tool {tool!r}: access must be one of {sorted(_TOOL_ACCESS)}",
        )
        out.append(RequestedTool(target_app_id=target, tool=tool, access=access))
    return tuple(out)


def requested_tool_permission_id(rt: RequestedTool) -> str:
    """Derive the delimiter-safe `tool.call:<target>:<tool>` permission id.

    The target app_id is percent-encoded (no safe chars) so its dots/colons can
    never be confused with the `:` field separators; tool names cannot contain `:`.
    """
    return f"tool.call:{quote(rt.target_app_id, safe='')}:{rt.tool}"


def requested_tool_declarations(
    requested_tools: tuple[RequestedTool, ...],
) -> tuple[PermissionDeclaration, ...]:
    """Fold each requested tool into a `tool.call:<target>:<tool>` permission declaration.

    This makes a requested tool an ordinary permission id so it flows through the
    existing approval -> `app_permission_requests` -> community-grant path (and the
    dangerous-ack gate) with no parallel flow. Duplicates collapse to one id.
    """
    seen: dict[str, PermissionDeclaration] = {}
    for rt in requested_tools:
        pid = requested_tool_permission_id(rt)
        risk = resolve_risk(pid)
        _require(risk is not None, "unknown_permission", f"{pid!r}")
        assert risk is not None  # nosec B101 -- _require already raised above otherwise
        seen.setdefault(
            pid,
            PermissionDeclaration(
                id=pid,
                risk=risk,
                justification=f"Calls tool {rt.tool!r} on {rt.target_app_id!r} ({rt.access})",
            ),
        )
    return tuple(seen.values())


#: Community scopes an `admin_tools` entry may require -- the closed vocabulary the gateway maps
#: onto the hub-api community role scopes (`community:moderate` -> `community:manage_channels`,
#: `community:admin` -> `community:manage_members`). `owner`/`member` are deliberately excluded:
#: an admin surface is never member-callable, and owner-only actions stay platform-side.
ADMIN_TOOL_SCOPES = frozenset({"community:moderate", "community:admin"})
_ADMIN_TOOL_KINDS = frozenset({"action", "read"})
_MAX_CONFIG_SCHEMA_BYTES = 64 * 1024


def parse_config_schema(raw: Any) -> dict[str, Any] | None:
    """Validate the optional `community_config_schema:` block (JSON Schema, per-community config).

    Absent (`None`) parses to `None`. The schema must be a mapping with `type: object`, be a valid
    JSON Schema (Draft 2020-12) and stay under 64 KiB; anything else raises `ManifestV2Error`
    (`invalid_config_schema`).
    """
    if raw is None:
        return None
    import json

    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    _require(
        isinstance(raw, dict), "invalid_config_schema", "community_config_schema must be a mapping"
    )
    _require(
        raw.get("type") == "object",
        "invalid_config_schema",
        "community_config_schema must declare type: object",
    )
    try:
        size = len(json.dumps(raw, separators=(",", ":")))
    except (TypeError, ValueError) as exc:
        raise ManifestV2Error(
            "invalid_config_schema", "community_config_schema is not JSON-serialisable"
        ) from exc
    _require(
        size <= _MAX_CONFIG_SCHEMA_BYTES,
        "invalid_config_schema",
        f"community_config_schema exceeds {_MAX_CONFIG_SCHEMA_BYTES} bytes",
    )
    try:
        Draft202012Validator.check_schema(raw)
    except SchemaError as exc:
        raise ManifestV2Error(
            "invalid_config_schema", f"not a valid JSON Schema: {exc.message}"
        ) from exc
    return dict(raw)


def check_legacy_config_schema(raw: dict[str, Any]) -> None:
    """Reject or flag the dead pre-v2 `config_schema:` key (`community_config_schema:` replaced it).

    Nothing reads `config_schema`, so a schema declared there silently never reaches a community
    admin. Non-empty content raises `ManifestV2Error` (`deprecated_config_schema`); an empty
    placeholder (`config_schema: {}`, still present in many catalog manifests) only logs a
    deprecation warning so it cannot be mistaken for a working declaration.
    """
    if "config_schema" not in raw:
        return
    legacy = raw["config_schema"]
    if legacy:
        raise ManifestV2Error(
            "deprecated_config_schema",
            "`config_schema` is deprecated and ignored; declare the per-community JSON Schema "
            "under `community_config_schema` instead",
        )
    logger.warning(
        "bundle manifest %s declares an empty deprecated `config_schema`; remove it "
        "(per-community settings use `community_config_schema`)",
        raw.get("app_id", "<unknown>"),
    )


def parse_admin_tools(raw_entries: Any, *, own_app_id: str) -> tuple[AdminTool, ...]:
    """Validate the optional `admin_tools:` list; absent (`None`) parses to none.

    Each entry is `{name, tool, kind, scope[, target_app_id]}`. `target_app_id` defaults to the
    bundle itself (a service bundle exposing its own tool); `name` must be unique. Raises
    `ManifestV2Error` (`invalid_admin_tools`) on any violation. Cross-checks against
    `exported_tools` / `requested_tools` happen in `_check_admin_tools_declared`.
    """
    if raw_entries is None:
        return ()
    _require(isinstance(raw_entries, list), "invalid_admin_tools", "admin_tools must be a list")
    out: list[AdminTool] = []
    seen: set[str] = set()
    for entry in raw_entries:
        _require(
            isinstance(entry, dict),
            "invalid_admin_tools",
            "each admin_tools entry must be a mapping",
        )
        name = entry.get("name")
        _require(
            isinstance(name, str) and bool(_TOOL_NAME_RE.fullmatch(name)),
            "invalid_admin_tools",
            "admin tool name must match [a-z][a-z0-9_.]{0,63}",
        )
        tool = entry.get("tool")
        _require(
            isinstance(tool, str) and bool(_TOOL_NAME_RE.fullmatch(tool)),
            "invalid_admin_tools",
            "admin tool `tool` must match [a-z][a-z0-9_.]{0,63}",
        )
        assert isinstance(name, str) and isinstance(tool, str)  # narrowed, for mypy
        _require(name not in seen, "invalid_admin_tools", f"admin tool {name!r} declared twice")
        seen.add(name)
        kind = entry.get("kind")
        _require(
            kind in _ADMIN_TOOL_KINDS,
            "invalid_admin_tools",
            f"admin tool {name!r}: kind must be one of {sorted(_ADMIN_TOOL_KINDS)}",
        )
        scope = entry.get("scope")
        _require(
            scope in ADMIN_TOOL_SCOPES,
            "invalid_admin_tools",
            f"admin tool {name!r}: scope must be one of {sorted(ADMIN_TOOL_SCOPES)}",
        )
        target = entry.get("target_app_id", own_app_id)
        _require(
            is_valid_app_id(target),
            "invalid_admin_tools",
            f"admin tool {name!r}: target_app_id must be a valid app_id",
        )
        out.append(AdminTool(name=name, tool=tool, kind=kind, scope=scope, target_app_id=target))
    return tuple(out)


def _check_admin_tools_declared(
    admin_tools: tuple[AdminTool, ...],
    *,
    own_app_id: str,
    exported: tuple[ExportedTool, ...],
    requested: tuple[RequestedTool, ...],
) -> None:
    """Every admin tool must be a tool this bundle exports, or one it requested (consented).

    An admin tool is never a back door to an un-consented cross-bundle call: a tool on another
    bundle must also appear in `requested_tools` so it rides the same approval/consent path.
    """
    exported_names = {t.name for t in exported}
    requested_keys = {(r.target_app_id, r.tool) for r in requested}
    for at in admin_tools:
        if at.target_app_id == own_app_id:
            _require(
                at.tool in exported_names,
                "admin_tool_undeclared",
                f"admin tool {at.name!r}: {at.tool!r} is not in this bundle's exported_tools",
            )
        else:
            _require(
                (at.target_app_id, at.tool) in requested_keys,
                "admin_tool_undeclared",
                f"admin tool {at.name!r}: {at.target_app_id}:{at.tool} is not in requested_tools",
            )


#: Exported-tool `required_scope` values a `user_tools` entry may expose to community members.
#: Admin, moderator, owner, and management scopes are rejected (fail closed).
MEMBER_SAFE_TOOL_SCOPES = frozenset(
    {
        "community:member",
        "music:requests.read",
        "music:history.read",
        "music:requests.write",
        "music:stats.read",
    }
)
_USER_PAGE_KEYS = frozenset({"title", "description", "icon", "category"})
_USER_PAGE_ICON_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_MAX_USER_TOOL_DESCRIPTION_LEN = 280
_MAX_USER_PAGE_TITLE_LEN = 80
_MAX_USER_PAGE_CATEGORY_LEN = 64


def parse_user_tools(raw_entries: Any, *, own_app_id: str) -> tuple[UserTool, ...]:
    """Validate the optional `user_tools:` list; absent (`None`) parses to none.

    Each entry is `{name, tool, kind[, description][, target_app_id]}`. `target_app_id` defaults
    to `own_app_id`; `name` must be unique; `kind` is `read` or `action`. Raises
    `ManifestV2Error` (`invalid_user_tools`) on any violation. Cross-checks against
    `exported_tools` / `requested_tools` and member safety happen in `_check_user_tools_declared`.
    """
    if raw_entries is None:
        return ()
    _require(isinstance(raw_entries, list), "invalid_user_tools", "user_tools must be a list")
    out: list[UserTool] = []
    seen: set[str] = set()
    for entry in raw_entries:
        _require(
            isinstance(entry, dict),
            "invalid_user_tools",
            "each user_tools entry must be a mapping",
        )
        name = entry.get("name")
        _require(
            isinstance(name, str) and bool(_TOOL_NAME_RE.fullmatch(name)),
            "invalid_user_tools",
            "user tool name must match [a-z][a-z0-9_.]{0,63}",
        )
        tool = entry.get("tool")
        _require(
            isinstance(tool, str) and bool(_TOOL_NAME_RE.fullmatch(tool)),
            "invalid_user_tools",
            "user tool `tool` must match [a-z][a-z0-9_.]{0,63}",
        )
        assert isinstance(name, str) and isinstance(tool, str)  # narrowed, for mypy
        _require(name not in seen, "invalid_user_tools", f"user tool {name!r} declared twice")
        seen.add(name)
        kind = entry.get("kind")
        _require(
            kind in _ADMIN_TOOL_KINDS,
            "invalid_user_tools",
            f"user tool {name!r}: kind must be one of {sorted(_ADMIN_TOOL_KINDS)}",
        )
        target = entry.get("target_app_id", own_app_id)
        _require(
            is_valid_app_id(target),
            "invalid_user_tools",
            f"user tool {name!r}: target_app_id must be a valid app_id",
        )
        description = entry.get("description")
        if description is not None:
            _require(
                isinstance(description, str)
                and 1 <= len(description.strip()) <= _MAX_USER_TOOL_DESCRIPTION_LEN,
                "invalid_user_tools",
                f"user tool {name!r}: description must be 1-{_MAX_USER_TOOL_DESCRIPTION_LEN} chars",
            )
            description = description.strip()
        out.append(
            UserTool(
                name=name,
                tool=tool,
                kind=kind,
                target_app_id=target,
                description=description,
            )
        )
    return tuple(out)


def _check_user_tools_declared(
    user_tools: tuple[UserTool, ...],
    *,
    own_app_id: str,
    exported: tuple[ExportedTool, ...],
    requested: tuple[RequestedTool, ...],
) -> None:
    """Every user tool must reference a declared exported/requested tool and be member-safe.

    For self-exported tools, `risk: dangerous` and non-member `required_scope` values are
    rejected so a bundle cannot accidentally expose privileged operations to regular members.
    """
    exported_by_name = {t.name: t for t in exported}
    requested_keys = {(r.target_app_id, r.tool) for r in requested}
    for ut in user_tools:
        if ut.target_app_id == own_app_id:
            target_tool = exported_by_name.get(ut.tool)
            _require(
                target_tool is not None,
                "user_tool_undeclared",
                f"user tool {ut.name!r}: {ut.tool!r} is not in this bundle's exported_tools",
            )
            assert target_tool is not None  # narrowed, for mypy
            _require(
                target_tool.risk != "dangerous",
                "user_tool_not_member_safe",
                f"user tool {ut.name!r}: dangerous tool {ut.tool!r} cannot be member-exposed",
            )
            _require(
                target_tool.required_scope is None
                or target_tool.required_scope in MEMBER_SAFE_TOOL_SCOPES,
                "user_tool_not_member_safe",
                f"user tool {ut.name!r}: scope {target_tool.required_scope!r} is not member-safe",
            )
            _require(
                ut.kind != "read" or target_tool.access == "read",
                "user_tool_not_read",
                f"user tool {ut.name!r}: read view must target a read-only tool",
            )
        else:
            _require(
                (ut.target_app_id, ut.tool) in requested_keys,
                "user_tool_undeclared",
                f"user tool {ut.name!r}: {ut.target_app_id}:{ut.tool} is not in requested_tools",
            )


def parse_user_page(raw: Any) -> UserPageMetadata | None:
    """Validate the optional `user_page:` metadata mapping; absent (`None`) parses to `None`."""
    if raw is None:
        return None
    _require(isinstance(raw, dict), "invalid_user_page", "user_page must be a mapping")
    unknown = sorted(set(raw) - _USER_PAGE_KEYS)
    _require(not unknown, "invalid_user_page", f"unknown user_page keys: {', '.join(unknown)}")
    title = raw.get("title")
    _require(
        isinstance(title, str) and 1 <= len(title.strip()) <= _MAX_USER_PAGE_TITLE_LEN,
        "invalid_user_page",
        f"user_page.title must be 1-{_MAX_USER_PAGE_TITLE_LEN} chars",
    )
    assert isinstance(title, str)  # narrowed, for mypy
    description = raw.get("description")
    if description is not None:
        _require(
            isinstance(description, str)
            and 1 <= len(description.strip()) <= _MAX_USER_TOOL_DESCRIPTION_LEN,
            "invalid_user_page",
            f"user_page.description must be 1-{_MAX_USER_TOOL_DESCRIPTION_LEN} chars",
        )
        description = description.strip()
    icon = raw.get("icon")
    if icon is not None:
        _require(
            isinstance(icon, str) and bool(_USER_PAGE_ICON_RE.fullmatch(icon)),
            "invalid_user_page",
            "user_page.icon must match [a-z0-9][a-z0-9-]{0,63}",
        )
    category = raw.get("category")
    if category is not None:
        _require(
            isinstance(category, str) and 1 <= len(category.strip()) <= _MAX_USER_PAGE_CATEGORY_LEN,
            "invalid_user_page",
            f"user_page.category must be 1-{_MAX_USER_PAGE_CATEGORY_LEN} chars",
        )
        category = category.strip()
    return UserPageMetadata(
        title=title.strip(),
        description=description,
        icon=icon,
        category=category,
    )


_WIDGET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_ALLOWED_OUTPUT_KINDS = frozenset({"text", "image", "sanitized_html", "surface"})


_SURFACE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def parse_presentation_widgets(
    presentation_stage: Any, app_id: str
) -> tuple[OverlayWidgetDeclaration, ...]:
    """Parse `stages.presentation.{owned_surfaces,overlay_widgets}` together (both optional).

    Surface names are global, so each owned surface must be namespaced under the declaring
    bundle: equal to `app_id` or start with `<app_id>.` (no squatting another bundle's name).
    """
    if not isinstance(presentation_stage, dict):
        return ()
    raw_owned = presentation_stage.get("owned_surfaces")
    owned: frozenset[str] = frozenset()
    if raw_owned is not None:
        _require(
            isinstance(raw_owned, list)
            and all(isinstance(x, str) and bool(_SURFACE_ID_RE.fullmatch(x)) for x in raw_owned),
            "invalid_owned_surfaces",
            "owned_surfaces must be a list of surface ids matching [a-z0-9][a-z0-9_.-]{0,63}",
        )
        squatted = [x for x in raw_owned if x != app_id and not x.startswith(f"{app_id}.")]
        _require(
            not squatted,
            "owned_surface_not_namespaced",
            f"owned_surfaces must equal or start with '{app_id}.'; got {squatted[:3]}",
        )
        owned = frozenset(raw_owned)
    return parse_overlay_widgets(presentation_stage.get("overlay_widgets"), owned)


def parse_overlay_widgets(
    raw_entries: Any, owned_surfaces: frozenset[str] = frozenset()
) -> tuple[OverlayWidgetDeclaration, ...]:
    """Validate the optional `stages.presentation.overlay_widgets` list; absent parses to `()`.

    An `output_kind: surface` widget may only name a surface the same bundle declares in
    `stages.presentation.owned_surfaces` (`owned_surfaces` here), so a bundle cannot point a
    widget at another bundle's surface.
    """
    if raw_entries is None:
        return ()
    _require(
        isinstance(raw_entries, list), "invalid_overlay_widgets", "overlay_widgets must be a list"
    )
    widgets: list[OverlayWidgetDeclaration] = []
    seen: set[str] = set()
    for entry in raw_entries:
        _require(
            isinstance(entry, dict),
            "invalid_overlay_widgets",
            "each overlay_widgets entry must be a mapping",
        )
        widget_id = entry.get("widget_id")
        _require(
            isinstance(widget_id, str) and bool(_WIDGET_ID_RE.fullmatch(widget_id)),
            "invalid_widget_id",
            f"widget_id {widget_id!r} must match [a-z0-9][a-z0-9_.-]{{0,127}}",
        )
        assert isinstance(widget_id, str)
        _require(
            widget_id not in seen,
            "duplicate_overlay_widget",
            f"widget {widget_id!r} declared twice",
        )
        seen.add(widget_id)

        display_name = entry.get("display_name")
        _require(
            isinstance(display_name, str) and 1 <= len(display_name.strip()) <= 120,
            "invalid_widget_display_name",
            "display_name must be a non-empty string <= 120 chars",
        )
        assert isinstance(display_name, str)

        output_kind = entry.get("output_kind")
        _require(
            isinstance(output_kind, str) and output_kind in _ALLOWED_OUTPUT_KINDS,
            "invalid_widget_output_kind",
            f"output_kind must be one of {sorted(_ALLOWED_OUTPUT_KINDS)}, got {output_kind!r}",
        )
        assert isinstance(output_kind, str)

        description = entry.get("description", "")
        _require(
            isinstance(description, str) and len(description) <= 280,
            "invalid_widget_description",
            "description must be a string <= 280 chars",
        )

        category = entry.get("category", "custom")
        _require(
            isinstance(category, str) and 1 <= len(category) <= 64,
            "invalid_widget_category",
            "category must be a string of 1..=64 chars",
        )

        surface_id = entry.get("surface_id")
        if surface_id is not None:
            _require(
                isinstance(surface_id, str) and 1 <= len(surface_id) <= 64,
                "invalid_widget_surface_id",
                "surface_id must be a string of 1..=64 chars",
            )
        _require(
            output_kind != "surface" or surface_id is not None,
            "invalid_widget_surface_id",
            "an output_kind 'surface' widget must name its surface_id",
        )
        _require(
            output_kind != "surface" or surface_id in owned_surfaces,
            "widget_surface_not_owned",
            f"surface {surface_id!r} is not listed in this bundle's owned_surfaces",
        )

        allow_standalone = entry.get("allow_standalone_output", True)
        _require(
            isinstance(allow_standalone, bool),
            "invalid_widget_standalone",
            "allow_standalone_output must be a bool",
        )

        def_x = entry.get("default_x", 48)
        def_y = entry.get("default_y", 48)
        def_w = entry.get("default_width", 400)
        def_h = entry.get("default_height", 200)
        def_z = entry.get("default_z_index", 10)

        _require(
            isinstance(def_x, int) and 0 <= def_x <= 3840,
            "invalid_widget_x",
            "default_x must be in 0..=3840",
        )
        _require(
            isinstance(def_y, int) and 0 <= def_y <= 2160,
            "invalid_widget_y",
            "default_y must be in 0..=2160",
        )
        _require(
            isinstance(def_w, int) and 32 <= def_w <= 3840,
            "invalid_widget_width",
            "default_width must be in 32..=3840",
        )
        _require(
            isinstance(def_h, int) and 32 <= def_h <= 2160,
            "invalid_widget_height",
            "default_height must be in 32..=2160",
        )
        _require(
            isinstance(def_z, int) and -1000 <= def_z <= 1000,
            "invalid_widget_z_index",
            "default_z_index must be in -1000..=1000",
        )

        props_schema = entry.get("props_schema", {})
        _require(
            isinstance(props_schema, dict),
            "invalid_widget_props_schema",
            "props_schema must be an object",
        )

        widgets.append(
            OverlayWidgetDeclaration(
                widget_id=widget_id,
                display_name=display_name.strip(),
                description=description,
                category=category,
                output_kind=output_kind,
                surface_id=surface_id,
                allow_standalone_output=allow_standalone,
                default_x=def_x,
                default_y=def_y,
                default_width=def_w,
                default_height=def_h,
                default_z_index=def_z,
                props_schema=props_schema,
            )
        )
    return tuple(widgets)


def _parse_consumes(
    raw_rules: list[dict[str, Any]],
    *,
    known_custom_platforms: frozenset[str],
    allow_wildcard: bool,
) -> tuple[ConsumeRule, ...]:
    """Validate and build every `consumes` rule of a `process` stage."""
    rules: list[ConsumeRule] = []
    for rule in raw_rules:
        platform = rule.get("platform", "")
        event_types = rule.get("event_types", [])
        _require(bool(platform), "missing_field", "consumes[].platform is required")
        _require(bool(event_types), "missing_field", "consumes[].event_types must be non-empty")
        if platform.startswith("custom:"):
            name = platform.removeprefix("custom:")
            _require(
                name in known_custom_platforms,
                "unknown_consumes_platform",
                f"{platform!r} is not registered for this tenant",
            )
        elif platform == "*":
            _require(
                allow_wildcard,
                "wildcard_consumes_not_allowed",
                "allow_wildcard_consumes is false for this tenant",
            )
        for event_type in event_types:
            if event_type == "**" or "**" in event_type.split("."):
                _require(
                    allow_wildcard,
                    "wildcard_consumes_not_allowed",
                    f"{event_type!r} requires allow_wildcard_consumes",
                )
        rules.append(
            ConsumeRule(
                platform=platform,
                source_id=rule.get("source_id"),
                event_types=tuple(event_types),
                filters=dict(rule.get("filters") or {}),
            )
        )
    return tuple(rules)


_MAX_JUSTIFICATION_LEN = 280
_MAX_OVERLAY_DURATION_S = 30
_MAX_REPUTATION_DELTA = 5
#: Mirrors `core/bundle_host_reputation/src/scale.rs` `MODERATION_CAP`.
_MAX_MODERATION_DELTA = 200
#: Mirrors the Rust catalog's `economy.wager`/`economy.transfer`
#: `per_call_abs_max` (`core/bundle_capability_gate/src/permission.rs`); the
#: gate re-clamps a declared bound to it, this is the approval-time check.
_MAX_ECONOMY_AMOUNT = 1_000
#: Declared per-call bound param name per money-moving economy permission.
_ECONOMY_BOUND_PARAM = {
    "economy.wager": "max_bet",
    "economy.transfer": "max_amount",
    "economy.credit": "max_amount",
    "economy.debit": "max_amount",
}
#: Elevated app-caller economy permissions and the admin-tunable host caps their
#: grant `params` may carry (`core/bundle_host_economy`'s `ElevatedCaps`): the
#: per-call maximum, the per-app daily total and the per-target-member daily
#: total. Ceilings mirror `bundle_host_economy::ELEVATED_*_CEILING`.
_ECONOMY_ELEVATED_IDS = ("economy.transfer_from", "economy.app_mint")
_ECONOMY_ELEVATED_CAP_PARAMS = {
    "max_per_op": 10_000,
    "max_per_day": 100_000,
    "max_per_target_per_day": 50_000,
}
_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_.]*$")


def parse_permission_declarations(
    raw_entries: list[dict[str, Any]],
) -> tuple[PermissionDeclaration, ...]:
    """Validate+build every structured `permissions:` entry (spec Sec2.1/2.2/2.3).

    The catalog is closed (`unknown_permission` on anything `resolve_risk`
    doesn't recognize); every `dangerous`-risk entry requires a non-empty
    `justification` (Sec2.3); `storage.tables` requires `params.schema` and
    vice versa (Sec2.3's mutual-requirement rule); `overlay.media` requires
    a non-empty `allowed_hosts` and a `max_duration_seconds` within the
    catalog ceiling unless it declares `params: {mode: data}` (data-only
    envelopes, no media -- any other param is then rejected);
    `reputation.*.write` bounds `delta_min`/`delta_max` within
    `|delta| <= 5` and validates every `reason_codes` entry;
    `economy.wager`/`economy.transfer` (issue #714) each require their own
    declared per-call bound (`params.max_bet` / `params.max_amount`) as an
    integer in `1..=1000`, and reject the other permission's bound param.
    `interaction.pii.receive` (raw PII in form/modal/interaction inputs,
    DEFAULT NO/`dangerous`) takes no special `params` -- like any other
    dangerous, non-parameterized catalog entry it only needs the
    justification above; the host's default-filter behavior when it is
    NOT granted is enforced at delivery time, not at manifest-parse time.
    """
    declarations: list[PermissionDeclaration] = []
    for entry in raw_entries:
        permission_id = entry.get("id", "")
        _require(
            not is_access_grant_id(str(permission_id)),
            "use_storage_access_block"
            if str(permission_id).startswith("storage.")
            else "use_table_access_block",
            f"{permission_id!r}: declare it via the table_access / storage_access block",
        )
        risk = resolve_risk(permission_id)
        _require(risk is not None, "unknown_permission", f"{permission_id!r}")
        assert risk is not None  # nosec B101 -- _require already raised above otherwise

        justification = entry.get("justification", "")
        _require(
            0 < len(justification) <= _MAX_JUSTIFICATION_LEN,
            "missing_justification",
            f"{permission_id!r} requires justification (1-{_MAX_JUSTIFICATION_LEN} chars)",
        )

        params = dict(entry.get("params") or {})

        if permission_id.startswith(NET_HTTP_PREFIXES):
            methods = params.get("methods")
            _require(
                isinstance(methods, list) and bool(methods) and set(methods) <= _ALLOWED_METHODS,
                "invalid_net_http_method",
                f"{permission_id!r} params.methods must be a non-empty subset of "
                f"{sorted(_ALLOWED_METHODS)}, got {methods!r}",
            )
            if permission_id.startswith(NET_HTTP_IP_PREFIXES):
                logger.warning(
                    "bundle manifest declares an IP-literal outbound permission %r -- "
                    "prefer net.http.fqdn:<host> where a stable hostname is available; "
                    "net.http.public-ip/private-ip are dangerous-risk and require explicit "
                    "per-tenant/community re-consent",
                    permission_id,
                )
        elif "methods" in params:
            _require(
                False,
                "invalid_net_http_method",
                "params.methods is only valid for a net.http.fqdn/public-ip/private-ip permission",
            )

        if permission_id == "storage.tables":
            _require(
                bool(params.get("schema")),
                "storage_tables_requires_schema",
                "storage.tables requires params.schema",
            )
        elif "schema" in params:
            _require(
                False,
                "storage_tables_requires_schema",
                "params.schema is only valid for storage.tables",
            )

        if permission_id == "overlay.media" and params.get("mode") == "data":
            # Data-only mode: the bundle pushes overlay envelopes (overlay/SCHEMA.md
            # `{extra: envelope}`) and never references external media, so any
            # media-mode param is a contradiction -- reject loudly.
            _require(
                set(params) == {"mode"},
                "invalid_overlay_data_mode",
                "overlay.media mode=data forbids params other than mode "
                f"(got {sorted(set(params) - {'mode'})})",
            )
        elif permission_id == "overlay.media":
            _require(
                params.get("mode", "media") == "media",
                "invalid_overlay_mode",
                f"overlay.media mode must be 'media' or 'data', got {params.get('mode')!r}",
            )
            allowed_hosts = params.get("allowed_hosts") or []
            _require(
                bool(allowed_hosts), "invalid_overlay_hosts", "overlay.media requires allowed_hosts"
            )
            for host in allowed_hosts:
                _require(
                    is_valid_egress_host(host, allow_wildcard=False),
                    "invalid_overlay_hosts",
                    f"{host!r} is not a valid, non-wildcard host",
                )
            max_duration = int(params.get("max_duration_seconds", 0))
            _require(
                0 < max_duration <= _MAX_OVERLAY_DURATION_S,
                "invalid_overlay_duration",
                f"max_duration_seconds={max_duration}",
            )

        if permission_id in ("reputation.community.write", "reputation.tenant.write"):
            delta_min = int(params.get("delta_min", 0))
            delta_max = int(params.get("delta_max", 0))
            _require(
                -_MAX_REPUTATION_DELTA <= delta_min <= 0 <= delta_max <= _MAX_REPUTATION_DELTA,
                "delta_out_of_bounds",
                f"delta_min={delta_min} delta_max={delta_max}",
            )
            reason_codes = params.get("reason_codes") or []
            _require(bool(reason_codes), "missing_reason_codes", f"{permission_id!r}")
            for code in reason_codes:
                _require(bool(_REASON_CODE_RE.match(code)), "invalid_reason_code", f"{code!r}")

        if permission_id == "reputation.moderation.write":
            delta_min = int(params.get("delta_min", 0))
            delta_max = int(params.get("delta_max", 0))
            _require(
                -_MAX_MODERATION_DELTA <= delta_min <= 0 <= delta_max <= _MAX_MODERATION_DELTA,
                "delta_out_of_bounds",
                f"delta_min={delta_min} delta_max={delta_max}",
            )

        if permission_id in _ECONOMY_BOUND_PARAM:
            bound_param = _ECONOMY_BOUND_PARAM[permission_id]
            declared = params.get(bound_param)
            _require(
                isinstance(declared, int)
                and not isinstance(declared, bool)
                and 1 <= declared <= _MAX_ECONOMY_AMOUNT,
                "invalid_economy_bound",
                f"{permission_id!r} requires params.{bound_param} as an integer in "
                f"1..={_MAX_ECONOMY_AMOUNT}, got {declared!r}",
            )
        if permission_id in _ECONOMY_ELEVATED_IDS:
            unknown = set(params) - set(_ECONOMY_ELEVATED_CAP_PARAMS)
            _require(
                not unknown,
                "invalid_economy_bound",
                f"{permission_id!r} params may only be {sorted(_ECONOMY_ELEVATED_CAP_PARAMS)}, "
                f"got {sorted(unknown)}",
            )
            for cap_param, ceiling in _ECONOMY_ELEVATED_CAP_PARAMS.items():
                if cap_param in params:
                    value = params[cap_param]
                    _require(
                        isinstance(value, int)
                        and not isinstance(value, bool)
                        and 1 <= value <= ceiling,
                        "invalid_economy_bound",
                        f"{permission_id!r} params.{cap_param} must be an integer in "
                        f"1..={ceiling}, got {value!r}",
                    )
        # A bound param is only valid on the permissions that declare it.
        for other_param in set(_ECONOMY_BOUND_PARAM.values()):
            if other_param in params and _ECONOMY_BOUND_PARAM.get(permission_id) != other_param:
                owners = sorted(i for i, p in _ECONOMY_BOUND_PARAM.items() if p == other_param)
                _require(
                    False,
                    "invalid_economy_bound",
                    f"params.{other_param} is only valid for {' / '.join(owners)}",
                )

        declarations.append(
            PermissionDeclaration(
                id=permission_id, risk=risk, justification=justification, params=params
            )
        )
    return tuple(declarations)


def parse_bundle_manifest_v2(
    raw: dict[str, Any],
    *,
    known_custom_platforms: frozenset[str],
    allow_wildcard_consumes: bool,
    allow_prebuilt: bool,
    trusted_source: bool = False,
) -> BundleManifestV2:
    """Parse+validate `raw` (a `yaml.safe_load`-d manifest); `ManifestV2Error` on failure.

    `trusted_source` is the SERVER-SIDE decision that the caller is a trusted
    install path (core seeder / platform admin); it alone authorizes
    `kind: service` and `exported_tools`. Fail-closed default False -- nothing
    the manifest says about itself (provider, app_id, module) confers it.
    """
    for key in (
        "schema_version",
        "app_id",
        "name",
        "version",
        "module",
        "provider",
        "language",
        "artifact",
        "stages",
    ):
        _require(key in raw, "missing_field", f"{key} is required")

    _require(
        raw["schema_version"] == 2,
        "unsupported_schema_version",
        f"got {raw['schema_version']!r}, expected 2",
    )
    _require(
        bool(_SEMVER_RE.match(raw["version"])),
        "bad_semver",
        f"{raw['version']!r} is not valid SemVer 2.0.0",
    )
    _require(
        is_valid_app_id(raw["app_id"]),
        "not_namespaced",
        f"{raw['app_id']!r} is not a valid app_id",
    )
    feature = raw.get("feature")
    if feature is None:
        feature = raw["app_id"].rsplit(".", 1)[0]
    _require(
        isinstance(feature, str)
        and len(feature) <= _FEATURE_MAX_LEN
        and bool(_FEATURE_RE.match(feature)),
        "not_namespaced",
        f"{feature!r} is not a valid feature id",
    )
    _require(
        raw["module"] in KNOWN_MODULES,
        "unknown_module",
        f"{raw['module']!r} is not a KNOWN_MODULES entry",
    )
    _require(
        raw["provider"] in {"builtin", "thirdparty"}, "invalid_provider", f"{raw['provider']!r}"
    )
    _require(raw["language"] in _ALLOWED_LANGUAGES, "unsupported_language", f"{raw['language']!r}")
    _require(raw["artifact"] in {"source", "prebuilt"}, "invalid_provider", f"{raw['artifact']!r}")
    if raw["language"] == "other":
        _require(
            raw["artifact"] == "prebuilt",
            "unsupported_language",
            "language 'other' requires artifact: prebuilt",
        )
    if raw["artifact"] == "prebuilt":
        _require(allow_prebuilt, "prebuilt_not_allowed", "bundles.allow_prebuilt is false")

    # Attribution/marketplace metadata (optional for a first-party
    # `builtin` bundle; mandatory for a `thirdparty` -- i.e. vendor --
    # bundle, per house supply-chain policy: a vendor port must be
    # credited and its license terms known before it is ever onboarded).
    is_vendor_bundle = raw["provider"] == "thirdparty"
    # `author` is required for EVERY bundle (not just vendor ones) and is normalized to its
    # canonical form (`github:<handle>` or a plain name); see flask_core.bundle_author.
    try:
        author = canonical_author(raw.get("author"))
    except AuthorError as exc:
        raise ManifestV2Error(exc.code, str(exc)) from exc
    license_id = raw.get("license")
    _require(
        bool(license_id) or not is_vendor_bundle,
        "vendor_license_required",
        "license is required for provider: thirdparty (vendor) bundles",
    )
    requires_review = False
    if license_id:
        _require(
            is_known_spdx(license_id),
            "unknown_spdx_license",
            f"{license_id!r} is not an allowlisted SPDX identifier",
        )
        requires_review = license_requires_review(license_id)

    source_url = raw.get("source_url")
    if source_url is not None:
        _require(
            is_https_url(source_url),
            "invalid_source_url",
            f"{source_url!r} must be an https:// URL",
        )

    homepage_url = raw.get("homepage_url")
    if homepage_url is not None:
        _require(
            is_https_url(homepage_url),
            "invalid_homepage_url",
            f"{homepage_url!r} must be an https:// URL",
        )

    alternative_to = tuple(raw.get("alternative_to") or [])
    for entry in alternative_to:
        _require(valid_alternative_to_entry(entry), "invalid_alternative_to", f"{entry!r}")

    notice = raw.get("notice")
    if notice is not None:
        _require(
            valid_notice(notice), "invalid_notice", "notice must be non-empty and <=10000 chars"
        )

    category = raw.get("category")
    if category is not None:
        _require(
            category in MARKETPLACE_CATEGORIES,
            "invalid_category",
            f"{category!r} is not one of {sorted(MARKETPLACE_CATEGORIES)}",
        )

    collection = raw.get("collection")
    if collection is not None:
        _require(
            isinstance(collection, str) and valid_collection_slug(collection),
            "invalid_collection",
            f"{collection!r} is not a lowercase kebab-case slug",
        )
    problem = collection_attribution_problem(collection, license_id, raw.get("notice"))
    _require(problem is None, "collection_attribution_required", problem or "")

    stages = raw["stages"]
    # An empty `stages` is legal ONLY for a trusted `kind: service` (an inbound-only platform
    # connector runs no pluggable process/action stage) -- enforced after `kind` is resolved.
    _require(
        "ingest" not in stages, "ingest_not_pluggable", "ingest is fixed code, not bundle-pluggable"
    )
    for stage_name in stages:
        _require(stage_name in _ALLOWED_STAGES, "unknown_surface", f"{stage_name!r}")

    consumes: tuple[ConsumeRule, ...] = ()
    if "process" in stages:
        process_consumes = stages["process"].get("consumes") or []
        _require(
            bool(process_consumes), "consumes_required", "a process stage must declare consumes"
        )
        consumes = _parse_consumes(
            process_consumes,
            known_custom_platforms=known_custom_platforms,
            allow_wildcard=allow_wildcard_consumes,
        )
    if "action" in stages:
        _require(
            not stages["action"].get("consumes"),
            "consumes_on_action_stage",
            "an action stage must not declare consumes",
        )

    supported_platforms = _parse_supported_platforms(
        raw.get("supported_platforms"), known_custom_platforms=known_custom_platforms
    )
    if supported_platforms is not None:
        for rule in consumes:
            _require(
                rule.platform in supported_platforms,
                "consumes_platform_unsupported",
                f"consumes platform {rule.platform!r} is not in supported_platforms",
            )

    command_declarations = parse_command_declarations(
        raw.get("commands"),
        known_custom_platforms=known_custom_platforms,
        supported_platforms=supported_platforms,
    )

    egress_rules: list[EgressRule] = []
    for entry in raw.get("egress") or []:
        host = entry.get("host", "")
        _require(
            bool(_EGRESS_HOST_RE.match(host)) and "://" not in host,
            "invalid_egress_host",
            f"{host!r}",
        )
        methods = tuple(entry.get("methods") or sorted(_ALLOWED_METHODS))
        _require(set(methods) <= _ALLOWED_METHODS, "invalid_egress_method", f"{methods!r}")
        egress_rules.append(EgressRule(host=host, methods=methods))

    tables: list[str] = []
    for table in (raw.get("data") or {}).get("tables") or []:
        _require(bool(_TABLE_RE.match(table)), "invalid_data_table", f"{table!r}")
        _require(
            table not in _RESERVED_TABLES,
            "reserved_data_table",
            f"{table!r} is a reserved identity table",
        )
        tables.append(table)

    permission_entries = raw.get("permissions") or []
    # Back-compat: a pre-existing bare string-list `permissions: [...]`
    # (the dead, never-enforced shape, spec Sec2.4) parses to zero
    # structured declarations rather than erroring -- only dict entries
    # (the new, real schema) are validated against the catalog.
    permission_declarations = parse_permission_declarations(
        [e for e in permission_entries if isinstance(e, dict)]
    )

    raw_limits = raw.get("limits") or {}
    timeout_ms = int(raw_limits.get("timeout_ms", 2000))
    memory_mb = int(raw_limits.get("memory_mb", 64))
    egress_rps = int(raw_limits.get("egress_rps", 10))
    _require(50 <= timeout_ms <= _MAX_TIMEOUT_MS, "limit_out_of_range", f"timeout_ms={timeout_ms}")
    _require(8 <= memory_mb <= _MAX_MEMORY_MB, "limit_out_of_range", f"memory_mb={memory_mb}")
    _require(1 <= egress_rps <= _MAX_EGRESS_RPS, "limit_out_of_range", f"egress_rps={egress_rps}")

    raw_kind = raw.get("kind")
    _require(
        raw_kind is None or raw_kind in _VALID_KINDS,
        "invalid_kind",
        f"kind must be one of {_VALID_KINDS}, got {raw_kind!r}",
    )
    if raw_kind == "service":
        _require(
            trusted_source,
            "untrusted_service_kind",
            "kind: service may only be declared via a trusted install path",
        )
    _require(
        bool(stages) or raw_kind == "service",
        "no_stages_declared",
        "stages must be non-empty (only a trusted kind: service may declare none)",
    )
    kind = raw_kind or _infer_kind(raw["app_id"], raw["module"])

    exported_tools = parse_exported_tools(raw.get("exported_tools"))
    _require(
        not exported_tools or kind == "service",
        "app_cannot_export_tools",
        "only a kind: service bundle may declare exported_tools",
    )
    _require(
        not exported_tools or trusted_source,
        "untrusted_service_kind",
        "exported_tools may only be declared via a trusted install path",
    )

    requested_tools = parse_requested_tools(raw.get("requested_tools"), own_app_id=raw["app_id"])
    check_legacy_config_schema(raw)
    community_config_schema = parse_config_schema(raw.get("community_config_schema"))
    admin_tools = parse_admin_tools(raw.get("admin_tools"), own_app_id=raw["app_id"])
    _check_admin_tools_declared(
        admin_tools, own_app_id=raw["app_id"], exported=exported_tools, requested=requested_tools
    )
    user_tools = parse_user_tools(raw.get("user_tools"), own_app_id=raw["app_id"])
    _check_user_tools_declared(
        user_tools, own_app_id=raw["app_id"], exported=exported_tools, requested=requested_tools
    )
    user_page = parse_user_page(raw.get("user_page"))
    presentation_stage = stages.get("presentation")
    _require(
        presentation_stage is None or isinstance(presentation_stage, dict),
        "invalid_stage",
        "stages.presentation must be a mapping",
    )
    overlay_widgets = parse_presentation_widgets(presentation_stage, raw["app_id"])
    declared_ids = {d.id for d in permission_declarations}
    permission_declarations = permission_declarations + tuple(
        d for d in requested_tool_declarations(requested_tools) if d.id not in declared_ids
    )

    try:
        table_access = parse_table_access(raw.get("table_access"))
    except TableAccessError as exc:
        raise ManifestV2Error(exc.reason, exc.detail) from exc
    _require(
        not table_access or kind != "service",
        "table_access_app_only",
        "table_access is for app bundles; a service bundle exposes platform behaviour as tools",
    )
    declared_ids = {d.id for d in permission_declarations}
    permission_declarations = permission_declarations + tuple(
        PermissionDeclaration(id=pid, risk="dangerous", justification=req.reason)
        for req in table_access
        for pid in table_access_permission_ids((req,))
        if pid not in declared_ids
    )

    try:
        storage_access = parse_storage_access(
            raw.get("storage_access"), own_app_id=str(raw.get("app_id", ""))
        )
    except StorageAccessError as exc:
        raise ManifestV2Error(exc.reason, exc.detail) from exc
    declared_ids = {d.id for d in permission_declarations}
    permission_declarations = permission_declarations + tuple(
        PermissionDeclaration(id=pid, risk="dangerous", justification=req.reason)
        for req in storage_access
        for pid in storage_access_permission_ids((req,))
        if pid not in declared_ids
    )

    schedule = parse_schedule(raw.get("schedule"))
    _require(
        schedule is None or scheduled_consume_rule_ok(raw["app_id"], consumes),
        "schedule_requires_hub_consume",
        f"a scheduled bundle must consume {SCHEDULE_PLATFORM}/{SCHEDULE_EVENT_TYPE} "
        f"with source_id absent or {app_id_slug(raw['app_id'])!r}",
    )

    return BundleManifestV2(
        schema_version=raw["schema_version"],
        app_id=raw["app_id"],
        name=raw["name"],
        version=raw["version"],
        feature=feature,
        module=raw["module"],
        provider=raw["provider"],
        language=raw["language"],
        artifact=raw["artifact"],
        execution_model=raw.get("execution_model", "native"),
        is_default=bool(raw.get("is_default", False)),
        stages=stages,
        egress=tuple(egress_rules),
        data_tables=tuple(tables),
        limits=Limits(timeout_ms=timeout_ms, memory_mb=memory_mb, egress_rps=egress_rps),
        permissions=tuple(e for e in permission_entries if isinstance(e, str)),
        permission_declarations=permission_declarations,
        routes_to=tuple(raw.get("routes_to") or []),
        consumes=consumes,
        author=author,
        license=license_id,
        license_requires_review=requires_review,
        source_url=source_url,
        alternative_to=alternative_to,
        homepage_url=homepage_url,
        notice=notice,
        category=category,
        collection=collection,
        supported_platforms=supported_platforms,
        command_declarations=command_declarations,
        kind=kind,
        exported_tools=exported_tools,
        requested_tools=requested_tools,
        trusted_source=trusted_source,
        table_access=table_access,
        storage_access=storage_access,
        schedule=schedule,
        community_config_schema=community_config_schema,
        admin_tools=admin_tools,
        overlay_widgets=overlay_widgets,
        user_tools=user_tools,
        user_page=user_page,
    )
