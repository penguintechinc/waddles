"""Seed the per-action Community Access Token (CAT) scopes into `permission_scopes`.

CATs fail closed (#1546): only routes opted in with `allow_cat` accept them, each with ONE
per-action scope. `POST /api/v1/admin/<id>/tokens/cats` validates requested scopes against the
`permission_scopes` catalog by `scope_key`, so every CAT-grantable scope must have a catalog row
or it can never be minted. Source of truth: `hub_api/services/cat_scopes.py::CAT_SCOPE_DESCRIPTIONS`
(pinned equal by `hub_api/tests/test_cat_admin_optins.py`).

`scope_name` (the legacy NOT NULL UNIQUE key from `011_add_scoped_tokens.sql`) is set to the same
value as `scope_key`. Idempotent (`ON CONFLICT DO NOTHING`, then a `scope_key` backfill for a row
that already existed under the same `scope_name`); a missing table is a no-op (fresh-replay safe).

Revision ID: 0149_cat_admin_scopes
Revises: 0148_retire_member_role
Create Date: 2026-11-27
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0149_cat_admin_scopes"
down_revision = "0148_retire_member_role"
branch_labels = None
depends_on = None

#: (scope_key, display_name, category, risk_level). Mirrors `services.cat_scopes`.
CAT_SCOPES: tuple[tuple[str, str, str, str], ...] = (
    ("overlay:browser_sources.read", "Read browser-source (overlay) URLs", "overlay", "medium"),
    ("overlay:browser_sources.rotate", "Regenerate browser-source keys", "overlay", "medium"),
    ("music:settings.read", "Read music station settings", "music", "low"),
    ("music:station.manage", "Administer the community music station", "music", "medium"),
    ("music:providers.read", "List connected music providers", "music", "low"),
    ("music:providers.disconnect", "Disconnect a music provider", "music", "medium"),
    ("music:radio.read", "List radio stations", "music", "low"),
    ("music:radio.add", "Add a radio station", "music", "medium"),
    ("music:radio.remove", "Remove a radio station", "music", "medium"),
    ("community.announcements:read", "Read community announcements", "announcements", "low"),
    ("community.announcements:create", "Create community announcements", "announcements", "medium"),
    (
        "community.announcements:publish",
        "Publish community announcements",
        "announcements",
        "medium",
    ),
    ("workflow:read", "Read community workflows", "workflow", "low"),
    ("workflow:create", "Create community workflows", "workflow", "high"),
    ("workflow:update", "Update community workflows", "workflow", "high"),
    ("workflow:delete", "Delete community workflows", "workflow", "high"),
    ("community.loyalty:read", "Read loyalty configuration", "loyalty", "low"),
    ("community.loyalty:write", "Update loyalty configuration", "loyalty", "medium"),
)

#: Scope names that did not exist anywhere before this revision (safe to delete on downgrade).
NEW_KEYS: tuple[str, ...] = tuple(
    key
    for key, *_ in CAT_SCOPES
    if key
    not in {
        "music:station.manage",
        "community.announcements:read",
        "community.loyalty:read",
        "community.loyalty:write",
    }
)

def _catalog_columns() -> set[str]:
    """Columns of `permission_scopes` (empty when the table does not exist)."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'permission_scopes'"
        )
    )
    return {str(r[0]) for r in rows}


def upgrade() -> None:
    """Insert one catalog row per CAT-grantable scope (column-aware; skips existing keys).

    The table exists in two historical shapes (`011_add_scoped_tokens.sql` with `scope_name`/
    `risk_level`, or the hub-api bind with `scope_key`/`display_name` only), so the INSERT names
    only the columns present. A row is skipped when its key already exists under either name.
    """
    cols = _catalog_columns()
    if "scope_key" not in cols:
        return
    bind = op.get_bind()
    for key, display, category, risk in CAT_SCOPES:
        values: dict[str, str] = {"scope_key": key}
        for col, val in (
            ("scope_name", key),
            ("display_name", display),
            ("description", display),
            ("category", category),
            ("risk_level", risk),
        ):
            if col in cols:
                values[col] = val
        match = "scope_key = :scope_key"
        if "scope_name" in cols:
            match += " OR scope_name = :scope_key"
        exists = bind.execute(
            sa.text(f"SELECT id, scope_key FROM permission_scopes WHERE {match}"),  # nosec B608
            {"scope_key": key},
        ).first()
        if exists is not None:
            if exists[1] is None:
                bind.execute(
                    sa.text("UPDATE permission_scopes SET scope_key = :scope_key WHERE id = :id"),
                    {"scope_key": key, "id": exists[0]},
                )
            continue
        names = ", ".join(values)
        params = ", ".join(f":{c}" for c in values)
        bind.execute(
            sa.text(f"INSERT INTO permission_scopes ({names}) VALUES ({params})"),  # nosec B608
            values,
        )


def downgrade() -> None:
    """Remove the catalog rows for the CAT scopes this revision introduced.

    `music:station.manage`, `community.announcements:read` and the loyalty scopes may predate
    this revision as catalog rows elsewhere, so downgrade removes only the scopes NEW here.
    """
    if "scope_key" not in _catalog_columns():
        return
    bind = op.get_bind()
    for key in NEW_KEYS:
        bind.execute(sa.text("DELETE FROM permission_scopes WHERE scope_key = :k"), {"k": key})
