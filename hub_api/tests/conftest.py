"""Shared fixtures for hub-api's own tests.

`bundle_data_pg_url`/`bundle_data_pg_conn` (`tests/test_bundle_data_ddl.py`)
are this repo's first real-Postgres test fixtures -- `bundle_data_ddl.py`'s
`psycopg2.sql.Composable.as_string()` golden-DDL rendering has no offline
path (psycopg2's C extension requires a real connection/cursor to apply
identifier/value quoting), and the RLS cross-tenant isolation test needs a
real Postgres to prove RLS policies actually isolate rows. Session-scoped
container (`postgres:17-bookworm`, matching `config/postgres`'s own pin),
function-scoped throwaway database per test for isolation. Skips (not
fails) when Docker is unavailable, same "environment-dependent, don't
block the rest of the suite" posture as any other optional integration
fixture.

`tenant_db` mirrors `libs/flask_core/tests/test_tenancy.py` and
`test_mcp_routes.py`'s own fixture exactly (in-memory pydal `tenants`
table, `migrate=True`) -- ephemeral, test-only schema. Production never
migrates `tenants` (see `app.py::_bind_reference_tables` -- schema owned
by `config/postgres/migrations/058_tenants_and_claims.sql`); tests need a
real row to resolve against, so they get their own throwaway table
instead of relaxing that production invariant.

`auth_db` (M1 Core Identity/Auth group) extends the same pattern with
`services.schema.bind_auth_tables()` -- every future port group that
needs its own tables should add its own `<group>_db` fixture here the
same way, rather than editing `tenant_db`/`auth_db` in place (keeps this
shared file append-only across the parallel port wave).

`overlay_db` (M7 Streaming/overlay+calls group) is this port's own
additive fixture, mirroring `auth_db`'s file-backed-sqlite/`migrate=True`
shape but also calling `services.schema.bind_overlay_tables()` for
`community_overlay_tokens`/`overlay_access_log` -- new tables `auth_db`
doesn't bind. Named `overlay_db` (not `streaming_db`) to avoid colliding
with the M7 Streaming (music/stream/streaming) group's own `streaming_db`
fixture below, which binds an unrelated table set via a same-named-but-
different `bind_streaming_tables()`/`bind_overlay_tables()` split (see
`services/schema.py`'s own docstring on that rename). `_seed_community`/
`_seed_membership` are this group's own seeding helpers for
`communities`/`community_members` (`services.community_access`'s authz
checks).

`ai_routing_db` (premium-AI model-routing group, greenfield) is another
additive fixture in the exact same shape as `overlay_db` -- `bind_auth_
tables()` (for `communities`/`community_members`, which `services.
community_access`'s admin/member checks query) plus `services.schema.
bind_ai_routing_tables()` (for `ai_model_config`/`ai_byok_keys`; the
`ai_token_balances`/`ai_token_transactions` tables it also defines are
unused dead schema now -- see that function's own docstring) plus
`bind_token_billing_tables()` (migration 076's real
`token_products`/`community_token_balances`/`token_transactions`, which
`services/token_ledger.py` delegates to as of the #234 reconciliation).
Seeds the `token_products` catalog rows that delegation needs before any
credit/debit can succeed (`"ai_routing_call"` -- migration 078's
production seed -- plus `"transcoding"`, exercised by `test_token_ledger.
py::TestDebitTokens::test_separate_consumable_types_have_independent_
balances`). Reuses `seed_community`/`seed_membership` unchanged -- they
take any `AsyncDAL`-like fixture with a `.dal` attribute, not just
`overlay_db` specifically.
"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from flask_core.auth import create_jwt_token
from flask_core.database import AsyncDAL
from penguin_dal import AsyncDB
from pydal import DAL, Field
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)

from services.schema import (
    bind_admin_tables,
    bind_ai_routing_tables,
    bind_app_bundle_tables,
    bind_auth_tables,
    bind_calendar_sync_tables,
    bind_community_authz_tables,
    bind_erasure_reputation_tables,
    bind_github_sync_tables,
    bind_guild_pairing_tables,
    bind_lifecycle_tables,
    bind_marketplace_module_tables,
    bind_music_tables,
    bind_overlay_tables,
    bind_platform_tables,
    bind_privacy_tables,
    bind_reputation_policy_tables,
    bind_stream_keys_tables,
    bind_streaming_tables,
    bind_superadmin_tenant_fields,
    bind_tenant_tables,
    bind_token_billing_tables,
)
from services.scope_registry import MODERATOR_SEED_SCOPES

# Env-gated real-Ollama fixtures (skip unless WADDLE_TEST_OLLAMA_URL is set) -- shared support
# in <repo>/tests/support; see docs/testing/ollama-realpath.md. Additive re-export only.
from tests.ollama_support import (  # noqa: E402,F401
    json_model,
    ollama_url,
    safety_model,
    single_flight,
    text_model,
)

#: Matches flask_core.tenancy/authz's own os.getenv("SECRET_KEY", ...) fallback.
SECRET_KEY = "change-me-in-production"

TENANT_SLUG = "acme-corp"

#: Second tenant slug -- `lifecycle_db`'s cross-tenant IDOR fixture data.
OTHER_TENANT_SLUG = "other-corp"

#: Test-only Ed25519 signing seed (NEVER a real platform key) -- see
#: `bundle_signing_test_env` below.
_TEST_SIGNING_PRIVATE_KEY_B64 = base64.b64encode(b"t" * 32).decode("ascii")
_TEST_SIGNING_KEY_ID = "test-key-1"


@pytest.fixture(autouse=True)
def jwt_keyring() -> Any:
    """Install a fresh in-memory ES256 key ring for every test (T10: no shared JWT secret).

    `create_jwt_token` signs with its active key and `verify_jwt_token` verifies by `kid`; tests
    that need a rotated / retired / foreign key build their own `InMemoryJwtKeyring`.
    """
    from flask_core import jwt_keyring as jk

    ring = jk.generate_test_keyring()
    previous = jk.get_jwt_keyring()
    jk.set_jwt_keyring(ring)
    yield ring
    jk.set_jwt_keyring(previous)


@pytest.fixture(autouse=True)
def bundle_signing_test_env(monkeypatch: Any) -> Any:
    """Every test gets a valid (test-only) Ed25519 artifact-signing key configured.

    `bundle_approval_service.approve_version()` (spec SS5.6, artifact
    signing) fails closed without a key configured -- rather than mock
    signing away across the ~30 existing `approve_version()`/`seed_one()`
    call sites in this suite, this autouse fixture makes REAL Ed25519
    signing happen on every approval, seeding both the `platform_vault`
    process cache (`SecretType.BUNDLE_SIGNING`) and the legacy env vars.
    A test specifically exercising the "no key configured" failure path
    clears the process cache (`get_process_cache().seed(())`) and/or
    removes env vars itself.
    """
    import uuid

    from services.platform_secrets.bootstrap import get_process_cache
    from services.platform_secrets.cache import CachedSecret
    from services.platform_secrets.registry import SecretType
    from services.platform_secrets.repository import STATE_ACTIVE

    monkeypatch.setenv("BUNDLE_SIGNING_PRIVATE_KEY", _TEST_SIGNING_PRIVATE_KEY_B64)
    monkeypatch.setenv("BUNDLE_SIGNING_KEY_ID", _TEST_SIGNING_KEY_ID)
    # The CLIs (seeder, backfill) load the vault from the database at start; the cache is seeded
    # directly below instead, so stub the DB load. Tests of the real loader capture the function
    # at import time (tests/test_platform_secrets_offline_signer.py).
    from services.platform_secrets import bootstrap as vault_bootstrap

    monkeypatch.setattr(vault_bootstrap, "load_offline_signer_cache", lambda *_a, **_k: 1)
    cache = get_process_cache()
    cache.seed(
        [
            CachedSecret(
                secret_type=int(SecretType.BUNDLE_SIGNING),
                scope_id=None,
                version=1,
                state=STATE_ACTIVE,
                kid=_TEST_SIGNING_KEY_ID,
                public_id=uuid.UUID(int=1),
                public_material=None,
                activated_at=None,
                verify_until=None,
                plaintext=b"t" * 32,
            )
        ]
    )
    yield
    cache.seed(())


@pytest.fixture(autouse=True)
def bundle_signing_sidecar_upload_mock(monkeypatch: Any) -> Any:
    """Stubs `storage_service.write_bundle_sidecar()` so no test hits a real MinIO/S3 endpoint.

    `approve_version()`'s new post-commit signed-sidecar upload
    (`bundle_signing_service.upload_signed_sidecar()`) would otherwise
    reach out for real -- mirrors `test_bundle_version_service.py`'s own
    `monkeypatch.setattr(svc.storage_service, "upload_bundle_component",
    ...)` pattern for the same reason. Returns the `AsyncMock` so a test
    that specifically wants to assert the upload happened (call count/
    args) can import this fixture and inspect it, or override it again
    with its own `monkeypatch.setattr` for a real-upload/failure-path test.
    """
    from unittest.mock import AsyncMock

    from services import storage_service

    mock = AsyncMock(return_value="bundles/mock/1/mock.json")
    monkeypatch.setattr(storage_service, "write_bundle_sidecar", mock)
    return mock


@pytest.fixture(autouse=True)
def isolated_token_revocation() -> Any:
    """Every test gets its own empty process-local JWT revocation store.

    `flask_core.auth.verify_jwt_token` consults a process-wide `TokenRevocation`; a user-wide
    cutoff written by one test (same `sub`, same second) would otherwise reject the tokens of the
    next. Yields the live instance so a test can assert on / drive revocations directly.
    """
    from flask_core import token_revocation as tr

    instance = tr.TokenRevocation(tr.MemoryBackend())
    previous = tr.configure_token_revocation(instance)
    yield instance
    tr.configure_token_revocation(previous)


@pytest.fixture
def tenant_db() -> Any:
    """In-memory pydal DB with one active tenant -- `tenants.slug`/`is_active` only."""
    dal = DAL("sqlite:memory")
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("is_active", "boolean", default=True),
    )
    dal.tenants.insert(slug=TENANT_SLUG, is_active=True)
    dal.commit()
    yield dal
    dal.close()


@pytest.fixture
def auth_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` with `tenants` + every M1 auth/identity/passkey/profile table.

    Services in this group call `async_dal.select_async`/`insert_async`/etc,
    which run on `AsyncDAL`'s own `ThreadPoolExecutor` (a different OS
    thread per call, see `flask_core.database.AsyncDAL`) -- `sqlite:memory`
    (as `tenant_db` above uses) is connection-scoped, so a worker thread
    opening its own connection sees a BLANK database, not the one the main
    thread just seeded (`sqlite3.OperationalError: no such table`, caught
    the hard way -- see `hub_api/PORTING.md`'s async_dal testing gotcha). A
    `tmp_path`-backed sqlite FILE is shared across connections/threads like
    real Postgres would be, so it exercises the exact code path
    `select_async`/`insert_async`/etc actually run in production.
    """
    # pool_size=1 -- sqlite file DBs serialize writes across connections;
    # AsyncDAL's own ThreadPoolExecutor otherwise opens up to `pool_size`
    # concurrent connections, which raced into "database is locked" against
    # a plain (non-WAL) sqlite file during this suite's own test-writing.
    # Real deployments target Postgres (see this fixture's own docstring),
    # where connection pooling has no such lock-contention behavior.
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'auth_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("public_id", "string", length=36, default=lambda: str(uuid.uuid4())),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    # tenant_settings (+ the tenant columns its routes read): the signup-domain resolver
    # (services/email_verification.py) reads a tenant's allowlist on every signup path.
    bind_tenant_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    # `lazy_tables=True` (AsyncDAL's own default) defers each table's
    # actual `CREATE TABLE` until first ORM access -- left lazy, the FIRST
    # access could happen on an `async_dal.*_async()` worker thread mid-
    # request, racing its own `CREATE TABLE` against the main thread's
    # still-open sqlite file handle ("database is locked"). Touching every
    # table once here, still on the main thread, forces that DDL to run
    # before any worker thread exists -- a test-only concern (production
    # Postgres has no such lazy-CREATE-races-a-thread failure mode).
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


#: Second tenant slug -- exists only in `overlay_db`, for cross-tenant IDOR tests
#: (`services.community_access._require_community_in_tenant`).
OTHER_TENANT_SLUG = "other-corp"


@pytest.fixture
def overlay_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` with `tenants` + auth tables + M7's own overlay/calls tables.

    Same connection-visibility rationale as `auth_db` (see its own
    docstring) -- a fresh file, not shared with `auth_db`, so tests in
    this group don't collide with M1's own fixture instance.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'overlay_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_overlay_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.tenants.insert(slug=OTHER_TENANT_SLUG, display_name="Other Corp", is_active=True)
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def ai_routing_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` with `tenants` + auth tables + the premium-AI routing group's own.

    Same connection-visibility rationale as `auth_db`/`overlay_db` above
    -- a fresh file, not shared with any other group's fixture.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'ai_routing_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_ai_routing_tables(dal, migrate=True)
    bind_token_billing_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.tenants.insert(slug=OTHER_TENANT_SLUG, display_name="Other Corp", is_active=True)
    dal.token_products.insert(
        key="ai_routing_call",
        name="AI Routing Call (Premium)",
        unit="token",
        price_cents=0,
        tokens_granted=1,
        active=True,
    )
    dal.token_products.insert(
        key="transcoding",
        name="Transcoding",
        unit="minute",
        price_cents=0,
        tokens_granted=1,
        active=True,
    )
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def streaming_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` for the M7 Streaming group (music/stream/streaming).

    Additive fixture (`hub_api/PORTING.md`: "add your own bind_<group>_
    tables() call to auth_db (or a new fixture) ... additive only, never
    edit the M1 group's own fixture logic") -- extends `auth_db`'s exact
    pattern with `services.schema.bind_streaming_tables()` on top of
    `bind_auth_tables()`, since `services.community_authz` needs both M1's
    `community_members`/`tenant_admins`/`communities` tables AND M7's own
    `community_roles`/`coordination`/`community_servers`/music tables in
    the same DAL instance.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'streaming_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        # alembic 0084 public UUID: relay-destination seals bind it into their AAD (0146).
        Field("public_id", "string", length=36, default=lambda: str(uuid.uuid4())),
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_streaming_tables(dal, migrate=True)
    bind_stream_keys_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    # See auth_db's own docstring -- forces lazy-table DDL to run on the
    # main thread before any AsyncDAL executor thread exists.
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def music_station_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` for the Music Station queue feature.

    Additive fixture, same rationale as `streaming_db` above -- extends
    `bind_auth_tables()` with BOTH `bind_streaming_tables()` (needed for
    the `coordination`/`community_servers` category-restriction check,
    `services.community_music_queue_service._is_live_music_category()`)
    AND this feature's own `bind_music_tables()`
    (`music_tracks`/`music_station_queue`/`music_policy`/
    `music_moderation_log`).
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'music_station_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_streaming_tables(dal, migrate=True)
    bind_music_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def automation_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` for the M-automation port group (workflow + github_sync).

    Same file-backed-sqlite/`pool_size=1`/lazy-table-touch rationale as
    `auth_db` above -- see that fixture's own docstring for the full
    gotcha writeup. Extends `bind_auth_tables()` with
    `bind_community_authz_tables()` (`community_roles`, for
    `services.community_authz.require_community_admin()`) and
    `bind_github_sync_tables()` (`github_repo_connections` and friends).
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'automation_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_tenant_tables(dal, migrate=True)
    bind_community_authz_tables(dal, migrate=True)
    bind_github_sync_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


def seed_community(
    overlay_db: Any, *, tenant_slug: str = TENANT_SLUG, name: str = "acme-community"
) -> int:
    """Insert one `communities` row scoped to `tenant_slug`; returns its id."""
    dal = overlay_db.dal
    tenant = dal(dal.tenants.slug == tenant_slug).select().first()
    community_id: int = dal.communities.insert(
        name=name, display_name=name, tenant_id=tenant.id, is_active=True
    )
    dal.commit()
    return community_id


_ROLE_KINDS = {"community-admin": 1, "community-owner": 1, "admin": 1, "moderator": 2}


def role_kind_fields(name: str) -> dict[str, Any]:
    """`is_system`/`role_kind` for a seeded role NAME, as the 0117 insert trigger sets them."""
    kind = _ROLE_KINDS.get(name, 0)
    return {"is_system": kind != 0, "role_kind": kind}


def _seed_kind_role(dal: Any, community_id: int, name: str) -> int | None:
    """Create (once) the predefined role row for `name`, as the 0117 trigger does for real seeding.

    Authorization reads scopes from `community_roles`, so a member seeded by NAME alone holds
    nothing; admin/owner get the admin kind (computed full scope set), moderator the moderator kind.
    Names with no predefined kind return None (a bare member row, no scopes).
    """
    kind = _ROLE_KINDS.get(name)
    if kind is None or "community_roles" not in dal.tables:
        return None
    existing = (
        dal((dal.community_roles.community_id == community_id) & (dal.community_roles.name == name))
        .select()
        .first()
    )
    if existing is not None:
        return int(existing.id)
    scopes = (
        ["community:manage_channels", "channels:moderate", *MODERATOR_SEED_SCOPES]
        if kind == 2
        else []
    )
    return int(
        dal.community_roles.insert(
            community_id=community_id,
            name=name,
            is_system=True,
            role_kind=kind,
            base_claims={"scopes": scopes},
        )
    )


def seed_membership(
    overlay_db: Any, *, community_id: int, user_id: int, role: str = "community-owner"
) -> None:
    """Insert one active `community_members` row for `user_id` in `community_id`."""
    dal = overlay_db.dal
    role_id = _seed_kind_role(dal, community_id, role)
    dal.community_members.insert(
        community_id=community_id,
        user_id=str(user_id),
        is_active=True,
        community_role_id=role_id,
    )
    dal.commit()


def seed_scoped_member(
    overlay_db: Any, *, community_id: int, user_id: int, scopes: list[str], name: str = "custom"
) -> None:
    """Active member holding a CUSTOM role with exactly `scopes` (no predefined kind, no extras)."""
    dal = overlay_db.dal
    role_id = dal.community_roles.insert(
        community_id=community_id,
        name=f"{name}{user_id}",
        is_system=False,
        role_kind=0,
        base_claims={"scopes": scopes},
    )
    dal.community_members.insert(
        community_id=community_id,
        user_id=str(user_id),
        is_active=True,
        community_role_id=role_id,
    )
    dal.commit()


def insert_global_admin(dal: Any, **fields: Any) -> int:
    """Insert a `hub_users` row and make it a global admin (admin of the `system` tenant)."""
    from services.global_identity import ensure_tables, grant_global_admin_sync

    ensure_tables(dal, migrate=True)
    user_id = int(dal.hub_users.insert(**fields))
    grant_global_admin_sync(dal, user_id)
    dal.commit()
    return user_id


def seed_super_admin(
    overlay_db: Any, *, user_id: int, username: str = "root", bootstrap: bool = False
) -> None:
    """Insert one `hub_users` row that is a global admin (admin of the `system` tenant).

    There is no `is_super_admin` flag: global admin = `tenant_admins` row on the reserved
    `system` tenant (`services.global_identity`). The row lands at `hub_users.id == user_id`;
    callers must insert this BEFORE minting the matching token so `hub_users`' own autoincrement
    lands on the same id `user_id` expects (fixtures' `hub_users` table starts empty, so the first
    insert lands on id 1).

    ``bootstrap=True`` marks it as the migration-081 seeded initial admin
    (``hub_users.is_bootstrap``), the one global admin the free-tier cap never counts.
    """
    from services.global_identity import grant_global_admin_sync

    dal = overlay_db.dal
    inserted_id: int = dal.hub_users.insert(username=username, is_bootstrap=bootstrap)
    assert inserted_id == user_id, (
        f"hub_users autoincrement landed on {inserted_id}, expected {user_id} -- "
        "insert this before any other hub_users row in the same fixture"
    )
    grant_global_admin_sync(dal, inserted_id)
    dal.commit()


def create_exclusions_table(dal: Any) -> None:
    """Create the sqlite twin of `public.data_use_exclusions` (alembic 0129) on `dal`.

    The suppression list is raw SQL (not a pydal-bound table) in production, so sqlite test
    harnesses that exercise consent / DSAR writes must create it explicitly.
    """
    dal.executesql(
        "CREATE TABLE IF NOT EXISTS data_use_exclusions (user_uuid TEXT NOT NULL, "
        "reason_code INTEGER NOT NULL, since TEXT DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY (user_uuid, reason_code))"
    )
    dal.commit()


@pytest.fixture
def privacy_db(tmp_path: Any) -> Any:
    """`auth_db`'s tables PLUS the Privacy/Compliance group's own.

    See `services.schema.bind_privacy_tables`.

    Same file-backed-sqlite/`pool_size=1`/eager-table-touch rationale as
    `auth_db` -- see that fixture's own docstring for the full gotcha
    writeup. A separate fixture (not a mutation of `auth_db`) per `hub_api/
    PORTING.md`'s Test pattern: additive-only, never edit another group's
    fixture in place.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'privacy_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_privacy_tables(dal, migrate=True)
    create_exclusions_table(dal)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def platform_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` for the M3 Platform-admin/Public group.

    Same `tmp_path`-backed-sqlite-file / `pool_size=1` / touch-every-table
    rationale as `auth_db` above (see its own docstring) -- additive, new
    fixture rather than editing `auth_db` in place (`hub_api/PORTING.md`'s
    Test pattern: "add your own `bind_<group>_tables()` call ... never
    edit the M1 group's own fixture logic"). `bind_platform_tables()`
    calls `bind_auth_tables()` itself, so this fixture alone covers every
    table this group's blueprints query.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'platform_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_platform_tables(dal, migrate=True)
    bind_tenant_tables(dal, migrate=True)
    bind_marketplace_module_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def admin_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` for the M3 Platform-admin group (admin/superadmin blueprints).

    Extends `auth_db`'s exact pattern (file-backed sqlite -- see that
    fixture's own docstring for the connection-scoping/`pool_size=1`
    rationale) with `bind_admin_tables()` + `bind_superadmin_tenant_fields()`,
    additive per `hub_api/PORTING.md`'s test-pattern guidance rather than
    editing `auth_db` in place.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'admin_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_admin_tables(dal, migrate=True)
    bind_marketplace_module_tables(dal, migrate=True)
    bind_superadmin_tenant_fields(dal, migrate=True)
    # Bundle-store reputation (alembic 0050/0097): admin reads/overrides go through these.
    bind_erasure_reputation_tables(dal, migrate=True)
    bind_reputation_policy_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    # See auth_db's own comment above -- forces lazy CREATE TABLE DDL to
    # run on the main thread before any async_dal worker thread exists.
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def tenant_admin_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` with every table the M2 Core Tenant group queries.

    Additive, independent of `auth_db` (own `tmp_path` sqlite file, own
    `AsyncDAL`) -- per `hub_api/PORTING.md`'s Test pattern section, a
    group needing tables `bind_auth_tables()` doesn't cover gets its own
    fixture rather than editing `auth_db` in place. Defines a narrow
    `tenants` table first (mirrors `auth_db`'s own bootstrap step -- in
    production this is `app.py::_bind_reference_tables`, off-limits to
    this port task), then calls the REAL `bind_auth_tables`/
    `bind_tenant_tables` -- the same functions `blueprints/v1/tenant.py`'s
    `_dal()` calls in production -- so this fixture exercises the actual
    binding code path (including `bind_tenant_tables`'s `redefine=True`
    extension of `tenants`/`communities`) rather than a hand-duplicated
    field list that could drift from it.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'tenant_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_marketplace_module_tables(dal, migrate=True)
    bind_tenant_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    # See auth_db's own comment above -- forces lazy CREATE TABLE DDL to
    # run on the main thread before any async_dal worker thread exists.
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def lifecycle_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` for the App Bundle 3-tier lifecycle group.

    Same file-backed-sqlite / `pool_size=1` / eager-table-touch rationale as
    `auth_db` above (see its own docstring). Extends `bind_auth_tables()`
    (`hub_users`/`communities`/`community_members`/`tenant_admins` --
    needed by `services.community_authz`) with `bind_community_authz_tables()`
    (`community_roles`) and this group's own `bind_lifecycle_tables()`
    (`app_catalog`/`app_tenant_availability`/`app_activations`).

    Seeds TWO tenants (`TENANT_SLUG` + `OTHER_TENANT_SLUG`) and one
    community per tenant, plus an `admin` `community_roles` row and a
    `community_members` row granting user `"1"` that role in the FIRST
    tenant's community only -- the fixture every per-community-IDOR test
    needs to prove a caller admin of one community cannot act on the
    other tenant's community. IDs are NOT returned (matches every other
    `*_db` fixture's `yield async_dal`-only shape, e.g. `automation_db`'s
    own `COMMUNITY_ID = 1` precedent in `test_community_authz.py`) --
    insertion order into a fresh sqlite file is deterministic (1-based
    autoincrement), so tests reference `LIFECYCLE_TENANT_ID = 1`,
    `LIFECYCLE_COMMUNITY_ID = 1`, `LIFECYCLE_OTHER_TENANT_ID = 2`,
    `LIFECYCLE_OTHER_COMMUNITY_ID = 2` (module-level constants below) the
    same way.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'lifecycle_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_community_authz_tables(dal, migrate=True)
    bind_lifecycle_tables(dal, migrate=True)

    tenant_id = dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    other_tenant_id = dal.tenants.insert(
        slug=OTHER_TENANT_SLUG, display_name="Other Corp", is_active=True
    )
    community_id = dal.communities.insert(
        name="acme-community", display_name="Acme Community", tenant_id=tenant_id, is_active=True
    )
    dal.communities.insert(
        name="other-community",
        display_name="Other Community",
        tenant_id=other_tenant_id,
        is_active=True,
    )
    role_id = dal.community_roles.insert(
        community_id=community_id,
        name="admin",
        is_system=True,
        role_kind=1,
        base_claims={"scopes": ["community:manage_members"]},
    )
    dal.community_members.insert(
        community_id=community_id,
        user_id="1",
        community_role_id=role_id,
        is_active=True,
    )
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


@pytest.fixture
def distribution_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` for the Distribution API (`blueprints/v1/distribution.py`).

    Same file-backed-sqlite/`pool_size=1`/lazy-table-touch rationale as
    `auth_db` above (see its own docstring). `bind_app_bundle_tables()`
    depends on `tenants`/`communities` already being bound -- `bind_auth_tables()`
    provides `communities`; `tenants` is defined narrowly here the same way
    every other fixture in this file bootstraps it (production's own
    `app.py::_bind_reference_tables` equivalent).
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'distribution_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_app_bundle_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


#: `lifecycle_db`'s deterministic seeded ids (fresh sqlite file, 1-based
#: autoincrement, insertion order == fixture body order above).
LIFECYCLE_TENANT_ID = 1
LIFECYCLE_OTHER_TENANT_ID = 2
LIFECYCLE_COMMUNITY_ID = 1
LIFECYCLE_OTHER_COMMUNITY_ID = 2


def make_token(*, scope: str = "", tenant: str = TENANT_SLUG, user_id: str = "u1") -> str:
    """Mint a JWT via the real `flask_core.auth.create_jwt_token` -- no hand-rolled JWTs.

    `user_id` defaults to the non-numeric `"u1"` (existing platform tests'
    expectation); Community-module tests exercising `auth_required` +
    `int(get_current_user(request)["user_id"])` pass a numeric string
    (e.g. `user_id="1"`) instead.
    """
    return create_jwt_token(
        user_id=user_id,
        username="alice",
        email="alice@example.com",
        roles=["viewer"],
        tenant=tenant,
        scope=scope,
    )


def make_user_token(*, user_id: int, scope: str = "", tenant: str = TENANT_SLUG) -> str:
    """Mint a JWT whose `sub` is a real `hub_users.id` -- for `services.current_user` callers."""
    return create_jwt_token(
        user_id=str(user_id),
        username="alice",
        email="alice@example.com",
        roles=["viewer"],
        tenant=tenant,
        scope=scope,
    )


_LEGACY_ADMIN_ROLES = {"super_admin", "platform-admin"}


def _with_global_admin_scope(scope: str) -> str:
    """Add the `users:admin` global-admin scope (the real token bypass authority, not `roles`)."""
    return " ".join(sorted({*scope.split(), "users:admin"}))


def make_super_admin_token(*, user_id: int, scope: str = "", tenant: str = TENANT_SLUG) -> str:
    """Mint a JWT with `roles=["super_admin"]` -- `sub` matches a `seed_super_admin()` row.

    `roles=["super_admin"]` itself is no longer what
    `services.community_access.require_community_admin`/
    `require_community_member` check (that bypass is now
    `services.community_authz.is_super_admin()`, DB-backed) -- callers must
    also `seed_super_admin(db, user_id=...)` with the same `user_id` for the
    bypass to actually trigger. Kept minting the `roles` claim anyway since
    `services.community_authz`'s OTHER bypass (`require_community_admin`'s
    platform-admin check, `_jwt_roles`) still reads it.
    """
    return create_jwt_token(
        user_id=str(user_id),
        username="root",
        email="root@example.com",
        roles=["super_admin"],
        tenant=tenant,
        scope=_with_global_admin_scope(scope),
    )


def make_user_token_with_roles(
    *, user_id: int, roles: list[str], scope: str = "", tenant: str = TENANT_SLUG
) -> str:
    """Like `make_user_token`, but with a caller-supplied `roles` claim.

    Additive helper (new function, not an edit to `make_user_token`) --
    needed by `services.community_authz`'s super-admin/platform-admin
    bypass tests (`roles=["super_admin"]`), which the fixed
    `roles=["viewer"]` in `make_user_token` can't express.
    """
    return create_jwt_token(
        user_id=str(user_id),
        username="alice",
        email="alice@example.com",
        roles=roles,
        tenant=tenant,
        scope=_with_global_admin_scope(scope) if set(roles) & _LEGACY_ADMIN_ROLES else scope,
    )


@pytest.fixture
def auth_headers():
    """Factory fixture: `auth_headers(scope="platform:read")` -> Authorization header dict."""

    def _make(*, scope: str = "", tenant: str = TENANT_SLUG, user_id: str = "u1") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {make_token(scope=scope, tenant=tenant, user_id=user_id)}"
        }

    return _make


#: Matches `services/community_common.py::is_valid_service_key`'s `SERVICE_API_KEY` lookup.
SERVICE_API_KEY = "test-service-key"


@pytest.fixture
def community_db(tenant_db: Any, monkeypatch: Any) -> Any:
    """`tenant_db` + every Community-module (M6) table (`migrate=True`) + one seeded community.

    `ensure_community_tables(dal, migrate=True)` reuses the exact same
    field definitions production binds with `migrate=False` (see
    `community_common.py`'s docstring) -- one schema definition, not a
    second one drifting in test fixtures. Also sets `SERVICE_API_KEY` for
    the internal (X-Service-Key) endpoint tests.
    """
    from services.community_common import ensure_community_tables
    from services.community_relay import _ensure_relay_tables

    monkeypatch.setenv("SERVICE_API_KEY", SERVICE_API_KEY)

    dal = tenant_db
    ensure_community_tables(dal, migrate=True)
    _ensure_relay_tables(dal, migrate=True)

    # `hub_user_identities` is a Core/Identity table (000_create_base_schema.sql),
    # not owned by the Community-module port -- `_find_hub_user_id` (community_
    # activity.py) queries it via raw `executesql`, which needs no pydal
    # `define_table` in production (the physical table already exists via
    # Core's own migration) but does need one here so sqlite:memory has a
    # real backing table to query against.
    if "hub_user_identities" not in dal.tables:
        dal.define_table(
            "hub_user_identities",
            dal.Field("hub_user_id", "integer"),
            dal.Field("platform", "string"),
            dal.Field("platform_user_id", "string"),
            migrate=True,
        )

    tenant_row = dal(dal.tenants.slug == TENANT_SLUG).select().first()
    community_id = dal.communities.insert(name="test-community", tenant_id=tenant_row.id)
    dal.commit()
    return dal, community_id


@pytest.fixture
def service_key_headers() -> dict[str, str]:
    """`X-Service-Key` header matching `community_db`'s `SERVICE_API_KEY`."""
    return {"X-Service-Key": SERVICE_API_KEY}


@pytest.fixture
def guild_pairing_db(tmp_path: Any) -> Any:
    """File-backed pydal DB for the guild-pairing/role-sync group (migration 0034).

    Additive fixture (`hub_api/PORTING.md`: new groups add their own
    `bind_<group>_tables()` call rather than editing an existing fixture)
    -- `bind_auth_tables()` for `tenants`/`communities`/`hub_users`, then
    `bind_guild_pairing_tables()` on top, same layering `ai_routing_db`/
    `overlay_db` use. Seeds one regular tenant + one global tenant + one
    community under the regular tenant, so both `CredentialResolver` lanes
    (tenant 0 / tenant N) and `community_in_tenant()` tenant-isolation
    checks are exercisable without each test re-seeding rows.

    Yields `(dal, community_id, tenant_id, global_tenant_id)`.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'guild_pairing_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_guild_pairing_tables(dal, migrate=True)

    tenant_id = dal.tenants.insert(
        slug=TENANT_SLUG, display_name="Acme Corp", is_active=True, is_global=False
    )
    global_tenant_id = dal.tenants.insert(
        slug=GLOBAL_TENANT_SLUG, display_name="Global", is_active=True, is_global=True
    )
    community_id = dal.communities.insert(name="test-community", tenant_id=tenant_id)
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield dal, community_id, tenant_id, global_tenant_id
    dal.close()


@pytest.fixture
def event_sync_db(tmp_path: Any) -> Any:
    """File-backed pydal DB for the Discord event-sync group (migration 0039_event_sync_enabled).

    Additive on top of `guild_pairing_db`'s own layering pattern --
    `bind_auth_tables()` + `bind_guild_pairing_tables()` (for `guild_tenant_
    pairings.event_sync_enabled` + `CredentialResolver`'s tenant lookup)
    plus this group's own `bind_calendar_sync_tables()` (`calendar_events`
    + `calendar_event_discord_syncs`). Seeds one regular tenant + one
    global tenant + one community + one `approved` calendar event under
    that community, so `event_discord_sync_service.py`'s tests can create
    a guild pairing and call `sync_event()`/`run_event_sync_reconcile_
    batch()` without each test re-seeding the base rows.

    Yields `(dal, community_id, tenant_id, global_tenant_id, event_id)`.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'event_sync_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_guild_pairing_tables(dal, migrate=True)
    bind_calendar_sync_tables(dal, migrate=True)

    tenant_id = dal.tenants.insert(
        slug=TENANT_SLUG, display_name="Acme Corp", is_active=True, is_global=False
    )
    global_tenant_id = dal.tenants.insert(
        slug=GLOBAL_TENANT_SLUG, display_name="Global", is_active=True, is_global=True
    )
    community_id = dal.communities.insert(name="test-community", tenant_id=tenant_id)
    now = datetime.now(UTC)
    event_id = dal.calendar_events.insert(
        community_id=community_id,
        title="Test Event",
        description="A test event",
        event_date=now,
        end_date=None,
        timezone="UTC",
        location="",
        status="approved",
        sync_status="pending",
        created_at=now,
        updated_at=now,
    )
    dal.commit()
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield dal, community_id, tenant_id, global_tenant_id, event_id
    dal.close()


#: Matches `flask_core.auth.DEFAULT_TENANT_SLUG` -- the always-visible global catalog tenant.
GLOBAL_TENANT_SLUG = "default"
#: A second, non-global tenant distinct from `TENANT_SLUG` -- proves the marketplace-catalog
#: port's tenant-scoping never leaks a THIRD tenant's rows to `TENANT_SLUG`'s caller.
OTHER_TENANT_SLUG = "other-corp"


@pytest.fixture
def marketplace_catalog_db(tmp_path: Any) -> Any:
    """File-backed pydal DB for the marketplace-catalog port group, `migrate=True`.

    Sync `dal` only, no `async_dal` -- this group never calls `*_async()`
    (see `services/marketplace_catalog_service.py`'s module docstring), so
    `hub_api/PORTING.md` Gotcha #2 (the executor-thread `sqlite:memory`
    isolation gotcha) does not apply on its own terms. A `tmp_path`-backed
    sqlite FILE is used anyway rather than `sqlite:memory` -- empirically,
    running this fixture back-to-back across ~40 tests in the same process
    as `tests/test_app_factory.py`'s own `sqlite:memory` `create_app()`
    DAL caused `test_healthz_returns_200` to fail (`pydal.DAL`'s
    thread-local connection-URI bookkeeping does not cleanly support many
    short-lived `DAL("sqlite:memory")` instances sharing one process/
    thread -- confirmed by bisecting which test file combination
    reproduced it). A uniquely-named file per test sidesteps the shared-
    URI collision entirely, matching `auth_db`'s own file-backed choice
    (for an unrelated reason -- see that fixture's docstring).

    Seeds three tenants (global, `TENANT_SLUG`, `OTHER_TENANT_SLUG`) and one
    `marketplace_catalog` row per visibility case a caller can hit: a core row
    (`tenant_id=None`, always visible), a global-tenant marketplace row (always
    visible), `TENANT_SLUG`'s own private marketplace row (visible only to
    `TENANT_SLUG`'s own caller or an anonymous global-only caller's absence
    thereof), and `OTHER_TENANT_SLUG`'s private marketplace row (must NEVER be
    visible to a `TENANT_SLUG` caller -- the cross-tenant-leak regression this
    group's port fixes over Node's unscoped original).

    Also seeds `hub_modules`/`hub_module_reviews`/`hub_module_installations`/
    `communities` for `blueprints/v1/marketplace_modules.py`'s tests. Yields
    `(dal, ids)` -- `ids` a dict of every id a test needs (`community_id`,
    `published_module_id`, `unpublished_module_id`, `core_module_id`),
    matching `community_db`'s own `(dal, community_id)` tuple-return
    convention rather than attaching ad hoc attributes to the `DAL` object.
    """
    from services.schema import bind_marketplace_module_tables

    dal = DAL(f"sqlite://{tmp_path / 'marketplace_catalog_test.db'}")
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("is_active", "boolean", default=True),
    )
    global_id = dal.tenants.insert(slug=GLOBAL_TENANT_SLUG, display_name="Global", is_active=True)
    tenant_id = dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    other_id = dal.tenants.insert(slug=OTHER_TENANT_SLUG, display_name="Other Corp", is_active=True)
    dal.commit()

    bind_marketplace_module_tables(dal, migrate=True)

    now = "2026-01-01 00:00:00"
    dal.marketplace_catalog.insert(
        source="core",
        source_id=1,
        name="core-widget",
        display_name="Core Widget",
        description="A core module",
        category="utility",
        is_core=True,
        pricing_type="free",
        price_cents=0,
        pricing_model="flat",
        version="1.0.0",
        author="PenguinTech",
        avg_rating=4.5,
        review_count=2,
        install_count=10,
        created_at=now,
        updated_at=now,
        tenant_id=None,
    )
    dal.marketplace_catalog.insert(
        source="marketplace",
        source_id=1,
        name="global-vendor-widget",
        display_name="Global Vendor Widget",
        description="A globally-approved vendor module",
        category="utility",
        is_core=False,
        pricing_type="free",
        price_cents=0,
        pricing_model="flat",
        version="1.0.0",
        author="Vendor A",
        avg_rating=4.0,
        review_count=1,
        install_count=5,
        created_at=now,
        updated_at=now,
        tenant_id=global_id,
    )
    dal.marketplace_catalog.insert(
        source="marketplace",
        source_id=2,
        name="acme-private-widget",
        display_name="Acme Private Widget",
        description="Acme Corp's own private vendor module",
        category="utility",
        is_core=False,
        pricing_type="paid",
        price_cents=500,
        pricing_model="flat",
        version="1.0.0",
        author="Vendor B",
        avg_rating=5.0,
        review_count=1,
        install_count=1,
        created_at=now,
        updated_at=now,
        tenant_id=tenant_id,
    )
    dal.marketplace_catalog.insert(
        source="marketplace",
        source_id=3,
        name="other-private-widget",
        display_name="Other Corp Private Widget",
        description="Other Corp's own private vendor module -- must never leak",
        category="utility",
        is_core=False,
        pricing_type="paid",
        price_cents=999,
        pricing_model="flat",
        version="1.0.0",
        author="Vendor C",
        avg_rating=3.0,
        review_count=1,
        install_count=1,
        created_at=now,
        updated_at=now,
        tenant_id=other_id,
    )

    # `hub_modules`/`hub_module_reviews`/`hub_module_installations`/`communities`
    # -- for `blueprints/v1/marketplace_modules.py` (moduleController.js port).
    # `communities` is a fresh, minimal binding local to this fixture (only
    # `name`/`display_name`/`logo_url`), never the shared `bind_auth_tables`/
    # `ensure_community_tables` definitions -- this fixture owns its own DAL
    # instance, so there is no double-`define_table` collision to guard against.
    dal.define_table(
        "communities",
        Field("name"),
        Field("display_name"),
        Field("logo_url"),
    )
    community_id = dal.communities.insert(
        name="test-community",
        display_name="Test Community",
        logo_url="https://example.com/logo.png",
    )

    # Catalog `marketplace` rows' `source_id`s (1..3) are `marketplace_modules.id`s: the catalog
    # now emits each entry's public UUID, so the backing rows must exist.
    from services.schema import bind_marketplace_vendor_tables

    bind_marketplace_vendor_tables(dal, migrate=True)
    for module_name in ("global-vendor-widget", "acme-private-widget", "other-private-widget"):
        dal.marketplace_modules.insert(
            name=module_name,
            slug=module_name,
            webhook_url="https://vendor.example/hook",
            webhook_secret="fixture-secret",
            status="approved",
        )
    dal.commit()

    published_id = dal.hub_modules.insert(
        name="published-module",
        display_name="Published Module",
        description="A published core module",
        version="1.0.0",
        author="PenguinTech",
        category="utility",
        is_published=True,
        is_core=False,
        is_featured=True,
        config_schema={"type": "object"},
        created_at=now,
        updated_at=now,
    )
    unpublished_id = dal.hub_modules.insert(
        name="unpublished-module",
        display_name="Unpublished Module",
        version="0.1.0",
        is_published=False,
        is_core=False,
        is_featured=False,
        created_at=now,
        updated_at=now,
    )
    core_module_id = dal.hub_modules.insert(
        name="core-module",
        display_name="Core Module",
        version="2.0.0",
        is_published=True,
        is_core=True,
        is_featured=False,
        created_at=now,
        updated_at=now,
    )
    dal.hub_module_reviews.insert(
        module_id=published_id, community_id=community_id, user_id=1, rating=5, created_at=now
    )
    dal.hub_module_installations.insert(
        community_id=community_id,
        module_id=published_id,
        is_enabled=True,
        installed_at=now,
        updated_at=now,
    )
    dal.commit()

    yield (
        dal,
        {
            "community_id": community_id,
            "published_module_id": published_id,
            "unpublished_module_id": unpublished_id,
            "core_module_id": core_module_id,
        },
    )
    dal.close()


@pytest.fixture
def marketplace_billing_db(tenant_db: Any) -> Any:
    """`tenant_db` + every M4 Marketplace Billing table (`migrate=True`) + one seeded community.

    Sync `dal` only (this group never calls `AsyncDAL.*_async()` -- see
    `services/marketplace_billing_service.py`'s module docstring), so
    `tenant_db`'s plain `sqlite:memory` DAL is safe to reuse directly here,
    unlike `auth_db`'s file-backed sqlite workaround for `AsyncDAL`'s
    cross-thread connection scoping.
    """
    from services.schema import bind_marketplace_billing_tables

    dal = tenant_db
    bind_marketplace_module_tables(dal, migrate=True)
    bind_marketplace_billing_tables(dal, migrate=True)

    tenant_row = dal(dal.tenants.slug == TENANT_SLUG).select().first()
    community_id = dal.communities.insert(name="test-community", tenant_id=tenant_row.id)
    dal.marketplace_settings.insert(
        setting_key="community_premium_base_price_cents", setting_value="500"
    )
    dal.marketplace_settings.insert(
        setting_key="community_premium_base_seat_limit", setting_value="50"
    )
    dal.marketplace_settings.insert(
        setting_key="community_premium_overage_price_cents", setting_value="10"
    )
    dal.commit()
    return dal, tenant_row.id, community_id


@pytest.fixture
def user_auth_headers():
    """Factory fixture: `user_auth_headers(user_id=42)` -> Authorization header dict.

    Unlike `auth_headers` (fixed `sub="u1"`, for `blueprints/v2/platform.py`-
    style scope tests), this mints a token whose `sub` is a real
    `hub_users.id` -- required by every M1 self-service route, which
    resolves the caller via `services.current_user.get_current_user_id`.
    """

    def _make(*, user_id: int, scope: str = "", tenant: str = TENANT_SLUG) -> dict[str, str]:
        token = make_user_token(user_id=user_id, scope=scope, tenant=tenant)
        return {"Authorization": f"Bearer {token}"}

    return _make


@pytest.fixture
def support_token_db(tenant_db: Any) -> Any:
    """`tenant_db` + Community-module tables + support/access-token tables + one seeded community.

    Mirrors `community_db`'s shape (`ensure_community_tables(dal,
    migrate=True)`), additionally binding `services.schema.
    bind_support_token_tables(dal, migrate=True)` for the support-ticket/
    PAT/CAT port group -- same one-schema-definition-not-two rationale as
    every other `<group>_db` fixture in this file. Also seeds two
    `hub_users` rows (reporter + admin) and one `permission_scopes` catalog
    entry, both needed by every PAT/CAT/ticket test in this group.
    """
    from services.community_common import ensure_community_tables
    from services.schema import bind_support_token_tables

    dal = tenant_db
    ensure_community_tables(dal, migrate=True)
    bind_support_token_tables(dal, migrate=True)

    tenant_row = dal(dal.tenants.slug == TENANT_SLUG).select().first()
    community_id = dal.communities.insert(name="test-community", tenant_id=tenant_row.id)
    dal.hub_users.insert(
        username="reporter", display_name="Reporter One", email="reporter@example.com"
    )
    dal.hub_users.insert(username="admin", display_name="Admin One", email="admin@example.com")
    dal.permission_scopes.insert(
        scope_key="chat:read",
        display_name="Read chat",
        description="Read chat messages",
        category="chat",
    )
    dal.commit()
    return dal, community_id


@pytest.fixture
def marketplace_db(tenant_db: Any, monkeypatch: Any) -> Any:
    """`tenant_db` + every Marketplace-vendor-port table (`migrate=True`).

    `bind_marketplace_vendor_tables(dal, migrate=True)` reuses production's
    exact field definitions (see `services/schema.py`'s own docstring) --
    additive-only fixture per `hub_api/PORTING.md`'s test-pattern
    guidance, never edits `tenant_db`/`auth_db`/`community_db` in place.
    Also sets `SERVICE_API_KEY` for the `internal_bp` (X-Service-Key)
    endpoint tests, matching `community_db`'s own precedent.
    """
    from services.schema import bind_marketplace_module_tables, bind_marketplace_vendor_tables

    monkeypatch.setenv("SERVICE_API_KEY", SERVICE_API_KEY)
    monkeypatch.setenv(
        "MARKETPLACE_ENCRYPTION_KEY",
        "0" * 64,  # 64 hex chars = 32 bytes, test-only key
    )

    dal = tenant_db
    bind_marketplace_module_tables(dal, migrate=True)
    bind_marketplace_vendor_tables(dal, migrate=True)
    return dal


@pytest.fixture
def token_billing_db(tmp_path: Any) -> Any:
    """File-backed `AsyncDAL` for the metered token billing group (migration 076).

    Same file-backed-sqlite/`pool_size=1`/eager-table-touch rationale as
    `auth_db` above (see its own docstring). `bind_auth_tables()` supplies
    every table `services.community_authz.authorize_community()` needs
    (`communities`, `community_members`, `community_roles`,
    `tenant_admins`); `bind_token_billing_tables()` adds this group's own
    three (`token_products`, `community_token_balances`,
    `token_transactions`). Two tenants seeded (`TENANT_SLUG`/
    `OTHER_TENANT_SLUG`, same pair `overlay_db` seeds) for the
    cross-tenant balance-IDOR regression test.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'token_billing_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("logo_url"),
        Field("is_global", "boolean", default=False),
        Field("is_active", "boolean", default=True),
        Field("config", "json"),
    )
    bind_auth_tables(dal, migrate=True)
    bind_token_billing_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    dal.tenants.insert(slug=OTHER_TENANT_SLUG, display_name="Other Corp", is_active=True)
    dal.commit()
    # See auth_db's own comment above -- forces lazy CREATE TABLE DDL to
    # run on the main thread before any async_dal worker thread exists.
    for table_name in dal.tables:
        dal(dal[table_name]).count()
    yield async_dal
    dal.close()


def seed_token_product(
    token_billing_db: Any,
    *,
    key: str = "ai_routing_call",
    name: str = "AI Routing Call",
    unit: str = "call",
    price_cents: int = 100,
    tokens_granted: int = 10,
    active: bool = True,
) -> int:
    """Insert one `token_products` row; returns its id."""
    dal = token_billing_db.dal
    product_id: int = dal.token_products.insert(
        key=key,
        name=name,
        unit=unit,
        price_cents=price_cents,
        tokens_granted=tokens_granted,
        active=active,
    )
    dal.commit()
    return product_id


def seed_token_balance(
    token_billing_db: Any, *, community_id: int, product_id: int, balance: int
) -> None:
    """Insert one `community_token_balances` row for a `(community_id, product_id)` pair."""
    dal = token_billing_db.dal
    dal.community_token_balances.insert(
        community_id=community_id, product_id=product_id, balance=balance
    )
    dal.commit()


# ---------------------------------------------------------------------------
# M2b workstreams/usage-metering group (spec Sec5.11/Sec5.12, D30/D31)
# ---------------------------------------------------------------------------
#
# R52 (coordinator ruling): "we aren't using pydal anymore for new
# tables... instead we are running penguin-dal." `ingest_sources`,
# `workstreams`, and `workstream_usage_hourly` (migrations 0020-0021) are
# this slice's own new tables, queried through `install_dal:
# penguin_dal.AsyncDB` (`services/bundle_install_dal.py`), never a new
# pydal binder. `bundle_install_db` supplies the one pydal table
# (`tenants`) these fixtures' tests need to insert against; Alembic owns
# the real DDL in production, `_create_bundle_install_tables()`
# reproduces the same three tables as sqlite-compatible SQLAlchemy Core
# schema for the unit-test fixture (no Alembic run in a unit test).

BUNDLE_TENANT_ID = 1
BUNDLE_COMMUNITY_ID = 1


@pytest.fixture
def bundle_install_db(tmp_path: Any) -> Any:
    """File-backed pydal `AsyncDAL` with a narrow `tenants` table plus `app_catalog` (M2a).

    Mirrors `distribution_db`'s own narrow-tenants shape above -- the
    M2b workstreams/usage-metering slice's own tests only ever needed a
    real tenant row. M2a (hub-api install hooks, spec Sec9) additionally
    needs `app_catalog` -- the `routes_to` cross-tenant check
    (`bundle_approval_service._validate_routes_to`) reads it read-only,
    and the approval-service tests insert `app_id`/`app_install_approvals`
    rows against it directly -- so this fixture calls the same
    `bind_app_bundle_tables()` production schema `distribution_db` uses,
    rather than hand-defining a third, drifting copy of `app_catalog`.
    """
    async_dal = AsyncDAL(f"sqlite://{tmp_path / 'bundle_install_test.db'}", pool_size=1)
    dal = async_dal.dal
    dal.define_table(
        "tenants",
        Field("slug", unique=True),
        Field("display_name"),
        Field("is_active", "boolean", default=True),
    )
    bind_app_bundle_tables(dal, migrate=True)
    dal.tenants.insert(slug=TENANT_SLUG, display_name="Acme Corp", is_active=True)
    # pydal's sqlite adapter defers a table's physical CREATE TABLE until
    # its first query, `migrate=True` alone is not enough -- force it now
    # so `install_dal.reflect()` (a separate SQLAlchemy connection onto
    # the same file) always sees `app_catalog`, even in a test that never
    # itself queries/inserts against it (e.g. a routes_to target that
    # legitimately does not exist in the catalog).
    dal(dal.app_catalog.app_id == "__force_migrate__").count()
    dal.commit()
    yield async_dal
    dal.close()


def _create_bundle_install_tables(conn: Any) -> None:
    """Synchronous SQLAlchemy Core DDL for the M2b workstreams/usage-metering tables.

    Run via `conn.run_sync()` inside `install_dal`'s `engine.begin()`
    block below. Alembic owns this DDL in real Postgres (migrations
    0020-0021); a unit test has no Alembic run, so this reproduces the
    same column set as a sqlite-compatible SQLAlchemy Core schema --
    plain generic types, no native UUID/JSONB.

    `workstream_usage_hourly.workstream_id` is a `String(36)` column
    here, not an integer FK -- the real Postgres column is `UUID`, while
    `workstreams.id` in this sqlite fixture stays an autoincrement
    integer (sqlite has no native UUID type). Every service function
    treats `workstream_id` as an opaque string on both backends, so
    `String(36)` holds either representation without a type mismatch.
    """
    metadata = MetaData()
    Table(
        "ingest_sources",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        # migration 0122: the UUID that crosses the API boundary (Postgres: gen_random_uuid()).
        Column(
            "public_id",
            String(36),
            unique=True,
            server_default=text(
                "(lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' "
                "|| substr(hex(randomblob(2)), 2) || '-a' || substr(hex(randomblob(2)), 2) "
                "|| '-' || hex(randomblob(6))))"
            ),
        ),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer),
        Column("platform", String(50), nullable=False),
        Column("source_id", String(255), nullable=False),
        Column("label", String(255), nullable=False),
        Column("secret_ciphertext", LargeBinary),
        Column("secret_iv", LargeBinary),
        Column("mapping", JSON),
        Column("enabled", Boolean, server_default="1"),
        Column("created_at", DateTime),
        Column("updated_at", DateTime),
        # Mirrors migration 0020's real `UNIQUE (tenant_id, platform,
        # source_id)` -- this sqlite fixture previously omitted it (every
        # other column-set-only table mirror in this function does too), but
        # services/ingest_source_registry_service.py's `create_ingest_source`
        # specifically depends on this constraint firing (caught as
        # `IntegrityError`, surfaced as a documented 409) for its own
        # "same source, second community of one tenant" gap -- untestable
        # without it. Every existing seeder in this file already uses
        # distinct `source_id` values per tenant/platform, so adding it here
        # doesn't perturb any other test.
        UniqueConstraint("tenant_id", "platform", "source_id"),
    )
    Table(
        "workstreams",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer),
        Column("ingest_source_id", BigInteger),
        Column("platform", String(50), nullable=False),
        Column("source_id", String(255), nullable=False),
        Column("created_at", DateTime),
        Column("disabled_at", DateTime),
    )
    Table(
        "workstream_usage_hourly",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer),
        Column("workstream_id", String(36), nullable=False),
        Column("stage", String(20), nullable=False),
        Column("app_id", String(255)),
        Column("hour", DateTime, nullable=False),
        Column("events", BigInteger, server_default="0"),
        Column("invocations", BigInteger, server_default="0"),
        Column("host_calls", BigInteger, server_default="0"),
        Column("actions_delivered", BigInteger, server_default="0"),
        Column("fuel_ms", BigInteger, server_default="0"),
        Column("outbound_bytes", BigInteger, server_default="0"),
        Column("media_minutes", Float),
        Column("recorded_at", DateTime),
    )
    # M2a hub-api install hooks (spec Sec9, Sec6.7-6.10) -- sqlite-compatible
    # mirror of migrations 0022-0023's Postgres DDL. Plain generic column
    # types, no native trigger/JSONB/partial-unique-index equivalents (the
    # audit trigger and the two partial-unique constraints are exercised
    # against real Postgres only, not this unit-test fixture).
    Table(
        "app_versions",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("app_id", String(255), nullable=False),
        Column("version", String(50), nullable=False),
        Column("artifact_digest", String(71)),
        Column("cwasm_digest", String(71)),
        Column("wasmtime_abi", String(50)),
        Column("collector", String(20)),
        Column("size_bytes", BigInteger),
        Column("language", String(20), nullable=False),
        Column("artifact_kind", String(20), nullable=False),
        Column("built_at", DateTime),
        Column("builder", String(100)),
        Column("scan_status", String(30), server_default="not_scanned"),
        Column("badge", String(100)),
        Column("approval_id", BigInteger),
        Column("created_at", DateTime),
        # migration 0024 -- the staged S3 object keys (storage_service.
        # bundle_component_key()/bundle_sidecar_key()), written by
        # bundle_version_service.py::_publish_prebuilt_version().
        Column("component_key", Text),
        Column("sidecar_key", Text),
        # migration 0026 -- per-version attribution snapshot, written by
        # bundle_version_service.py::_publish_prebuilt_version().
        Column("author", String(255)),
        Column("license", String(50)),
        Column("license_review_required", Boolean, server_default="0"),
        Column("source_url", Text),
        # migration 0040 -- artifact signing (spec SS5.6/Gemini review
        # condition 9), written by bundle_signing_service.py at approval
        # time (bundle_approval_service._write_approval_and_activate()).
        Column("artifact_signature", Text),
        Column("artifact_signature_key_id", String(100)),
        Column("artifact_signed_approval_id", BigInteger),
        Column("artifact_signed_at", DateTime),
    )
    Table(
        "app_active_versions",
        metadata,
        Column("app_id", String(255), nullable=False),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer, server_default="0"),
        Column("version_id", BigInteger, nullable=False),
        Column("activated_by", Integer),
        Column("activated_at", DateTime),
    )
    Table(
        "app_version_uploads",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("app_id", String(255), nullable=False),
        Column("version", String(50), nullable=False),
        Column("tenant_id", Integer, nullable=False),
        Column("requested_by", Integer),
        Column("artifact_kind", String(20), nullable=False),
        Column("language", String(20), nullable=False),
        Column("status", String(30), server_default="UPLOADED"),
        Column("reject_reason", String(100)),
        Column("compiler_job_name", String(255)),
        Column("staging_manifest_key", String(500)),
        Column("staging_source_key", String(500)),
        Column("staging_component_key", String(500)),
        Column("manifest_json", JSON),
        Column("app_version_id", BigInteger),
        Column("created_at", DateTime),
        Column("updated_at", DateTime),
        # migration 0031 -- set only by advance_state()'s own FSM transitions (plus
        # create_version()'s stall-abandon/REJECTED-reuse writes), never by a
        # same-status column write (_set_staging_component_key(), etc.). The
        # create_version() stall check reads this column, not updated_at.
        Column("status_changed_at", DateTime),
    )
    Table(
        "bundle_community_config",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer, nullable=False),
        Column("app_id", String(255), nullable=False),
        Column("version", Integer, nullable=False),
        Column("config", JSON, nullable=False),
        Column("schema_sha256", String(64), nullable=False),
        Column("updated_by", Integer),
        Column("created_at", DateTime),
        # Mirrors migration 0082's UNIQUE -- the save race guard.
        UniqueConstraint("tenant_id", "community_id", "app_id", "version"),
    )
    Table(
        "app_install_approvals",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer),
        Column("app_id", String(255), nullable=False),
        Column("version", String(50), nullable=False),
        Column("permission_hash", String(71), nullable=False),
        Column("summary_json", JSON, nullable=False),
        Column("approved_by", Integer),
        Column("approved_at", DateTime),
        Column("superseded_by", BigInteger),
        # migration 0026 -- "human" (default, global-admin approved) or
        # "system:core-seeder" (seed_core_bundles.py, no human approval).
        Column("approval_source", String(50), server_default="human"),
    )
    Table(
        "app_stream_grants",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer),
        Column("app_id", String(255), nullable=False),
        Column("stream_key", String(500), nullable=False),
        Column("platform", String(50), nullable=False),
        Column("source_id", String(255), nullable=False),
        Column("label", String(255), nullable=False),
        Column("granted_by", Integer),
        Column("granted_at", DateTime),
        Column("revoked_at", DateTime),
    )
    Table(
        "platform_settings",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("key", String(150), nullable=False, unique=True),
        Column("value", String),
        Column("updated_by", Integer),
        Column("updated_at", DateTime),
    )
    # `communities` is a pre-existing production table
    # (services/schema.py::bind_auth_tables) -- reflected here as its
    # sqlite-compatible mirror (id + tenant_id only, the columns
    # `bundle_approval_service._validate_community_tenant` actually reads)
    # for the same R52 reason as `audit_log` below: no full pydal schema
    # bootstrap in this fixture, and the check reads it read-only through
    # `install_dal`, never a new pydal binder.
    Table(
        "communities",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("public_id", String(36)),
        Column("name", String(255)),
        Column("is_active", Boolean),
        Column("is_public", Boolean),
        Column("platform", String(50)),
        Column("platform_server_id", String(255)),
    )
    # community_servers (000_create_base_schema.sql) -- the approved source<->community links the
    # slash-command desired-state / active-context lookups read.
    Table(
        "community_servers",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("community_id", Integer, nullable=False),
        Column("platform", String(50), nullable=False),
        Column("platform_server_id", String(255), nullable=False),
        Column("status", String(50), server_default="pending"),
        Column("is_primary", Boolean, server_default="0"),
    )
    # user_active_context (migration 0082) -- sqlite mirror; the real constraints are proven on
    # Postgres in alembic/tests/test_0084_user_active_context.py.
    Table(
        "user_active_context",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("user_uuid", Uuid, nullable=False),
        Column("platform", String(50), nullable=False),
        Column("source_id", String(255), nullable=False),
        Column("community_id", Integer, nullable=False),
        Column("updated_at", DateTime),
        UniqueConstraint("user_uuid", "platform", "source_id"),
    )
    # app_source_bindings (migration 0025) -- AUTO-BIND record of which
    # ingest_sources an approved app consumes (services/app_source_
    # binding_service.py::sync_bindings(), called from
    # bundle_approval_service._write_approval_and_activate()).
    Table(
        "app_source_bindings",
        metadata,
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer, nullable=False, server_default="0"),
        Column("app_id", String(255), nullable=False),
        Column("platform", String(50), nullable=False),
        Column("source_id", String(255), nullable=False),
        Column("created_at", DateTime),
    )
    # app_commands (migration 0062) -- slash-command registry, hub-api the
    # only writer. sqlite-compatible mirror: plain types, no FKs / CHECKs
    # (the real constraints are proven against Postgres in
    # alembic/tests/test_0062_app_commands_registry.py).
    Table(
        "app_commands",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer, nullable=False, server_default="0"),
        Column("app_id", String(255), nullable=False),
        Column("command", String(32), nullable=False),
        Column("command_types", SmallInteger, nullable=False, server_default="1"),
        Column("platforms", JSON, nullable=False),
        Column("description", String(100)),
        Column("registered_at", DateTime),
        UniqueConstraint("tenant_id", "community_id", "app_id", "command"),
    )
    # bundle_precompile_requests (migration 0108) -- AOT precompile queue, enqueued by the
    # approval/signing paths. sqlite mirror; the lease SQL is Postgres-only and proven in
    # alembic/tests/test_0108_bundle_precompile_requests.py.
    Table(
        "bundle_precompile_requests",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("artifact_digest", String(80), nullable=False),
        Column("app_id", String(255), nullable=False),
        Column("version", String(64), nullable=False),
        Column("requested_at", DateTime),
        Column("claimed_at", DateTime),
        Column("attempts", Integer, nullable=False, server_default="0"),
        Column("last_error", String(500)),
        UniqueConstraint("artifact_digest"),
    )
    # app_global_installs / bundle_tenant_availability (migration 0027) --
    # GLOBAL and TENANT tiers of the App Bundle 3-tier split
    # (services/bundle_approval_service.py's own module docstring).
    Table(
        "app_global_installs",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("app_id", String(255), nullable=False),
        Column("version", String(50), nullable=False),
        Column("version_id", BigInteger, nullable=False),
        Column("permission_hash", String(71), nullable=False),
        Column("summary_json", JSON, nullable=False),
        Column("install_source", String(50), server_default="human"),
        Column("installed_by", Integer),
        Column("installed_at", DateTime),
        Column("revoked_by", Integer),
        Column("revoked_at", DateTime),
        Column("superseded_by", BigInteger),
    )
    Table(
        "bundle_tenant_availability",
        metadata,
        Column("tenant_id", Integer, nullable=False),
        Column("app_id", String(255), nullable=False),
        Column("available", Boolean, server_default="1"),
        Column("pinned_version_id", BigInteger),
        Column("updated_by", Integer),
        Column("updated_at", DateTime),
    )
    # app_permission_requests / app_tenant_permission_restrictions /
    # community_permission_grants / app_permission_grant_versions /
    # bundle_reputation_adjustments (migration 0032) -- sqlite-compatible
    # mirror of the Bundle Permissions & Capability Gate grant-storage
    # tables (services/bundle_permission_service.py).
    Table(
        "app_permission_requests",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("app_id", String(255), nullable=False),
        Column("version", String(50), nullable=False),
        Column("permission_id", String(255), nullable=False),
        Column("risk", String(20), nullable=False),
        Column("params_json", JSON, server_default="{}"),
        Column("justification", Text, nullable=False),
        Column("approved_by", Integer),
        Column("approval_source", String(50), server_default="human"),
        Column("approved_at", DateTime),
    )
    Table(
        "app_tenant_permission_restrictions",
        metadata,
        Column("tenant_id", Integer, nullable=False),
        Column("app_id", String(255), nullable=False),
        Column("permission_id", String(255), nullable=False),
        Column("restricted_by", Integer),
        Column("restricted_at", DateTime),
    )
    Table(
        "community_permission_grants",
        metadata,
        Column("community_id", Integer, nullable=False),
        Column("tenant_id", Integer, nullable=False),
        Column("app_id", String(255), nullable=False),
        Column("permission_id", String(255), nullable=False),
        Column("params_json", JSON, server_default="{}"),
        Column("granted_by", Integer),
        Column("granted_at", DateTime),
        Column("revoked_by", Integer),
        Column("revoked_at", DateTime),
    )
    Table(
        "app_permission_grant_versions",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer, nullable=False),
        Column("app_id", String(255), nullable=False),
        Column("version", String(50), nullable=False),
        Column("grant_version", Integer, nullable=False),
        Column("permission_snapshot_hash", String(71), nullable=False),
        Column("effective_at", DateTime),
    )
    Table(
        "bundle_reputation_adjustments",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("app_id", String(255), nullable=False),
        Column("tenant_id", Integer, nullable=False),
        Column("community_id", Integer),
        Column("target_user_uuid", String(36), nullable=False),
        Column("scope", String(20), nullable=False),
        Column("delta", Integer, nullable=False),
        Column("reason_code", String(100), nullable=False),
        Column("occurred_at", DateTime),
        Column("reversal_of", BigInteger),
    )
    # instance_permission_policies / instance_permission_policy_audit
    # (migration 0033) -- sqlite-compatible mirror of the instance policy
    # layer (services/bundle_instance_policy_service.py).
    Table(
        "instance_permission_policies",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("permission_key", String(255), nullable=False),
        Column("param_scope", String(255)),
        Column("action", String(10), nullable=False),
        Column("set_by", Integer),
        Column("set_at", DateTime),
    )
    Table(
        "instance_permission_policy_audit",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("permission_key", String(255), nullable=False),
        Column("param_scope", String(255)),
        Column("previous_action", String(10)),
        Column("new_action", String(10), nullable=False),
        Column("cascaded_revocations", Integer, server_default="0"),
        Column("set_by", Integer),
        Column("set_at", DateTime),
    )
    # `audit_log` is a pre-existing production table (services/schema.py's
    # `bind_admin_tables()`), reflected here as its sqlite-compatible
    # mirror because this fixture has no full pydal schema bootstrap --
    # `bundle_approval_service._audit_routes_to_refusal` writes to it via
    # `install_dal.audit_log` (R52: read/write through install_dal since
    # reflect() sees the whole live schema in production).
    Table(
        "audit_log",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("user_id", Integer),
        Column("action", String(100), nullable=False),
        Column("target_type", String(50)),
        Column("target_id", String(255)),
        Column("details", JSON),
        Column("ip_address", String(45)),
        Column("user_agent", String),
        Column("created_at", DateTime),
    )
    # `app_id_owners` (alembic 0136): atomic first-claim ownership + UNIQUE storage key.
    Table(
        "app_id_owners",
        metadata,
        Column("app_id", String(127), primary_key=True),
        Column("owner_id", Integer),
        Column("storage_key", String(63), nullable=False, unique=True),
        Column("created_at", DateTime, server_default=func.now(), nullable=False),
    )
    metadata.create_all(conn)
    # pydal-created `tenants` / `app_catalog` pre-date migration 0082's `public_id`; mirror it
    # (the real NOT NULL/unique/default are proven on Postgres in test_0082).
    for table in ("tenants", "app_catalog"):
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN public_id CHAR(36)")


@pytest.fixture
async def install_dal(bundle_install_db: Any) -> Any:
    """`penguin_dal.AsyncDB` for every M2b/M2a bundle-install test.

    Points at the exact same sqlite file as `bundle_install_db`
    (`bundle_install_db.uri`) so both fixtures see each other's rows in
    the same test -- `bundle_install_db` (pydal) seeds `tenants` and
    `app_catalog`; this fixture creates the M2b/M2a tables directly via
    `_create_bundle_install_tables()` and then calls `await install_dal.
    reflect()`, which discovers both.
    """
    install_dal = AsyncDB(bundle_install_db.uri, pool_size=1, echo=False)
    async with install_dal.engine.begin() as conn:
        await conn.run_sync(_create_bundle_install_tables)
    await install_dal.reflect()
    yield install_dal
    await install_dal.close()


@pytest.fixture(scope="session")
def bundle_data_pg_url() -> Any:
    """Session-scoped real-Postgres container URL for `test_bundle_data_ddl.py`.

    See this module's own docstring for why a live Postgres is required at
    all. Imports `testcontainers` lazily so a Docker-less environment only
    skips these specific tests, not collection of this whole file.
    """
    try:
        from testcontainers.community.postgres import PostgresContainer
    except Exception as exc:  # pragma: no cover - environment-dependent
        pytest.skip(f"testcontainers unavailable: {exc}")

    try:
        container = PostgresContainer("postgres:17-bookworm")
        container.start()
    except Exception as exc:  # pragma: no cover - environment-dependent
        pytest.skip(f"docker unavailable for bundle_data_pg tests: {exc}")

    url = container.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")

    # Roles are cluster-wide (not per-database) in Postgres -- created once
    # here, not in the per-test `bundle_data_pg_conn` fixture below, or the
    # second test's `CREATE ROLE` would fail with `DuplicateObject`.
    import psycopg2

    role_conn = psycopg2.connect(url)
    role_conn.autocommit = True
    with role_conn.cursor() as cur:
        cur.execute("CREATE ROLE waddles_bundle_runtime")
        # A real, non-superuser table-owner role -- needed by test_force_
        # rls_binds_the_owning_role_too: Postgres superusers always bypass
        # RLS regardless of FORCE (per Postgres's own RLS docs), so
        # confirming FORCE actually binds the *owner* requires the owner to
        # not be a superuser in the first place. NOLOGIN since tests always
        # reach it via `SET ROLE`, never a direct connection.
        cur.execute("CREATE ROLE waddles_bundle_migrator NOLOGIN")
    role_conn.close()

    try:
        yield url
    finally:
        container.stop()


@pytest.fixture
def bundle_data_pg_conn(bundle_data_pg_url: str) -> Any:
    """A fresh, empty Postgres database per test -- full isolation without recreating the container.

    Also creates the `app_core`/`app_community` schemas, the `pgcrypto`
    extension (`gen_random_uuid()`, used by the platform-owned `row_id`
    column default), and the schema-level `USAGE`/`CREATE` grants Phase
    0's separate role/schema-provisioning step is responsible for in
    production (not this module's concern -- `bundle_data_ddl` only issues
    the explicit *per-table* `GRANT` on top of that baseline).
    `waddles_bundle_runtime`/`waddles_bundle_migrator` themselves are
    created once, cluster-wide, by `bundle_data_pg_url` above.
    """
    import uuid

    import psycopg2
    from psycopg2 import sql as pg_sql

    admin_conn = psycopg2.connect(bundle_data_pg_url)
    admin_conn.autocommit = True
    db_name = f"bundle_ddl_test_{uuid.uuid4().hex[:12]}"
    with admin_conn.cursor() as cur:
        cur.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(db_name)))
    admin_conn.close()

    test_url = bundle_data_pg_url.rsplit("/", 1)[0] + f"/{db_name}"
    conn = psycopg2.connect(test_url)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
        cur.execute("CREATE SCHEMA IF NOT EXISTS app_core")
        cur.execute("CREATE SCHEMA IF NOT EXISTS app_community")
        cur.execute("GRANT USAGE ON SCHEMA app_core, app_community TO waddles_bundle_runtime")
        cur.execute(
            "GRANT USAGE, CREATE ON SCHEMA app_core, app_community TO waddles_bundle_migrator"
        )

    yield conn

    conn.close()
    cleanup_conn = psycopg2.connect(bundle_data_pg_url)
    cleanup_conn.autocommit = True
    with cleanup_conn.cursor() as cur:
        cur.execute(
            pg_sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(pg_sql.Identifier(db_name))
        )
    cleanup_conn.close()


@pytest.fixture(autouse=True)
def deterministic_user_uuids(  # type: ignore[no-untyped-def]
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
):
    """Swap the two `hub_users.uuid` DB lookups for the pure mapping in `tests/user_ids.py`.

    User/member routes take `<uuuid:user_id>`; existing tests seed users by numeric id, so the
    fake maps numeric id <-> `uid(n)` without needing a `hub_users.uuid` row. Tests proving the
    real lookup opt out with `@pytest.mark.real_user_ids`.
    """
    if request.node.get_closest_marker("real_user_ids"):
        yield
        return
    import sys

    from services import user_public_id
    from tests.user_ids import uid, uid_to_int

    async def fake_lookup_user_id(public_id: str) -> int:
        resolved = uid_to_int(public_id)
        return resolved if resolved > 0 else user_public_id.UNKNOWN_USER_ID

    async def fake_lookup_user_public_ids(user_ids, **_kwargs):  # type: ignore[no-untyped-def]
        out: dict[int, str] = {}
        for raw in user_ids:
            try:
                out[int(str(raw))] = uid(int(str(raw)))
            except (TypeError, ValueError):
                continue
        return out

    real_one = user_public_id.lookup_user_id
    real_many = user_public_id.lookup_user_public_ids
    for name, module in list(sys.modules.items()):
        if module is None or not name.startswith(("services", "blueprints")):
            continue
        if getattr(module, "lookup_user_id", None) is real_one:
            monkeypatch.setattr(module, "lookup_user_id", fake_lookup_user_id)
        if getattr(module, "lookup_user_public_ids", None) is real_many:
            monkeypatch.setattr(module, "lookup_user_public_ids", fake_lookup_user_public_ids)
    yield


@pytest.fixture(autouse=True)
def _fake_env_external_erasure(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swap the service's default `EnvExternalErasure` for a recording fake (returns {}).

    Production fails loud without `VALKEY_KV_URL`; tests that run the default erasure path would
    otherwise need a live kv Valkey. Only `services.data_privacy_service`'s binding is replaced, so
    tests importing `services.erasure_external` directly are unaffected. Opt out with
    `@pytest.mark.real_env_erasure`.
    """
    if request.node.get_closest_marker("real_env_erasure"):
        return
    from services import data_privacy_service
    from tests.erasure_support import FakeExternal

    monkeypatch.setattr(data_privacy_service, "EnvExternalErasure", FakeExternal)


@pytest.fixture(autouse=True)
def _uuid_community_response_guard(request: pytest.FixtureRequest):  # type: ignore[no-untyped-def]
    """Opt-in guard against numeric community ids in JSON responses.

    In a module that sets `UUID_COMMUNITY_RESPONSES = True`, every JSON response read through
    `get_json()` must carry community ids as UUID strings (never a numeric id), except internal
    service-key routes. The per-module denominator is enforced by the module-scope fixture below,
    so zero examined is a failure.
    """
    module = request.module
    if not getattr(module, "UUID_COMMUNITY_RESPONSES", False):
        yield
        return

    from quart.testing.client import QuartClient
    from quart.wrappers.response import Response

    from tests.community_ids import assert_no_numeric_community_ids

    original_get_json = Response.get_json
    original_open = QuartClient.open

    async def tagged_open(self: Any, path: str, *args: Any, **kwargs: Any) -> Any:
        response = await original_open(self, path, *args, **kwargs)
        response.__dict__["_probe_path"] = str(path)
        return response

    async def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        body = await original_get_json(self, *args, **kwargs)
        # Internal service-key routes are machine routes: numeric community ids by design.
        if "/api/v1/internal/" in self.__dict__.get("_probe_path", ""):
            return body
        examined = assert_no_numeric_community_ids(body, expect_at_least=0)
        module.__dict__["_community_ids_examined"] = (
            module.__dict__.get("_community_ids_examined", 0) + examined
        )
        return body

    Response.get_json = guarded  # type: ignore[method-assign]
    QuartClient.open = tagged_open  # type: ignore[method-assign]
    try:
        yield
    finally:
        Response.get_json = original_get_json  # type: ignore[method-assign]
        QuartClient.open = original_open  # type: ignore[method-assign]


@pytest.fixture(autouse=True, scope="module")
def _uuid_community_guard_denominator(request: pytest.FixtureRequest):  # type: ignore[no-untyped-def]
    """Fail a guarded module whose full run examined zero community id keys (a vacuous guard)."""
    yield
    module = request.module
    if not getattr(module, "UUID_COMMUNITY_RESPONSES", False):
        return
    if request.config.getoption("keyword", default="") or request.config.getoption(
        "markexpr", default=""
    ):
        return  # a -k/-m subset may legitimately touch no community-id response
    examined = module.__dict__.get("_community_ids_examined", 0)
    assert examined >= 1, (
        f"{module.__name__}: UUID_COMMUNITY_RESPONSES guard examined {examined} community id "
        "keys across the module (zero examined proves nothing)"
    )


def apply_route_guard_bypass(monkeypatch: Any) -> None:
    """Make the read-route guards (`services.route_guards`) admit every caller as an admin.

    For legacy blueprint-contract test modules that exercise handler behaviour with a bare
    token and no seeded membership. The guards themselves are proven by
    `tests/test_read_route_guards.py` and `tests/test_read_route_authz.py`, which never use it.
    The tenant fence (`community_in_tenant` -> 404) still runs.
    """
    import blueprints.v1.bot as bot_module
    import blueprints.v1.ingest_sources as ingest_module
    from services import route_guards
    from services.community_authz import CallerStanding

    standing = CallerStanding(is_member=True, is_admin=True, bypass=True)

    def _admin(*_a: Any, **_k: Any) -> CallerStanding:
        return standing

    monkeypatch.setattr(route_guards, "resolve_caller_standing_sync", _admin)
    monkeypatch.setattr(bot_module, "resolve_caller_standing_sync", _admin)
    monkeypatch.setattr(ingest_module, "resolve_caller_standing_sync", _admin)
    monkeypatch.setattr(route_guards, "get_current_user_id", lambda _r: 1)
    monkeypatch.setattr(route_guards, "is_global_admin_sync", lambda *_a, **_k: True)


@pytest.fixture
def bypass_route_guards(monkeypatch: Any) -> Any:
    """Fixture form of `apply_route_guard_bypass` (re-call it after a `monkeypatch.undo()`)."""
    apply_route_guard_bypass(monkeypatch)
    yield


@pytest.fixture(autouse=True)
def sqlite_community_role_seeding(monkeypatch: pytest.MonkeyPatch) -> None:
    """On sqlite DALs, stand in for the Postgres-only `seed_community_system_roles()` function.

    sqlite has no stored functions, so this inserts just the predefined rows the create/join
    paths link members to (plus the admin role an owner appoints), by NAME and KIND only (the
    admin kind's scopes are computed from the registry; no scope list is copied here). Postgres
    DALs always run the real SQL function -- `tests/test_community_role_seeding_pg.py` proves the
    real path.
    """
    from services import member_roles
    from services.scope_registry import KIND_ADMIN, KIND_FIXED

    real = member_roles.seed_community_system_roles

    def seed(dal: Any, community_id: int) -> None:
        if dal._adapter.dbengine != "sqlite":
            real(dal, community_id)
            return
        roles = dal.community_roles
        for name, kind in (
            (member_roles.COMMUNITY_OWNER_ROLE, KIND_ADMIN),
            (member_roles.COMMUNITY_ADMIN_ROLE, KIND_ADMIN),
            (member_roles.COMMUNITY_MEMBER_ROLE, KIND_FIXED),
        ):
            if dal((roles.community_id == community_id) & (roles.name == name)).isempty():
                roles.insert(
                    community_id=community_id,
                    name=name,
                    is_system=True,
                    role_kind=kind,
                    base_claims={"scopes": []},
                )

    monkeypatch.setattr(member_roles, "seed_community_system_roles", seed)
