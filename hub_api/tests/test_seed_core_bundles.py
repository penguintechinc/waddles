"""Tests for `cli/seed_core_bundles.py` -- the SYSTEM-actor core-bundle seeder.

Reuses the `install_dal`/`bundle_install_db` fixtures every other bundle-install test uses
(`tests/conftest.py`) -- same schema, same `TENANT_SLUG` ("acme-corp") seeded tenant row, so a
catalog entry here targets that slug rather than "default" (the seeder never hardcodes a tenant
slug; "default" is only `bundles/core-bundles.yaml`'s own default).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml

from cli import seed_core_bundles as seeder
from cli.seed_core_bundles import (
    ActivationTarget,
    CatalogEntry,
    CoreBundleSeederError,
    load_catalog,
    reconcile_removed_core_bundles,
    seed_one,
)
from services.bundle_app_id import bundle_storage_key
from services.bundle_approval_service import activate_for_community
from services.bundle_component_validator import ComponentValidationResult
from services.bundle_permission_service import get_approved_permission_ids
from services.bundle_version_service import STATUS_PUBLISHED
from services.errors import ApiError
from tests.conftest import TENANT_SLUG

_MANIFEST: dict[str, Any] = {
    "schema_version": 2,
    "app_id": "penguintechinc.waddles.ping",
    "name": "Ping Example Bundle (Rust)",
    "version": "1.0.0",
    "feature": "example",
    "module": "core",
    "provider": "builtin",
    "author": "github:penguintechinc",
    "language": "rust",
    "artifact": "prebuilt",
    "execution_model": "native",
    "is_default": False,
    "stages": {
        "process": {
            "entry": "waddle:bundle/process-stage#transform",
            "consumes": [{"platform": "twitch", "event_types": ["chat.message"]}],
        },
        "action": {"entry": "waddle:bundle/action-stage#dispatch"},
    },
    # Sec3.6 GLOBAL/COMMUNITY-tier self-heal regression coverage (PR #433 blocker)
    # needs a real declared capability so `_grant_core_bundle_permissions()` has
    # something to grant -- `storage.kv` matches the review's own reproduction.
    "permissions": [{"id": "storage.kv", "justification": "Persists per-channel counters."}],
}
_COMPONENT_BYTES = b"fake-wasm-ping-component-bytes"


async def _seed_community(install_dal: Any, *, tenant_id: int = 1, name: str = "acme") -> int:
    """A `communities` row -- COMMUNITY-tier activation targets need a real community_id."""
    return int(await install_dal.communities.async_insert(tenant_id=tenant_id, name=name))


def _write_bundle(
    tmp_path: Path, *, manifest: dict[str, Any] = _MANIFEST, community_id: int | None = None
) -> CatalogEntry:
    """`community_id`, when given, makes the default target a full COMMUNITY-tier activation.

    `None` (the default) is TENANT-tier availability only under the
    3-tier split -- see `ActivationTarget`'s own docstring.
    """
    (tmp_path / "ping.manifest.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    (tmp_path / "ping.wasm").write_bytes(_COMPONENT_BYTES)
    return CatalogEntry(
        app_id=manifest["app_id"],
        version=manifest["version"],
        language="rust",
        manifest_path="ping.manifest.yaml",
        artifact_path="ping.wasm",
        activation_targets=(ActivationTarget(tenant_slug=TENANT_SLUG, community_id=community_id),),
    )


def _patch_validator_and_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same monkeypatch shape `test_bundle_version_service.py` uses -- no real wasm-tools/S3."""
    from services import bundle_version_service as bvs

    monkeypatch.setattr(
        bvs, "validate_component", AsyncMock(return_value=ComponentValidationResult(ok=True))
    )
    digest = hashlib.sha256(_COMPONENT_BYTES).hexdigest()
    monkeypatch.setattr(
        bvs.storage_service,
        "upload_bundle_component",
        AsyncMock(return_value=f"bundles/penguintechinc.waddles.ping/1.0.0/{digest}.wasm"),
    )


# ---------------------------------------------------------------------------
# HARD GUARD
# ---------------------------------------------------------------------------


async def test_seed_one_refuses_a_non_core_app_id(install_dal: Any, tmp_path: Path) -> None:
    entry = _write_bundle(tmp_path, manifest={**_MANIFEST, "app_id": "acmecorp.widgets.evil"})
    with pytest.raises(CoreBundleSeederError, match="penguintechinc.waddles."):
        await seed_one(install_dal, entry, tmp_path)


async def test_seed_one_refuses_before_touching_the_database(
    install_dal: Any, tmp_path: Path
) -> None:
    """The HARD GUARD runs before any manifest read/DB write -- no app_catalog row is created."""
    entry = _write_bundle(tmp_path, manifest={**_MANIFEST, "app_id": "acmecorp.widgets.evil"})
    with pytest.raises(CoreBundleSeederError):
        await seed_one(install_dal, entry, tmp_path)
    rows = await install_dal(install_dal.app_catalog.app_id == "acmecorp.widgets.evil").select()
    assert not rows


@pytest.mark.parametrize(
    "app_id",
    [
        pytest.param("penguintechinc.waddlesx.ping", id="near-miss-not-a-dot-boundary"),
        pytest.param("penguintechinc.waddles.pÿng", id="latin-supplement-not-ascii"),
        # Fullwidth 'l' (U+FF4C) NFKC-normalizes to ASCII 'l' -- normalization changes the
        # string, so it is refused outright regardless of what it visually resembles.
        pytest.param("penguintechinc.waddles.exampｌe", id="nfkc-changing-fullwidth-l"),
        # Cyrillic 'а' (U+0430) is NOT touched by NFKC (different script, not canonically
        # equivalent to Latin 'a') -- caught by the ASCII-only charset regex instead.
        pytest.param("penguintechinc.wаddles.ping", id="cyrillic-homoglyph-a"),
        pytest.param("Penguintechinc.Waddles.Ping", id="uppercase"),
        pytest.param("penguintechinc..waddles.ping", id="consecutive-dots-empty-segment"),
        pytest.param("penguintechinc.waddles.p_ng", id="underscore-not-in-charset"),
        pytest.param("penguintechinc.other.x", id="wrong-repo-under-reserved-org"),
        pytest.param("penguintechinc.waddles.ping.", id="trailing-dot-empty-segment"),
    ],
)
def test_guard_core_namespace_refuses_lookalike_and_malformed_app_ids(app_id: str) -> None:
    with pytest.raises(CoreBundleSeederError):
        seeder._guard_core_namespace(app_id)


def test_guard_core_namespace_accepts_a_well_formed_core_app_id() -> None:
    seeder._guard_core_namespace("penguintechinc.waddles.ping")  # must not raise


# ---------------------------------------------------------------------------
# Happy path: publish + activate under the SYSTEM actor
# ---------------------------------------------------------------------------


async def test_seed_one_publishes_and_activates_under_system_actor(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_validator_and_storage(monkeypatch)
    community_id = await _seed_community(install_dal)
    entry = _write_bundle(tmp_path, community_id=community_id)

    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    assert [r.outcome for r in results] == ["made_available", "activated"]

    installed_row = (
        await install_dal(install_dal.app_global_installs.app_id == entry.app_id).select()
    ).first()
    assert installed_row is not None
    assert installed_row.installed_by is None  # SYSTEM actor, never a fake hub_users row
    assert installed_row.install_source == "system:core-seeder"

    availability_row = (
        await install_dal(
            (install_dal.bundle_tenant_availability.tenant_id == 1)
            & (install_dal.bundle_tenant_availability.app_id == entry.app_id)
        ).select()
    ).first()
    assert availability_row is not None
    assert availability_row.available is True

    catalog_row = (
        await install_dal(install_dal.app_catalog.app_id == entry.app_id).select()
    ).first()
    assert catalog_row is not None
    assert catalog_row.module == "core"

    version_row = (
        await install_dal(
            (install_dal.app_versions.app_id == entry.app_id)
            & (install_dal.app_versions.version == entry.version)
        ).select()
    ).first()
    assert version_row is not None
    assert version_row.artifact_kind == "prebuilt"

    upload_row = (
        await install_dal(install_dal.app_version_uploads.app_id == entry.app_id).select()
    ).first()
    assert upload_row.status == STATUS_PUBLISHED
    assert upload_row.requested_by is None  # SYSTEM actor, never a fake hub_users row

    approval_row = (
        await install_dal(install_dal.app_install_approvals.app_id == entry.app_id).select()
    ).first()
    assert approval_row is not None
    assert approval_row.approved_by is None
    assert approval_row.approval_source == "system:core-seeder"

    active_row = (
        await install_dal(
            (install_dal.app_active_versions.app_id == entry.app_id)
            & (install_dal.app_active_versions.community_id == community_id)
        ).select()
    ).first()
    assert active_row is not None
    assert active_row.version_id == version_row.id
    assert active_row.activated_by is None


async def test_ensure_app_catalog_row_logs_without_a_reserved_logrecord_key_collision(
    install_dal: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: a brand-new `app_catalog` row must log successfully, not crash.

    `_ensure_app_catalog_row()`'s "row created" log call previously passed
    `extra={"module": manifest.module}` -- "module" collides with
    `logging.LogRecord`'s own reserved `module` attribute (the calling module's
    name, always present on every record), so `Logger.makeRecord()` unconditionally
    raises `KeyError: "Attempt to overwrite 'module' in LogRecord"` the instant this
    logger's effective level allows INFO through. That crash was invisible under
    pytest's default logging config (root logger defaults to WARNING, so
    `logger.info(...)`'s `isEnabledFor(INFO)` fast-path skips `makeRecord()`
    entirely) -- but very real under the deployed seeder's `main()`, which calls
    `logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))`, enabling INFO and
    triggering the crash on every genuinely first-time catalog entry (a pre-existing
    row skips this log call entirely via its `if existing: return` early-out, which
    is why a repeat/upgrade install never surfaced it). `caplog.set_level(INFO, ...)`
    below reproduces that same "INFO enabled" condition a plain pytest run would
    otherwise mask.
    """
    _patch_validator_and_storage(monkeypatch)
    caplog.set_level(logging.INFO, logger="waddles.hub_api.core_bundle_seeder")
    entry = _write_bundle(tmp_path)

    # Must not raise -- a fresh app_id's first seed always hits the "row created"
    # log call; before the fix this raised KeyError before ever reaching the DB
    # insert's caller (seed_one), surfacing in _run() as a generic "bundle failed".
    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert results

    catalog_row = (
        await install_dal(install_dal.app_catalog.app_id == entry.app_id).select()
    ).first()
    assert catalog_row is not None
    assert any(
        record.message == "core-bundle-seeder: app_catalog row created" for record in caplog.records
    )


async def test_seed_one_with_no_community_id_activates_tenant_wide(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`community_id=None` (`bundles/core-bundles.yaml`'s own default) activates tenant-wide.

    Regression: seeder skipped activation for community_id null (alpha
    2026-10-02) -- a catalog entry with no `community_id` used to make the
    app available in the tenant's marketplace and then `continue`,
    permanently skipping `app_active_versions`/`app_source_bindings`
    (via `services.bundle_approval_service.activate_tenant_wide()`'s
    schema sentinel split -- see its own docstring). Never silently skip:
    `bundles/core-bundles.yaml`'s every real entry declares
    `community_id: null`, so a skip here means the DB-driven data plane
    never loads penguintechinc.waddles.* at all.
    """
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)  # community_id=None (default)

    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in results] == ["made_available", "activated"]

    availability_row = (
        await install_dal(
            (install_dal.bundle_tenant_availability.tenant_id == 1)
            & (install_dal.bundle_tenant_availability.app_id == entry.app_id)
        ).select()
    ).first()
    assert availability_row is not None
    assert availability_row.available is True

    active_row = (
        await install_dal(
            (install_dal.app_active_versions.app_id == entry.app_id)
            & (
                install_dal.app_active_versions.community_id
                == seeder.TENANT_WIDE_COMMUNITY_SENTINEL
            )
        ).select()
    ).first()
    assert active_row is not None

    approval_row = (
        await install_dal(install_dal.app_install_approvals.app_id == entry.app_id).select()
    ).first()
    assert approval_row is not None
    assert approval_row.community_id is None
    assert approval_row.approval_source == "system:core-seeder"


async def test_seed_one_tenant_wide_grants_ensure_the_sentinel_community_row(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: tenant-wide grants need the sentinel `communities` row (id 0) to exist.

    `community_permission_grants.community_id` FKs `communities(id)` but tenant-wide grants
    use sentinel 0, which no migration ever created -> `Key (community_id)=(0) is not
    present` on Postgres (36/40 core bundles failed to grant, #480 kind-e2e). The seeder
    must create the row itself (idempotently) before granting.
    """
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)  # community_id=None -> tenant-wide

    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())  # idempotent

    sentinel = await install_dal(
        install_dal.communities.id == seeder.TENANT_WIDE_COMMUNITY_SENTINEL
    ).select()
    assert len(sentinel) == 1
    assert sentinel.first().name == seeder._SENTINEL_COMMUNITY_NAME
    grants = await install_dal(
        (install_dal.community_permission_grants.app_id == entry.app_id)
        & (
            install_dal.community_permission_grants.community_id
            == seeder.TENANT_WIDE_COMMUNITY_SENTINEL
        )
    ).select()
    assert {r.permission_id for r in grants} == {"storage.kv"}


async def test_grant_helper_logs_and_continues_on_an_unexpected_error(
    install_dal: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Defence-in-depth: a non-ApiError (e.g. IntegrityError) never aborts the seeder run."""
    _patch_validator_and_storage(monkeypatch)
    monkeypatch.setattr(
        seeder, "grant_community_permissions", AsyncMock(side_effect=RuntimeError("boom"))
    )
    entry = _write_bundle(tmp_path)
    with caplog.at_level(logging.ERROR):
        results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in results] == ["made_available", "activated"]
    assert "RuntimeError: boom" in caplog.text


async def test_seed_one_with_connection_scope_activates_per_community_not_tenant_wide(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tenant-wide catalog target + a resolved connection scope activates at the REAL community.

    svc-ingest routes a guild to its real community's stream, so the seeder must activate there
    (signing + auto-bind via `activate_for_community`) -- and must NOT also write the sentinel
    row when every connection resolved.
    """
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)  # community_id=None -> tenant-wide target
    community_id = await _seed_community(install_dal)

    scopes = {
        TENANT_SLUG: seeder.TenantConnectionScope(
            community_ids=(community_id,), needs_tenant_wide=False
        )
    }
    results = await seed_one(
        install_dal, entry, tmp_path, valkey_client=AsyncMock(), connection_scopes=scopes
    )
    assert [r.outcome for r in results] == ["made_available", "activated"]
    assert f"community_id={community_id}" in results[-1].detail

    rows = await install_dal(install_dal.app_active_versions.app_id == entry.app_id).select()
    assert {r.community_id for r in rows} == {community_id}
    version_row = (
        await install_dal(install_dal.app_versions.app_id == entry.app_id).select()
    ).first()
    assert version_row.artifact_signature  # signed on activation


async def test_seed_one_with_unresolved_connection_keeps_tenant_wide_fallback(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`needs_tenant_wide=True` (some connection resolved to no community) keeps both scopes."""
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)
    community_id = await _seed_community(install_dal)

    scopes = {
        TENANT_SLUG: seeder.TenantConnectionScope(
            community_ids=(community_id,), needs_tenant_wide=True
        )
    }
    results = await seed_one(
        install_dal, entry, tmp_path, valkey_client=AsyncMock(), connection_scopes=scopes
    )
    assert [r.outcome for r in results] == ["made_available", "activated", "activated"]
    rows = await install_dal(install_dal.app_active_versions.app_id == entry.app_id).select()
    assert {r.community_id for r in rows} == {community_id, seeder.TENANT_WIDE_COMMUNITY_SENTINEL}


async def test_resolve_connection_community_prefers_verified_link_and_fails_closed(
    install_dal: Any,
) -> None:
    """Verified link wins; none or ambiguous -> None (tenant-wide fallback)."""
    from services.bundle_install_dal import raw_sql_write

    for ddl in (
        "ALTER TABLE communities ADD COLUMN platform VARCHAR(50)",
        "ALTER TABLE communities ADD COLUMN platform_server_id VARCHAR(255)",
        "ALTER TABLE communities ADD COLUMN is_active BOOLEAN DEFAULT 1",
        "CREATE TABLE IF NOT EXISTS community_servers (id INTEGER PRIMARY KEY, "
        "community_id INTEGER, platform VARCHAR(50), platform_server_id VARCHAR(255), "
        "status VARCHAR(50))",
    ):
        try:
            await raw_sql_write(install_dal, ddl)
        except Exception:  # noqa: BLE001, S110 -- column may already exist in the fixture schema
            pass
    cid = await _seed_community(install_dal, name="demo")
    other = await _seed_community(install_dal, name="other")
    await raw_sql_write(
        install_dal,
        "INSERT INTO community_servers (community_id, platform, platform_server_id, status) "
        "VALUES (:c, 'discord', 'g1', 'approved')",
        {"c": cid},
    )
    conn = seeder.PlatformConnection(
        tenant_slug=TENANT_SLUG, platform="discord", source_id="g1", label="g1"
    )
    assert (
        await seeder.resolve_connection_community(install_dal, tenant_id=1, connection=conn) == cid
    )

    unknown = seeder.PlatformConnection(
        tenant_slug=TENANT_SLUG, platform="discord", source_id="nope", label="nope"
    )
    assert (
        await seeder.resolve_connection_community(install_dal, tenant_id=1, connection=unknown)
        is None
    )

    await raw_sql_write(
        install_dal,
        "INSERT INTO community_servers (community_id, platform, platform_server_id, status) "
        "VALUES (:c, 'discord', 'g1', 'approved')",
        {"c": other},
    )
    assert (
        await seeder.resolve_connection_community(install_dal, tenant_id=1, connection=conn) is None
    )
    # wrong tenant never resolves
    assert (
        await seeder.resolve_connection_community(install_dal, tenant_id=999, connection=conn)
        is None
    )


async def test_resolve_connection_community_aligns_with_resolve_scope_security_checks(
    install_dal: Any,
) -> None:
    """Align with dataplane_scope.resolve_scope (#872).

    - inactive verified claimant refuses (never falls through to same-tenant legacy)
    - cross-tenant contention on verified or legacy pool fails closed (None)
    - twitch source_id matching is case-insensitive
    """
    from services.bundle_install_dal import raw_sql_write

    for ddl in (
        "ALTER TABLE communities ADD COLUMN platform VARCHAR(50)",
        "ALTER TABLE communities ADD COLUMN platform_server_id VARCHAR(255)",
        "ALTER TABLE communities ADD COLUMN is_active BOOLEAN DEFAULT 1",
        "CREATE TABLE IF NOT EXISTS community_servers (id INTEGER PRIMARY KEY, "
        "community_id INTEGER, platform VARCHAR(50), platform_server_id VARCHAR(255), "
        "status VARCHAR(50))",
    ):
        try:
            await raw_sql_write(install_dal, ddl)
        except Exception:  # noqa: BLE001, S110 -- column may already exist in the fixture schema
            pass

    other_tenant_id = int(
        await install_dal.tenants.async_insert(
            slug="other-corp", display_name="Other Corp", is_active=True
        )
    )

    # 1. Inactive verified owner MUST NOT fall through to an active legacy community in same tenant.
    inactive_verified = await _seed_community(install_dal, tenant_id=1, name="inactive-verified")
    legacy_same_tenant = await _seed_community(install_dal, tenant_id=1, name="legacy-fallback")
    await raw_sql_write(
        install_dal,
        "UPDATE communities SET is_active = 0 WHERE id = :c",
        {"c": inactive_verified},
    )
    await raw_sql_write(
        install_dal,
        "UPDATE communities SET platform = 'discord', platform_server_id = 'g-inactive' "
        "WHERE id = :c",
        {"c": legacy_same_tenant},
    )
    await raw_sql_write(
        install_dal,
        "INSERT INTO community_servers (community_id, platform, platform_server_id, status) "
        "VALUES (:c, 'discord', 'g-inactive', 'approved')",
        {"c": inactive_verified},
    )
    assert (
        await seeder.resolve_connection_community(
            install_dal,
            tenant_id=1,
            connection=seeder.PlatformConnection(
                tenant_slug=TENANT_SLUG, platform="discord", source_id="g-inactive", label="g"
            ),
        )
        is None
    )

    # 2. Cross-tenant contention on verified claimants fails closed even for tenant 1.
    c_t1 = await _seed_community(install_dal, tenant_id=1, name="t1-contested")
    c_t2 = await _seed_community(install_dal, tenant_id=other_tenant_id, name="t2-contested")
    for cid in (c_t1, c_t2):
        await raw_sql_write(
            install_dal,
            "INSERT INTO community_servers (community_id, platform, platform_server_id, status) "
            "VALUES (:c, 'discord', 'g-contested', 'approved')",
            {"c": cid},
        )
    assert (
        await seeder.resolve_connection_community(
            install_dal,
            tenant_id=1,
            connection=seeder.PlatformConnection(
                tenant_slug=TENANT_SLUG, platform="discord", source_id="g-contested", label="g"
            ),
        )
        is None
    )

    # 3. Cross-tenant contention on legacy-only claimants fails closed.
    l_t1 = await _seed_community(install_dal, tenant_id=1, name="t1-legacy-contested")
    l_t2 = await _seed_community(
        install_dal, tenant_id=other_tenant_id, name="t2-legacy-contested"
    )
    for cid in (l_t1, l_t2):
        await raw_sql_write(
            install_dal,
            "UPDATE communities SET platform = 'discord', platform_server_id = 'g-leg-contest' "
            "WHERE id = :c",
            {"c": cid},
        )
    assert (
        await seeder.resolve_connection_community(
            install_dal,
            tenant_id=1,
            connection=seeder.PlatformConnection(
                tenant_slug=TENANT_SLUG,
                platform="discord",
                source_id="g-leg-contest",
                label="g",
            ),
        )
        is None
    )

    # 4. Twitch source_id is case-folded to match dataplane_scope.normalize.
    tw_cid = await _seed_community(install_dal, tenant_id=1, name="tw-case")
    await raw_sql_write(
        install_dal,
        "INSERT INTO community_servers (community_id, platform, platform_server_id, status) "
        "VALUES (:c, 'twitch', 'mychannel', 'approved')",
        {"c": tw_cid},
    )
    assert (
        await seeder.resolve_connection_community(
            install_dal,
            tenant_id=1,
            connection=seeder.PlatformConnection(
                tenant_slug=TENANT_SLUG, platform="TWITCH", source_id="MyChannel", label="tw"
            ),
        )
        == tw_cid
    )

    # 5. Inactive target tenant fails closed.
    inactive_tenant_id = int(
        await install_dal.tenants.async_insert(
            slug="suspended-corp", display_name="Suspended", is_active=False
        )
    )
    susp_cid = await _seed_community(
        install_dal, tenant_id=inactive_tenant_id, name="susp-comm"
    )
    await raw_sql_write(
        install_dal,
        "INSERT INTO community_servers (community_id, platform, platform_server_id, status) "
        "VALUES (:c, 'discord', 'g-suspended', 'approved')",
        {"c": susp_cid},
    )
    assert (
        await seeder.resolve_connection_community(
            install_dal,
            tenant_id=inactive_tenant_id,
            connection=seeder.PlatformConnection(
                tenant_slug="suspended-corp",
                platform="discord",
                source_id="g-suspended",
                label="g",
            ),
        )
        is None
    )


async def test_seed_one_with_no_community_id_rerun_is_a_no_op(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tenant-wide activation has its own no-op check, keyed on the DB sentinel, not `None`."""
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)

    first = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in first] == ["made_available", "activated"]

    second = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in second] == ["no_op"]

    approvals = await install_dal(install_dal.app_install_approvals.app_id == entry.app_id).select()
    assert len(approvals) == 1, "a no-op re-run must not write a second approval row"


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


async def test_seed_one_reruns_are_a_no_op(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same app_id+version+digest, already active -> no new approval row, `outcome == "no_op"`."""
    _patch_validator_and_storage(monkeypatch)
    community_id = await _seed_community(install_dal)
    entry = _write_bundle(tmp_path, community_id=community_id)

    first = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in first] == ["made_available", "activated"]

    second = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in second] == ["no_op"]

    approvals = await install_dal(install_dal.app_install_approvals.app_id == entry.app_id).select()
    assert len(approvals) == 1, "a no-op re-run must not write a second approval row"

    versions = await install_dal(install_dal.app_versions.app_id == entry.app_id).select()
    assert len(versions) == 1, "a no-op re-run must not publish a second app_versions row"


async def test_seed_one_records_app_id_owner_idempotently_across_reseeds(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeding twice leaves exactly one `app_id_owners` row (NULL owner = system actor)."""
    _patch_validator_and_storage(monkeypatch)
    community_id = await _seed_community(install_dal)
    entry = _write_bundle(tmp_path, community_id=community_id)

    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    rows = await install_dal(install_dal.app_id_owners.app_id == entry.app_id).select()
    assert len(rows) == 1
    assert rows[0].owner_id is None
    assert rows[0].storage_key == bundle_storage_key(entry.app_id)


async def test_seed_one_fails_loudly_when_its_storage_key_belongs_to_another_app_id(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-existing row holding this id's storage key (different app_id) refuses the seed."""
    _patch_validator_and_storage(monkeypatch)
    community_id = await _seed_community(install_dal)
    entry = _write_bundle(tmp_path, community_id=community_id)
    await install_dal.app_id_owners.async_insert(
        app_id="evil.squatter.bundle",
        owner_id=99,
        storage_key=bundle_storage_key(entry.app_id),
    )

    with pytest.raises(ApiError) as exc:
        await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert exc.value.status_code == 409
    versions = await install_dal(install_dal.app_versions.app_id == entry.app_id).select()
    assert len(versions) == 0, "a refused seed must not publish anything"


async def test_seed_one_self_heals_permission_grants_for_a_pre_catalog_bundle(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (PR #433 blocker, reviewed and reproduced): backfill GLOBAL + COMMUNITY tiers.

    `_grant_core_bundle_permissions()`'s own docstring already explains the failure mode: a
    core bundle first installed BEFORE the permission-catalog system existed (count/lurk/rps
    etc., installed 2026-09-27, one day before the catalog landed 2026-09-28) is
    `already_installed` forever once re-seeded, and `seed_core_permission_requests()` (the
    GLOBAL-tier write, `app_permission_requests`) used to run only `if not already_installed:`
    -- so the GLOBAL tier was never backfilled for it. With the GLOBAL ceiling permanently
    empty, `grant_community_permissions()` computes `allowed = approved(EMPTY) - restricted`,
    finds every required permission "not in catalog", and raises
    `permission_not_in_catalog_grant` (422) -- caught by `_grant_core_bundle_permissions()`'s
    own `except ApiError` and only logged, so `community_permission_grants` stayed empty
    forever. Once `bundle_capability_gate::authorize()` (PR #433) is live, that empty grant
    row makes every `storage.kv` (etc.) host call for that bundle DENY forever.

    This test simulates exactly that pre-existing state: seed once (both tiers populated
    normally), then delete both tier rows while leaving install/activation state intact --
    the install/activate steps are then no-ops on a re-run (`already_installed`/`_already_
    active` both true), isolating the self-heal path under test to the permission-grant calls
    alone. Must fail on the pre-fix code (GLOBAL tier gated behind `if not already_installed`)
    and pass after the fix (`seed_core_permission_requests()` called unconditionally every
    run, `cli/seed_core_bundles.py::seed_one`).
    """
    _patch_validator_and_storage(monkeypatch)
    community_id = await _seed_community(install_dal)
    entry = _write_bundle(tmp_path, community_id=community_id)

    first = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in first] == ["made_available", "activated"]

    approved_before = await get_approved_permission_ids(
        install_dal, app_id=entry.app_id, version=entry.version
    )
    assert approved_before == frozenset({"storage.kv"})
    grants_before = await install_dal(
        (install_dal.community_permission_grants.app_id == entry.app_id)
        & (install_dal.community_permission_grants.community_id == community_id)
        & (install_dal.community_permission_grants.revoked_at == None)  # noqa: E711
    ).select()
    assert {r.permission_id for r in grants_before} == {"storage.kv"}

    # Simulate a bundle that was installed/activated before the permission-catalog system
    # existed: wipe BOTH grant tiers, leave `app_global_installs`/`app_active_versions`
    # (install + activation state) untouched -- `already_installed` and `_already_active`
    # will both report `True` on the re-run below, exactly like a real pre-existing bundle.
    await install_dal(install_dal.app_permission_requests.app_id == entry.app_id).delete()
    await install_dal(install_dal.community_permission_grants.app_id == entry.app_id).delete()
    assert not await get_approved_permission_ids(
        install_dal, app_id=entry.app_id, version=entry.version
    )

    second = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in second] == ["no_op"], "install/activation state is untouched"

    approved_after = await get_approved_permission_ids(
        install_dal, app_id=entry.app_id, version=entry.version
    )
    assert approved_after == frozenset({"storage.kv"}), (
        "GLOBAL tier (app_permission_requests) must be backfilled on every seeder run, "
        "not just the first install"
    )
    grants_after = await install_dal(
        (install_dal.community_permission_grants.app_id == entry.app_id)
        & (install_dal.community_permission_grants.community_id == community_id)
        & (install_dal.community_permission_grants.revoked_at == None)  # noqa: E711
    ).select()
    assert {r.permission_id for r in grants_after} == {"storage.kv"}, (
        "COMMUNITY tier (community_permission_grants) must be re-granted once the GLOBAL "
        "ceiling is backfilled -- a pre-existing core bundle must end up with a live grant "
        "row matching its manifest's declared capabilities"
    )


async def test_seed_one_community_grant_carries_declared_economy_bounds(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The auto-grant stores the manifest's `max_bet`/`max_amount`, not `{}` (= the 1000 ceiling).

    `bundle_capability_gate::economy_amount_bound` reads the per-call bound from the GRANT's
    `params_json` and treats an absent value as the catalog ceiling, so a SYSTEM grant written
    with `params_by_id=None` silently dropped every declared bound (`steal` declares 10,
    `jackpot` 500). Non-economy permissions keep their previous empty params.
    """
    _patch_validator_and_storage(monkeypatch)
    community_id = await _seed_community(install_dal)
    manifest = {
        **_MANIFEST,
        "permissions": [
            {"id": "storage.kv", "justification": "Persists per-community cooldowns."},
            {"id": "identity.resolve", "justification": "Resolves the actor to a uuid."},
            {
                "id": "economy.wager",
                "justification": "Settles the stake atomically.",
                "params": {"max_bet": 25},
            },
            {
                "id": "economy.transfer",
                "justification": "Pays the penalty to the victim.",
                "params": {"max_amount": 10},
            },
        ],
    }
    entry = _write_bundle(tmp_path, manifest=manifest, community_id=community_id)

    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in results] == ["made_available", "activated"]

    rows = await install_dal(
        (install_dal.community_permission_grants.app_id == entry.app_id)
        & (install_dal.community_permission_grants.community_id == community_id)
        & (install_dal.community_permission_grants.revoked_at == None)  # noqa: E711
    ).select()
    params = {r.permission_id: r.params_json for r in rows}
    assert set(params) == {"storage.kv", "identity.resolve", "economy.wager", "economy.transfer"}
    assert params["economy.wager"] == {"max_bet": 25}
    assert params["economy.transfer"] == {"max_amount": 10}
    assert params["storage.kv"] in ({}, None)
    assert params["identity.resolve"] in ({}, None)


async def test_seed_one_new_digest_publishes_a_new_version(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bumped catalog version + new artifact activates a NEW version_id, not a no-op."""
    _patch_validator_and_storage(monkeypatch)
    community_id = await _seed_community(install_dal)
    entry = _write_bundle(tmp_path, community_id=community_id)
    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    new_manifest = {**_MANIFEST, "version": "1.0.1"}
    (tmp_path / "ping.manifest.yaml").write_text(yaml.safe_dump(new_manifest), encoding="utf-8")
    (tmp_path / "ping.wasm").write_bytes(_COMPONENT_BYTES + b"-v2")
    bumped_entry = CatalogEntry(
        app_id=entry.app_id,
        version="1.0.1",
        language="rust",
        manifest_path="ping.manifest.yaml",
        artifact_path="ping.wasm",
        activation_targets=entry.activation_targets,
    )
    digest = hashlib.sha256(_COMPONENT_BYTES + b"-v2").hexdigest()
    from services import bundle_version_service as bvs

    monkeypatch.setattr(
        bvs.storage_service,
        "upload_bundle_component",
        AsyncMock(return_value=f"bundles/{entry.app_id}/1.0.1/{digest}.wasm"),
    )

    results = await seed_one(install_dal, bumped_entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in results] == ["activated"]

    versions = await install_dal(install_dal.app_versions.app_id == entry.app_id).select()
    assert len(versions) == 2

    active_row = (
        await install_dal(
            (install_dal.app_active_versions.app_id == entry.app_id)
            & (install_dal.app_active_versions.community_id == community_id)
        ).select()
    ).first()
    new_version_row = (
        await install_dal(
            (install_dal.app_versions.app_id == entry.app_id)
            & (install_dal.app_versions.version == "1.0.1")
        ).select()
    ).first()
    assert active_row.version_id == new_version_row.id


async def test_seed_one_same_version_different_digest_is_refused(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content drift under an UNCHANGED version string is a conflict, never a silent overwrite."""
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)
    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    (tmp_path / "ping.wasm").write_bytes(_COMPONENT_BYTES + b"-different-content")

    with pytest.raises(ApiError) as excinfo:
        await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "digest_conflict"
    # The message is the operator's only signal when this fires from a Helm hook Job log --
    # it must say what happened and exactly what to do, not just carry a machine code.
    assert "ACTION REQUIRED" in excinfo.value.message
    assert "bundles/core-bundles.yaml" in excinfo.value.message
    assert "immutable" in excinfo.value.message


# ---------------------------------------------------------------------------
# Multiple activation targets
# ---------------------------------------------------------------------------


async def test_seed_one_activates_every_configured_target_independently(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_validator_and_storage(monkeypatch)
    other_tenant_id = await install_dal.tenants.async_insert(
        slug="other-tenant", display_name="Other Tenant", is_active=True
    )
    community_id = await _seed_community(install_dal, tenant_id=1, name="acme")
    other_community_id = await _seed_community(
        install_dal, tenant_id=int(other_tenant_id), name="other-community"
    )
    entry = _write_bundle(tmp_path)
    entry = CatalogEntry(
        app_id=entry.app_id,
        version=entry.version,
        language=entry.language,
        manifest_path=entry.manifest_path,
        artifact_path=entry.artifact_path,
        activation_targets=(
            ActivationTarget(tenant_slug=TENANT_SLUG, community_id=community_id),
            ActivationTarget(tenant_slug="other-tenant", community_id=other_community_id),
        ),
    )

    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert [r.outcome for r in results] == [
        "made_available",
        "activated",
        "made_available",
        "activated",
    ]

    active_rows = await install_dal(install_dal.app_active_versions.app_id == entry.app_id).select()
    assert {r.tenant_id for r in active_rows} == {1, int(other_tenant_id)}


# ---------------------------------------------------------------------------
# load_catalog() -- bundles/core-bundles.yaml's own shape
# ---------------------------------------------------------------------------


def test_load_catalog_parses_the_real_repo_catalog() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    entries = load_catalog(repo_root / "bundles" / "core-bundles.yaml")

    # Subset, not exact-match (fix/seed-catalog-subset-assertion): core-bundles.yaml grows
    # continuously -- the `command` bundle (gh-613-adjacent) and the ~12-bundle bot_process
    # migration queued behind it both add entries here. An exact `==` against a frozen set
    # would red this test on every single addition. This proves every KNOWN core bundle is
    # still present (and the catalog still parses) without forbidding new ones.
    known_app_ids = {
        "penguintechinc.waddles.ping",
        "penguintechinc.waddles.pyping",
        "penguintechinc.waddles.csping",
        # PR batch 1 (2026-10-03): token-safe Python command bundles -- relay/kv only, no
        # handle echoed back, so these ship ahead of the PII-tokenization pipeline #427/#429.
        "penguintechinc.waddles.eightball",
        "penguintechinc.waddles.roll",
        "penguintechinc.waddles.lurk",
        "penguintechinc.waddles.count",
    }
    catalog_app_ids = {e.app_id for e in entries}
    missing = known_app_ids - catalog_app_ids
    assert not missing, f"expected core bundles missing from bundles/core-bundles.yaml: {missing}"

    for entry in entries:
        # ActivationTarget(tenant_slug="default") defaults community_id=None -- every real
        # catalog entry activates tenant-wide, never scoped to one community (seeder.
        # ActivationTarget's own docstring: community_id=None is NOT a skip, see
        # activate_tenant_wide()).
        assert entry.activation_targets == (ActivationTarget(tenant_slug="default"),)

    # regression: csping 1.0.0 is permanently retired (fix/csping-version-bump) -- alpha's
    # app_versions already had a 1.0.0 row published from the pre-#573 Dockerfile.core-bundles
    # (missing the `COPY sdk/waddle-sdk-cs` layer), and #573's fix changed the compiled
    # csping.wasm for that same nominal version, so re-seeding 1.0.0 now 409s as
    # digest_conflict. 1.0.1 is the first version built from the corrected Dockerfile.
    versions_by_app_id = {e.app_id: e.version for e in entries}
    # 1.0.1 -> 1.0.2: manifest-only bump declaring `chat.send:<platform>` (least privilege).
    # 1.0.2 -> 1.0.3: manifest-only author backfill.
    # 1.0.3 -> 1.0.4: app_id cutover (the new app_id changes the signed payload).
    assert versions_by_app_id["penguintechinc.waddles.csping"] == "1.0.4"


def test_load_catalog_defaults_a_missing_activation_targets_to_default(tmp_path: Path) -> None:
    catalog_path = tmp_path / "catalog.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": "penguintechinc.waddles.ping",
                        "version": "1.0.0",
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    entries = load_catalog(catalog_path)
    assert entries[0].activation_targets == (ActivationTarget(tenant_slug="default"),)


def test_load_catalog_accepts_a_connector_tools_wit_world_row(tmp_path: Path) -> None:
    """A platform-connector row (`wit_world: connector-tools`) loads like any rust service row.

    The seeder never validates `wit_world` (only the python build script does, for python rows),
    so connector rows must parse and keep their app_id/version/activation targets intact.
    """
    catalog_path = tmp_path / "catalog.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": "penguintechinc.waddles.twitch",
                        "version": "1.0.0",
                        "language": "rust",
                        "wit_world": "connector-tools",
                        "kind": "service",
                        "source_dir": "rust/twitch",
                        "manifest_path": "twitch.manifest.yaml",
                        "artifact_path": "twitch.wasm",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    entries = load_catalog(catalog_path)
    assert [(e.app_id, e.language, e.source_dir) for e in entries] == [
        ("penguintechinc.waddles.twitch", "rust", "rust/twitch")
    ]


# ---------------------------------------------------------------------------
# CORE_BUNDLES_TENANT_SLUGS env override
# ---------------------------------------------------------------------------


def test_env_override_replaces_every_entrys_activation_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CORE_BUNDLES_TENANT_SLUGS", "acme-corp, other-corp")
    entry = CatalogEntry(
        app_id="penguintechinc.waddles.ping",
        version="1.0.0",
        language="rust",
        manifest_path="ping.manifest.yaml",
        artifact_path="ping.wasm",
        activation_targets=(ActivationTarget(tenant_slug="default"),),
    )
    resolved = seeder._resolve_activation_targets(entry)
    assert resolved == (
        ActivationTarget(tenant_slug="acme-corp"),
        ActivationTarget(tenant_slug="other-corp"),
    )


# ---------------------------------------------------------------------------
# Error paths -- unknown tenant, catalog/manifest version mismatch, stalled upload
# ---------------------------------------------------------------------------


async def test_resolve_tenant_id_raises_for_an_unknown_tenant_slug(install_dal: Any) -> None:
    with pytest.raises(ApiError) as excinfo:
        await seeder._resolve_tenant_id(install_dal, "does-not-exist")
    assert excinfo.value.code == "tenant_not_found"


async def test_seed_one_refuses_when_catalog_version_does_not_match_manifest(
    install_dal: Any, tmp_path: Path
) -> None:
    entry = _write_bundle(tmp_path)
    mismatched = CatalogEntry(
        app_id=entry.app_id,
        version="9.9.9",
        language=entry.language,
        manifest_path=entry.manifest_path,
        artifact_path=entry.artifact_path,
        activation_targets=entry.activation_targets,
    )
    with pytest.raises(CoreBundleSeederError, match="does not match manifest version"):
        await seed_one(install_dal, mismatched, tmp_path)


async def test_resolve_or_publish_version_reports_a_stalled_upload_clearly(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserved fail-loud path: an INSPECTING row touched moments ago is NOT self-healed.

    `_recover_stalled_core_upload()`'s own grace window (`CORE_BUNDLE_SEEDER_STALL_RECOVERY_
    SECONDS`, default 30s) refuses to touch a row this fresh -- it cannot yet safely assume
    the owning process is dead -- so this remains a hard, operator-actionable failure.
    """
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)
    now = datetime.now(UTC)
    await install_dal.app_version_uploads.async_insert(
        app_id=entry.app_id,
        version=entry.version,
        tenant_id=1,
        artifact_kind="prebuilt",
        language="rust",
        status="INSPECTING",
        created_at=now,
        updated_at=now,
    )

    with pytest.raises(ApiError) as excinfo:
        await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert excinfo.value.code == "stalled_core_bundle_upload"


# regression: the actual alpha incident this fixes -- a prior seeder Job crashed mid-INSPECTING
# (e.g. after a SeaweedFS blip) and Kubernetes restarted the Job per its own backoffLimit well
# inside bundle_version_service's own 15m general-purpose stall-timeout window, so create_version()
# alone never got a chance to self-heal it; the seeder must recover its OWN orphaned row instead
# of crashing the whole Helm hook (gh "stalled_core_bundle_upload", alpha stuck at 33/40 bundles).
async def test_seed_one_self_heals_an_orphaned_stalled_inspecting_row(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)
    stale = datetime.now(UTC) - timedelta(minutes=5)
    orphaned_id = await install_dal.app_version_uploads.async_insert(
        app_id=entry.app_id,
        version=entry.version,
        tenant_id=1,
        artifact_kind="prebuilt",
        language="rust",
        status="INSPECTING",
        created_at=stale,
        updated_at=stale,
        status_changed_at=stale,
    )

    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    assert [r.outcome for r in results] == ["made_available", "activated"]

    upload_row = (
        await install_dal(install_dal.app_version_uploads.app_id == entry.app_id).select()
    ).first()
    assert upload_row.status == STATUS_PUBLISHED
    # The orphaned row was reused in place (create_version()'s own REJECTED-row-reuse path),
    # never left behind as a second row alongside a fresh one.
    assert upload_row.id == orphaned_id

    all_rows = await install_dal(
        (install_dal.app_version_uploads.app_id == entry.app_id)
        & (install_dal.app_version_uploads.version == entry.version)
    ).select()
    assert len(all_rows) == 1


async def test_seed_one_self_heal_is_idempotent_on_a_second_rerun(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second seeder run after a successful self-heal is a clean no_op, not a repeat conflict."""
    _patch_validator_and_storage(monkeypatch)
    entry = _write_bundle(tmp_path)
    stale = datetime.now(UTC) - timedelta(minutes=5)
    await install_dal.app_version_uploads.async_insert(
        app_id=entry.app_id,
        version=entry.version,
        tenant_id=1,
        artifact_kind="prebuilt",
        language="rust",
        status="INSPECTING",
        created_at=stale,
        updated_at=stale,
        status_changed_at=stale,
    )
    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    assert [r.outcome for r in results] == ["no_op"]


async def test_resolve_or_publish_version_still_fails_loud_for_an_ambiguous_published_row(
    install_dal: Any, tmp_path: Path
) -> None:
    """Preserved fail-loud path: a PUBLISHED upload row with no matching app_versions row.

    `_resolve_or_publish_version()` already checked `app_versions` directly first and only
    reaches `create_version()` when no published version exists there -- so an
    `app_version_uploads` row claiming PUBLISHED at this point means the two tables disagree.
    That is a genuine data-integrity gap, never a crash artifact, and `_recover_stalled_core_
    upload()` must never auto-resolve it no matter how old the row is.
    """
    entry = _write_bundle(tmp_path)
    long_ago = datetime.now(UTC) - timedelta(hours=1)
    await install_dal.app_version_uploads.async_insert(
        app_id=entry.app_id,
        version=entry.version,
        tenant_id=1,
        artifact_kind="prebuilt",
        language="rust",
        status=STATUS_PUBLISHED,
        created_at=long_ago,
        updated_at=long_ago,
        status_changed_at=long_ago,
    )

    with pytest.raises(ApiError) as excinfo:
        await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    assert excinfo.value.code == "stalled_core_bundle_upload"

    # Untouched -- still PUBLISHED, never reset/deleted by the self-heal path.
    upload_row = (
        await install_dal(install_dal.app_version_uploads.app_id == entry.app_id).select()
    ).first()
    assert upload_row.status == STATUS_PUBLISHED


# ---------------------------------------------------------------------------
# _run() -- the batch driver: success + refused + failed outcomes in one pass
# ---------------------------------------------------------------------------


async def test_run_examines_every_catalog_entry_and_reports_a_nonzero_exit_on_any_failure(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_validator_and_storage(monkeypatch)

    async def _fake_build_install_dal(database_url: str, pool_size: int) -> Any:
        return install_dal

    class _FakeConfig:
        database_url = "sqlite://"

    monkeypatch.setattr(seeder, "build_install_dal", _fake_build_install_dal)
    monkeypatch.setattr(seeder.HubAPIConfig, "from_env", staticmethod(lambda: _FakeConfig()))
    monkeypatch.setattr(install_dal, "close", AsyncMock())
    # _run() calls seed_one() with no valkey_client override (that param is test-only, see
    # seed_one()'s own docstring) -- process_prebuilt_component()'s action-stage group
    # provisioning would otherwise reach for a real Valkey connection.
    from services import bundle_version_service as bvs_module

    monkeypatch.setattr(bvs_module.valkey_admin_client, "build_client", lambda: AsyncMock())

    _write_bundle(tmp_path)  # ping.manifest.yaml + ping.wasm at tmp_path
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": "penguintechinc.waddles.ping",
                        "version": "1.0.0",
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG}],
                    },
                    {
                        "app_id": "acmecorp.widgets.evil",
                        "version": "1.0.0",
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG}],
                    },
                    {
                        "app_id": "penguintechinc.waddles.missing",
                        "version": "1.0.0",
                        "language": "rust",
                        "manifest_path": "missing.manifest.yaml",
                        "artifact_path": "missing.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    exit_code = await seeder._run(tmp_path, catalog_path)

    assert exit_code == 1  # non-zero: 2 of 3 bundles failed
    # This catalog's own activation_targets carry no community_id -- TENANT-tier
    # availability only (see `ActivationTarget`'s own docstring), not COMMUNITY activation.
    available = await install_dal(
        (install_dal.bundle_tenant_availability.app_id == "penguintechinc.waddles.ping")
        & (install_dal.bundle_tenant_availability.available == True)  # noqa: E712
    ).select()
    assert len(available) == 1  # the one good bundle still seeded successfully


def _patch_run_dependencies(install_dal: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same `_run()`-level plumbing `test_run_examines_every_catalog_entry_...` sets up."""

    async def _fake_build_install_dal(database_url: str, pool_size: int) -> Any:
        return install_dal

    class _FakeConfig:
        database_url = "sqlite://"

    monkeypatch.setattr(seeder, "build_install_dal", _fake_build_install_dal)
    monkeypatch.setattr(seeder.HubAPIConfig, "from_env", staticmethod(lambda: _FakeConfig()))
    monkeypatch.setattr(install_dal, "close", AsyncMock())
    from services import bundle_version_service as bvs_module

    monkeypatch.setattr(bvs_module.valkey_admin_client, "build_client", lambda: AsyncMock())


async def test_run_rerun_with_the_same_digest_is_a_clean_no_op_at_process_level(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exact Helm-hook re-run scenario: same catalog, same artifact, run twice.

    Regression scope: a re-run of an already-seeded core bundle (e.g. a Helm
    post-upgrade hook firing again with no new artifact) must exit 0, never be treated as
    a failure -- see module docstring's Idempotency section.
    """
    _patch_validator_and_storage(monkeypatch)
    _patch_run_dependencies(install_dal, monkeypatch)

    _write_bundle(tmp_path)
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": "penguintechinc.waddles.ping",
                        "version": "1.0.0",
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    first_exit = await seeder._run(tmp_path, catalog_path)
    second_exit = await seeder._run(tmp_path, catalog_path)

    assert first_exit == 0
    assert second_exit == 0  # idempotent re-run: no-op, not a failure

    versions = await install_dal(
        install_dal.app_versions.app_id == "penguintechinc.waddles.ping"
    ).select()
    assert len(versions) == 1  # never republished


async def test_run_reports_a_clear_digest_conflict_as_a_warning_and_clean_exit(
    install_dal: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """regression: gh-576 -- a digest conflict is logged clearly but no longer fails the Job.

    `digest_conflict` is in `RECOVERABLE_API_ERROR_CODES` (componentize-py's Python bundles
    can legitimately drift byte-for-byte across rebuilds with no source change -- see that
    constant's own docstring); `_run()` now logs it at WARNING with the full operator-facing
    detail and exits 0 rather than blocking every subsequent `helm upgrade` forever on a
    cosmetic artifact-byte mismatch the operator cannot even durably fix (the NEXT rebuild can
    drift again). Guards against the original operator-facing regression too: `str(ApiError
    (...))` renders as a raw `(message, status_code, code)` args tuple (ApiError has no
    `Exception.__init__()` call, see services/errors.py) unless `_run()` special-cases
    `ApiError` and embeds `.message`/`.code` in the RENDERED log line itself -- not only in
    `extra` (which `caplog` captures regardless of formatter, masking the gap in CI; a plain
    `kubectl logs` tail never renders `extra` under this module's bare `logging.basicConfig()`).
    """
    _patch_validator_and_storage(monkeypatch)
    _patch_run_dependencies(install_dal, monkeypatch)

    entry = _write_bundle(tmp_path)
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": entry.app_id,
                        "version": entry.version,
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    first_exit = await seeder._run(tmp_path, catalog_path)
    assert first_exit == 0

    # Simulate the real alpha incident: a different digest shows up under the SAME
    # catalog version string (e.g. a non-reproducible build drifting between runs).
    (tmp_path / "ping.wasm").write_bytes(_COMPONENT_BYTES + b"-drifted")

    # INFO (not WARNING) -- need both the WARNING conflict line AND the INFO summary line.
    with caplog.at_level("INFO", logger="waddles.hub_api.core_bundle_seeder"):
        second_exit = await seeder._run(tmp_path, catalog_path)

    assert second_exit == 0  # recoverable: never blocks the Helm hook

    conflict_records = [
        r
        for r in caplog.records
        if r.name == "waddles.hub_api.core_bundle_seeder"
        and r.levelname == "WARNING"
        and getattr(r, "error_code", None) == "digest_conflict"
    ]
    assert conflict_records, "expected a logged warning for the conflicting bundle"
    record = conflict_records[0]
    # The app_id, version, code, and message are in the RENDERED message itself -- never
    # only in `extra`.
    rendered = record.getMessage()
    assert entry.app_id in rendered
    assert "digest_conflict" in rendered
    assert "ACTION REQUIRED" in rendered
    assert "DIFFERENT digest" in rendered
    assert record.error_code == "digest_conflict"
    assert record.status_code == 409

    summary_records = [
        r for r in caplog.records if r.getMessage().startswith("core-bundle-seeder: summary")
    ]
    assert summary_records, "expected a summary log line"
    expected = f"{entry.app_id}@{entry.version} (digest_conflict)"
    assert expected in summary_records[-1].skipped_conflicts[0]


async def test_run_a_fatal_api_error_still_fails_the_run_and_other_bundles_still_seed(
    install_dal: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every ApiError code outside RECOVERABLE_API_ERROR_CODES still fails the run.

    Full detail still lands in the rendered line (not only in `extra`), and one bundle's
    failure never stops the remaining catalog entries from being processed.
    """
    _patch_validator_and_storage(monkeypatch)
    _patch_run_dependencies(install_dal, monkeypatch)

    _write_bundle(tmp_path)  # ping.manifest.yaml + ping.wasm at tmp_path
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": "penguintechinc.waddles.ping",
                        "version": "1.0.0",
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [{"tenant_slug": "no-such-tenant"}],
                    },
                    {
                        "app_id": "penguintechinc.waddles.ping",
                        "version": "1.0.0",
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    with caplog.at_level("ERROR", logger="waddles.hub_api.core_bundle_seeder"):
        exit_code = await seeder._run(tmp_path, catalog_path)

    assert exit_code == 1  # tenant_not_found is NOT in RECOVERABLE_API_ERROR_CODES

    failure_records = [
        r for r in caplog.records if r.levelname == "ERROR" and "tenant_not_found" in r.getMessage()
    ]
    assert failure_records, "expected the tenant_not_found ApiError logged with full detail"
    assert "no-such-tenant" in failure_records[0].getMessage()

    # The second catalog entry (same bundle, a valid tenant) still seeded despite the first
    # entry's failure -- one bundle's fatal error never aborts the batch.
    available = await install_dal(
        (install_dal.bundle_tenant_availability.app_id == "penguintechinc.waddles.ping")
        & (install_dal.bundle_tenant_availability.available == True)  # noqa: E712
    ).select()
    assert len(available) == 1


async def test_run_logs_the_exception_type_and_message_on_an_unexpected_storage_failure(
    install_dal: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """regression: the alpha `!ping` blocker.

    A boto3 `ClientError` (bad S3 credentials / bucket-grant mismatch, see storage_service's
    `BUNDLE_BUCKET_NAME` split) landed in `_run()`'s generic `except Exception` branch and
    rendered as a bare "core-bundle-seeder: bundle failed" with NO detail under this module's
    own `logging.basicConfig()` (default format drops every `extra` key). The exception's type
    and message must now be in the message string itself, not only in `extra` (which `caplog`
    captures regardless, but a plain `kubectl logs` tail never renders).
    """
    from services import bundle_version_service as bvs

    monkeypatch.setattr(
        bvs, "validate_component", AsyncMock(return_value=ComponentValidationResult(ok=True))
    )
    monkeypatch.setattr(
        bvs.storage_service,
        "upload_bundle_component",
        AsyncMock(side_effect=ConnectionError("access denied: dummy InvalidAccessKeyId")),
    )
    _patch_run_dependencies(install_dal, monkeypatch)

    entry = _write_bundle(tmp_path)
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": entry.app_id,
                        "version": entry.version,
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with caplog.at_level("ERROR", logger="waddles.hub_api.core_bundle_seeder"):
        exit_code = await seeder._run(tmp_path, catalog_path)

    assert exit_code == 1

    failure_records = [
        r
        for r in caplog.records
        if getattr(r, "app_id", None) == entry.app_id and r.levelname == "ERROR"
    ]
    assert failure_records, "expected a logged failure for the storage exception"
    record = failure_records[0]
    # The error type/message are in the rendered message itself -- never only in `extra`.
    assert "ConnectionError" in record.getMessage()
    assert "access denied: dummy InvalidAccessKeyId" in record.getMessage()
    assert record.error_type == "ConnectionError"
    assert record.error == "access denied: dummy InvalidAccessKeyId"


# ---------------------------------------------------------------------------
# main() -- CLI wiring
# ---------------------------------------------------------------------------


def test_main_wires_bundles_dir_and_catalog_and_returns_runs_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Path] = {}

    async def _fake_run(bundles_dir: Path, catalog_path: Path) -> int:
        captured["bundles_dir"] = bundles_dir
        captured["catalog_path"] = catalog_path
        return 7

    monkeypatch.setattr(seeder, "_run", _fake_run)

    exit_code = seeder.main(["--bundles-dir", str(tmp_path)])

    assert exit_code == 7
    assert captured["bundles_dir"] == tmp_path
    assert captured["catalog_path"] == tmp_path / seeder.DEFAULT_CATALOG_FILENAME


def test_main_honors_an_explicit_catalog_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Path] = {}

    async def _fake_run(bundles_dir: Path, catalog_path: Path) -> int:
        captured["catalog_path"] = catalog_path
        return 0

    monkeypatch.setattr(seeder, "_run", _fake_run)
    custom_catalog = tmp_path / "custom.yaml"

    exit_code = seeder.main(["--bundles-dir", str(tmp_path), "--catalog", str(custom_catalog)])

    assert exit_code == 0
    assert captured["catalog_path"] == custom_catalog


# ---------------------------------------------------------------------------
# Platform connections -- registered before bundle activation (see module docstring)
# ---------------------------------------------------------------------------

_PYPING_MANIFEST: dict[str, Any] = {
    "schema_version": 2,
    "app_id": "penguintechinc.waddles.pyping",
    "name": "Ping Example Bundle (Python)",
    "version": "1.0.0",
    "feature": "example",
    "module": "core",
    "provider": "builtin",
    "author": "github:penguintechinc",
    "language": "python",
    "artifact": "prebuilt",
    "execution_model": "native",
    "is_default": False,
    "stages": {
        "process": {
            "entry": "waddle:bundle/process-stage#transform",
            "consumes": [
                {"platform": "twitch", "event_types": ["chat.message"]},
                {"platform": "discord", "event_types": ["chat.message"]},
            ],
        },
        "action": {"entry": "waddle:bundle/action-stage#dispatch"},
    },
}
_PYPING_COMPONENT_BYTES = b"fake-wasm-pyping-component-bytes"


def _write_pyping_bundle(tmp_path: Path) -> CatalogEntry:
    (tmp_path / "pyping.manifest.yaml").write_text(
        yaml.safe_dump(_PYPING_MANIFEST), encoding="utf-8"
    )
    (tmp_path / "pyping.wasm").write_bytes(_PYPING_COMPONENT_BYTES)
    return CatalogEntry(
        app_id=_PYPING_MANIFEST["app_id"],
        version=_PYPING_MANIFEST["version"],
        language="python",
        manifest_path="pyping.manifest.yaml",
        artifact_path="pyping.wasm",
        activation_targets=(ActivationTarget(tenant_slug=TENANT_SLUG),),
    )


def test_load_platform_connections_extends_the_static_catalog_with_the_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "platform_connections": [
                    {
                        "tenant_slug": "default",
                        "platform": "twitch",
                        "source_id": "static-source",
                        "label": "static",
                    }
                ],
                "bundles": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(
        seeder._PLATFORM_CONNECTIONS_ENV,
        json.dumps(
            [
                {
                    "tenant_slug": "default",
                    "platform": "discord",
                    "source_id": "dg-474965105759748096",
                }
            ]
        ),
    )

    connections = seeder.load_platform_connections(catalog_path)

    assert connections == (
        seeder.PlatformConnection(
            tenant_slug="default", platform="twitch", source_id="static-source", label="static"
        ),
        seeder.PlatformConnection(
            tenant_slug="default",
            platform="discord",
            source_id="dg-474965105759748096",
            label="dg-474965105759748096",
        ),
    )


async def test_seed_platform_connection_is_idempotent(install_dal: Any) -> None:
    connection = seeder.PlatformConnection(
        tenant_slug=TENANT_SLUG,
        platform="discord",
        source_id="dg-474965105759748096",
        label="svc-ingest Discord guild",
    )

    first = await seeder.seed_platform_connection(install_dal, connection)
    assert first.outcome == "created"

    second = await seeder.seed_platform_connection(install_dal, connection)
    assert second.outcome == "no_op"

    rows = await install_dal(
        install_dal.ingest_sources.source_id == "dg-474965105759748096"
    ).select()
    assert len(rows) == 1
    assert rows.first().secret_ciphertext is None


async def test_run_registers_platform_connections_before_activating_a_bundle_that_binds_to_it(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pyping consumes discord -- auto-bind only grants it if the connection registered FIRST."""
    _patch_validator_and_storage(monkeypatch)
    digest = hashlib.sha256(_PYPING_COMPONENT_BYTES).hexdigest()
    from services import bundle_version_service as bvs

    monkeypatch.setattr(
        bvs.storage_service,
        "upload_bundle_component",
        AsyncMock(return_value=f"bundles/penguintechinc.waddles.pyping/1.0.0/{digest}.wasm"),
    )
    monkeypatch.setattr(bvs.valkey_admin_client, "build_client", lambda: AsyncMock())

    async def _fake_build_install_dal(database_url: str, pool_size: int) -> Any:
        return install_dal

    class _FakeConfig:
        database_url = "sqlite://"

    monkeypatch.setattr(seeder, "build_install_dal", _fake_build_install_dal)
    monkeypatch.setattr(seeder.HubAPIConfig, "from_env", staticmethod(lambda: _FakeConfig()))
    monkeypatch.setattr(install_dal, "close", AsyncMock())

    # Auto-bind (app_source_binding_service.sync_bindings()) only runs at COMMUNITY-tier
    # activation under the 3-tier split -- both the platform connection AND the bundle's
    # own activation target need the SAME real community_id (sync_bindings() matches
    # ingest_sources.community_id exactly, no tenant-wide fallback for a real community_id).
    community_id = await _seed_community(install_dal)

    _write_pyping_bundle(tmp_path)
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "platform_connections": [
                    {
                        "tenant_slug": TENANT_SLUG,
                        "platform": "discord",
                        "source_id": "dg-474965105759748096",
                        "label": "svc-ingest Discord guild",
                        "community_id": community_id,
                    }
                ],
                "bundles": [
                    {
                        "app_id": "penguintechinc.waddles.pyping",
                        "version": "1.0.0",
                        "language": "python",
                        "manifest_path": "pyping.manifest.yaml",
                        "artifact_path": "pyping.wasm",
                        "activation_targets": [
                            {"tenant_slug": TENANT_SLUG, "community_id": community_id}
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    exit_code = await seeder._run(tmp_path, catalog_path)

    assert exit_code == 0
    connection_row = (
        await install_dal(install_dal.ingest_sources.source_id == "dg-474965105759748096").select()
    ).first()
    assert connection_row is not None
    assert connection_row.secret_ciphertext is None

    bindings = await install_dal(
        install_dal.app_source_bindings.app_id == "penguintechinc.waddles.pyping"
    ).select()
    assert {b.platform for b in bindings} == {"discord"}
    assert bindings.first().source_id == "dg-474965105759748096"


async def test_run_registers_platform_connection_and_binds_tenant_wide_to_discord(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The REAL shape: `bundles/core-bundles.yaml` declares `community_id: null` everywhere.

    Regression: seeder skipped activation for community_id null (alpha
    2026-10-02) -- this is the end-to-end reproduction of the alpha bug,
    `CORE_BUNDLES_PLATFORM_CONNECTIONS`-shaped connection included (the
    exact object shape `k8s/helm/waddlebot/templates/core-bundle-seeder-
    job.yaml` renders from `pipeline.rustDataPlane.svcProcess.
    processIngestPlatform`/`processIngestSourceId`), proving the fix
    activates tenant-wide AND auto-binds the tenant-wide Discord ingest
    source in one `_run()` pass -- no real `communities` row anywhere in
    this test.
    """
    _patch_validator_and_storage(monkeypatch)
    digest = hashlib.sha256(_PYPING_COMPONENT_BYTES).hexdigest()
    from services import bundle_version_service as bvs

    monkeypatch.setattr(
        bvs.storage_service,
        "upload_bundle_component",
        AsyncMock(return_value=f"bundles/penguintechinc.waddles.pyping/1.0.0/{digest}.wasm"),
    )
    monkeypatch.setattr(bvs.valkey_admin_client, "build_client", lambda: AsyncMock())

    async def _fake_build_install_dal(database_url: str, pool_size: int) -> Any:
        return install_dal

    class _FakeConfig:
        database_url = "sqlite://"

    monkeypatch.setattr(seeder, "build_install_dal", _fake_build_install_dal)
    monkeypatch.setattr(seeder.HubAPIConfig, "from_env", staticmethod(lambda: _FakeConfig()))
    monkeypatch.setattr(install_dal, "close", AsyncMock())

    _write_pyping_bundle(tmp_path)
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "platform_connections": [
                    {
                        "tenant_slug": TENANT_SLUG,
                        "platform": "discord",
                        "source_id": "dg-474965105759748096",
                        "label": "svc-ingest platform connection",
                        "community_id": None,
                    }
                ],
                "bundles": [
                    {
                        "app_id": "penguintechinc.waddles.pyping",
                        "version": "1.0.0",
                        "language": "python",
                        "manifest_path": "pyping.manifest.yaml",
                        "artifact_path": "pyping.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG, "community_id": None}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    exit_code = await seeder._run(tmp_path, catalog_path)

    assert exit_code == 0
    connection_row = (
        await install_dal(install_dal.ingest_sources.source_id == "dg-474965105759748096").select()
    ).first()
    assert connection_row is not None
    assert connection_row.community_id is None

    active_row = (
        await install_dal(
            (install_dal.app_active_versions.app_id == "penguintechinc.waddles.pyping")
            & (
                install_dal.app_active_versions.community_id
                == seeder.TENANT_WIDE_COMMUNITY_SENTINEL
            )
        ).select()
    ).first()
    assert active_row is not None

    bindings = await install_dal(
        install_dal.app_source_bindings.app_id == "penguintechinc.waddles.pyping"
    ).select()
    assert {b.platform for b in bindings} == {"discord"}
    assert bindings.first().source_id == "dg-474965105759748096"
    assert bindings.first().community_id == seeder.TENANT_WIDE_COMMUNITY_SENTINEL


# ---------------------------------------------------------------------------
# `reconcile_removed_core_bundles()` -- regression for the uninstall/scale-
# sync symmetry gap (requirement, Justin: "uninstall should delete them just
# like install adds them, otherwise our scale will get out of sync" --
# horizontally-scaled hub-api replicas, and the Rust data plane, all read
# `app_active_versions` directly). Scoping to `approval_source="system:
# core-seeder"` CURRENT rows is the safety boundary under test here.
# ---------------------------------------------------------------------------


async def _seeded_system_activation(
    install_dal: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    app_id: str = "penguintechinc.waddles.ping",
) -> tuple[str, int]:
    """Seed one SYSTEM-owned COMMUNITY-tier activation via the real `seed_one()` path.

    Returns `(app_id, community_id)` -- the caller drives `reconcile_removed_core_bundles()`
    against it directly, rather than through `_run()`'s own catalog-loading/looping layer.
    """
    _patch_validator_and_storage(monkeypatch)
    community_id = await _seed_community(install_dal)
    entry = _write_bundle(
        tmp_path, manifest={**_MANIFEST, "app_id": app_id}, community_id=community_id
    )
    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    return app_id, community_id


async def _active_row(install_dal: Any, *, app_id: str, community_id: int) -> Any:
    return (
        await install_dal(
            (install_dal.app_active_versions.app_id == app_id)
            & (install_dal.app_active_versions.community_id == community_id)
        ).select()
    ).first()


async def test_reconcile_removed_core_bundles_deletes_a_dropped_system_bundle(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`app_id` dropped from the catalog -- its SYSTEM-owned `app_active_versions` row is GONE.

    Regression for the requirement itself: before this fix the seeder only ever activated,
    never uninstalled, so a bundle removed from `bundles/core-bundles.yaml` left a stale row
    behind forever -- exactly the horizontal-scale drift the requirement names.
    """
    app_id, community_id = await _seeded_system_activation(install_dal, tmp_path, monkeypatch)
    assert await _active_row(install_dal, app_id=app_id, community_id=community_id) is not None

    results, failures = await reconcile_removed_core_bundles(
        install_dal,
        catalog_app_ids=frozenset(),  # app_id no longer in the catalog
    )

    assert failures == 0
    assert [r.outcome for r in results] == ["uninstalled_reconcile"]
    assert results[0].app_id == app_id
    assert await _active_row(install_dal, app_id=app_id, community_id=community_id) is None


async def test_reconcile_removed_core_bundles_preserves_an_app_still_in_the_catalog(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common case every real seeder run hits: nothing dropped, nothing deleted."""
    app_id, community_id = await _seeded_system_activation(install_dal, tmp_path, monkeypatch)

    results, failures = await reconcile_removed_core_bundles(
        install_dal, catalog_app_ids=frozenset({app_id})
    )

    assert failures == 0
    assert results == []
    assert await _active_row(install_dal, app_id=app_id, community_id=community_id) is not None


async def test_reconcile_removed_core_bundles_never_touches_a_human_reactivated_app(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CRITICAL scoping test: a human-owned activation must never be deleted by this sweep.

    A community-admin who later re-activates a dropped core bundle through the human-gated
    `activate_for_community()` path supersedes the SYSTEM-owned `app_install_approvals` row
    with their own `approval_source="human"` one -- the exact same upsert `activate_for_
    community()` already performs on `app_active_versions` for a re-activation. The reconcile
    sweep's query predicate (`approval_source == SYSTEM_ACTOR`) must no longer match this row,
    by construction, even though `app_id` is still absent from the catalog.
    """
    app_id, community_id = await _seeded_system_activation(install_dal, tmp_path, monkeypatch)

    # A human community-admin takes ownership of the same (tenant, community, app_id).
    await activate_for_community(
        install_dal,
        tenant_id=1,
        community_id=community_id,
        app_id=app_id,
        activated_by=7,  # a real human actor id -- never SYSTEM
    )
    approval_row = (
        await install_dal(
            (install_dal.app_install_approvals.app_id == app_id)
            & (install_dal.app_install_approvals.superseded_by == None)  # noqa: E711
        ).select()
    ).first()
    assert approval_row.approval_source == "human"

    results, failures = await reconcile_removed_core_bundles(
        install_dal,
        catalog_app_ids=frozenset(),  # still absent from the catalog
    )

    assert failures == 0
    assert results == []  # never matched -- the human row is not a reconcile candidate at all
    assert await _active_row(install_dal, app_id=app_id, community_id=community_id) is not None


async def test_reconcile_removed_core_bundles_kill_switch_on_preserves_legacy_behavior(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`waddles.disable-seeder-uninstall-reconcile` ON reverts to the legacy activate-only seeder.

    Opt-out kill-switch (critical-rules.md "Core platform mechanisms... opt-out kill-switch"):
    ON is the escape hatch for a same-day mitigation without a redeploy, never the default.
    """
    app_id, community_id = await _seeded_system_activation(install_dal, tmp_path, monkeypatch)
    monkeypatch.setattr(seeder, "feature_enabled", AsyncMock(return_value=True))

    results, failures = await reconcile_removed_core_bundles(
        install_dal, catalog_app_ids=frozenset()
    )

    assert failures == 0
    assert results == []  # kill-switch ON -- no deletes performed
    assert await _active_row(install_dal, app_id=app_id, community_id=community_id) is not None


async def test_reconcile_removed_core_bundles_is_idempotent_on_rerun(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second sweep over an already-deleted row is a clean no-op, never a failure."""
    app_id, community_id = await _seeded_system_activation(install_dal, tmp_path, monkeypatch)

    first_results, first_failures = await reconcile_removed_core_bundles(
        install_dal, catalog_app_ids=frozenset()
    )
    assert first_failures == 0
    assert len(first_results) == 1

    second_results, second_failures = await reconcile_removed_core_bundles(
        install_dal, catalog_app_ids=frozenset()
    )
    assert second_failures == 0
    assert second_results == []  # already gone -- NOT_FOUND swallowed, not re-reported


async def test_run_wires_the_reconcile_sweep_end_to_end(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_run()` itself, not just the unit, performs the sweep.

    A dropped bundle's second `helm upgrade` run deletes its stale `app_active_versions`
    row with a clean (0) exit code.
    """
    _patch_validator_and_storage(monkeypatch)
    _patch_run_dependencies(install_dal, monkeypatch)
    community_id = await _seed_community(install_dal)
    _write_bundle(tmp_path, community_id=community_id)  # ping.manifest.yaml + ping.wasm

    first_catalog = tmp_path / "core-bundles.yaml"
    first_catalog.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": "penguintechinc.waddles.ping",
                        "version": "1.0.0",
                        "language": "rust",
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [
                            {"tenant_slug": TENANT_SLUG, "community_id": community_id}
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert await seeder._run(tmp_path, first_catalog) == 0
    assert (
        await _active_row(
            install_dal, app_id="penguintechinc.waddles.ping", community_id=community_id
        )
        is not None
    )

    # Second run: the catalog no longer lists the bundle at all (dropped entirely).
    second_catalog = tmp_path / "core-bundles-empty.yaml"
    second_catalog.write_text(yaml.safe_dump({"bundles": []}), encoding="utf-8")

    assert await seeder._run(tmp_path, second_catalog) == 0
    assert (
        await _active_row(
            install_dal, app_id="penguintechinc.waddles.ping", community_id=community_id
        )
        is None
    )


async def test_raw_guild_connection_resolves_via_raw_id_and_binds_at_dg_prefixed_source(
    install_dal: Any,
) -> None:
    """Raw guild id -> community via raw id; ingest source registered at svc-ingest's dg-{id}."""
    from services.bundle_install_dal import raw_sql_write

    for ddl in (
        "ALTER TABLE communities ADD COLUMN platform VARCHAR(50)",
        "ALTER TABLE communities ADD COLUMN platform_server_id VARCHAR(255)",
        "ALTER TABLE communities ADD COLUMN is_active BOOLEAN DEFAULT 1",
        "CREATE TABLE IF NOT EXISTS community_servers (id INTEGER PRIMARY KEY, "
        "community_id INTEGER, platform VARCHAR(50), platform_server_id VARCHAR(255), "
        "status VARCHAR(50))",
    ):
        try:
            await raw_sql_write(install_dal, ddl)
        except Exception:  # noqa: BLE001, S110 -- column may already exist in the fixture schema
            pass
    guild = "474965105759748096"
    cid = await _seed_community(install_dal, name="guild-community")
    await raw_sql_write(
        install_dal,
        "INSERT INTO community_servers (community_id, platform, platform_server_id, status) "
        "VALUES (:c, 'discord', :g, 'approved')",
        {"c": cid, "g": guild},
    )
    conn = seeder.PlatformConnection(
        tenant_slug=TENANT_SLUG, platform="discord", source_id=guild, label=guild
    )
    assert (
        await seeder.resolve_connection_community(install_dal, tenant_id=1, connection=conn) == cid
    )

    result = await seeder.seed_platform_connection(install_dal, conn)
    assert result.source_id == f"dg-{guild}"
    assert (
        len(await install_dal(install_dal.ingest_sources.source_id == f"dg-{guild}").select()) == 1
    )
    assert len(await install_dal(install_dal.ingest_sources.source_id == guild).select()) == 0


def test_ingest_source_id_matches_svc_ingest_conventions() -> None:
    assert seeder.ingest_source_id("discord", "123") == "dg-123"
    assert seeder.ingest_source_id("discord", "dg-123") == "dg-123"
    assert seeder.ingest_source_id("twitch", "#PenguinzPlays") == "tw-penguinzplays"
    assert seeder.ingest_source_id("slack", "T1") == "T1"


# ---------------------------------------------------------------------------
# bundle.yaml / hub-manifest.yaml agreement (bundle-mcp P1 Task 7)
# ---------------------------------------------------------------------------


async def test_seed_one_refuses_when_manifest_files_disagree_on_kind(
    install_dal: Any, tmp_path: Path
) -> None:
    entry = _write_bundle(tmp_path)
    entry = CatalogEntry(
        app_id=entry.app_id,
        version=entry.version,
        language=entry.language,
        manifest_path=entry.manifest_path,
        artifact_path=entry.artifact_path,
        activation_targets=entry.activation_targets,
        source_dir="src",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "bundle.yaml").write_text(
        yaml.safe_dump({**_MANIFEST, "kind": "service"}), encoding="utf-8"
    )

    with pytest.raises(CoreBundleSeederError, match="disagree on 'kind'"):
        await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())


async def test_seed_one_matching_manifest_files_seed(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_validator_and_storage(monkeypatch)
    hub = {**_MANIFEST, "kind": "service"}
    entry = _write_bundle(tmp_path, manifest=hub)
    entry = CatalogEntry(
        app_id=entry.app_id,
        version=entry.version,
        language=entry.language,
        manifest_path=entry.manifest_path,
        artifact_path=entry.artifact_path,
        activation_targets=entry.activation_targets,
        source_dir="src",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "bundle.yaml").write_text(yaml.safe_dump(hub), encoding="utf-8")

    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    assert results
    assert {r.app_id for r in results} == {entry.app_id}
    assert all(r.version == entry.version for r in results)
    assert [r.outcome for r in results] == ["made_available", "activated"]


async def test_agreement_check_warns_when_bundle_yaml_absent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    entry = CatalogEntry(
        app_id="penguintechinc.waddles.x",
        version="1.0.0",
        language="python",
        manifest_path="m.yaml",
        artifact_path="a.wasm",
        activation_targets=(),
        source_dir="nope",
    )
    with caplog.at_level("WARNING"):
        seeder._assert_manifest_files_agree(entry, tmp_path, {"kind": "app"})
    assert "core_bundle_agreement_check_skipped" in caplog.text


@pytest.mark.parametrize("bad", [None, [], "x"])
def test_agreement_check_rejects_non_mapping_manifest(tmp_path: Path, bad: Any) -> None:
    entry = CatalogEntry(
        app_id="penguintechinc.waddles.x",
        version="1.0.0",
        language="python",
        manifest_path="m.yaml",
        artifact_path="a.wasm",
        activation_targets=(),
        source_dir="src",
    )
    with pytest.raises(CoreBundleSeederError, match="not a mapping"):
        seeder._assert_manifest_files_agree(entry, tmp_path, bad)


def test_real_catalog_bundle_yaml_and_hub_manifest_agree() -> None:
    """Every real core bundle's two manifest files agree (denominator asserted > 0)."""
    bundles_dir = Path(__file__).resolve().parents[2] / "bundles"
    checked = 0
    for entry in load_catalog(bundles_dir / "core-bundles.yaml"):
        sdk = bundles_dir / entry.source_dir / "bundle.yaml"
        if not entry.source_dir or not sdk.is_file():
            continue
        hub = yaml.safe_load((bundles_dir / entry.source_dir / "hub-manifest.yaml").read_text())
        seeder._assert_manifest_files_agree(entry, bundles_dir, hub)
        checked += 1
    assert checked > 0


_CONNECTOR_APP_IDS = (
    "penguintechinc.waddles.twitch",
    "penguintechinc.waddles.discord",
    "penguintechinc.waddles.youtube",
    "penguintechinc.waddles.wix",
)
#: Connectors whose manifest declares the dangerous `connector.pii.read`. Wix is events-only (it
#: syncs Wix Events and ingests no member data), so it declares -- and is granted -- none.
_PII_READ_CONNECTORS = frozenset(_CONNECTOR_APP_IDS) - {"penguintechinc.waddles.wix"}


def test_real_catalog_has_the_connector_tools_rows() -> None:
    """P6b: twitch/discord/youtube/wix connectors are catalog rows (connector-tools shape)."""
    bundles_dir = Path(__file__).resolve().parents[2] / "bundles"
    by_id = {e.app_id: e for e in load_catalog(bundles_dir / "core-bundles.yaml")}
    raw = yaml.safe_load((bundles_dir / "core-bundles.yaml").read_text())["bundles"]
    raw_by_id = {r["app_id"]: r for r in raw}
    for app_id in _CONNECTOR_APP_IDS:
        platform = app_id.rsplit(".", 1)[1]
        assert app_id in by_id, app_id
        row = raw_by_id[app_id]
        assert (row["language"], row["wit_world"], row["kind"]) == (
            "rust",
            "connector-tools",
            "service",
        )
        assert row["source_dir"] == f"rust/{platform}"
        # discord/wix flat filenames are `<platform>-connector.*`: plain `<platform>.*` is the
        # python app's (the flat /core-bundles/ namespace must stay collision-free).
        stem = f"{platform}-connector" if platform in ("discord", "wix") else platform
        assert row["artifact_path"] == f"{stem}.wasm"
        assert row["manifest_path"] == f"{stem}.manifest.yaml"


def test_real_catalog_has_the_spectrum_connector_row() -> None:
    """#486: the inbound-only Spectrum connector is a catalog row on the `connector` world."""
    bundles_dir = Path(__file__).resolve().parents[2] / "bundles"
    entry = {e.app_id: e for e in load_catalog(bundles_dir / "core-bundles.yaml")}[
        "penguintechinc.waddles.spectrum"
    ]
    raw = {
        r["app_id"]: r
        for r in yaml.safe_load((bundles_dir / "core-bundles.yaml").read_text())["bundles"]
    }["penguintechinc.waddles.spectrum"]
    assert (raw["language"], raw["wit_world"], raw["kind"]) == ("rust", "connector", "service")
    assert raw["source_dir"] == "rust/spectrum"
    assert (raw["manifest_path"], raw["artifact_path"]) == (
        "spectrum.manifest.yaml",
        "spectrum.wasm",
    )
    hub = yaml.safe_load((bundles_dir / "rust/spectrum/hub-manifest.yaml").read_text())
    seeder._assert_manifest_files_agree(entry, bundles_dir, hub)


@pytest.mark.parametrize("app_id", _CONNECTOR_APP_IDS)
async def test_seed_one_seeds_each_real_connector_row_and_grants_its_declared_permissions(
    app_id: str, install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeds every connector from the REAL catalog + REAL hub-manifest (wasm bytes faked).

    `wit_world: connector-tools` never reaches the seeder's validation, so the row seeds like any
    rust service; as a core bundle the seeder pre-grants EVERY declared permission
    and nothing else -- including the dangerous `connector.pii.read` only where the manifest
    declares it (not for the events-only Wix connector).
    """
    _patch_validator_and_storage(monkeypatch)
    bundles_dir = Path(__file__).resolve().parents[2] / "bundles"  # noqa: ASYNC240
    catalog = {e.app_id: e for e in load_catalog(bundles_dir / "core-bundles.yaml")}
    real = catalog[app_id]
    (tmp_path / real.manifest_path).write_bytes(
        (bundles_dir / real.source_dir / "hub-manifest.yaml").read_bytes()
    )
    (tmp_path / real.artifact_path).write_bytes(_COMPONENT_BYTES)
    community_id = await _seed_community(install_dal)
    entry = CatalogEntry(
        app_id=real.app_id,
        version=real.version,
        language=real.language,
        manifest_path=real.manifest_path,
        artifact_path=real.artifact_path,
        activation_targets=(ActivationTarget(tenant_slug=TENANT_SLUG, community_id=community_id),),
    )

    results = await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())

    assert [r.outcome for r in results] == ["made_available", "activated"]
    grants = await install_dal(install_dal.community_permission_grants.app_id == app_id).select()
    granted = {row.permission_id for row in grants}
    declared = {
        p["id"]
        for p in yaml.safe_load((bundles_dir / real.source_dir / "hub-manifest.yaml").read_text())[
            "permissions"
        ]
    }
    assert declared, f"{app_id} declares no permissions"
    assert granted == declared
    assert ("connector.pii.read" in granted) == (app_id in _PII_READ_CONNECTORS)


def test_real_catalog_manifest_and_artifact_filenames_are_unique() -> None:
    """regression: the connector `discord.wasm` collided with the python discord app's output.

    Every row lands in ONE flat `/core-bundles/` dir (python rows via `dist/.` COPY), so a
    duplicate `manifest_path`/`artifact_path` silently overwrites another bundle's files.
    """
    bundles_dir = Path(__file__).resolve().parents[2] / "bundles"
    rows = yaml.safe_load((bundles_dir / "core-bundles.yaml").read_text())["bundles"]
    assert len(rows) > 50, f"only {len(rows)} catalog rows examined"
    for key in ("manifest_path", "artifact_path"):
        names = [r[key] for r in rows]
        dupes = sorted({n for n in names if names.count(n) > 1})
        assert not dupes, f"duplicate {key} in core-bundles.yaml: {dupes}"


def _service_manifest() -> Any:
    """The `_MANIFEST` fixture parsed, then flipped to `kind: service` (trusted-source shape)."""
    import dataclasses

    from services.bundle_manifest_v2 import parse_bundle_manifest_v2

    manifest = parse_bundle_manifest_v2(
        dict(_MANIFEST),
        known_custom_platforms=frozenset(),
        allow_wildcard_consumes=False,
        allow_prebuilt=True,
        trusted_source=True,
    )
    return dataclasses.replace(manifest, kind="service")


async def test_ensure_app_catalog_row_writes_the_manifest_kind_on_insert(install_dal: Any) -> None:
    """Regression: a fresh catalog row carries the manifest kind, not the column default.

    The INSERT used to omit `kind`, so every seeded `kind: service` bundle was catalogued as
    an app and `_validate_requested_tool_targets` rejected it (`tool_target_not_service`).
    """
    manifest = _service_manifest()
    await seeder._ensure_app_catalog_row(install_dal, manifest)
    row = (await install_dal(install_dal.app_catalog.app_id == manifest.app_id).select()).first()
    assert row.kind == "service"


@pytest.mark.parametrize("stale_kind", ["app", None])
async def test_ensure_app_catalog_row_repairs_a_stale_kind_idempotently(
    install_dal: Any, stale_kind: str | None
) -> None:
    """A row seeded before the fix (kind 'app'/NULL) is reconciled to the manifest kind."""
    from services.bundle_install_dal import raw_sql_write

    manifest = _service_manifest()
    await seeder._ensure_app_catalog_row(install_dal, manifest)
    await raw_sql_write(
        install_dal,
        "UPDATE app_catalog SET kind = :k WHERE app_id = :a",
        {"k": stale_kind, "a": manifest.app_id},
    )
    for _ in range(2):  # second pass is a no-op
        await seeder._ensure_app_catalog_row(install_dal, manifest)
        row = (
            await install_dal(install_dal.app_catalog.app_id == manifest.app_id).select()
        ).first()
        assert row.kind == "service"


async def test_ensure_app_catalog_row_persists_vendor_attribution(install_dal: Any) -> None:
    """A fresh catalog row stores author/source_url so the marketplace can derive its vendor."""
    manifest = _service_manifest()
    await seeder._ensure_app_catalog_row(install_dal, manifest)
    row = (await install_dal(install_dal.app_catalog.app_id == manifest.app_id).select()).first()
    assert row.author == "github:penguintechinc"


async def test_ensure_app_catalog_row_backfills_null_attribution_idempotently(
    install_dal: Any,
) -> None:
    """Rows seeded before attribution was written (NULL author/source_url) are reconciled."""
    import dataclasses

    from services.bundle_install_dal import raw_sql_write

    manifest = dataclasses.replace(
        _service_manifest(), source_url="https://github.com/penguintechinc/waddles/tree/main/x"
    )
    await seeder._ensure_app_catalog_row(install_dal, manifest)
    await raw_sql_write(
        install_dal,
        "UPDATE app_catalog SET author = NULL, source_url = NULL WHERE app_id = :a",
        {"a": manifest.app_id},
    )
    for _ in range(2):  # second pass is a no-op
        await seeder._ensure_app_catalog_row(install_dal, manifest)
        row = (
            await install_dal(install_dal.app_catalog.app_id == manifest.app_id).select()
        ).first()
        assert row.author == "github:penguintechinc"
        assert row.source_url == manifest.source_url


@pytest.mark.parametrize(
    ("author", "source_url", "ok"),
    [
        pytest.param("github:some-org", None, True, id="github-author"),
        pytest.param("Plain Name", "https://github.com/some-org/repo/tree/main/x", True, id="url"),
        pytest.param("Plain Name", None, False, id="neither"),
        pytest.param(None, "https://gitlab.com/o/r", False, id="non-github-url"),
    ],
)
def test_assert_vendor_derivable(author: str | None, source_url: str | None, ok: bool) -> None:
    """The seeder refuses a bundle that no GitHub org can be attributed to."""
    import dataclasses

    manifest = dataclasses.replace(_service_manifest(), author=author, source_url=source_url)
    if ok:
        seeder._assert_vendor_derivable(manifest)
    else:
        with pytest.raises(CoreBundleSeederError, match="vendor"):
            seeder._assert_vendor_derivable(manifest)


def test_every_real_core_bundle_manifest_has_a_derivable_vendor() -> None:
    """Denominator-counted: every shipped first-party manifest passes the seeder vendor gate."""
    from services.bundle_manifest_v2 import parse_bundle_manifest_v2

    bundles_dir = Path(__file__).resolve().parents[2] / "bundles"
    entries = seeder.load_catalog(bundles_dir / "core-bundles.yaml")
    checked = 0
    for entry in entries:
        raw = yaml.safe_load((bundles_dir / entry.source_dir / "hub-manifest.yaml").read_text())
        manifest = parse_bundle_manifest_v2(
            raw,
            known_custom_platforms=frozenset(),
            allow_wildcard_consumes=False,
            allow_prebuilt=True,
            trusted_source=True,
        )
        seeder._assert_vendor_derivable(manifest)
        checked += 1
    assert checked >= 100, f"only {checked} manifests examined"


def _single_row_catalog(tmp_path: Path, entry: CatalogEntry, language: str) -> Path:
    """Write a one-row catalog for `entry` with the given `language`; return its path."""
    catalog_path = tmp_path / "core-bundles.yaml"
    catalog_path.write_text(
        yaml.safe_dump(
            {
                "bundles": [
                    {
                        "app_id": entry.app_id,
                        "version": entry.version,
                        "language": language,
                        "manifest_path": "ping.manifest.yaml",
                        "artifact_path": "ping.wasm",
                        "activation_targets": [{"tenant_slug": TENANT_SLUG}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return catalog_path


@pytest.mark.parametrize(
    "language", ["python", "javascript", "nodejs", "typescript", "TypeScript", "ruby"]
)
async def test_scripted_digest_mismatch_is_a_logged_counted_noop_keeping_the_row(
    install_dal: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    language: str,
) -> None:
    """Policy: scripted (python/node/ts) bundles are not byte-checked; logged, counted, kept."""
    _patch_validator_and_storage(monkeypatch)
    rust_entry = _write_bundle(tmp_path)
    entry = replace(rust_entry, language=language)
    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    before = (await install_dal(install_dal.app_versions.app_id == entry.app_id).select()).first()

    (tmp_path / "ping.wasm").write_bytes(_COMPONENT_BYTES + b"-different-content")
    drift: list[str] = []
    with caplog.at_level("INFO", logger="waddles.hub_api.core_bundle_seeder"):
        await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock(), digest_drift=drift)

    rows = await install_dal(install_dal.app_versions.app_id == entry.app_id).select()
    assert len(rows) == 1
    assert rows.first().artifact_digest == before.artifact_digest  # existing row kept
    assert len(drift) == 1
    assert f"existing={before.artifact_digest[:12]}" in drift[0]
    assert f"{entry.app_id}@{entry.version}" in drift[0]
    warnings = [
        r
        for r in caplog.records
        if r.levelname == "WARNING" and "byte-check not enforced (policy)" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert entry.app_id in warnings[0].getMessage()
    assert warnings[0].existing_digest_prefix == before.artifact_digest[:12]
    assert warnings[0].this_build_digest_prefix != warnings[0].existing_digest_prefix


@pytest.mark.parametrize(
    "language", ["python", "javascript", "nodejs", "typescript", "TypeScript", "ruby"]
)
async def test_run_scripted_digest_mismatch_is_not_a_conflict_or_failure(
    install_dal: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    language: str,
) -> None:
    """`_run()`: exit 0, NOT in skipped_conflicts, counted in digest_drift_not_enforced."""
    _patch_validator_and_storage(monkeypatch)
    _patch_run_dependencies(install_dal, monkeypatch)
    entry = _write_bundle(tmp_path)
    catalog_path = _single_row_catalog(tmp_path, entry, language)

    assert await seeder._run(tmp_path, catalog_path) == 0
    (tmp_path / "ping.wasm").write_bytes(_COMPONENT_BYTES + b"-drifted")
    with caplog.at_level("INFO", logger="waddles.hub_api.core_bundle_seeder"):
        assert await seeder._run(tmp_path, catalog_path) == 0

    summary = [
        r for r in caplog.records if r.getMessage().startswith("core-bundle-seeder: summary")
    ][-1]
    assert summary.failures == 0
    assert summary.skipped_conflicts == []
    assert len(summary.digest_drift_not_enforced) == 1
    assert not [r for r in caplog.records if getattr(r, "error_code", None) == "digest_conflict"]


@pytest.mark.parametrize("language", ["rust", "csharp", "go", "RUST"])
async def test_compiled_digest_mismatch_still_raises_digest_conflict(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    """Compiled (rust/csharp/go) bundles keep the strict 409 digest_conflict byte check."""
    _patch_validator_and_storage(monkeypatch)
    entry = replace(_write_bundle(tmp_path), language=language)
    await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())
    (tmp_path / "ping.wasm").write_bytes(_COMPONENT_BYTES + b"-different-content")

    drift: list[str] = []
    with pytest.raises(ApiError) as excinfo:
        await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock(), digest_drift=drift)
    assert excinfo.value.code == "digest_conflict"
    assert excinfo.value.status_code == 409
    assert drift == []


async def test_unknown_catalog_language_fails_loud(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A language that is neither compiled nor scripted is a loud seeder error, not a guess."""
    _patch_validator_and_storage(monkeypatch)
    entry = replace(_write_bundle(tmp_path), language="cobol")
    with pytest.raises(CoreBundleSeederError, match="unknown catalog language 'cobol'"):
        await seed_one(install_dal, entry, tmp_path, valkey_client=AsyncMock())


async def test_run_unknown_catalog_language_fails_the_run(
    install_dal: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_run()` counts an unknown-language row as a failure (non-zero exit)."""
    _patch_validator_and_storage(monkeypatch)
    _patch_run_dependencies(install_dal, monkeypatch)
    entry = _write_bundle(tmp_path)
    catalog_path = _single_row_catalog(tmp_path, entry, "cobol")
    assert await seeder._run(tmp_path, catalog_path) == 1


def test_every_catalog_language_is_classified_compiled_or_scripted() -> None:
    """Every real catalog row's language is known to the digest policy (no unknown fails loud)."""
    catalog = Path(__file__).resolve().parents[2] / "bundles" / "core-bundles.yaml"
    entries = seeder.load_catalog(catalog)
    assert len(entries) >= 100
    known = seeder.COMPILED_LANGUAGES | seeder.SCRIPTED_LANGUAGES
    unknown = {seeder.normalize_language(e.language) for e in entries} - known
    assert not unknown, f"unclassified catalog languages: {unknown}"


def test_language_classes_are_disjoint_and_exactly_the_owner_policy() -> None:
    """Compiled = rust/csharp/go; scripted = python + node aliases + typescript + ruby; disjoint."""
    assert seeder.COMPILED_LANGUAGES == frozenset({"rust", "csharp", "go"})
    assert seeder.SCRIPTED_LANGUAGES == frozenset(
        {"python", "javascript", "nodejs", "typescript", "ruby"}
    )
    assert not seeder.COMPILED_LANGUAGES & seeder.SCRIPTED_LANGUAGES
    assert seeder.normalize_language("  NodeJS ") == "nodejs"


def test_language_sets_stay_plain_frozenset_string_literals() -> None:
    """The Rust executor_profile parity test parses these textually -- keep the literal shape."""
    src = (Path(__file__).resolve().parents[1] / "cli" / "seed_core_bundles.py").read_text()
    for name in ("COMPILED_LANGUAGES", "SCRIPTED_LANGUAGES"):
        match = re.search(
            rf"^{name} = frozenset\(\{{((?:\s*\"[a-z0-9_-]+\",?)+)\s*\}}\)$", src, re.M
        )
        assert match, f"{name} is no longer a plain frozenset literal of string literals"
