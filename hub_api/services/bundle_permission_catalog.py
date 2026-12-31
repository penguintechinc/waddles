"""The Android-style permission catalog (spec Sec1) -- stable ids, risk, family ids.

`docs/superpowers/specs/2026-09-28-bundle-permissions-and-capability-gate.md`
Sec1: every permission has a stable id and a risk level (`normal` shown but
never blocked on; `dangerous` requires an explicit per-id reviewer
acknowledgement at every tier that sees it for the first time, Sec3.1/3.3).
This module is the single source of truth both `bundle_manifest_v2.py`
(manifest-parse-time validation) and `bundle_permission_service.py`
(consent-flow validation) import from -- the catalog is closed, never
per-bundle-extensible (Sec2.3: "Reject an unknown permission id outright").

Outbound HTTP is three separate, separately-approvable permission families
(2026-09-28 decision), never one bare `net.http:<host>`:
`net.http.fqdn:<host>` is the preferred, `normal`-risk form; `net.http.
public-ip:<ip>` (a bare public IP, no FQDN) and `net.http.private-ip:
<ip|cidr>` are both `dangerous` -- highlighted on every consent screen the
same as any other dangerous permission. Loopback, link-local/metadata, and
this cluster's own pod/service/node CIDRs are unconditionally denied for
both IP families regardless of consent -- a bundle can never grant itself
egress to the platform's own infrastructure.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
from typing import Literal

from services.bundle_app_id import APP_ID_PATTERN
from services.bundle_app_id import CORE_NAMESPACE_PREFIX as _CORE_NAMESPACE_PREFIX
from services.bundle_storage_access import (
    STORAGE_OPS,
    is_storage_access_id,
    parse_storage_access_id,
)
from services.bundle_table_access import (
    TABLE_ACCESS_OPS,
    TABLE_ACCESS_PREFIX,
    is_table_access_id,
    parse_table_access_id,
)

logger = logging.getLogger(__name__)

Risk = Literal["normal", "dangerous"]

IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

#: No `net.http.private-ip` grant may be coarser than this -- a /8 would
#: hand a bundle the whole RFC1918 `10.0.0.0/8` block; /16 is the widest
#: block an operator should ever need to hand a single bundle (justification
#: required on every entry regardless, Sec2.3).
_MAX_PRIVATE_PREFIX_V4 = 16
_MAX_PRIVATE_PREFIX_V6 = 64

_ALWAYS_DENIED_STATIC: tuple[IpNetwork, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),  # loopback
    ipaddress.ip_network("::1/128"),  # loopback (v6)
    ipaddress.ip_network("169.254.0.0/16"),  # link-local, incl. 169.254.169.254 cloud metadata
    ipaddress.ip_network("fe80::/10"),  # link-local (v6)
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IMDSv2 (v6) -- outside fe80::/10
)


def _cluster_deny_networks() -> tuple[IpNetwork, ...]:
    """This cluster's own pod/service/node CIDRs -- env-configured, never hardcoded.

    Sourced from `CLUSTER_POD_CIDR`/`CLUSTER_SERVICE_CIDR`/`CLUSTER_NODE_CIDR`
    (comma-separated within each) since these differ per deployment; a
    bundle must never be able to grant itself egress to the platform's own
    infrastructure even via an otherwise-valid `net.http.private-ip` entry.
    """
    raw = ",".join(
        v
        for v in (
            os.environ.get("CLUSTER_POD_CIDR", ""),
            os.environ.get("CLUSTER_SERVICE_CIDR", ""),
            os.environ.get("CLUSTER_NODE_CIDR", ""),
        )
        if v
    )
    networks: list[IpNetwork] = []
    for cidr in raw.split(","):
        cidr = cidr.strip()
        if not cidr:
            continue
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _overlaps_always_denied(network: IpNetwork) -> bool:
    """`True` iff `network` overlaps loopback, link-local/metadata, or a cluster CIDR."""
    for denied in (*_ALWAYS_DENIED_STATIC, *_cluster_deny_networks()):
        if network.version == denied.version and network.overlaps(denied):
            return True
    return False


#: Static (non-parameterized) catalog ids -> risk level. Every id in Sec1's
#: table that is NOT one of the `<family>:<param>` shapes below.
STATIC_PERMISSIONS: dict[str, Risk] = {
    "storage.kv": "normal",
    "storage.tables": "normal",
    "storage.objects.read": "normal",
    "storage.objects.write": "normal",
    "overlay.media": "dangerous",
    #: Control plane of svc-streaming's WebRTC rooms/SFU (`webrtc` host capability):
    #: create/close rooms, mint short-lived room join tokens, route tracks. `dangerous`:
    #: it opens real-time media ingress/egress and mints credentials. Host wiring
    #: (gate PermissionFamily + stage forwarding) is separate work -- see the webrtc
    #: service bundle PR ("Needs from host seams (S0)").
    "webrtc.control": "dangerous",
    #: Read-only subscribe to svc-streaming-rust's stream-lifecycle hooks
    #: (`on-start`/`on-stop`/`on-segment`/`on-recording-ready`,
    #: `wit/waddle-bundle/stage.wit`'s `streaming-lifecycle` export,
    #: issue #456). `normal`: no outbound call, no write capability of its
    #: own -- the bundle only receives host-pushed stream metadata (stream
    #: id, platform, segment/recording URLs). Host wiring (actually linking
    #: the export, enforcing the grant) is deferred past this catalog entry.
    "streaming.lifecycle.subscribe": "normal",
    "ai.generate": "dangerous",
    #: Image generation via the community's own BYOK provider key; Professional+ tier
    #: enforced host-side (2026-11-06 harness-media-generation spec). Spends the key owner's money.
    "media.generate": "dangerous",
    #: Raw PII (not just a tenant-tokenized UUID) embedded in a form/modal/
    #: interaction input the bundle receives -- e.g. a free-text field the
    #: user typed a name/email/phone into. DEFAULT NO, `dangerous`: without
    #: this permission granted, the host filters PII out of interaction
    #: inputs before they ever reach the bundle (best-effort filtering --
    #: the host-side filter implementation is separate work, not this
    #: catalog entry). Subject to the instance-wide deny policy like any
    #: other permission (`_reject_instance_denied` in `bundle_permissions.py`).
    "interaction.pii.receive": "dangerous",
    "users.profile.read": "normal",
    "telemetry.logs": "normal",
    "telemetry.metrics": "normal",
    "reputation.read": "normal",
    "reputation.community.write": "dangerous",
    "reputation.tenant.write": "dangerous",
    #: ADMIN-only absolute score override (bundle-MCP-tools P5): sets a
    #: member's community score outright, outside the capped-delta quota
    #: (`core/bundle_capability_gate`'s `reputation.community.admin`).
    #: `dangerous` -- an admin must explicitly approve the grant.
    "reputation.community.admin": "dangerous",
    #: Core-only reputation families mirrored from `core/bundle_capability_gate`
    #: (the host refuses non-`penguintechinc.waddles.` apps): own/admin ledger page, the
    #: tenant aggregate + auto-ban policy, and MODERATION-class deltas (cap 200).
    "reputation.history.read": "normal",
    "reputation.tenant.read": "normal",
    "reputation.moderation.write": "dangerous",
    #: Per-action grant mirrored from `core/bundle_capability_gate`: lets a bundle's CONFIRMED
    #: platform `mod.unban` lift the matching Waddles floor/soft ban in its own community (core
    #: moderation bundles on svc_action's explicit allowlist hold it implicitly).
    "reputation.floor_ban.lift": "dangerous",
    #: Shared community currency (issue #714), `core/bundle_capability_gate`'s
    #: `economy.*` families. `read` = balance/leaderboard; `wager` = atomic
    #: stake-debit/payout-credit (+ `max-bet`); `transfer` = member-to-member.
    #: The two money-moving ids are `dangerous` and carry their own amount
    #: ceilings (a separate quota family from reputation's point caps).
    "economy.read": "normal",
    "economy.wager": "dangerous",
    "economy.transfer": "dangerous",
    #: Compound host-cap ops (P4 Task 1), `core/bundle_capability_gate`'s
    #: `economy.credit`/`debit`/`admin_adjust`/`pot.pay` families. `credit` =
    #: MINT (credit/batch-credit/exchange; mint-capped per call, per day and by
    #: the community supply ceiling); `debit` = spend/burn of the actor's own
    #: balance; `admin_adjust` = privileged set/delta of any member's balance;
    #: `pot.pay` = multi-winner payout from the community pot. All `dangerous`.
    "economy.credit": "dangerous",
    "economy.debit": "dangerous",
    "economy.admin_adjust": "dangerous",
    "economy.pot.pay": "dangerous",
    #: ELEVATED app-caller primitives of the economy SERVICE bundle
    #: (`core/bundle_capability_gate`'s `economy.transfer_from` /
    #: `economy.app_mint`). The grant that matters is the CALLING app's: an app
    #: needs `transfer_from` to move/burn a NON-actor member's funds and
    #: `app_mint` to create/set currency through the service. `dangerous` ->
    #: bold-red per-app community-admin approval, recorded with the approver;
    #: the grant `params` carry the admin-set host caps (see
    #: `bundle_manifest_v2._ECONOMY_ELEVATED_CAP_PARAMS`).
    "economy.transfer_from": "dangerous",
    "economy.app_mint": "dangerous",
    #: Resolves the invocation's triggering actor (and an @mention target the
    #: triggering message carried) to the community `user_uuid` that
    #: `economy.*`/`reputation.*` name their targets by -- UUID-only, never a
    #: platform id/handle/name (`core/bundle_capability_gate`'s
    #: `identity.resolve`). `normal`: it exposes nothing a bundle does not
    #: already hold (the `{user:<uuid>}` placeholder), grants no write, and is
    #: rate limited; the host fails closed on unlinked/non-member/ambiguous.
    "identity.resolve": "normal",
    #: Gates the connector world's `identity.lookup` -- the one capability that
    #: returns raw PII (handle, display name) to a guest
    #: (`core/bundle_capability_gate`'s `connector.pii.read`). `dangerous`;
    #: global-approved and first-party-core-only: the executor refuses to link
    #: it for a non-`penguintechinc.waddles.` app_id, and a vendor namespace can never
    #: carry a core app_id (`vendor_bundle_authz.enforce_vendor_namespace`).
    "connector.pii.read": "dangerous",
    "flags.read": "normal",
    "platform.scheduled": "normal",
    "platform.context": "normal",
    "platform.clock": "normal",
    "platform.log": "normal",
    #: Host-mediated game-server network access (`gameserver-net` WIT
    #: interface: rcon-open / tcp-open / udp-exchange). `dangerous`, global-admin
    #: approved, first-party-core only. The guest names an admin-registered
    #: connection by UUID; the host resolves address + RCON password, runs the
    #: SSRF guard on the resolved IP, and never returns either to the guest.
    "gameserver.net": "dangerous",
    #: Host-mediated translation backend (`translate-backend` WIT interface:
    #: in-cluster LibreTranslate translate/detect and opt-in TranslateGemma LLM
    #: refinement). `dangerous`, global-admin approved, first-party-core only:
    #: endpoints and credentials remain host-configured and never enter the guest.
    "translate.backend": "dangerous",
}

#: Compiled-in relay providers `chat.send:<platform>`/`moderation.<platform>`
#: may name -- mirrors `bundle_manifest_v2`'s own provider allowlist scope
#: (kept independent here so this module has no import-cycle onto it).
RELAY_PROVIDERS = frozenset({"twitch", "discord", "kick", "youtube", "slack", "mattermost"})

_HOST_RE = re.compile(
    r"^(\*\.)?[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_CHAT_SEND_RE = re.compile(r"^chat\.send:(?P<platform>[a-z0-9_-]+)$")
_CHAT_DELETE_RE = re.compile(r"^chat\.delete:(?P<platform>[a-z0-9_-]+)$")
_DM_SEND_RE = re.compile(r"^dm\.send:(?P<platform>[a-z0-9_-]+)$")
_MODERATION_RE = re.compile(r"^moderation\.(?P<platform>[a-z0-9_-]+)$")
#: Platform-op families (`<family>:<platform>`) added for the v3.0 op seams, with their risk --
#: mirrors Rust `permission.rs` (`MessageEdit`, `MessageReaction`, `CommandsRegister`,
#: `EventsubManage`, `InteractionRespond`). Keep the two in sync.
PLATFORM_OP_FAMILIES: dict[str, Risk] = {
    "message.edit": "dangerous",
    "chat.clear": "dangerous",
    "webhook.manage": "dangerous",
    "message.reaction": "normal",
    "commands.register": "dangerous",
    "eventsub.manage": "dangerous",
    "interaction.respond": "normal",
}
_PLATFORM_OP_RE = re.compile(
    r"^(?P<family>message\.edit|chat\.clear|webhook\.manage|message\.reaction"
    r"|commands\.register|eventsub\.manage|interaction\.respond)"
    r":(?P<platform>[a-z0-9_-]+)$"
)
# `tool.call:<target_app_id>:<tool>` -- mirrors Rust `permission.rs`
# (`validate_tool_target` / `validate_tool_name`) and the one app-id grammar in
# `bundle_app_id` (`APP_ID_PATTERN`: segments `[a-z0-9][a-z0-9-]*`, no `_`) / `_TOOL_NAME_RE`.
# Matched with `.fullmatch` (no `$`, which would accept a trailing newline); `:` can't appear
# in a segment so the split is unambiguous.
_TOOL_CALL_RE = re.compile(
    rf"tool\.call:(?P<target>{APP_ID_PATTERN})" r":(?P<tool>[a-z][a-z0-9_.]{0,63})"
)
_NET_HTTP_FQDN_RE = re.compile(r"^net\.http\.fqdn:(?P<host>.+)$")
_NET_HTTP_PUBLIC_IP_RE = re.compile(r"^net\.http\.public-ip:(?P<ip>.+)$")
_NET_HTTP_PRIVATE_IP_RE = re.compile(r"^net\.http\.private-ip:(?P<value>.+)$")

#: Every `net.http.*` permission-id prefix, in one place -- used by
#: `bundle_manifest_v2.py` for the shared `params.methods` gate and by the
#: IP-literal advisory-warning check.
NET_HTTP_PREFIXES = ("net.http.fqdn:", "net.http.public-ip:", "net.http.private-ip:")
NET_HTTP_IP_PREFIXES = ("net.http.public-ip:", "net.http.private-ip:")


def resolve_risk(permission_id: str) -> Risk | None:
    """The risk level for `permission_id`, or `None` if it is not a catalog member at all.

    Checks the static table first, then the parameterized families.
    `chat.send:<platform>` is `normal` (Sec1); `moderation.<platform>` is
    `dangerous`. Outbound HTTP is three separate families (2026-09-28):
    `net.http.fqdn:<host>` is `normal` (the preferred form); `net.http.
    public-ip:<ip>` and `net.http.private-ip:<ip|cidr>` are both
    `dangerous` -- a bare IP with no FQDN is inherently higher-risk
    (opaque, cache-poisoning/rebinding-prone, harder to audit) whether or
    not the address itself is externally routable.
    """
    if permission_id in STATIC_PERMISSIONS:
        return STATIC_PERMISSIONS[permission_id]

    # `tool.call` is `dangerous` -- mirrors Rust `Risk::Dangerous`. Keep in sync.
    if _TOOL_CALL_RE.fullmatch(permission_id):
        return "dangerous"

    # `platform.table.<op>:<table>.<column>` -- `dangerous`, and ONLY for an
    # allowlisted triple (an off-allowlist table/column/op is not a catalog
    # member at all). Mirrors Rust `PermissionFamily::PlatformTable{Read,Write}`.
    if parse_table_access_id(permission_id) is not None:
        return "dangerous"

    # `storage.<op>:<prefix_owner>` -- cross-prefix object-storage access; dangerous.
    if parse_storage_access_id(permission_id) is not None:
        return "dangerous"

    match = _NET_HTTP_FQDN_RE.match(permission_id)
    if match and is_valid_fqdn(match.group("host")):
        return "normal"

    match = _NET_HTTP_PUBLIC_IP_RE.match(permission_id)
    if match and is_valid_public_ip(match.group("ip")):
        return "dangerous"

    match = _NET_HTTP_PRIVATE_IP_RE.match(permission_id)
    if match and is_valid_private_ip_or_cidr(match.group("value")):
        return "dangerous"

    match = _CHAT_SEND_RE.match(permission_id)
    if match and match.group("platform") in RELAY_PROVIDERS:
        return "normal"

    # `chat.delete:<platform>` (destructive moderation-class) and
    # `dm.send:<platform>` (reaches a user outside any public channel,
    # PII-adjacent) are both `dangerous` -- mirrors the Rust catalog in
    # `core/bundle_capability_gate/src/permission.rs` (provider-framework
    # Step 0, issue #719). Keep the two in sync.
    for pattern in (_CHAT_DELETE_RE, _DM_SEND_RE):
        match = pattern.match(permission_id)
        if match and match.group("platform") in RELAY_PROVIDERS:
            return "dangerous"

    match = _MODERATION_RE.match(permission_id)
    if match and match.group("platform") in RELAY_PROVIDERS:
        return "dangerous"

    match = _PLATFORM_OP_RE.match(permission_id)
    if match and match.group("platform") in RELAY_PROVIDERS:
        return PLATFORM_OP_FAMILIES[match.group("family")]

    return None


def permission_family(permission_id: str) -> str:
    """The instance-policy family key for `permission_id` -- a *type*, never one instance.

    Static ids are their own family (`storage.objects`); every
    parameterized family (`net.http.fqdn:<host>`, `net.http.public-ip:
    <ip>`, `net.http.private-ip:<ip|cidr>`, `chat.send:<platform>`,
    `moderation.<platform>`) collapses to its bare family prefix -- the
    instance policy layer (2026-09-28 decision) allows/denies a
    permission *type* instance-wide, never a single parameterized value.
    """
    for prefix in NET_HTTP_PREFIXES:
        if permission_id.startswith(prefix):
            return prefix.rstrip(":")
    if _TOOL_CALL_RE.fullmatch(permission_id):
        return "tool.call"
    if is_table_access_id(permission_id) or is_storage_access_id(permission_id):
        return permission_id.split(":", 1)[0]
    if _CHAT_SEND_RE.match(permission_id):
        return "chat.send"
    if _CHAT_DELETE_RE.match(permission_id):
        return "chat.delete"
    if _DM_SEND_RE.match(permission_id):
        return "dm.send"
    if _MODERATION_RE.match(permission_id):
        return "moderation"
    op_match = _PLATFORM_OP_RE.match(permission_id)
    if op_match:
        return op_match.group("family")
    return permission_id


def is_valid_fqdn(host: str) -> bool:
    """`True` iff `host` is a valid public hostname for `net.http.fqdn` -- no wildcard, no IP.

    Wildcards are rejected here (unlike the general egress-host grammar
    used elsewhere) because `net.http.fqdn` names exactly one allowlisted
    egress host per grant, not a pattern; an IP literal must instead use
    the dedicated `net.http.public-ip`/`net.http.private-ip` family so its
    risk is assessed as an IP, not smuggled in as a "hostname".
    """
    if not is_valid_egress_host(host, allow_wildcard=False):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError as exc:
        # Expected: a valid hostname never parses as an IP literal -- this
        # is the normal, non-error path for every genuine FQDN.
        logger.debug("is_valid_fqdn: %r is not an IP literal (%s), treating as hostname", host, exc)
        return True
    return False  # parses as a bare IP -- not a hostname


def is_valid_public_ip(value: str) -> bool:
    """`True` iff `value` is a single, globally-routable IP address (never a CIDR).

    Rejects loopback, link-local/metadata, and this cluster's own CIDRs
    even though `ip.is_global` would already exclude most of those --
    the explicit deny-list check also catches an operator-configured
    cluster CIDR that happens to use globally-routable addresses (some
    cloud CNIs assign public IPs to pod/node ranges).
    """
    try:
        ip = ipaddress.ip_address(value)
    except ValueError as exc:
        # Expected: a caller-supplied net.http.public-ip value that isn't a
        # valid IP literal is routine rejection, not a system fault.
        logger.debug("is_valid_public_ip: %r does not parse as an IP (%s)", value, exc)
        return False
    single = ipaddress.ip_network(f"{ip}/{ip.max_prefixlen}")
    if _overlaps_always_denied(single):
        return False
    return ip.is_global


def is_valid_private_ip_or_cidr(value: str) -> bool:
    """`True` iff `value` is a private IP or CIDR, never coarser than `_MAX_PRIVATE_PREFIX_V4/6`.

    Rejects loopback, link-local/metadata, and this cluster's own
    pod/service/node CIDRs unconditionally -- Sec("always denied"): a
    bundle can never grant itself egress to the platform's own
    infrastructure via this family, no matter how the request is scoped.
    """
    try:
        network = ipaddress.ip_network(value, strict=False)
    except ValueError as exc:
        # Expected: a caller-supplied net.http.private-ip value that isn't
        # a valid IP/CIDR is routine rejection, not a system fault.
        logger.debug(
            "is_valid_private_ip_or_cidr: %r does not parse as an IP/CIDR (%s)", value, exc
        )
        return False
    if _overlaps_always_denied(network):
        return False
    max_prefix = _MAX_PRIVATE_PREFIX_V4 if network.version == 4 else _MAX_PRIVATE_PREFIX_V6
    if network.prefixlen < max_prefix:
        return False
    return network.is_private


def is_valid_egress_host(host: str, *, allow_wildcard: bool = True) -> bool:
    """`True` iff `host` matches the shared egress-host grammar (`_HOST_RE`), no `://` scheme.

    `allow_wildcard=False` additionally rejects a leading `*.` label --
    used by contexts (e.g. `overlay.media.allowed_hosts`, spec Sec2.2)
    where a wildcard host is a real supply-chain risk (an iframe/overlay
    source can point anywhere under it) rather than a narrow outbound
    egress rule.
    """
    if not isinstance(host, str) or not host or "://" in host:
        return False
    if not allow_wildcard and "*" in host:
        return False
    return bool(_HOST_RE.match(host))


#: Every key `permission_family()` can return for a parameterized id -- the instance-policy
#: key space together with `STATIC_PERMISSIONS`.
PARAMETERIZED_FAMILIES: frozenset[str] = frozenset(
    {
        "net.http.fqdn",
        "net.http.public-ip",
        "net.http.private-ip",
        "chat.send",
        "chat.delete",
        "dm.send",
        "moderation",
        "tool.call",
        *PLATFORM_OP_FAMILIES,
        *(f"storage.{op}" for op in STORAGE_OPS),
        *(f"{TABLE_ACCESS_PREFIX}{op}" for op in TABLE_ACCESS_OPS),
    }
)


def is_known_policy_key(key: str) -> bool:
    """`True` iff `key` is a catalog id or a catalog family -- a valid instance-policy key.

    A typo'd or renamed key (e.g. the retired `storage.objects`) would otherwise be stored as
    a policy that silently never matches anything.
    """
    return key in STATIC_PERMISSIONS or key in PARAMETERIZED_FAMILIES


def is_known_permission(permission_id: str) -> bool:
    """`True` iff `permission_id` resolves to a risk level -- i.e. is a catalog member."""
    return resolve_risk(permission_id) is not None


def is_dangerous(permission_id: str) -> bool:
    """`True` iff `permission_id` is a catalog member AND `dangerous` risk.

    `False` for an unknown id -- callers that need to distinguish
    "unknown" from "normal" must call `resolve_risk` directly.
    """
    return resolve_risk(permission_id) == "dangerous"


#: `penguintechinc.waddles.*` -- the reserved first-party namespace pre-granted at
#: catalog approval by `seed_core_bundles.py` (spec Sec3.6). Re-exported from the one
#: grammar module (`bundle_app_id`); detection is `bundle_app_id.is_core_namespace`.
CORE_NAMESPACE_PREFIX = _CORE_NAMESPACE_PREFIX
