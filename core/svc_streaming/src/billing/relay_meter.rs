//! Resource metering + token debits for relay destinations and transcode (owner rate card,
//! 2026-12-03): one blended token unit for compute, GPU and egress.
//!
//! ```text
//! tokens = egress_GB * r_net + cpu_vcpu_hours * r_cpu + gpu_session_hours * r_gpu
//! ```
//!
//! Every [`MeterConfig::interval`] (default 5 min) each live relay destination is priced on the
//! bytes the loopback forwarder wrote upstream (plus its share of the ffmpeg process CPU when
//! the pipeline is passthrough), and a transcoded pipeline on its ffmpeg CPU time and GPU
//! session time. Whole tokens are debited through hub-api's EXISTING internal ledger route
//! (`TokenLedgerClient::debit_metered`, service machine JWT); the fractional remainder carries
//! to the next interval. The idempotency key is `(kind, session_id, subject, interval_index)`,
//! so a retry never double-charges.
//!
//! Outcomes:
//! - refused (`insufficient_balance` -- community cap / pool exhausted): THAT destination is
//!   stopped loudly ([`crate::relay_keys::RelayResultCode::TokensExhausted`]); ingest, HLS and
//!   other destinations keep running. A refused transcode marks the community exhausted so the
//!   next admission is passthrough (the running encode is not killed: never kill ingest).
//! - ledger unavailable / forbidden / no actor: ERROR log + metric, the amount carries over and
//!   the relay continues (a billing outage never takes a live stream down).
//! - every rate 0 (alpha default): no ledger call; the would-be debit (priced at the default
//!   card) is logged and counted as `outcome = would_debit`.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, LazyLock, Mutex as StdMutex};
use std::time::Duration;

use async_trait::async_trait;
use tokio::sync::watch;

use crate::billing::token_ledger::{
    TokenDebitResult, TokenLedgerClient, REASON_INSUFFICIENT_BALANCE,
};
use crate::egress::relay::forwarder::{LoopbackForwarder, RelaySlot};
use crate::pipeline::model::PipelineId;
use crate::relay_keys::RelayResultCode;
use crate::telemetry::relay::RelayTelemetry;

const BYTES_PER_GB: f64 = 1_000_000_000.0;
const SECS_PER_HOUR: f64 = 3600.0;

/// Token rate card. Rates are tokens per unit; never negative.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RateCard {
    /// Tokens per GB of egress.
    pub net_per_gb: f64,
    /// Tokens per vCPU-hour.
    pub cpu_per_vcpu_hour: f64,
    /// Tokens per GPU-encode-session-hour.
    pub gpu_per_session_hour: f64,
}

impl RateCard {
    /// Owner defaults: 2 / 2 / 10.
    pub const DEFAULT: Self = Self {
        net_per_gb: 2.0,
        cpu_per_vcpu_hour: 2.0,
        gpu_per_session_hour: 10.0,
    };

    /// Validates a configured card (finite, non-negative) -- a bad value fails loud at boot.
    pub fn new(net: f64, cpu: f64, gpu: f64) -> anyhow::Result<Self> {
        for (name, v) in [("net", net), ("cpu", cpu), ("gpu", gpu)] {
            if !v.is_finite() || v < 0.0 {
                anyhow::bail!("token rate {name} must be a finite, non-negative number");
            }
        }
        Ok(Self {
            net_per_gb: net,
            cpu_per_vcpu_hour: cpu,
            gpu_per_session_hour: gpu,
        })
    }

    /// Prices `usage` on this card.
    #[must_use]
    pub fn price(&self, usage: Usage) -> f64 {
        usage.egress_bytes as f64 / BYTES_PER_GB * self.net_per_gb
            + usage.cpu_seconds / SECS_PER_HOUR * self.cpu_per_vcpu_hour
            + usage.gpu_seconds / SECS_PER_HOUR * self.gpu_per_session_hour
    }

    /// True when every rate is 0: metering runs, the ledger is never called.
    #[must_use]
    pub fn is_zero(&self) -> bool {
        self.net_per_gb == 0.0 && self.cpu_per_vcpu_hour == 0.0 && self.gpu_per_session_hour == 0.0
    }

    /// The card a would-be debit is priced on: each 0 rate replaced by its default.
    #[must_use]
    pub fn would_be(&self) -> Self {
        let pick = |v: f64, d: f64| if v == 0.0 { d } else { v };
        Self {
            net_per_gb: pick(self.net_per_gb, Self::DEFAULT.net_per_gb),
            cpu_per_vcpu_hour: pick(self.cpu_per_vcpu_hour, Self::DEFAULT.cpu_per_vcpu_hour),
            gpu_per_session_hour: pick(
                self.gpu_per_session_hour,
                Self::DEFAULT.gpu_per_session_hour,
            ),
        }
    }
}

/// Resource usage over one interval.
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct Usage {
    /// Bytes written to the destination.
    pub egress_bytes: u64,
    /// Process CPU seconds attributed.
    pub cpu_seconds: f64,
    /// GPU encode-session seconds attributed.
    pub gpu_seconds: f64,
}

/// What is being metered.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MeterKind {
    /// One relay destination.
    Relay,
    /// One transcoded pipeline.
    Transcode,
}

impl MeterKind {
    /// Metric label and idempotency-key prefix.
    #[must_use]
    pub fn label(self) -> &'static str {
        match self {
            Self::Relay => "relay",
            Self::Transcode => "transcode",
        }
    }

    fn ledger_reason(self) -> &'static str {
        match self {
            Self::Relay => "svc_streaming_relay_metered",
            Self::Transcode => "svc_streaming_transcode_metered",
        }
    }
}

/// Stable debit idempotency key: `{kind}:{session}:{subject}:{interval}` (no timestamp).
#[must_use]
pub fn idempotency_key(
    kind: MeterKind,
    session_id: &str,
    subject: &str,
    interval_index: u64,
) -> String {
    format!("{}:{session_id}:{subject}:{interval_index}", kind.label())
}

/// Fractional-token carry + interval counter for one metered subject.
#[derive(Debug, Default, Clone)]
pub struct IntervalAccount {
    carry: f64,
    next_interval: u64,
}

impl IntervalAccount {
    /// Adds `tokens` and returns `(interval_index, whole_tokens_to_debit)`; the fraction carries.
    pub fn settle(&mut self, tokens: f64) -> (u64, i64) {
        self.carry += tokens.max(0.0);
        let whole = self.carry.floor();
        self.carry -= whole;
        let idx = self.next_interval;
        self.next_interval += 1;
        (idx, whole as i64)
    }

    /// Puts an undebited amount back (ledger unavailable): it is retried next interval.
    pub fn restore(&mut self, whole: i64) {
        self.carry += whole as f64;
    }
}

/// One debit request for [`TokenDebiter`].
#[derive(Debug, Clone)]
pub struct DebitRequest<'a> {
    /// Numeric community (machine-JWT `community` claim).
    pub community_id: i32,
    /// Community public UUID (route segment).
    pub community_uuid: &'a str,
    /// Active member the debit is on behalf of.
    pub actor_user_id: i64,
    /// Whole tokens.
    pub amount: i64,
    /// What is metered.
    pub kind: MeterKind,
    /// Audit reference (destination / config UUID).
    pub reference: &'a str,
    /// Replay key.
    pub idempotency_key: &'a str,
}

/// The ledger seam (production: hub-api; tests: a scripted fake).
#[async_trait]
pub trait TokenDebiter: Send + Sync {
    /// Debits once per idempotency key; never errors (see [`TokenDebitResult`]).
    async fn debit(&self, req: DebitRequest<'_>) -> TokenDebitResult;
}

/// [`TokenDebiter`] over hub-api's internal debit route.
pub struct LedgerDebiter {
    /// Pooled ledger client (service machine JWT).
    pub client: Arc<TokenLedgerClient>,
    /// hub-api base URL.
    pub hub_api_url: String,
    /// The single blended token product debited by every metered feature.
    pub product_key: String,
}

#[async_trait]
impl TokenDebiter for LedgerDebiter {
    async fn debit(&self, req: DebitRequest<'_>) -> TokenDebitResult {
        self.client
            .debit_metered(
                &self.hub_api_url,
                req.actor_user_id,
                req.community_id,
                req.community_uuid,
                req.amount,
                &self.product_key,
                req.kind.ledger_reason(),
                req.reference,
                req.idempotency_key,
            )
            .await
    }
}

/// Process CPU/GPU sampling for a pipeline (production: `/proc/<ffmpeg pid>/stat`).
#[async_trait]
pub trait PipelineCpu: Send + Sync {
    /// Cumulative CPU seconds of the pipeline's current ffmpeg process, if running.
    async fn cpu_seconds(&self, pipeline_id: PipelineId) -> Option<f64>;
}

#[async_trait]
impl PipelineCpu for crate::pipeline::FfmpegSupervisor {
    async fn cpu_seconds(&self, pipeline_id: PipelineId) -> Option<f64> {
        let pid = self.process_id(pipeline_id).await?;
        proc_cpu_seconds(pid)
    }
}

/// `utime + stime` of `/proc/<pid>/stat` in seconds (USER_HZ = 100 on Linux).
#[must_use]
pub fn proc_cpu_seconds(pid: u32) -> Option<f64> {
    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    parse_proc_stat_cpu(&stat)
}

fn parse_proc_stat_cpu(stat: &str) -> Option<f64> {
    // Fields after the `(comm)` (which may contain spaces): state is field 3; utime/stime are
    // fields 14/15 (1-based), i.e. indexes 11/12 after the closing paren.
    let rest = &stat[stat.rfind(')')? + 1..];
    let fields: Vec<&str> = rest.split_whitespace().collect();
    let utime: f64 = fields.get(11)?.parse().ok()?;
    let stime: f64 = fields.get(12)?.parse().ok()?;
    Some((utime + stime) / 100.0)
}

/// Meter settings.
#[derive(Debug, Clone, Copy)]
pub struct MeterConfig {
    /// Rate card.
    pub rates: RateCard,
    /// Settlement interval.
    pub interval: Duration,
}

/// Who/what a meter run bills.
#[derive(Debug, Clone)]
pub struct MeterCtx {
    /// Numeric community.
    pub community_id: i32,
    /// Community public UUID.
    pub community_uuid: String,
    /// Member debited on behalf of (`None` = cannot debit: loud, relay continues).
    pub actor_user_id: Option<i64>,
    /// Run id (stable for the pipeline run): idempotency-key component.
    pub session_id: String,
}

/// One interval's outcome for one subject.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MeterOutcome {
    /// Debited this many whole tokens (0 = nothing whole yet).
    Debited(i64),
    /// Rates are 0: would have debited (rounded tokens at the default card).
    WouldDebit,
    /// Refused by the ledger (cap / pool): the subject must stop.
    Refused,
    /// Ledger/credential/actor problem: carried over, subject continues.
    Error,
}

static EXHAUSTED_COMMUNITIES: LazyLock<StdMutex<HashSet<i32>>> =
    LazyLock::new(|| StdMutex::new(HashSet::new()));

fn exhausted() -> std::sync::MutexGuard<'static, HashSet<i32>> {
    EXHAUSTED_COMMUNITIES
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
}

/// True when a metered debit for `community_id` was last refused (transcode admission then
/// degrades to passthrough until a debit succeeds again).
#[must_use]
pub fn community_exhausted(community_id: i32) -> bool {
    exhausted().contains(&community_id)
}

static METER_STOPS: LazyLock<StdMutex<HashMap<PipelineId, Vec<watch::Sender<bool>>>>> =
    LazyLock::new(|| StdMutex::new(HashMap::new()));

/// Registers a stop signal for a meter loop of `pipeline_id`; [`stop_meters`] flips it (the
/// loop then settles a final interval and exits).
pub fn register_meter_stop(pipeline_id: PipelineId) -> watch::Receiver<bool> {
    let (tx, rx) = watch::channel(false);
    METER_STOPS
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .entry(pipeline_id)
        .or_default()
        .push(tx);
    rx
}

/// Stops every meter loop of `pipeline_id` (pipeline teardown). Idempotent.
pub fn stop_meters(pipeline_id: PipelineId) {
    let maybe_senders = METER_STOPS
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .remove(&pipeline_id);
    if let Some(senders) = maybe_senders {
        for tx in senders {
            let _ = tx.send(true);
        }
    }
}

/// The settlement engine shared by the relay and transcode loops.
pub struct Meter {
    cfg: MeterConfig,
    debiter: Arc<dyn TokenDebiter>,
    telemetry: RelayTelemetry,
}

impl Meter {
    /// Builds a meter.
    #[must_use]
    pub fn new(
        cfg: MeterConfig,
        debiter: Arc<dyn TokenDebiter>,
        telemetry: RelayTelemetry,
    ) -> Self {
        Self {
            cfg,
            debiter,
            telemetry,
        }
    }

    /// The configured interval.
    #[must_use]
    pub fn interval(&self) -> Duration {
        self.cfg.interval
    }

    /// Prices `usage`, settles it on `account` and debits (or logs the would-be debit).
    pub async fn settle(
        &self,
        ctx: &MeterCtx,
        kind: MeterKind,
        subject: &str,
        account: &mut IntervalAccount,
        usage: Usage,
    ) -> MeterOutcome {
        if self.cfg.rates.is_zero() {
            let would = self.cfg.rates.would_be().price(usage);
            let (interval_index, _) = account.settle(0.0);
            tracing::info!(
                kind = kind.label(),
                subject,
                interval_index,
                would_be_tokens = would,
                egress_bytes = usage.egress_bytes,
                cpu_seconds = usage.cpu_seconds,
                gpu_seconds = usage.gpu_seconds,
                "metering: rate 0 -- would-be debit recorded, ledger not called"
            );
            self.telemetry.tokens(kind.label(), "would_debit", would);
            return MeterOutcome::WouldDebit;
        }
        let tokens = self.cfg.rates.price(usage);
        let (interval_index, whole) = account.settle(tokens);
        if whole == 0 {
            self.telemetry.tokens(kind.label(), "carried", tokens);
            return MeterOutcome::Debited(0);
        }
        let Some(actor) = ctx.actor_user_id else {
            tracing::error!(
                kind = kind.label(),
                subject,
                community_uuid = %ctx.community_uuid,
                tokens = whole,
                "metering: no active owner/admin member to debit on behalf of -- debit not possible (stream continues)"
            );
            account.restore(whole);
            self.telemetry.tokens(kind.label(), "error", whole as f64);
            return MeterOutcome::Error;
        };
        let key = idempotency_key(kind, &ctx.session_id, subject, interval_index);
        let result = self
            .debiter
            .debit(DebitRequest {
                community_id: ctx.community_id,
                community_uuid: &ctx.community_uuid,
                actor_user_id: actor,
                amount: whole,
                kind,
                reference: subject,
                idempotency_key: &key,
            })
            .await;
        if result.ok {
            exhausted().remove(&ctx.community_id);
            tracing::debug!(
                kind = kind.label(),
                subject,
                interval_index,
                tokens = whole,
                "metering: debited"
            );
            self.telemetry.tokens(kind.label(), "debited", whole as f64);
            MeterOutcome::Debited(whole)
        } else if result.blocked_reason.as_deref() == Some(REASON_INSUFFICIENT_BALANCE) {
            exhausted().insert(ctx.community_id);
            tracing::error!(
                kind = kind.label(),
                subject,
                community_uuid = %ctx.community_uuid,
                tokens = whole,
                "metering: debit refused (community cap / tenant pool exhausted)"
            );
            self.telemetry.tokens(kind.label(), "refused", whole as f64);
            MeterOutcome::Refused
        } else {
            tracing::error!(
                kind = kind.label(),
                subject,
                reason = result.blocked_reason.as_deref().unwrap_or("unknown"),
                tokens = whole,
                "metering: debit failed -- amount carried to the next interval (stream continues)"
            );
            account.restore(whole);
            self.telemetry.tokens(kind.label(), "error", whole as f64);
            MeterOutcome::Error
        }
    }

    /// One relay settlement pass over `slots`: per destination egress bytes since the last pass
    /// (+ an equal share of `cpu_delta` when the pipeline is passthrough). A refused debit stops
    /// ONLY that destination. Returns each settled destination's outcome.
    pub async fn settle_relay_interval(
        &self,
        ctx: &MeterCtx,
        forwarder: &LoopbackForwarder,
        slots: &[Arc<RelaySlot>],
        state: &mut HashMap<String, (u64, IntervalAccount)>,
        cpu_delta: f64,
    ) -> Vec<(String, MeterOutcome)> {
        let live: Vec<&Arc<RelaySlot>> = slots.iter().filter(|s| !s.is_stopped()).collect();
        let share = if live.is_empty() {
            0.0
        } else {
            cpu_delta / live.len() as f64
        };
        let mut out = Vec::with_capacity(live.len());
        let mut any_refused = false;
        for slot in live {
            let entry = state
                .entry(slot.destination_uuid.clone())
                .or_insert_with(|| (0, IntervalAccount::default()));
            let now = slot.bytes();
            let usage = Usage {
                egress_bytes: now.saturating_sub(entry.0),
                cpu_seconds: share,
                gpu_seconds: 0.0,
            };
            entry.0 = now;
            let outcome = self
                .settle(
                    ctx,
                    MeterKind::Relay,
                    &slot.destination_uuid,
                    &mut entry.1,
                    usage,
                )
                .await;
            if outcome == MeterOutcome::Refused {
                any_refused = true;
                forwarder.stop_destination(slot, RelayResultCode::TokensExhausted);
            }
            out.push((slot.destination_uuid.clone(), outcome));
        }
        if any_refused {
            exhausted().insert(ctx.community_id);
        }
        out
    }
}

/// Runs the relay meter for one pipeline until `stop` flips (teardown): every interval settles
/// each live destination. `cpu` is `Some` only for passthrough pipelines (a transcoded
/// pipeline's CPU is billed by [`run_transcode_meter`]).
pub async fn run_relay_meter(
    meter: Arc<Meter>,
    forwarder: Arc<LoopbackForwarder>,
    pipeline_id: PipelineId,
    ctx: MeterCtx,
    cpu: Option<Arc<dyn PipelineCpu>>,
    mut stop: watch::Receiver<bool>,
) {
    let mut state = HashMap::new();
    let mut last_cpu = None;
    let mut ticker = tokio::time::interval(meter.interval());
    ticker.tick().await;
    loop {
        let final_pass = tokio::select! {
            _ = ticker.tick() => false,
            _ = stop.changed() => true,
        };
        let cpu_delta = match &cpu {
            Some(c) => cpu_delta(c.as_ref(), pipeline_id, &mut last_cpu).await,
            None => 0.0,
        };
        let slots = forwarder.slots_for(pipeline_id);
        meter
            .settle_relay_interval(&ctx, &forwarder, &slots, &mut state, cpu_delta)
            .await;
        if final_pass || *stop.borrow() {
            return;
        }
    }
}

/// Runs the transcode meter for one pipeline until `stop` flips: CPU seconds of the ffmpeg
/// process (+ GPU session time when a hardware encoder is in use) per interval.
pub async fn run_transcode_meter(
    meter: Arc<Meter>,
    pipeline_id: PipelineId,
    ctx: MeterCtx,
    cpu: Arc<dyn PipelineCpu>,
    gpu_session: bool,
    mut stop: watch::Receiver<bool>,
) {
    let mut account = IntervalAccount::default();
    let mut last_cpu = None;
    let subject = format!("pipeline-{pipeline_id}");
    let mut ticker = tokio::time::interval(meter.interval());
    ticker.tick().await;
    let mut last_tick = tokio::time::Instant::now();
    loop {
        let final_pass = tokio::select! {
            _ = ticker.tick() => false,
            _ = stop.changed() => true,
        };
        let elapsed = last_tick.elapsed().as_secs_f64();
        last_tick = tokio::time::Instant::now();
        let usage = Usage {
            egress_bytes: 0,
            cpu_seconds: cpu_delta(cpu.as_ref(), pipeline_id, &mut last_cpu).await,
            gpu_seconds: if gpu_session { elapsed } else { 0.0 },
        };
        let outcome = meter
            .settle(&ctx, MeterKind::Transcode, &subject, &mut account, usage)
            .await;
        if outcome == MeterOutcome::Refused {
            tracing::error!(%pipeline_id, "metering: transcode tokens exhausted -- next admission falls back to passthrough");
        }
        if final_pass || *stop.borrow() {
            return;
        }
    }
}

async fn cpu_delta(cpu: &dyn PipelineCpu, pipeline_id: PipelineId, last: &mut Option<f64>) -> f64 {
    match cpu.cpu_seconds(pipeline_id).await {
        Some(now) => {
            // First sample: the process started with this run, so its whole CPU time is this
            // run's. A drop means ffmpeg restarted: the new process's total is the delta.
            let delta = last.map_or(now, |prev| if now >= prev { now - prev } else { now });
            *last = Some(now);
            delta
        }
        None => 0.0,
    }
}

#[cfg(test)]
mod tests;
