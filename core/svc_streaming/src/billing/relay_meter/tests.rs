use super::*;
use crate::egress::relay::dial::DialGuard;
use crate::egress::relay::forwarder::{default_tls_config, RelayEvent};
use crate::relay_keys::{DestinationSecret, OpenedDestination};
use tokio::sync::mpsc;

#[derive(Default)]
struct FakeLedger {
    refuse_subjects: Vec<String>,
    unavailable: bool,
    seen: StdMutex<Vec<(String, i64, String)>>,
}

#[async_trait]
impl TokenDebiter for FakeLedger {
    async fn debit(&self, req: DebitRequest<'_>) -> TokenDebitResult {
        self.seen.lock().unwrap_or_else(|e| e.into_inner()).push((
            req.reference.to_string(),
            req.amount,
            req.idempotency_key.to_string(),
        ));
        let (ok, reason) = if self.unavailable {
            (false, Some("ledger_unavailable".to_string()))
        } else if self.refuse_subjects.iter().any(|s| s == req.reference) {
            (false, Some(REASON_INSUFFICIENT_BALANCE.to_string()))
        } else {
            (true, None)
        };
        TokenDebitResult {
            ok,
            balance_after: ok.then_some(100),
            blocked_reason: reason,
        }
    }
}

fn ctx(actor: Option<i64>, community_id: i32) -> MeterCtx {
    MeterCtx {
        community_id,
        community_uuid: "cu".into(),
        actor_user_id: actor,
        session_id: "sess-1".into(),
    }
}

fn meter(rates: RateCard, ledger: Arc<FakeLedger>) -> Meter {
    Meter::new(
        MeterConfig {
            rates,
            interval: Duration::from_secs(300),
        },
        ledger,
        RelayTelemetry::shared(),
    )
}

#[test]
fn rate_card_prices_the_owner_formula() {
    let u = Usage {
        egress_bytes: 3_000_000_000,
        cpu_seconds: 1800.0,
        gpu_seconds: 3600.0,
    };
    // 3 GB*2 + 0.5 vCPU-h*2 + 1 GPU-h*10 = 17
    assert!((RateCard::DEFAULT.price(u) - 17.0).abs() < 1e-9);
    assert!(RateCard::new(-1.0, 0.0, 0.0).is_err());
    assert!(RateCard::new(f64::NAN, 0.0, 0.0).is_err());
    let zero = RateCard::new(0.0, 0.0, 0.0).unwrap_or_else(|e| panic!("{e}"));
    assert!(zero.is_zero());
    assert_eq!(zero.would_be(), RateCard::DEFAULT);
}

#[test]
fn interval_account_carries_fractions_and_restores() {
    let mut a = IntervalAccount::default();
    assert_eq!(a.settle(0.6), (0, 0));
    assert_eq!(a.settle(0.6), (1, 1));
    assert_eq!(a.settle(2.0), (2, 2));
    a.restore(2);
    assert_eq!(a.settle(0.0), (3, 2));
}

#[test]
fn idempotency_key_is_session_destination_interval() {
    assert_eq!(
        idempotency_key(MeterKind::Relay, "s", "d-1", 7),
        "relay:s:d-1:7"
    );
    assert_ne!(
        idempotency_key(MeterKind::Relay, "s", "d-1", 7),
        idempotency_key(MeterKind::Transcode, "s", "d-1", 7)
    );
}

#[test]
fn proc_stat_parsing_handles_spaces_in_comm() {
    let stat = "1234 (ff mpeg) S 1 1 1 0 -1 4194560 100 0 0 0 250 50 0 0 20 0 1 0 100 0 0";
    assert_eq!(parse_proc_stat_cpu(stat), Some(3.0));
    assert_eq!(parse_proc_stat_cpu("garbage"), None);
    assert!(proc_cpu_seconds(std::process::id()).is_some());
}

#[tokio::test]
async fn rate_zero_never_calls_the_ledger_but_records_the_would_be_debit() {
    let ledger = Arc::new(FakeLedger::default());
    let m = meter(
        RateCard::new(0.0, 0.0, 0.0).unwrap_or_else(|e| panic!("{e}")),
        Arc::clone(&ledger),
    );
    let mut acct = IntervalAccount::default();
    let out = m
        .settle(
            &ctx(Some(1), 1),
            MeterKind::Relay,
            "d-1",
            &mut acct,
            Usage {
                egress_bytes: 10_000_000_000,
                ..Usage::default()
            },
        )
        .await;
    assert_eq!(out, MeterOutcome::WouldDebit);
    assert!(ledger
        .seen
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .is_empty());
}

#[tokio::test]
async fn ledger_outage_and_missing_actor_carry_over_and_never_stop() {
    let ledger = Arc::new(FakeLedger {
        unavailable: true,
        ..FakeLedger::default()
    });
    let m = meter(RateCard::DEFAULT, Arc::clone(&ledger));
    let mut acct = IntervalAccount::default();
    let big = Usage {
        egress_bytes: 5_000_000_000,
        ..Usage::default()
    };
    assert_eq!(
        m.settle(&ctx(Some(1), 2), MeterKind::Relay, "d", &mut acct, big)
            .await,
        MeterOutcome::Error
    );
    assert_eq!(
        m.settle(&ctx(None, 2), MeterKind::Relay, "d", &mut acct, big)
            .await,
        MeterOutcome::Error
    );
    // The first 10 tokens were restored and are re-attempted with the next 10.
    let seen = ledger
        .seen
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clone();
    assert_eq!(seen.len(), 1);
    assert_eq!(seen[0].1, 10);
}

async fn forwarder() -> (Arc<LoopbackForwarder>, mpsc::UnboundedReceiver<RelayEvent>) {
    let (tx, rx) = mpsc::unbounded_channel();
    let f = LoopbackForwarder::bind(
        DialGuard::system(),
        RelayTelemetry::shared(),
        Some(tx),
        default_tls_config().unwrap_or_else(|e| panic!("{e}")),
    )
    .await
    .unwrap_or_else(|e| panic!("{e}"));
    (f, rx)
}

fn dest(id: i32) -> OpenedDestination {
    OpenedDestination {
        id,
        destination_uuid: format!("d-{id}"),
        platform_code: 1,
        secret: DestinationSecret::new("rtmp://live.example.net/app".into(), "k".into()),
    }
}

#[tokio::test]
async fn debit_refusal_stops_only_that_destination() {
    let (fwd, mut events) = forwarder().await;
    let pid: PipelineId = uuid::Uuid::new_v4();
    let a = fwd.register(pid, dest(1));
    let b = fwd.register(pid, dest(2));
    let ledger = Arc::new(FakeLedger {
        refuse_subjects: vec!["d-2".into()],
        ..FakeLedger::default()
    });
    let m = meter(RateCard::DEFAULT, Arc::clone(&ledger));
    let mut state = HashMap::new();
    // 2 GB "already forwarded" per destination -> 4 tokens each this interval.
    state.insert("d-1".to_string(), (0u64, IntervalAccount::default()));
    let slots = fwd.slots_for(pid);
    // Simulate forwarded bytes via a zero baseline and a large CPU share instead: CPU 3600s
    // split across 2 live destinations = 0.5 vCPU-h each = 1 token each.
    let out = m
        .settle_relay_interval(&ctx(Some(7), 3), &fwd, &slots, &mut state, 3600.0)
        .await;
    let by: HashMap<String, MeterOutcome> = out.into_iter().collect();
    assert_eq!(by["d-1"], MeterOutcome::Debited(1));
    assert_eq!(by["d-2"], MeterOutcome::Refused);
    assert!(!a.slot.is_stopped());
    assert!(b.slot.is_stopped());
    let ev = events.recv().await.unwrap_or_else(|| panic!("event"));
    assert_eq!(
        (ev.destination_id, ev.code),
        (2, RelayResultCode::TokensExhausted)
    );
    assert!(community_exhausted(3));

    // Next interval: only the live destination is settled; a success clears the mark.
    let slots = fwd.slots_for(pid);
    let out = m
        .settle_relay_interval(&ctx(Some(7), 3), &fwd, &slots, &mut state, 7200.0)
        .await;
    assert_eq!(out.len(), 1);
    assert_eq!(out[0].0, "d-1");
    assert!(!community_exhausted(3));
    let keys: Vec<String> = ledger
        .seen
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .iter()
        .map(|s| s.2.clone())
        .collect();
    assert!(keys.contains(&"relay:sess-1:d-1:0".to_string()));
    assert!(keys.contains(&"relay:sess-1:d-1:1".to_string()));
}
