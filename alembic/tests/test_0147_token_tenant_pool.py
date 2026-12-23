"""Tests for 0147_token_tenant_pool.

Metadata (id length, chained off 0146, single head) runs everywhere; the real-Postgres
round-trip (three tables + constraints present at head, `token_transactions.balance_after`
nullable, downgrade drops exactly the three tables and restores NOT NULL, re-upgrade works)
runs where docker is available.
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
    migrated_postgres,
)

_MIGRATION = (
    Path(__file__).resolve().parent.parent / "versions" / "0147_token_tenant_pool.py"
)
_PRIOR = "0146_stream_dest_tenant_seal"
_TABLES = {"tenant_token_pools", "tenant_token_caps", "community_token_weekly_spend"}

#: 076's ledger table (the pg harness stamps 0019 on a minimal bootstrap, so 076 never runs).
_CREATE_LEDGER = """
CREATE TABLE token_transactions (
    id SERIAL PRIMARY KEY, community_id INTEGER NOT NULL, product_id INTEGER NOT NULL,
    delta INTEGER NOT NULL, reason VARCHAR(255) NOT NULL, ref VARCHAR(255),
    balance_after INTEGER NOT NULL CHECK (balance_after >= 0),
    created_at TIMESTAMPTZ DEFAULT NOW())
"""


def _load() -> ModuleType:
    """Import the migration module by path."""
    spec = importlib.util.spec_from_file_location("migration_0147", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _owner(db: PgTestDatabase) -> Any:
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


def _tables(owner: Any) -> set[str]:
    with owner.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' "
            "AND table_name = ANY(%s)",
            (list(_TABLES),),
        )
        return {r[0] for r in cur.fetchall()}


def _balance_after_nullable(owner: Any) -> bool:
    with owner.cursor() as cur:
        cur.execute(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'token_transactions' AND column_name = 'balance_after'"
        )
        return bool(cur.fetchone()[0] == "YES")


def test_metadata_single_head_off_0146() -> None:
    """Revision id <= 32 chars, chained off 0146, and the graph has exactly one head."""
    m = _load()
    assert (m.revision, m.down_revision) == ("0147_token_tenant_pool", _PRIOR)
    assert len(m.revision) <= 32
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1, f"alembic heads: {script.get_heads()}"
    assert "0147_token_tenant_pool" in {r.revision for r in script.walk_revisions()}


@pytest.mark.skipif(
    not DOCKER_AVAILABLE, reason="docker CLI not available in this environment"
)
def test_upgrade_constraints_and_downgrade_roundtrip() -> None:
    """Head has the three tables + constraints; down drops them; ledger nullability round-trips."""
    with migrated_postgres("0147-token-pool") as db:
        owner = _owner(db)
        assert _tables(owner) == _TABLES
        with owner.cursor() as cur:
            cur.execute("INSERT INTO tenants (slug) VALUES ('t0147') RETURNING id")
            tenant_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO communities (name, tenant_id) VALUES ('c', %s) RETURNING id",
                (tenant_id,),
            )
            community_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO tenant_token_pools (tenant_id, week_id, pool_size, granted_balance, "
                "pool_source_code) VALUES (%s, 202649, 10000, 10000, 1) RETURNING public_id",
                (tenant_id,),
            )
            assert cur.fetchone()[0] is not None  # UUID default
            with pytest.raises(psycopg2.errors.CheckViolation):
                cur.execute(
                    "UPDATE tenant_token_pools SET granted_balance = -1 WHERE tenant_id = %s",
                    (tenant_id,),
                )
            cur.execute(
                "INSERT INTO tenant_token_caps (tenant_id, community_tier_code, weekly_cap) "
                "VALUES (%s, 1, NULL)",
                (tenant_id,),
            )
            with pytest.raises(psycopg2.errors.UniqueViolation):
                cur.execute(
                    "INSERT INTO tenant_token_caps (tenant_id, community_tier_code, weekly_cap) "
                    "VALUES (%s, 1, 5)",
                    (tenant_id,),
                )
            with pytest.raises(psycopg2.errors.CheckViolation):
                cur.execute(
                    "INSERT INTO tenant_token_caps (tenant_id, community_tier_code) "
                    "VALUES (%s, 3)",
                    (tenant_id,),
                )
            cur.execute(
                "INSERT INTO community_token_weekly_spend (tenant_id, community_id, week_id, "
                "spent) VALUES (%s, %s, 202649, 5)",
                (tenant_id, community_id),
            )
            with pytest.raises(psycopg2.errors.UniqueViolation):
                cur.execute(
                    "INSERT INTO community_token_weekly_spend (tenant_id, community_id, week_id) "
                    "VALUES (%s, %s, 202649)",
                    (tenant_id, community_id),
                )

        # With the 076 ledger present, 0147 makes balance_after nullable; downgrade restores it.
        alembic_cli("downgrade", _PRIOR, dsn=db.dsn)
        assert _tables(owner) == set()
        with owner.cursor() as cur:
            cur.execute(_CREATE_LEDGER)
        alembic_cli("upgrade", "head", dsn=db.dsn)
        assert _tables(owner) == _TABLES
        assert _balance_after_nullable(owner)
        with owner.cursor() as cur:
            cur.execute(
                "INSERT INTO token_transactions (community_id, product_id, delta, reason, "
                "balance_after) VALUES (1, 1, -1, 'r', NULL)"
            )
        alembic_cli("downgrade", _PRIOR, dsn=db.dsn)
        assert not _balance_after_nullable(owner)
        with owner.cursor() as cur:
            cur.execute("SELECT balance_after FROM token_transactions")
            assert cur.fetchall() == [(0,)]
        alembic_cli("upgrade", "head", dsn=db.dsn)
        assert _tables(owner) == _TABLES
        owner.close()
