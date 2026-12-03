"""Token model configuration -- the ONE source of truth for the rate card, caps and reset clock.

Owner decisions (2026-12-03): a token is a blended infra-cost unit; every metered feature
(relay, transcode, ...) prices its usage with the same rate card. Values come from the
environment (chart `tokens.*` values -> the shared `waddlebot-config` ConfigMap, which both
hub-api and svc-streaming load via `envFrom`), never hardcoded at a call site:

| Env | Default | Meaning |
|-----|---------|---------|
| `TOKEN_RATE_NET_PER_GB` | 2 | tokens per GB egress |
| `TOKEN_RATE_CPU_PER_VCPU_HOUR` | 2 | tokens per vCPU-hour |
| `TOKEN_RATE_GPU_PER_SESSION_HOUR` | 10 | tokens per GPU-encode-session-hour |
| `TOKEN_CAP_FREE_DEFAULT` | 100 | default weekly cap of a Free community (base value) |
| `TOKEN_CAP_PREMIUM_MULTIPLIER` | 10 | Premium default cap = base x multiplier |
| `TOKEN_POOL_RESET_WEEKDAY` | 6 | reset weekday, 0=Mon .. 6=Sun |
| `TOKEN_POOL_RESET_HOUR_UTC` | 0 | reset hour (UTC) |
| `TOKEN_POOL_LICENSE_CACHE_MAX_AGE_DAYS` | 14 | max age of a cached licensed pool size |

The Free-tenant weekly pool (10,000) is fixed by the owner and doubles as the fallback when a
licensed tenant's pool size was never observed; it is a constant, not an env knob.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

logger = logging.getLogger(__name__)

#: Fixed weekly pool of a Free tenant AND the fallback when no licensed value was ever seen.
FREE_TENANT_WEEKLY_POOL: Final[int] = 10_000
DEFAULT_POOL_FALLBACK: Final[int] = FREE_TENANT_WEEKLY_POOL

#: Community tier codes (mirror `community_tier_service.TIER_CODE_*`; stored in tenant_token_caps).
COMMUNITY_TIER_FREE: Final[int] = 1
COMMUNITY_TIER_PREMIUM: Final[int] = 2
COMMUNITY_TIERS: Final[frozenset[int]] = frozenset({COMMUNITY_TIER_FREE, COMMUNITY_TIER_PREMIUM})


def _int_env(name: str, default: int, *, minimum: int = 0, maximum: int | None = None) -> int:
    """Read a bounded integer env value; a bad value logs WARNING and keeps the safe default."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("token_pool_config.bad_env name=%s reason=not_integer", name)
        return default
    if value < minimum or (maximum is not None and value > maximum):
        logger.warning("token_pool_config.bad_env name=%s reason=out_of_range", name)
        return default
    return value


@dataclass(slots=True, frozen=True)
class RateCard:
    """Tokens charged per unit of infra consumption (single rate card for every feature)."""

    net_per_gb: int
    cpu_per_vcpu_hour: int
    gpu_per_session_hour: int

    def tokens_for(self, *, egress_gb: float, vcpu_hours: float, gpu_session_hours: float) -> int:
        """Price a usage sample; rounds UP so a partial unit is never free."""
        raw = (
            egress_gb * self.net_per_gb
            + vcpu_hours * self.cpu_per_vcpu_hour
            + gpu_session_hours * self.gpu_per_session_hour
        )
        whole = int(raw)
        return whole if raw == whole else whole + 1


def rate_card() -> RateCard:
    """Return the configured rate card (read per call: an operator change needs no code change)."""
    return RateCard(
        net_per_gb=_int_env("TOKEN_RATE_NET_PER_GB", 2),
        cpu_per_vcpu_hour=_int_env("TOKEN_RATE_CPU_PER_VCPU_HOUR", 2),
        gpu_per_session_hour=_int_env("TOKEN_RATE_GPU_PER_SESSION_HOUR", 10),
    )


def cap_base_free() -> int:
    """Default weekly cap of a Free community (`TOKEN_CAP_FREE_DEFAULT`, default 100)."""
    return _int_env("TOKEN_CAP_FREE_DEFAULT", 100)


def cap_multiplier(tier_code: int) -> int:
    """Tier multiplier on the base cap: Free 1x, Premium `TOKEN_CAP_PREMIUM_MULTIPLIER` (10x)."""
    if tier_code == COMMUNITY_TIER_PREMIUM:
        return _int_env("TOKEN_CAP_PREMIUM_MULTIPLIER", 10, minimum=1)
    return 1


def default_cap(tier_code: int) -> int:
    """Default weekly cap for a community tier -- ONE base value x the tier multiplier."""
    return cap_base_free() * cap_multiplier(tier_code)


def license_cache_max_age() -> timedelta:
    """Max age of a cached licensed pool size (`TOKEN_POOL_LICENSE_CACHE_MAX_AGE_DAYS`, 14).

    Older than this, an unreachable license server no longer earns the cached licensed size:
    the tenant drops to the Free pool until the server answers again (2 token weeks default).
    """
    return timedelta(days=_int_env("TOKEN_POOL_LICENSE_CACHE_MAX_AGE_DAYS", 14, minimum=1))


def _reset_shift() -> timedelta:
    """Offset that maps the configured reset instant onto ISO Monday 00:00."""
    weekday = _int_env("TOKEN_POOL_RESET_WEEKDAY", 6, maximum=6)
    hour = _int_env("TOKEN_POOL_RESET_HOUR_UTC", 0, maximum=23)
    return timedelta(days=(7 - weekday) % 7, hours=-hour)


def week_id(now: datetime | None = None) -> int:
    """Token-week id: ISO year*100 + ISO week of the reset-aligned clock.

    With the default Sunday 00:00 UTC reset, Sunday 00:00 starts a new id (the clock is shifted
    +1 day so Sunday reads as ISO Monday). Monotonic across year boundaries.
    """
    current = (now or datetime.now(UTC)).astimezone(UTC) + _reset_shift()
    iso = current.isocalendar()
    return int(iso.year) * 100 + int(iso.week)


def next_reset_at(now: datetime | None = None) -> datetime:
    """UTC instant the next token week starts (for the pool-status DTO)."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    shift = _reset_shift()
    aligned = current + shift
    monday = (aligned - timedelta(days=aligned.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return monday + timedelta(days=7) - shift
