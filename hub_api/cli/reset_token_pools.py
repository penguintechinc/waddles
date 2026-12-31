"""Weekly tenant token-pool reset (K8s CronJob `templates/token-pool-reset-cronjob.yaml`).

Brings every tenant's pool into the current token week: `granted_balance` resets to the
weekly pool size (Free 10,000; licensed tiers from the license server, last-known value on an
outage, else 10,000) with NO carryover; `purchased_balance` is never touched. Idempotent per
tenant per week, so a retry or a late run re-resets nothing.

Exit code is 0 ONLY when at least one tenant was examined and none failed -- a sweep over zero
tenants or with any failure exits 1 (never a masked success).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from typing import Any

from config import HubAPIConfig
from services import token_pool_service
from services.schema import bind_community_tier_tables, bind_token_billing_tables

logger = logging.getLogger("waddles.hub_api.reset_token_pools")


def _bind_tenants(dal: Any) -> None:
    """Minimal `tenants` binding for the sweep (slug is the license-tier lookup key only)."""
    if "tenants" in dal.tables:
        return
    from pydal import Field  # noqa: PLC0415 - CLI-only import

    dal.define_table("tenants", Field("slug", "string"), migrate=False)


def _bind_communities(dal: Any) -> None:
    """Minimal `communities` binding (tier resolution reads it)."""
    if "communities" in dal.tables:
        return
    from pydal import Field  # noqa: PLC0415 - CLI-only import

    dal.define_table("communities", Field("tenant_id", "integer"), migrate=False)


async def run(async_dal: Any, dal: Any, fetcher: token_pool_service.TokenPoolFetcher) -> int:
    """Run one sweep and translate the summary into a process exit code."""
    summary = await token_pool_service.reset_all_pools(async_dal, dal, fetcher=fetcher)
    if summary.examined == 0:
        logger.error("reset-token-pools: examined 0 tenants -- refusing to report success")
        return 1
    if summary.failed:
        logger.error("reset-token-pools: %d of %d tenants failed", summary.failed, summary.examined)
        return 1
    logger.info(
        "reset-token-pools: examined=%d reset=%d skipped=%d",
        summary.examined,
        summary.reset,
        summary.skipped,
    )
    return 0


async def _run() -> int:
    from flask_core import init_database  # noqa: PLC0415 - heavy import, CLI-only

    cfg = HubAPIConfig.from_env()
    async_dal = init_database(cfg.database_url, pool_size=2)
    dal = async_dal.dal
    try:
        _bind_tenants(dal)
        _bind_communities(dal)
        bind_community_tier_tables(dal)
        bind_token_billing_tables(dal)
        fetcher = token_pool_service.LicenseServerTokenPoolFetcher(async_dal, dal)
        return await run(async_dal, dal, fetcher)
    except Exception:
        logger.exception("reset-token-pools: failed")
        return 1
    finally:
        await async_dal.close_async()


def main(argv: list[str] | None = None) -> int:
    """CLI entry point -- exit 0 only when >=1 tenant was examined and none failed."""
    if not logging.getLogger().handlers:
        logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "").parse_args(argv)
    return asyncio.run(_run())


if __name__ == "__main__":  # pragma: no cover - script-execution guard
    sys.exit(main())
