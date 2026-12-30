"""Real-Postgres tests for 0149_svc_process_identity_reads (issue #1307).

svc-process reads non-PII pseudonym mappings (`ephemeral_pseudonyms`, `hub_user_identities`,
`hub_users`, `community_members`, `tenants`) straight from the read-only replica under
`waddles_svc_process` instead of calling hub-api `MintEphemeralPseudonyms` on every message.

Proves against a real Postgres chain and a bare mini DB:
* `0149_svc_process_identity_reads` chains off `0148_retire_member_role` as the single head;
* `config/postgres/service-roles.yaml` declares the exact same column grants;
* `LOOKUP_SQL` (extracted verbatim from `core/svc_process/src/identity_db.rs`) runs as
  `waddles_svc_process` for both linked hub users and ephemeral pseudonyms, and respects
  tenant isolation;
* every PII column (`handle`, `handle_seen_at`, `display_name`, `username`, `email`,
  `platform_username`) and every write statement is rejected with `InsufficientPrivilege`;
* `downgrade` revokes every column grant cleanly (no leftover `pg_attribute.attacl`).
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import psycopg2
import psycopg2.errors
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from pg_docker import (
    DOCKER_AVAILABLE,
    REPO_ROOT,
    PgTestDatabase,
    _free_port,
    _wait_ready,
    alembic_cli,
    load_service_roles_module,
    migrated_postgres,
)

requires_docker = pytest.mark.skipif(
    not DOCKER_AVAILABLE, reason="docker CLI not available in this environment"
)

_MIGRATION = (
    Path(__file__).resolve().parent.parent
    / "versions"
    / "0149_svc_process_identity_reads.py"
)
_RUST_SOURCE = REPO_ROOT / "core" / "svc_process" / "src" / "identity_db.rs"
_PRIOR = "0148_retire_member_role"
_ROLE = "waddles_svc_process"
_HUB_UUID = str(uuid.UUID("11111111-1111-4111-8111-111111111111"))
_EPHEM_UUID_T1 = str(uuid.UUID("22222222-2222-4222-8222-222222222222"))
_EPHEM_UUID_T2 = str(uuid.UUID("33333333-3333-4333-8333-333333333333"))


def _load() -> ModuleType:
    """Import the migration module by path."""
    spec = importlib.util.spec_from_file_location("migration_0149", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _lookup_sql() -> str:
    """The Rust reader's statement, verbatim from `LOOKUP_SQL`."""
    text = _RUST_SOURCE.read_text(encoding="utf-8")
    match = re.search(r'pub const LOOKUP_SQL: &str = "\\\n(.*?)";\n', text, re.DOTALL)
    assert match is not None, "LOOKUP_SQL not found in core/svc_process/src/identity_db.rs"
    return match.group(1)


def _connect(db: PgTestDatabase, user: str, password: str) -> Any:
    """Autocommit connection (one denied statement never poisons the next)."""
    conn = psycopg2.connect(
        host=db.host,
        port=db.port,
        user=user,
        password=password,
        dbname=db.dbname,
        connect_timeout=10,
    )
    conn.autocommit = True
    return conn


def _owner(db: PgTestDatabase) -> Any:
    return _connect(db, db.user, db.password)


def _col_priv(owner: Any, table: str, column: str) -> bool:
    with owner.cursor() as cur:
        cur.execute(
            "SELECT has_column_privilege(%s, %s, %s, 'SELECT')",
            (_ROLE, table, column),
        )
        return bool(cur.fetchone()[0])


def test_metadata_single_head_off_0148() -> None:
    """Revision id <= 32 chars, chained off 0148_retire_member_role, single Alembic head."""
    m = _load()
    assert (m.revision, m.down_revision) == (
        "0149_svc_process_identity_reads",
        _PRIOR,
    )
    assert len(m.revision) <= 32
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"alembic heads: {heads}"
    assert heads[0] == m.revision


def test_catalog_declares_exact_non_pii_grants() -> None:
    """`service-roles.yaml` matches `0149` and contains zero PII columns."""
    catalog = load_service_roles_module().load_catalog()
    by_name = {r.name: r for r in catalog.roles}
    proc = by_name[_ROLE]
    grants = _load().GRANTS
    for table, cols in grants.items():
        assert tuple(proc.columns[table]["SELECT"]) == cols
        assert table not in proc.tables
        for pii in ("handle", "handle_seen_at", "display_name", "username", "email", "platform_username"):
            assert pii not in cols


@pytest.fixture(scope="module")
def real_chain() -> Iterator[PgTestDatabase]:
    """Fresh full-chain Postgres at head (incl. 0149), seeded with two tenants."""
    if not DOCKER_AVAILABLE:
        pytest.skip("docker CLI not available in this environment")
    with migrated_postgres("0149-identity-reads") as db:
        owner = _owner(db)
        with owner.cursor() as cur:
            cur.execute(
                "INSERT INTO tenants (id, slug) VALUES (951, 'id-a'), (952, 'id-b')"
            )
            cur.execute(
                "INSERT INTO communities (id, name, tenant_id) VALUES "
                "(9510, 'c1', 951), (9520, 'c2', 952)"
            )
            cur.execute(
                "INSERT INTO hub_users (id, uuid, username, display_name) VALUES "
                "(9501, %s, 'alice_login', 'Alice Secret')",
                (_HUB_UUID,),
            )
            cur.execute(
                "INSERT INTO hub_user_identities "
                "(hub_user_id, platform, platform_user_id, platform_username) VALUES "
                "(9501, 'discord', '1001', 'alice_oauth')"
            )
            cur.execute(
                "INSERT INTO community_members "
                "(community_id, user_id, platform, platform_user_id, display_name) VALUES "
                "(9510, '9501', 'discord', '1001', 'AliceNick')"
            )
            cur.execute(
                "INSERT INTO ephemeral_pseudonyms "
                "(pseudonym, tenant_id, platform, platform_user_id, handle) VALUES "
                "(%s, 951, 'discord', '3003', 'CarolSecret'), "
                "(%s, 952, 'discord', '3003', 'OtherCarol')",
                (_EPHEM_UUID_T1, _EPHEM_UUID_T2),
            )
        owner.close()
        yield db


@requires_docker
def test_role_runs_lookup_sql_and_denies_all_pii_and_writes(
    real_chain: PgTestDatabase,
) -> None:
    """`waddles_svc_process` resolves mapped identities in-tenant and is denied all PII/writes."""
    conn = _connect(real_chain, _ROLE, real_chain.service_role_passwords[_ROLE])
    with conn.cursor() as cur:
        cur.execute("PREPARE id_lookup(bigint, text[], text[]) AS " + _lookup_sql())
        cur.execute(
            "EXECUTE id_lookup(%s, %s::text[], %s::text[])",
            [951, ["discord", "discord", "discord"], ["1001", "3003", "9999"]],
        )
        rows = {(r[0], r[1]): r[2] for r in cur.fetchall()}
        assert rows == {
            ("discord", "1001"): _HUB_UUID,
            ("discord", "3003"): _EPHEM_UUID_T1,
        }
        # Cross-tenant: tenant 952 must not see tenant 951's linked user 1001, and sees its own 3003.
        cur.execute(
            "EXECUTE id_lookup(%s, %s::text[], %s::text[])",
            [952, ["discord", "discord"], ["1001", "3003"]],
        )
        rows_t2 = {(r[0], r[1]): r[2] for r in cur.fetchall()}
        assert rows_t2 == {("discord", "3003"): _EPHEM_UUID_T2}

    for forbidden in (
        "SELECT handle FROM ephemeral_pseudonyms",
        "SELECT handle_seen_at FROM ephemeral_pseudonyms",
        "SELECT platform_username FROM hub_user_identities",
        "SELECT display_name FROM hub_users",
        "SELECT username FROM hub_users",
        "SELECT display_name FROM community_members",
        "INSERT INTO ephemeral_pseudonyms (tenant_id, platform, platform_user_id) VALUES (951, 'discord', 'x')",
        "UPDATE ephemeral_pseudonyms SET handle = NULL",
        "DELETE FROM ephemeral_pseudonyms",
    ):
        with conn.cursor() as cur, pytest.raises(psycopg2.errors.InsufficientPrivilege):
            cur.execute(forbidden)
    conn.close()


@requires_docker
def test_downgrade_revokes_exactly_then_upgrade_regrants(
    real_chain: PgTestDatabase,
) -> None:
    """upgrade -> downgrade -> upgrade toggles 0149 grants cleanly with zero leftover ACLs."""
    owner = _owner(real_chain)
    grants = _load().GRANTS
    for table, cols in grants.items():
        for col in cols:
            assert _col_priv(owner, table, col), f"missing {table}.{col}"
    alembic_cli("downgrade", _PRIOR, dsn=real_chain.dsn)
    for table, cols in grants.items():
        for col in cols:
            assert not _col_priv(owner, table, col), f"leftover {table}.{col}"
    alembic_cli("upgrade", "head", dsn=real_chain.dsn)
    for table, cols in grants.items():
        for col in cols:
            assert _col_priv(owner, table, col), f"regrant missing {table}.{col}"
    owner.close()


_MINI_SQL = """
CREATE ROLE waddles_svc_process LOGIN PASSWORD 'testpass123';
CREATE TABLE tenants (id INTEGER PRIMARY KEY, slug TEXT);
CREATE TABLE hub_users (id BIGINT PRIMARY KEY, uuid UUID, display_name TEXT, username TEXT);
CREATE TABLE hub_user_identities (hub_user_id BIGINT, platform TEXT, platform_user_id TEXT, platform_username TEXT);
CREATE TABLE community_members (community_id BIGINT, user_id TEXT, platform TEXT, platform_user_id TEXT, display_name TEXT);
CREATE TABLE ephemeral_pseudonyms (tenant_id INTEGER, platform TEXT, platform_user_id TEXT, pseudonym UUID, handle TEXT);
"""


@pytest.fixture
def mini_db() -> Iterator[PgTestDatabase]:
    """Bare Postgres 17 with just the role and tables for DROP ROLE verification."""
    if not DOCKER_AVAILABLE:
        pytest.skip("docker CLI not available in this environment")
    container = f"waddles-migtest-0149-mini-{_free_port()}"
    port = _free_port()
    db = PgTestDatabase(
        host="127.0.0.1",
        port=port,
        user="waddlebot",
        password="testpass123",
        dbname="waddlebot",
    )
    subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            container,
            "-e",
            f"POSTGRES_USER={db.user}",
            "-e",
            f"POSTGRES_PASSWORD={db.password}",
            "-e",
            f"POSTGRES_DB={db.dbname}",
            "-p",
            f"127.0.0.1:{port}:5432",
            "postgres:17-bookworm",
            "-c",
            "fsync=off",
            "-c",
            "full_page_writes=off",
        ],
        capture_output=True,
        check=True,
    )
    try:
        _wait_ready(container, db.user, db.dbname)
        subprocess.run(
            ["docker", "exec", "-i", container, "psql", "-U", db.user, "-d", db.dbname],
            input=_MINI_SQL,
            text=True,
            capture_output=True,
            check=True,
        )
        yield db
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)


def _run(db: PgTestDatabase, fn_name: str) -> None:
    conn = _owner(db)
    with conn.cursor() as cur, patch("alembic.op.execute", side_effect=cur.execute):
        getattr(_load(), fn_name)()
    conn.close()


@requires_docker
def test_drop_role_succeeds_after_downgrade(mini_db: PgTestDatabase) -> None:
    """DROP ROLE fails while 0149 grants exist and succeeds cleanly after downgrade."""
    _run(mini_db, "upgrade")
    _run(mini_db, "upgrade")
    owner = _owner(mini_db)
    with owner.cursor() as cur, pytest.raises(psycopg2.errors.DependentObjectsStillExist):
        cur.execute(f"DROP ROLE {_ROLE}")
    _run(mini_db, "downgrade")
    _run(mini_db, "downgrade")
    with owner.cursor() as cur:
        cur.execute(f"DROP ROLE {_ROLE}")
    owner.close()
