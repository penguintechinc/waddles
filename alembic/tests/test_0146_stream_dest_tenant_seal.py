"""Tests for 0146_stream_dest_tenant_seal.

Metadata (id length, chained off 0145, single head) and the svc-streaming grant catalog run
everywhere; the real-Postgres round-trip (columns, platform_code backfill, seal CHECK,
`stream-relay` audit purpose, downgrade drops exactly the added columns) runs where docker is.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg2
import psycopg2.errors
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from pg_docker import (
    DOCKER_AVAILABLE,
    REPO_ROOT,
    PgTestDatabase,
    alembic_cli,
    load_service_roles_module,
    migrated_postgres,
)

_MIGRATION = Path(__file__).resolve().parent.parent / "versions" / "0146_stream_dest_tenant_seal.py"
_PRIOR = "0145_radio_station_default"
_ADDED = {"seal_format", "dek_version", "platform_code", "last_result_code", "last_checked_at"}


def _load() -> ModuleType:
    """Import the migration module by path."""
    spec = importlib.util.spec_from_file_location("migration_0146", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _owner(db: PgTestDatabase) -> Any:
    """Autocommit owner connection."""
    conn = psycopg2.connect(
        host=db.host,
        port=db.port,
        user=db.user,
        password=db.password,
        dbname=db.dbname,
        connect_timeout=10,
    )
    conn.autocommit = True
    return conn


def _columns(owner: Any) -> set[str]:
    """Column names currently on `streaming_destinations`."""
    with owner.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'streaming_destinations'"
        )
        return {row[0] for row in cur.fetchall()}


def test_metadata_single_head_off_0145() -> None:
    """Revision id <= 32 chars, chained off 0145, and the graph has exactly one head."""
    m = _load()
    assert (m.revision, m.down_revision) == ("0146_stream_dest_tenant_seal", _PRIOR)
    assert len(m.revision) <= 32
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f"alembic heads: {heads}"


def test_svc_streaming_role_reads_destinations_and_updates_only_health_columns() -> None:
    """The migration and the role catalog agree: SELECT + column UPDATE(health) only."""
    roles = load_service_roles_module()
    catalog = roles.load_catalog()
    spec = next(r for r in catalog.roles if r.name == "waddles_svc_streaming")
    assert spec.tables["streaming_destinations"] == frozenset({"SELECT"})
    assert dict(spec.columns["streaming_destinations"]) == {
        "UPDATE": ("last_result_code", "last_checked_at")
    }
    assert {"last_result_code", "last_checked_at"} <= _ADDED


#: Minimal shapes of the legacy SQL 079 config table + 0077 destinations table. The pg harness
#: stamps a minimal bootstrap where neither exists, so the test creates them itself.
_CREATE_TABLES = """
CREATE TABLE IF NOT EXISTS streaming_configs (id SERIAL PRIMARY KEY, community_id INTEGER);
CREATE TABLE streaming_destinations (
    id SERIAL PRIMARY KEY,
    public_id VARCHAR(36) NOT NULL UNIQUE,
    config_id INTEGER NOT NULL REFERENCES streaming_configs(id) ON DELETE CASCADE,
    platform VARCHAR(20) NOT NULL
        CHECK (platform IN ('twitch', 'youtube', 'facebook', 'kick', 'custom')),
    display_url VARCHAR(300) NOT NULL,
    rtmp_url_enc TEXT NOT NULL,
    stream_key_enc TEXT NOT NULL
);
INSERT INTO streaming_configs (community_id) VALUES (1);
INSERT INTO streaming_destinations (public_id, config_id, platform, display_url, rtmp_url_enc,
    stream_key_enc)
VALUES ('aaaaaaaa-0000-4000-8000-000000000001', 1, 'kick', 'rtmps://x', 'c1', 'c2'),
       ('aaaaaaaa-0000-4000-8000-000000000002', 1, 'youtube', 'rtmp://y', 'c3', 'c4');
"""


def _audit_check(owner: Any) -> str | None:
    """Definition of the issuance-audit purpose CHECK, or None when the table is absent."""
    with owner.cursor() as cur:
        cur.execute("SELECT to_regclass('keystore.stream_dek_issuances') IS NOT NULL")
        if not cur.fetchone()[0]:
            return None
        cur.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_stream_dek_issuances_purpose'"
        )
        row = cur.fetchone()
        return str(row[0]) if row else ""


@pytest.mark.skipif(not DOCKER_AVAILABLE, reason="docker CLI not available in this environment")
def test_upgrade_backfills_and_constrains_then_downgrade_drops_exactly_the_columns() -> None:
    """Missing table = no-op; with it, head adds the columns (legacy rows = format 1, codes
    backfilled), enforces the seal CHECK, widens the audit purpose; downgrade reverts."""
    with migrated_postgres("0146-relay-seal") as db:
        owner = _owner(db)
        assert _columns(owner) == set()  # reached head without the table: no-op
        check = _audit_check(owner)
        if check is not None:
            assert "stream-relay" in check
        alembic_cli("downgrade", _PRIOR, dsn=db.dsn)
        check = _audit_check(owner)
        if check is not None:
            assert "stream-relay" not in check and "at-rest" in check
        with owner.cursor() as cur:
            cur.execute(_CREATE_TABLES)
        alembic_cli("upgrade", "head", dsn=db.dsn)
        assert _ADDED <= _columns(owner)
        with owner.cursor() as cur:
            cur.execute(
                "SELECT platform, platform_code, seal_format, dek_version "
                "FROM streaming_destinations ORDER BY id"
            )
            assert cur.fetchall() == [("kick", 4, 1, None), ("youtube", 2, 1, None)]
            # Format 2 needs a DEK version; format 1 must not carry one; unknown formats refused.
            for bad in ("seal_format = 2", "dek_version = 3", "seal_format = 3, dek_version = 1"):
                with pytest.raises(psycopg2.errors.CheckViolation):
                    cur.execute(f"UPDATE streaming_destinations SET {bad} WHERE id = 1")
            cur.execute("UPDATE streaming_destinations SET seal_format = 2, dek_version = 1")
            with pytest.raises(psycopg2.errors.CheckViolation):
                cur.execute("UPDATE streaming_destinations SET platform_code = 9")
        check = _audit_check(owner)
        if check is not None:
            assert "stream-relay" in check

        alembic_cli("downgrade", _PRIOR, dsn=db.dsn)
        cols = _columns(owner)
        assert not (_ADDED & cols)
        assert {"platform", "rtmp_url_enc", "stream_key_enc", "public_id"} <= cols

        alembic_cli("upgrade", "head", dsn=db.dsn)
        assert _ADDED <= _columns(owner)
        owner.close()
