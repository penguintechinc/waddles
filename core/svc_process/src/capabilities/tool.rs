//! `tool.invoke` stage-side handler (bundle-MCP-tools P3b): a guest's
//! `tool.invoke` arrives as the host call `Db:"tool.invoke"` with
//! `{target, tool, args, idempotency_key}`; this module authorizes it
//! (`bundle_tool_call::plan_tool_call`: zero-trust validation, self/cycle/depth
//! guard, the P1 matrix, the P2 `tool.call` gate, target resolution) and runs
//! the nested invoke of the target service bundle's `tool-provider.call`.
//!
//! The policy is shared with `core/svc_action` through `bundle-tool-call`; this
//! file is only the svc_process-specific glue (the per-invocation capability
//! set, the connection registry, and building the TARGET's own capabilities).
//!
//! Scope handling: the nested invoke's capability set is derived from the
//! caller's by [`StageCapabilities::for_tool_target`] -- the host-asserted
//! tenant/community are carried UNCHANGED, the app/version become the TARGET's
//! (so the target authorizes under its OWN grants), and the call chain grows by
//! one. The caller guest never names a community, tenant, or actor.
//!
//! Same-stage only: the target must be loaded on THIS stage's executor. A
//! target that is not (another stage's bundle) fails loudly as
//! `target_unavailable` -- cross-stage calls need the ack-queue path and are
//! not built yet.

use std::sync::Arc;
use std::time::Instant;

use bundle_active_set::ActiveVersionSnapshot;
use bundle_host_kv::KvBackend;
use bundle_tool_call::ToolRefusal;
use penguin_bundle_host::wire::{HostCallBody, HostResultError, TraceContext};

use super::{denied, identity, CapabilityHandler, IdentityScope, StageCapabilities};
use crate::host_api::ConnectionRegistry;
use crate::stage_metrics;

/// The per-invocation `tool.invoke` wiring: what resolves targets, which
/// executor connection runs the nested call, and where this invocation sits in
/// the call chain / deadline budget. Built by `crate::spine` for a top-level
/// invocation (`chain = [app_id]`) and derived per hop by
/// [`StageCapabilities::for_tool_target`].
#[derive(Clone)]
pub struct ToolContext {
    /// Resolved at call time (`.active()`), never cached: a reconnect replaces
    /// the connection.
    pub connections: Arc<ConnectionRegistry>,
    /// The live active-version snapshot -- the sole source of a target's
    /// platform-installed digest/version and the P1 tool facts.
    pub snapshot: ActiveVersionSnapshot,
    /// The call chain INCLUDING this invocation's own app as the last element.
    pub chain: Vec<String>,
    /// When this invocation's executor budget runs out; bounds every nested
    /// call (`None` = unbounded outer, the nested call is still capped at 8s).
    pub deadline: Option<Instant>,
    /// The caller's trace context, forwarded onto the nested invoke.
    pub trace: Option<TraceContext>,
    /// `true` once any hop of the chain was invoked as a READ tool: the whole
    /// downstream subtree is then read-only and may not invoke a write tool
    /// (a read-labelled call must never mutate, and has no retry token of its
    /// own to make a nested write replay-safe).
    pub read_only: bool,
}

impl<K: KvBackend> StageCapabilities<K> {
    /// Attaches the `tool.invoke` wiring for this invocation.
    #[must_use]
    pub fn with_tool(mut self, tool: ToolContext) -> Self {
        self.tool = Some(tool);
        self
    }

    /// The host-VERIFIED actor of this invocation (see
    /// [`identity::resolve_actor_scopes`]), or the fail-closed
    /// [`bundle_tool_call::ActorContext::none`] when the invocation is not
    /// user-originated or the actor/role cannot be resolved (no identity
    /// wiring, unlinked, inactive, no role, directory down). Never guest input.
    /// Shared by `tool.invoke` (scope-restricted targets) and the host-cap ops
    /// that need the CALLER's scope (`reputation.override`).
    pub(super) async fn resolve_verified_actor(&self) -> bundle_tool_call::ActorContext {
        let (Some(wiring), Some(invocation)) = (&self.identity, &self.invocation_identity) else {
            tracing::info!(
                app_id = %self.app_id, community_id = self.community_id,
                "no identity wiring; scope-restricted operations are refused"
            );
            return bundle_tool_call::ActorContext::none();
        };
        let scope = IdentityScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
        };
        match identity::resolve_actor_scopes(wiring, invocation, scope).await {
            Ok(actor) => self.with_call_participant(actor).await,
            Err(e) => {
                tracing::info!(
                    app_id = %self.app_id, community_id = self.community_id,
                    outcome = e.wire_code(),
                    "actor/role unresolved; scope-restricted operations are refused"
                );
                bundle_tool_call::ActorContext::none()
            }
        }
    }
}

impl<K: KvBackend> StageCapabilities<K> {
    /// Attaches the host-derived per-community call-participant pseudonym to a
    /// verified actor (`identity::resolve_participant`). A pre-verified admin actor
    /// or any derivation failure leaves it `None`: tools that need it then refuse
    /// (fail closed), they never fall back to the global `user_uuid`.
    async fn with_call_participant(
        &self,
        mut actor: bundle_tool_call::ActorContext,
    ) -> bundle_tool_call::ActorContext {
        let (Some(wiring), Some(invocation)) = (&self.identity, &self.invocation_identity) else {
            return actor;
        };
        let scope = IdentityScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
        };
        match identity::resolve_participant(wiring, invocation, scope, &self.tenant).await {
            Ok(p) => actor.participant = Some(p.to_string()),
            Err(e) => tracing::info!(
                app_id = %self.app_id, community_id = self.community_id,
                outcome = e.wire_code(),
                "call participant unresolved; participant-bound tools are refused"
            ),
        }
        actor
    }
}

impl<K: KvBackend + 'static> StageCapabilities<K> {
    /// Derives the capability set the nested TARGET invoke runs under: the same
    /// process-wide wirings and host-asserted tenant/community/verified scope,
    /// but the TARGET's app id + platform-installed version (its own grants) and
    /// the grown call chain / shortened deadline. The caller's identity facts
    /// ride along unchanged as host-derived context (the target decides whether
    /// to use them; they are never app-suppliable).
    pub(super) fn for_tool_target(
        &self,
        plan: &bundle_tool_call::ToolPlan,
        ctx: ToolContext,
    ) -> Self {
        // A guest retry token is first scoped by its authenticated caller, then
        // domain-separated by target/tool. It becomes the host mutation event
        // namespace; each nested attempt starts ordinal zero. Read calls get
        // no mutation namespace and cannot consume the parent's ordinals.
        let mutation_event_id = if plan.write {
            plan.idempotency_key.as_deref().map(|raw| {
                use sha2::{Digest, Sha256};
                let scoped = bundle_tool_call::scoped_idempotency_key(
                    self.tenant_id,
                    self.community_id,
                    &plan.caller_app_id,
                    plan.actor.actor.as_deref(),
                    raw,
                );
                let mut hash = Sha256::new();
                for part in ["tool-mutation-v1", &scoped, &plan.target_app_id, &plan.tool] {
                    hash.update(part.as_bytes());
                    hash.update([0x1f]);
                }
                format!("tool:{:x}", hash.finalize())
            })
        } else {
            None
        };
        Self {
            tenant: self.tenant.clone(),
            community: self.community.clone(),
            app_id: plan.target_app_id.clone(),
            tenant_id: self.tenant_id,
            community_id: self.community_id,
            app_version: plan.target_version,
            kv: self.kv.clone(),
            kv_sealing: self.kv_sealing.clone(),
            egress: Arc::clone(&self.egress),
            gate: Arc::clone(&self.gate),
            db: self.db.clone(),
            reputation: self.reputation.clone(),
            economy: self.economy.clone(),
            platform_table: self.platform_table.clone(),
            object_storage: self.object_storage.clone(),
            gameserver_net: self.gameserver_net.clone(),
            gs_sessions: Arc::new(super::gameserver_net::SessionTable::default()),
            identity: self.identity.clone(),
            ai: self.ai.clone(),
            tier_source: self.tier_source.clone(),
            tenant_tier_override: self.tenant_tier_override,
            media: self.media.clone(),
            surface: self.surface.clone(),
            translate: self.translate.clone(),
            media_deadline: ctx.deadline.or(self.media_deadline),
            ai_deadline: ctx.deadline.or(self.ai_deadline),
            translate_deadline: ctx.deadline.or(self.translate_deadline),
            invocation_identity: self.invocation_identity.as_ref().map(|identity| {
                Arc::new(identity.for_tool_call(
                    mutation_event_id,
                    &plan.caller_app_id,
                    &plan.target_app_id,
                ))
            }),
            verified_scope: self.verified_scope,
            bundle_config: self.bundle_config.clone(),
            community_public_ids: self.community_public_ids.clone(),
            stage_metrics: Arc::clone(&self.stage_metrics),
            // The direct caller of this hop: its own grants (not the target's)
            // authorize the target's elevated primitives.
            tool_caller: Some(super::ToolCaller {
                app_id: plan.caller_app_id.clone(),
                app_version: self.app_version,
            }),
            tool: Some(ToolContext {
                // Sticky: once any hop ran as a READ, the whole subtree is read-only.
                read_only: ctx.read_only || !plan.write,
                ..ctx
            }),
        }
    }

    /// Resolve identity without fetching a role for an already-authorized write.
    /// The verified UUID binds retry keys across users without granting any scope.
    ///
    /// Only the genuinely actor-less outcomes (no linked/active member behind the
    /// event) bind the empty actor. A resolver outage or backend failure fails
    /// CLOSED: an unattributed write must never run because a lookup broke.
    async fn resolve_write_actor(&self) -> Result<bundle_tool_call::ActorContext, ToolRefusal> {
        let (Some(wiring), Some(invocation)) = (&self.identity, &self.invocation_identity) else {
            return Ok(bundle_tool_call::ActorContext::none());
        };
        let scope = IdentityScope {
            tenant_id: self.tenant_id,
            community_id: self.community_id,
        };
        match identity::resolve_actor(wiring, invocation, scope).await {
            Ok(user) => Ok(bundle_tool_call::ActorContext {
                actor: Some(user.to_string()),
                scopes: Vec::new(),
                participant: None,
            }),
            Err(
                error @ (identity::IdentityError::NotLinked | identity::IdentityError::NotAMember),
            ) => {
                tracing::debug!(code = error.wire_code(), "tool write actor unresolved");
                Ok(bundle_tool_call::ActorContext::none())
            }
            Err(error) => {
                tracing::warn!(
                    app_id = %self.app_id, community_id = self.community_id,
                    code = error.wire_code(),
                    "tool write refused: actor identity could not be resolved"
                );
                Err(ToolRefusal::TargetUnavailable(
                    "actor identity could not be resolved; retry".to_string(),
                ))
            }
        }
    }

    /// `tool.invoke` (see the module doc). Returns the target's `{ok}` /
    /// `{tool_error}` envelope on success; every refusal is a typed host-call
    /// error carrying one of the snake_case codes the executor maps.
    pub(super) async fn handle_tool(
        &self,
        call: &HostCallBody,
    ) -> Result<serde_json::Value, HostResultError> {
        if call.op != "tool.invoke" {
            return Err(denied(
                "unknown_op",
                format!("tool op {:?} not supported", call.op),
            ));
        }
        let started = Instant::now();
        // Set by `run_tool_invoke` once the target resolved: only then are the
        // names host-verified and safe as metric labels.
        let mut resolved: Option<(String, String)> = None;
        let outcome = self.run_tool_invoke(call, &mut resolved).await;
        let (target, tool) = resolved.unwrap_or_else(|| {
            (
                stage_metrics::TOOL_UNRESOLVED.to_string(),
                stage_metrics::TOOL_UNRESOLVED.to_string(),
            )
        });
        self.stage_metrics.record_tool_call(
            &target,
            &tool,
            outcome.as_ref().map_or_else(ToolRefusal::code, |_| "ok"),
            started.elapsed(),
        );
        // PII-free: ids, tool name and outcome only -- never args.
        match &outcome {
            Ok(_) => tracing::debug!(
                app_id = %self.app_id, community_id = self.community_id,
                outcome = "ok", "tool.invoke served"
            ),
            Err(r) => tracing::info!(
                app_id = %self.app_id, community_id = self.community_id,
                outcome = r.code(), "tool.invoke refused"
            ),
        }
        outcome.map_err(|r| denied(r.code(), r.message()))
    }

    async fn run_tool_invoke(
        &self,
        call: &HostCallBody,
        resolved: &mut Option<(String, String)>,
    ) -> Result<serde_json::Value, ToolRefusal> {
        let Some(ctx) = &self.tool else {
            // Production activations always call `with_tool`; reaching this
            // means a capabilities value was built without tool wiring.
            // Refuse (fail closed) and say so loudly.
            tracing::error!(
                "tool.invoke refused: capabilities were built without tool wiring (with_tool never called)"
            );
            return Err(ToolRefusal::TargetUnavailable(
                "tool.invoke is unavailable for this activation (no tool wiring configured)"
                    .to_string(),
            ));
        };
        // 1-5: validate, guard, matrix, gate, resolve. No executor slot is
        // touched until this returns.
        let req = bundle_tool_call::parse_request(&call.args)?;
        // The AUTOMATED floor ban (reputation service -> platform ban tool): the host-asserted
        // `system:reputation_floor` actor, only under the strict eligibility in `floor_ban`.
        // `None` (not an eligible claim) continues through the ordinary human-actor path below,
        // which refuses a caller without the tool's required scope.
        if let Some(outcome) = self.try_floor_ban(ctx, &req).await {
            return outcome;
        }
        let gate_scope = self.gate_scope();
        // Steps 1-5 (self/cycle/depth, the caller's requested_tools, the P2
        // gate, target resolution + app->app ban, write-key) are actor-
        // independent and run entirely in memory. The host-verified actor is
        // resolved from the directory (a DB read) ONLY after this authorization
        // passes AND the target tool is scope-restricted -- so an ungranted,
        // cyclic, or depth-exceeded caller never triggers a directory lookup,
        // and the lookup cannot be used as a timing oracle for ungranted tools.
        let authorized = bundle_tool_call::authorize_tool_call(
            &self.app_id,
            &ctx.chain,
            req,
            &ctx.snapshot,
            &self.gate,
            &gate_scope,
        )?;
        // A read-invoked chain may never reach a write tool: a read-labelled
        // call must not mutate, and it has no retry token of its own to make a
        // nested write replay-safe. Refused before any directory lookup.
        if ctx.read_only && authorized.is_write() {
            tracing::info!(
                app_id = %self.app_id, community_id = self.community_id,
                "tool.invoke refused: a read tool may not invoke a write tool"
            );
            return Err(ToolRefusal::Forbidden(
                "a tool invoked as read may not invoke a write tool".to_string(),
            ));
        }
        let actor = if authorized.required_scope().is_some() {
            self.resolve_verified_actor().await
        } else if authorized.is_write() {
            self.resolve_write_actor().await?
        } else {
            bundle_tool_call::ActorContext::none()
        };
        let plan = authorized.into_plan(&actor)?;
        *resolved = Some((plan.target_app_id.clone(), plan.tool.clone()));
        tracing::debug!(
            app_id = %self.app_id, target = %plan.target_app_id, tool = %plan.tool,
            community_id = self.community_id, write = plan.write, depth = plan.next_chain.len() - 1,
            "tool.invoke authorized"
        );

        self.run_nested(ctx, &plan).await
    }

    /// Step 6: the nested invoke of the planned target on the active executor connection.
    pub(super) async fn run_nested(
        &self,
        ctx: &ToolContext,
        plan: &bundle_tool_call::ToolPlan,
    ) -> Result<serde_json::Value, ToolRefusal> {
        let deadline = bundle_tool_call::nested_deadline(ctx.deadline)?;
        let conn = ctx.connections.active().ok_or_else(|| {
            ToolRefusal::TargetUnavailable("no executor connection is active".to_string())
        })?;
        let nested_ctx = ToolContext {
            chain: plan.next_chain.clone(),
            deadline: Some(Instant::now() + deadline),
            ..ctx.clone()
        };
        let target_caps: Arc<dyn CapabilityHandler> =
            Arc::new(self.for_tool_target(plan, nested_ctx));
        let result =
            crate::spine::invoke_tool_call(&conn, plan, deadline, ctx.trace.clone(), target_caps)
                .await;
        if let Err(ToolRefusal::TargetUnavailable(_)) = &result {
            tracing::warn!(
                app_id = %self.app_id, target = %plan.target_app_id, tool = %plan.tool,
                "tool target unavailable on this stage's executor (cross-stage tool \
                 calls are not yet supported)"
            );
        }
        result
    }

    /// Runs a hub-api bundle-admin call (`crate::bundle_admin`): `self` is the CALLER bundle's
    /// capability set (`app_id` = the signed `caller_app_id`, scope = the signed tenant/community),
    /// `actor` the actor whose scopes the gateway's MAC covers. Same P1 matrix / `tool.call` gate
    /// as a guest `tool.invoke` (own-bundle tools excepted, see
    /// [`bundle_tool_call::authorize_admin_call`]); the verified actor's scopes then gate
    /// `required_scope` tools.
    ///
    /// # Errors
    /// The typed [`ToolRefusal`] naming the first refused step.
    pub async fn invoke_admin_tool(
        &self,
        args: &serde_json::Value,
        actor: bundle_tool_call::ActorContext,
    ) -> Result<serde_json::Value, ToolRefusal> {
        let Some(ctx) = &self.tool else {
            return Err(ToolRefusal::TargetUnavailable(
                "tool calls are unavailable (no tool wiring configured)".to_string(),
            ));
        };
        let req = bundle_tool_call::parse_request(args)?;
        let authorized = bundle_tool_call::authorize_admin_call(
            &self.app_id,
            req,
            &ctx.snapshot,
            &self.gate,
            &self.gate_scope(),
        )?;
        let plan = authorized.into_plan(&actor)?;
        self.run_nested(ctx, &plan).await
    }
}

#[cfg(test)]
#[path = "tool_tests.rs"]
mod tool_tests;
