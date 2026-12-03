"""Tenant weekly token pool, per-tier community spend caps, per-community weekly spend counter.

Token model (owner 2026-12-03): ONE weekly token pool per TENANT; communities spend FROM it,
each limited by a weekly cap for its community tier (Free/Premium) that the TENANT ADMIN may
override (incl. unlimited). Three tables, all numeric-PK + `public_id` UUID, int-enum codes,
no PII:

- `tenant_token_pools` (one row per tenant): `granted_balance` resets to `pool_size` every
  token week (Sunday 00:00 UTC by default, NO carryover); `purchased_balance` never resets.
  `week_id` = ISO year*100 + ISO week of the reset-aligned clock. `pool_source_code` int enum:
  1 free_fixed, 2 license_server, 3 license_cached, 4 fallback_default. `licensed_pool_size` /
  `licensed_observed_at` hold the last-known license-server value (outage fallback).
- `tenant_token_caps` (0..2 rows per tenant): override of the weekly cap for one community tier
  (`community_tier_code` 1 Free, 2 Premium). `weekly_cap` NULL = unlimited. No row = default.
- `community_token_weekly_spend`: tokens a community drew from its tenant pool in one week.

Pool debits write the COMMUNITY's own remaining weekly allowance (cap minus spent) into the
community-scoped `token_transactions.balance_after` -- never the tenant-wide pool balance -- and
NULL when the community's cap is unlimited, so `balance_after` becomes nullable (guarded on the
table existing; minimal CI bootstraps have no ledger). Downgrade backfills NULL -> 0 and restores
NOT NULL.

Downgrade drops the three tables (data loss is limited to the weekly counters / pool state;
the `token_transactions` ledger rows written by pool debits are untouched).

Revision ID: 0147_token_tenant_pool
Revises: 0146_stream_dest_tenant_seal
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision = "0147_token_tenant_pool"
down_revision = "0146_stream_dest_tenant_seal"
branch_labels = None
depends_on = None

UPGRADE_SQL: tuple[str, ...] = (
    """
CREATE TABLE IF NOT EXISTS tenant_token_pools (
    id BIGSERIAL PRIMARY KEY,
    public_id UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    tenant_id INTEGER NOT NULL UNIQUE REFERENCES tenants(id) ON DELETE CASCADE,
    week_id INTEGER NOT NULL CHECK (week_id > 0),
    pool_size INTEGER NOT NULL CHECK (pool_size >= 0),
    granted_balance INTEGER NOT NULL CHECK (granted_balance >= 0),
    purchased_balance INTEGER NOT NULL DEFAULT 0 CHECK (purchased_balance >= 0),
    pool_source_code SMALLINT NOT NULL CHECK (pool_source_code IN (1, 2, 3, 4)),
    licensed_pool_size INTEGER CHECK (licensed_pool_size IS NULL OR licensed_pool_size >= 0),
    licensed_observed_at TIMESTAMPTZ,
    reset_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
""",
    """
CREATE TABLE IF NOT EXISTS tenant_token_caps (
    id BIGSERIAL PRIMARY KEY,
    public_id UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    community_tier_code SMALLINT NOT NULL CHECK (community_tier_code IN (1, 2)),
    weekly_cap INTEGER CHECK (weekly_cap IS NULL OR weekly_cap >= 0),
    updated_by INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_tenant_token_caps_tier UNIQUE (tenant_id, community_tier_code)
)
""",
    """
CREATE TABLE IF NOT EXISTS community_token_weekly_spend (
    id BIGSERIAL PRIMARY KEY,
    public_id UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    community_id INTEGER NOT NULL REFERENCES communities(id) ON DELETE CASCADE,
    week_id INTEGER NOT NULL CHECK (week_id > 0),
    spent INTEGER NOT NULL DEFAULT 0 CHECK (spent >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_community_token_weekly_spend UNIQUE (community_id, week_id)
)
""",
    "CREATE INDEX IF NOT EXISTS ix_community_token_weekly_spend_tenant_week "
    "ON community_token_weekly_spend (tenant_id, week_id)",
    """
DO $$
BEGIN
    IF to_regclass('token_transactions') IS NOT NULL THEN
        ALTER TABLE token_transactions ALTER COLUMN balance_after DROP NOT NULL;
    END IF;
END
$$
""",
)

DOWNGRADE_SQL: tuple[str, ...] = (
    """
DO $$
BEGIN
    IF to_regclass('token_transactions') IS NOT NULL THEN
        UPDATE token_transactions SET balance_after = 0 WHERE balance_after IS NULL;
        ALTER TABLE token_transactions ALTER COLUMN balance_after SET NOT NULL;
    END IF;
END
$$
""",
    "DROP TABLE IF EXISTS community_token_weekly_spend",
    "DROP TABLE IF EXISTS tenant_token_caps",
    "DROP TABLE IF EXISTS tenant_token_pools",
)


def upgrade() -> None:
    """Create the tenant pool, cap override and weekly spend tables (idempotent)."""
    for stmt in UPGRADE_SQL:
        op.execute(stmt)


def downgrade() -> None:
    """Drop exactly the three tables this revision created."""
    for stmt in DOWNGRADE_SQL:
        op.execute(stmt)
