"""OTel instruments for the tenant token pool (debit, refusal, weekly reset).

Labels are bounded enums only (outcome / source / tier). NEVER a tenant, community or user id:
no identifier and no PII in any attribute. A dead exporter never breaks a debit -- the OTel API
no-ops without a configured SDK.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import metrics, trace

_SCOPE = "waddles.hub_api.token_pool"
_meter = metrics.get_meter(_SCOPE)
_tracer = trace.get_tracer(_SCOPE)

debits = _meter.create_counter(
    "waddles_token_pool_debits_total",
    description="Tenant-pool debit attempts by outcome (ok, cap_reached, pool_empty, ...).",
)
debited_tokens = _meter.create_counter(
    "waddles_token_pool_debited_tokens_total",
    description="Tokens drawn from tenant pools, by balance bucket (granted / purchased).",
)
debit_duration = _meter.create_histogram(
    "waddles_token_pool_debit_duration_seconds",
    unit="s",
    description="End-to-end tenant-pool debit latency (lock + checks + ledger write), by outcome.",
)
resets = _meter.create_counter(
    "waddles_token_pool_resets_total",
    description="Weekly pool reset decisions per tenant, by outcome (reset, skipped, failed).",
)
pool_size_resolutions = _meter.create_counter(
    "waddles_token_pool_size_resolutions_total",
    description="Weekly pool size resolutions by source (free_fixed, license_server, ...).",
)

license_fallbacks = _meter.create_counter(
    "waddles_token_pool_license_fallback_total",
    description="Licensed pool size not taken from a fresh license read, by reason.",
)


@contextmanager
def span(name: str, **attrs: Any) -> Iterator[Any]:
    """Start a span with bounded attributes (callers pass enums/counts only, never ids)."""
    with _tracer.start_as_current_span(name) as current:
        for key, value in attrs.items():
            current.set_attribute(key, value)
        yield current
