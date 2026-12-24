//! OTel instruments for owner-entered relay destinations (WP3): relay start latency
//! (histogram), bytes forwarded, tokens metered/debited, refusals and key failures.
//!
//! Labels are low-cardinality and secret-free: result/reason codes, `platform_code`, and the
//! debit `kind` -- never a URL, host, stream key, tenant or community id.

use std::sync::{Arc, OnceLock};
use std::time::Duration;

use opentelemetry::metrics::{Counter, Histogram, Meter};
use opentelemetry::{global, KeyValue};

use crate::relay_keys::RelayResultCode;

const METER_NAME: &str = "svc_streaming.relay";

struct Instruments {
    start_seconds: Histogram<f64>,
    bytes: Counter<u64>,
    tokens: Counter<f64>,
    refusals: Counter<u64>,
    key_unavailable: Counter<u64>,
    debits: Counter<u64>,
}

/// Cheap-to-clone handle over the relay instruments.
#[derive(Clone)]
pub struct RelayTelemetry {
    inner: Arc<Instruments>,
}

impl std::fmt::Debug for RelayTelemetry {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("RelayTelemetry").finish_non_exhaustive()
    }
}

static SHARED: OnceLock<RelayTelemetry> = OnceLock::new();

impl RelayTelemetry {
    /// Builds instruments from an explicit meter (tests install an in-memory provider).
    pub fn with_meter(meter: &Meter) -> Self {
        Self {
            inner: Arc::new(Instruments {
                start_seconds: meter
                    .f64_histogram("streaming_relay_start_seconds")
                    .with_unit("s")
                    .with_description("Relay destination start latency (key open + dial + publish), by result")
                    .build(),
                bytes: meter
                    .u64_counter("streaming_relay_bytes_total")
                    .with_unit("By")
                    .with_description("Bytes forwarded to relay destinations, by platform_code")
                    .build(),
                tokens: meter
                    .f64_counter("streaming_relay_tokens_total")
                    .with_description("Tokens metered for relay/transcode (would-be debits when the rate is 0), by kind and outcome")
                    .build(),
                refusals: meter
                    .u64_counter("streaming_relay_refusals_total")
                    .with_description("Relay destinations refused or stopped, by reason")
                    .build(),
                key_unavailable: meter
                    .u64_counter("streaming_relay_key_unavailable_total")
                    .with_description("Relay destinations whose credential could not be opened, by reason")
                    .build(),
                debits: meter
                    .u64_counter("streaming_relay_debits_total")
                    .with_description("Token debit attempts for relay/transcode, by kind and outcome")
                    .build(),
            }),
        }
    }

    /// The process-wide handle (global meter provider; first use after telemetry init).
    pub fn shared() -> Self {
        SHARED
            .get_or_init(|| Self::with_meter(&global::meter(METER_NAME)))
            .clone()
    }

    /// One relay destination start finished (`result` = its result code).
    pub fn start_latency(&self, result: RelayResultCode, elapsed: Duration) {
        self.inner.start_seconds.record(
            elapsed.as_secs_f64(),
            &[KeyValue::new("result", result.label())],
        );
    }

    /// Bytes forwarded to one destination.
    pub fn bytes(&self, platform_code: i16, bytes: u64) {
        self.inner.bytes.add(
            bytes,
            &[KeyValue::new("platform_code", i64::from(platform_code))],
        );
    }

    /// A destination was refused or stopped.
    pub fn refusal(&self, reason: RelayResultCode) {
        self.inner
            .refusals
            .add(1, &[KeyValue::new("reason", reason.label())]);
    }

    /// A destination's credential could not be opened.
    pub fn key_unavailable(&self, reason: RelayResultCode) {
        self.inner
            .key_unavailable
            .add(1, &[KeyValue::new("reason", reason.label())]);
    }

    /// Tokens metered for one interval (`kind` = relay|transcode, `outcome` = debited|
    /// would_debit|refused|error).
    pub fn tokens(&self, kind: &'static str, outcome: &'static str, tokens: f64) {
        let attrs = [
            KeyValue::new("kind", kind),
            KeyValue::new("outcome", outcome),
        ];
        self.inner.tokens.add(tokens, &attrs);
        self.inner.debits.add(1, &attrs);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use opentelemetry::metrics::MeterProvider as _;
    use opentelemetry_sdk::metrics::{InMemoryMetricExporter, PeriodicReader, SdkMeterProvider};

    #[test]
    fn every_instrument_emits_with_secret_free_labels() {
        let exporter = InMemoryMetricExporter::default();
        let provider = SdkMeterProvider::builder()
            .with_reader(PeriodicReader::builder(exporter.clone()).build())
            .build();
        let t = RelayTelemetry::with_meter(&provider.meter("t"));
        t.start_latency(RelayResultCode::Ok, Duration::from_millis(40));
        t.bytes(1, 4096);
        t.refusal(RelayResultCode::CapExceeded);
        t.key_unavailable(RelayResultCode::LegacySealRefused);
        t.tokens("relay", "would_debit", 0.5);
        provider.force_flush().unwrap_or_else(|e| panic!("{e}"));
        let out = format!(
            "{:?}",
            exporter
                .get_finished_metrics()
                .unwrap_or_else(|e| panic!("{e}"))
        );
        for name in [
            "streaming_relay_start_seconds",
            "streaming_relay_bytes_total",
            "streaming_relay_refusals_total",
            "streaming_relay_key_unavailable_total",
            "streaming_relay_tokens_total",
            "streaming_relay_debits_total",
        ] {
            assert!(out.contains(name), "{name} not emitted");
        }
        assert!(!out.contains("rtmp://"));
    }
}
