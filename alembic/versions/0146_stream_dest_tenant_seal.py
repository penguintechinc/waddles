"""Per-tenant relay-destination seal: seal metadata + health columns, `stream-relay` audit purpose.

`streaming_destinations` (0077) holds owner-entered restream credentials. Until now they were
sealed with the PLATFORM key (`provider_connections.vault.seal_secret`), which svc-streaming
must never hold, so the relay could not open them. New writes are sealed under the tenant's
`stream-relay` subkey (HKDF of the tenant at-rest DEK under its own lineage label, served by
`KeyService.GetTenantDek(STREAM_RELAY)` to svc-streaming only). This revision adds:

- `seal_format SMALLINT NOT NULL DEFAULT 1` -- int enum: 1 = legacy platform-key seal (hub-api
  readable only; flagged for owner re-entry), 2 = per-tenant `stream-relay` envelope.
- `dek_version INTEGER` -- the tenant DEK version a format-2 row was sealed under (NULL for 1).
- `platform_code SMALLINT` -- int enum mirror of `platform` (1 twitch, 2 youtube, 3 facebook,
  4 kick, 5 custom), backfilled; the string column stays one release, then is dropped.
- `last_result_code SMALLINT`, `last_checked_at TIMESTAMPTZ` -- relay health, written by
  svc-streaming (column-scoped UPDATE grant in config/postgres/service-roles.yaml).
- `keystore.stream_dek_issuances` purpose CHECK += 'stream-relay' (0120 pattern).

Same two-environment rule as 0077: a missing `streaming_destinations` is a no-op only on the
minimal CI bootstrap (empty legacy ledger); a populated ledger without the table raises.
Downgrade drops exactly the added columns and restores the two-lineage audit CHECK (NOT VALID:
audit rows are never deleted).

Revision ID: 0146_stream_dest_tenant_seal
Revises: 0145_radio_station_default
Create Date: 2026-12-03
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from alembic import op

revision = "0146_stream_dest_tenant_seal"
down_revision = "0145_radio_station_default"
branch_labels = None
depends_on = None

_LOG = logging.getLogger("alembic.runtime.migration")

_AUDIT_TABLE = "keystore.stream_dek_issuances"
_AUDIT_CONSTRAINT = "ck_stream_dek_issuances_purpose"

_UPGRADE_DESTINATIONS = (
    "ALTER TABLE streaming_destinations "
    "ADD COLUMN IF NOT EXISTS seal_format SMALLINT NOT NULL DEFAULT 1",
    "ALTER TABLE streaming_destinations ADD COLUMN IF NOT EXISTS dek_version INTEGER",
    "ALTER TABLE streaming_destinations ADD COLUMN IF NOT EXISTS platform_code SMALLINT",
    "ALTER TABLE streaming_destinations ADD COLUMN IF NOT EXISTS last_result_code SMALLINT",
    "ALTER TABLE streaming_destinations ADD COLUMN IF NOT EXISTS last_checked_at TIMESTAMPTZ",
    """
    UPDATE streaming_destinations SET platform_code = CASE platform
        WHEN 'twitch' THEN 1 WHEN 'youtube' THEN 2 WHEN 'facebook' THEN 3
        WHEN 'kick' THEN 4 WHEN 'custom' THEN 5 END
     WHERE platform_code IS NULL
    """,
    "ALTER TABLE streaming_destinations DROP CONSTRAINT IF EXISTS ck_streaming_destinations_seal",
    """
    ALTER TABLE streaming_destinations ADD CONSTRAINT ck_streaming_destinations_seal CHECK (
        (seal_format = 1 AND dek_version IS NULL)
        OR (seal_format = 2 AND dek_version IS NOT NULL AND dek_version >= 1))
    """,
    "ALTER TABLE streaming_destinations "
    "DROP CONSTRAINT IF EXISTS ck_streaming_destinations_platform_code",
    """
    ALTER TABLE streaming_destinations ADD CONSTRAINT ck_streaming_destinations_platform_code
        CHECK (platform_code IS NULL OR platform_code BETWEEN 1 AND 5)
    """,
    """
    COMMENT ON COLUMN streaming_destinations.seal_format IS
        '1 = legacy platform-key seal (hub-api only, re-entry required); 2 = tenant stream-relay envelope'
    """,
)

_DOWNGRADE_DESTINATIONS = (
    "ALTER TABLE streaming_destinations DROP CONSTRAINT IF EXISTS ck_streaming_destinations_seal",
    "ALTER TABLE streaming_destinations "
    "DROP CONSTRAINT IF EXISTS ck_streaming_destinations_platform_code",
    "ALTER TABLE streaming_destinations DROP COLUMN IF EXISTS last_checked_at",
    "ALTER TABLE streaming_destinations DROP COLUMN IF EXISTS last_result_code",
    "ALTER TABLE streaming_destinations DROP COLUMN IF EXISTS platform_code",
    "ALTER TABLE streaming_destinations DROP COLUMN IF EXISTS dek_version",
    "ALTER TABLE streaming_destinations DROP COLUMN IF EXISTS seal_format",
)

_DROP_PURPOSE_CHECKS = """
DO $$
DECLARE c record;
BEGIN
    IF to_regclass('keystore.stream_dek_issuances') IS NULL THEN
        RETURN;
    END IF;
    FOR c IN
        SELECT con.conname
        FROM pg_constraint con
        WHERE con.conrelid = 'keystore.stream_dek_issuances'::regclass
          AND con.contype = 'c'
          AND pg_get_constraintdef(con.oid) LIKE '%purpose%'
          AND pg_get_constraintdef(con.oid) NOT LIKE '%outcome%'
    LOOP
        EXECUTE format('ALTER TABLE keystore.stream_dek_issuances DROP CONSTRAINT %I', c.conname);
    END LOOP;
END $$
"""


def _table_present(conn: Connection, name: str) -> bool:
    """True when `name` (schema-qualified or public) resolves to a relation."""
    return bool(conn.execute(sa.text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name}).scalar())


def _legacy_ledger_present(conn: Connection) -> bool:
    """True when ``schema_migrations`` exists with at least one row (0077's rule)."""
    if not _table_present(conn, "public.schema_migrations"):
        return False
    return bool(conn.execute(sa.text("SELECT EXISTS (SELECT 1 FROM schema_migrations)")).scalar())


def _set_audit_check(conn: Connection, lineages: tuple[str, ...], *, not_valid: bool) -> None:
    """Replace the issuance-audit purpose CHECK with one allowing exactly `lineages`."""
    if not _table_present(conn, _AUDIT_TABLE):
        return
    op.execute(_DROP_PURPOSE_CHECKS)
    allowed = ", ".join(f"'{lineage}'" for lineage in lineages)
    suffix = " NOT VALID" if not_valid else ""
    op.execute(
        f"ALTER TABLE {_AUDIT_TABLE} ADD CONSTRAINT {_AUDIT_CONSTRAINT} "
        f"CHECK (purpose IS NULL OR purpose IN ({allowed})){suffix}"
    )


def upgrade() -> None:
    """Add the seal/health columns and widen the audit purpose CHECK to `stream-relay`."""
    conn = op.get_bind()
    _set_audit_check(conn, ("ingest-stream", "at-rest", "stream-relay"), not_valid=False)
    if not _table_present(conn, "public.streaming_destinations"):
        if _legacy_ledger_present(conn):
            raise RuntimeError(
                "0146: legacy ledger is populated but streaming_destinations (0077) is missing; "
                "refusing to continue on an incomplete baseline."
            )
        _LOG.warning("0146: streaming_destinations absent (minimal/CI bootstrap) -- skipping DDL")
        return
    for statement in _UPGRADE_DESTINATIONS:
        op.execute(sa.text(statement))


def downgrade() -> None:
    """Drop exactly the added columns/constraints; audit CHECK back to two lineages (NOT VALID)."""
    conn = op.get_bind()
    if _table_present(conn, "public.streaming_destinations"):
        for statement in _DOWNGRADE_DESTINATIONS:
            op.execute(sa.text(statement))
    _set_audit_check(conn, ("ingest-stream", "at-rest"), not_valid=True)
