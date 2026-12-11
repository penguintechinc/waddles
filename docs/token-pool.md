# Tenant weekly token pool

Tokens are a blended infra-cost unit. Every metered feature (relay, transcode, ...) spends them
from ONE weekly pool per **tenant**; each community is limited by a weekly cap for its tier.

## Model

| Item | Rule |
|------|------|
| Pool size | Free tenant: fixed 10,000/week. Professional/Enterprise: licensed amount (`tokens.weekly_pool` from license.penguintech.io `/api/v2/entitlements`) |
| License server unreachable | Transport error, timeout, HTTP 5xx/429: last-known licensed size if observed within `TOKEN_POOL_LICENSE_CACHE_MAX_AGE_DAYS` (14), else 10,000 |
| Authoritative "no" | 4xx, bad payload, no license key, no tokens value: 10,000 and the cached licensed size is cleared |
| Reset | Every Sunday 00:00 UTC (configurable). Granted balance resets to the pool size, no carryover. Purchased tokens never reset |
| Spend order | Grant first, then purchased |
| Community caps | Free default 100, Premium default 1000 (one base value x tier multiplier 10). The tenant admin can override either tier, including unlimited (`null`) |

## Rate card (single source: chart `tokens.*` -> `waddlebot-config` ConfigMap)

| Env | Default |
|-----|---------|
| `TOKEN_RATE_NET_PER_GB` | 2 tokens/GB egress |
| `TOKEN_RATE_CPU_PER_VCPU_HOUR` | 2 tokens/vCPU-hour |
| `TOKEN_RATE_GPU_PER_SESSION_HOUR` | 10 tokens/GPU-encode-session-hour |
| `TOKEN_CAP_FREE_DEFAULT` / `TOKEN_CAP_PREMIUM_MULTIPLIER` | 100 / 10 |
| `TOKEN_POOL_RESET_WEEKDAY` / `TOKEN_POOL_RESET_HOUR_UTC` | 6 (Sun) / 0 |

hub-api and svc-streaming both load the ConfigMap via `envFrom`.

## Debit (`POST /api/v1/internal/communities/{uuid}/tokens/debit`, svc-streaming machine JWT)

Same request shape (variable `amount`, `idempotency_key`). One DB transaction per debit: tenant
advisory lock + pool row `FOR UPDATE`, lazy weekly reset, cap check, pool check, decrement,
weekly spend counter, ledger row. Idempotent replay as in alembic 0135.

| Status | `blocked_reason` / `code` | Meaning |
|--------|---------------------------|---------|
| 200 | - | `balance_after` = the community's remaining weekly allowance (`null` = unlimited cap). Never the tenant pool balance |
| 402 | `pool_empty` / `POOL_EMPTY` | Tenant pool spent: buy tokens or wait for the reset (upsell body). Wins when both bind |
| 402 | `cap_reached` / `CAP_REACHED` | Community hit its tier cap: the tenant admin can raise it or upgrade the community |
| 409 | `idempotency_key_conflict` | Key reused by another actor/amount or after the replay window |
| 503 | `ledger_unavailable` | Fails closed |

Kill-switch: PostHog `waddles.disable-tenant-token-pool` ON falls back to the legacy
per-community balance debit (unseen/OFF = tenant pool).

## Tenant-admin API (flag `waddles.tenant-token-pool`, scopes + `tenant:admin`)

| Route | Scope |
|-------|-------|
| `GET /api/v1/tenant/{slug}/tokens/pool` | `tokens:pool.read` |
| `GET /api/v1/tenant/{slug}/tokens/caps` | `tokens:pool.read` |
| `PUT /api/v1/tenant/{slug}/tokens/caps/{tier}` (`{"weeklyCap": n \| null}` or `{"useDefault": true}`) | `tokens:caps.manage` |

## Weekly reset job

CronJob `<release>-token-pool-reset` (`pipeline.hubApi.tokenPoolReset`, default `0 0 * * 0`) runs
`python3 -m cli.reset_token_pools`. Idempotent per tenant per week; weeks only move forward.
Exits 1 when any tenant failed or zero tenants were examined. Debits reset a stale pool lazily,
so a missed run never carries last week's grant over.

## Telemetry

Metrics: `waddles_token_pool_debits_total{outcome}`, `waddles_token_pool_debit_duration_seconds`,
`waddles_token_pool_debited_tokens_total{bucket}`, `waddles_token_pool_resets_total{outcome}`,
`waddles_token_pool_size_resolutions_total{source}`, `waddles_token_pool_license_fallback_total{reason}`.
Spans: `token_pool.debit`, `token_pool.reset_all`. No tenant/community/user ids in labels.
