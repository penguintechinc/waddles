# Data-plane database routing: primary vs read replica

Default topology is a PostgreSQL primary plus read replicas (chart README, "PostgreSQL topology"). A replica can lag
(`readReplicas.maxLagSeconds`, default 30s, removes a lagging replica from the `-ro` Service). Rule: **a path reads a
replica only when a stale row is harmless and self-healing; anything that gates a decision, advances a cursor, or
could release erased data reads the primary.**

| Component / path | Env (Helm) | Target | Reason |
|---|---|---|---|
| svc-process / svc-action changelog consumer: safe-seq watermark, `read_changes`, active-set / scope / source-binding reads, initial + full-reconcile loads | `DB_WATERMARK_HOST` (primary FQDN) | **primary** | The watermark comes from the primary; if change rows or active-set rows came from a lagging replica, `tracker.advance(safe_seq)` would skip rows below `safe_seq` forever (a missed revocation or deactivation). All of these reads share ONE connection so the cursor and the rows it covers are always from the same node. Tests: `consumer_applies_a_change_below_safe_seq_from_its_own_connection_never_a_lagging_replica`, `changelog_consumer_host_never_resolves_to_the_reader_replica_host` (both crates), chart `test_changelog_consumer_stays_on_primary_and_ingest_has_no_replica`. |
| svc-process / svc-action bundle-grant gate loader (`PgGrantLoader`) | `DB_READER_HOST` (`-ro`) | replica | Polled on an interval already (`bundle_config_poll_interval`); a grant change becomes visible within poll + replica lag (bounded by `maxLagSeconds`). Revisit if grant revocation must be immediate. |
| svc-process / svc-action per-community bundle config (`bundle_config_db`, issue #1306) | `DATABASE_REPLICA_URL` (`-ro`) | replica | Read-mostly config; falls back to the primary with a WARN when unset. |
| svc-process inbound PII tokenization identity lookup (`core/svc_process/src/identity_db.rs`, issue #1307) | `DATABASE_REPLICA_URL` (`-ro`) | replica | Pseudonym UUIDs (`ephemeral_pseudonyms.pseudonym` and linked `hub_users.uuid`) for a `(tenant_id, platform, platform_user_id)` are immutable once minted and carry zero PII (`waddles_svc_process` holds column-scoped `SELECT` on mapping columns only — never `handle` or `display_name`). A replica miss delegates only the missing items to `hub-api` `MintEphemeralPseudonyms`; an erased mapping lagging by up to `maxLagSeconds` only ever yields an opaque UUID, never erased PII. Falls back to `DATABASE_URL` (primary) with a WARN when unset; fails closed on replica/mint errors. Tests: `replica_dsn_wins_and_primary_is_warn_fallback`, `real_postgres_replica_hit_miss_cross_tenant_and_role_boundaries`, `handle_delivered_160_consumers_replica_hit_zero_hub_calls_and_fail_closed_on_error`. |
| svc-ingest display-name / detokenization resolver (`egress.rs`) | `DATABASE_URL` (primary); **no replica env** | **primary** | A lagging replica could still hold a user's name after an erasure and release PII. Test: `display_name_resolver_is_wired_to_the_primary_database_url_only` (Rust) and the chart assertion that svc-ingest has no `DATABASE_REPLICA_URL`. |
| hub-api writes, migrations, read-your-own-write paths | `DATABASE_URL` | primary | Writes; freshness required. |
| hub-api read pool | `DATABASE_READ_REPLICA_URL` (`-ro`) | replica (opt-in per route) | The pool exists; routes opt in. Routes needing read-after-write, authz, or erasure freshness must stay on the primary. |
| svc-streaming orchestrator state | `DATABASE_URL` | primary | Coordination state. |

Adding a replica read: put it in this table with its staleness argument and a test that pins the target.

## PR #1305 Alpha Rate-Limit Stopgap Decision (`GRPC_RATE_LIMIT_RPS` / `BURST`)

**Decision (issue #1307): KEEP temporarily as a burst backstop only until `dal2alpha` verifies zero per-message `MintEphemeralPseudonyms` calls, then REVERT to defaults (`50` rps / `100` burst).**

- `k8s/helm/waddlebot/values-dal2alpha.yaml` currently sets `GRPC_RATE_LIMIT_RPS: "500"` and `GRPC_RATE_LIMIT_BURST: "1000"` (PR #1305) to absorb the 160-consumer per-message mint storm before `tokenize_memo` (PR #1309) and `ReplicaFirstMinter` (#1307) landed.
- With #1307 deployed, `svc-process` resolves known users from `DATABASE_REPLICA_URL` (0 `hub-api` calls) and shares a single in-process lookup across 160 consumers (`tokenize_memo`), calling `MintEphemeralPseudonyms` only for truly unminted users.
- Verification criteria on `dal2alpha` before reverting `values-dal2alpha.yaml`: confirm `grpc_server_handled{rpc.method="/waddles.hub.internal.v1.IdentityService/MintEphemeralPseudonyms", caller_class="svc-process"}` drops to new-user misses only and `waddles_process_identity_replica_lookup_total{outcome="hit"}` handles steady-state traffic with zero `RESOURCE_EXHAUSTED` rejections.
