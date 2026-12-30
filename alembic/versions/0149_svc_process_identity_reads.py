"""Column-scoped read-only identity mapping access for `waddles_svc_process` (issue #1307).

User decision 2026-11-13 (issue #1307): `hub-api` is the authoritative writer/minter of
`ephemeral_pseudonyms`; `svc-process` reads already-minted mappings straight from the read-only
PostgreSQL replica (`core/svc_process/src/identity_db.rs`) under its own least-privilege role
(`waddles_svc_process`), calling `hub-api` `MintEphemeralPseudonyms` ONLY on a replica miss.

Grants (SELECT only, column-scoped -- NEVER `handle`, `handle_seen_at`, `display_name`,
`username`, `email`, `password_hash`, `platform_username` or any write anywhere):

  - `ephemeral_pseudonyms (tenant_id, platform, platform_user_id, pseudonym)` -- unlinked
    platform-account -> pseudonym UUID mapping, filtered by `tenant_id`.
  - `hub_user_identities (hub_user_id, platform, platform_user_id)` -- linked platform account
    lookup key (join key to `hub_users`).
  - `hub_users (id, uuid)` -- external pseudonym UUID for linked hub accounts.
  - `community_members (community_id, user_id, platform, platform_user_id)` -- tenant-membership
    gate for linked hub accounts (matches `resolve_identity_uuid()` in 0048/0105).
  - `tenants (id, slug)` -- slug -> numeric `tenant_id` resolution for legacy v2 envelopes.

`communities (id, tenant_id, public_id)` is already granted to `waddles_svc_process` by 0132.
The same grants are declared in `config/postgres/service-roles.yaml`, which
`migrations/run-alembic.sh` re-asserts with `service_roles.py reconcile --strict`.

Idempotent and fresh-replay / minimal-bootstrap safe (matches `0101_svc_ingest_display_names`):
skips cleanly if the role, table, or columns do not yet exist. Downgrade revokes exactly these
column grants so no `pg_attribute.attacl` entry blocks `DROP ROLE`.

Revision ID: 0149_svc_process_identity_reads
Revises: 0148_retire_member_role
Create Date: 2026-12-22
"""

from __future__ import annotations

from alembic import op

revision = "0149_svc_process_identity_reads"
down_revision = "0148_retire_member_role"
branch_labels = None
depends_on = None

_ROLE = "waddles_svc_process"

#: table -> non-PII columns granted SELECT. Fixed literals, never user input.
GRANTS: dict[str, tuple[str, ...]] = {
    "ephemeral_pseudonyms": ("tenant_id", "platform", "platform_user_id", "pseudonym"),
    "hub_user_identities": ("hub_user_id", "platform", "platform_user_id"),
    "hub_users": ("id", "uuid"),
    "community_members": ("community_id", "user_id", "platform", "platform_user_id"),
    "tenants": ("id", "slug"),
}


def _guarded(table: str, cols: tuple[str, ...], body: str) -> str:
    """Run `body` only if the role, `table`, and every one of `cols` exist (fresh-replay safe)."""
    col_list = ", ".join(f"'{c}'" for c in cols)
    return (
        "DO $$ BEGIN\n"  # nosec B608 -- fixed literals only
        f"  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{_ROLE}')\n"
        f"     AND to_regclass('public.{table}') IS NOT NULL\n"
        "     AND (SELECT count(*) FROM information_schema.columns\n"
        f"          WHERE table_schema = 'public' AND table_name = '{table}'\n"
        f"            AND column_name IN ({col_list})) = {len(cols)} THEN\n"
        f"    {body}\n"
        "  END IF;\n"
        "END $$;"
    )


def upgrade() -> None:
    """Grant column-scoped SELECT on non-PII identity mapping columns to svc-process."""
    for table, cols in GRANTS.items():
        op.execute(
            _guarded(
                table,
                cols,
                f"GRANT SELECT ({', '.join(cols)}) ON {table} TO {_ROLE};",
            )
        )


def downgrade() -> None:
    """Revoke exactly the column grants this revision added (back to 0148's state)."""
    for table, cols in GRANTS.items():
        op.execute(
            _guarded(
                table,
                cols,
                f"REVOKE SELECT ({', '.join(cols)}) ON {table} FROM {_ROLE};",
            )
        )
