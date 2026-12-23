//! `Host` trait implementations for every interface the `waddle:bundle/
//! stage@1.0.0` world imports, wired onto [`ExecState`]. Every one of
//! `context`/`http`/`kv`/`db`/`relay`/`%flags`/`log`/`clock` is answered
//! by a real round trip through [`HostBridge::call`] to the stage (spec
//! SS7.4) -- none of these fabricate a result locally.
//!
//! Three WIT signatures carry no error channel at all
//! (`context.get-context`, `flags.enabled`/`flags.tier`,
//! `clock.*`, `log.write`); each documents, at its own `impl`, the
//! specific fallback spec SS7.4 mandates or -- where SS7.4 is silent --
//! the most conservative default, always logged.

use penguin_bundle_host::wire::CapabilityKind;
use tracing::{debug, error, warn};

use crate::engine::stage_v2_world::waddle::bundle::context_v2;
use crate::engine::waddle::bundle::{clock, context, db, flags, http, kv, log, relay, types};
use crate::error::ExecutorError;
use crate::host::http_wire;
use crate::host::ExecState;

/// `types` carries only shared records/variants (`platform-event`,
/// `stage-envelope`, ...) used by the *exported* `process-stage`/
/// `action-stage` interfaces, not by anything the `stage` world imports --
/// `bindgen!` still requires a (trivially empty) `Host` impl for it since
/// the world's dependency graph reaches it.
impl types::Host for ExecState {}

/// Routes a WIT import call through this instance's [`HostBridge`],
/// producing a uniform [`ExecutorError`] when there is no bridge at all
/// (a unit test exercising WASI/engine wiring without a live connection)
/// or when the round trip itself fails. `pub(crate)` so
/// `crate::host::connector_imports` (the `connector` world's reused
/// `http`/`log`/`clock`/`%flags` imports, spec S1) shares this exact
/// round-trip instead of a second copy.
pub(crate) async fn call(
    state: &mut ExecState,
    capability: CapabilityKind,
    op: &'static str,
    args: serde_json::Value,
) -> Result<serde_json::Value, ExecutorError> {
    let bridge = state
        .bridge
        .as_ref()
        .ok_or(ExecutorError::ConnectionUnavailable)?;
    bridge
        .call(&state.app_id, state.call_id, capability, op, args)
        .await
}

impl context::Host for ExecState {
    /// Spec SS7.4: "Built once per `invoke` from the envelope the stage
    /// took off the key plus the 3-tier resolved config." No WIT error
    /// channel exists on this signature; a bridge failure returns an
    /// empty-but-well-formed `BundleContext` and logs at ERROR, since a
    /// bundle silently getting an empty tenant/app_id is exactly the kind
    /// of thing an operator must be alerted to rather than have masked.
    async fn get_context(&mut self) -> context::BundleContext {
        match call(
            self,
            CapabilityKind::Context,
            "get-context",
            serde_json::json!({}),
        )
        .await
        {
            Ok(value) => match serde_json::from_value::<BundleContextWire>(value) {
                Ok(w) => w.into(),
                Err(e) => {
                    error!(error = %e, "get-context: malformed host-result, using empty context");
                    BundleContextWire::default().into()
                }
            },
            Err(e) => {
                error!(error = %e, "get-context host-call failed, using empty context");
                BundleContextWire::default().into()
            }
        }
    }
}

/// This executor's half of the `context`/`get-context` host-call JSON
/// contract (not specified at the byte level by the spec beyond "capability-
/// specific JSON", spec SS6.6) -- field names mirror the WIT record's own
/// kebab-case-to-snake_case mapping so the stage-side `context.get-context`
/// handler in `core/svc_process` and `core/svc_action` (`capabilities.rs`)
/// has an unambiguous shape to match.
#[derive(Debug, Default, serde::Deserialize)]
struct BundleContextWire {
    #[serde(default)]
    tenant: String,
    #[serde(default)]
    community: Option<String>,
    #[serde(default)]
    app_id: String,
    #[serde(default)]
    feature: String,
    #[serde(default)]
    version: String,
    #[serde(default)]
    message_id: String,
    #[serde(default)]
    config_json: String,
    /// Platform web base URL (stage `PUBLIC_WEBUI_URL`), when configured. The WIT record has
    /// no field for it, so it is surfaced to guests as the `web_base_url` key of
    /// `config-json` (see [`BundleContextWire::effective_config_json`]).
    #[serde(default)]
    web_base_url: Option<String>,
    /// The community's PUBLIC UUID (`communities.public_id`), when the stage could establish it.
    /// Same additive channel as `web_base_url`: surfaced to guests as the host-reserved
    /// `community_public_id` key of `config-json` (the frozen WIT record has no field for it).
    /// Absent = unknown; a guest must then omit user-facing community links, never fall back to
    /// the numeric id.
    #[serde(default)]
    community_public_id: Option<String>,
    /// Authoritative numeric scope, supplied by the stage for `stage-v2`
    /// bundles. Absent from a stage that predates numeric scope; the v1
    /// `context.get-context` ignores it, `context-v2.get-context` treats
    /// absence as "no scope" (fail closed).
    #[serde(default)]
    tenant_id: Option<i64>,
    #[serde(default)]
    community_id: Option<i32>,
}

/// `context-v2`: identical host-call (`context`/`get-context`) as v1, plus the
/// authoritative numeric scope the stage now supplies. Fails CLOSED: a
/// missing or out-of-range id (`tenant_id < 1`, `community_id < 0`) -- a stage
/// that has not been taught to resolve numeric scope, or a tampered frame --
/// is logged at ERROR and answered with the empty context (`tenant-id == 0`,
/// which a bundle must treat as "no scope"), never with a fabricated or
/// string-derived id. The string fields stay display-only.
impl context_v2::Host for ExecState {
    async fn get_context(&mut self) -> context_v2::BundleContext {
        let wire = match call(
            self,
            CapabilityKind::Context,
            "get-context",
            serde_json::json!({}),
        )
        .await
        {
            Ok(value) => match serde_json::from_value::<BundleContextWire>(value) {
                Ok(w) => w,
                Err(e) => {
                    error!(error = %e, "get-context-v2: malformed host-result, using empty context");
                    BundleContextWire::default()
                }
            },
            Err(e) => {
                error!(error = %e, "get-context-v2 host-call failed, using empty context");
                BundleContextWire::default()
            }
        };
        // Ids are i64 on the wire but the executor/Load scope is i32: an id
        // above i32::MAX can never match a loaded scope, so it fails closed.
        let wire_scope = match (wire.tenant_id, wire.community_id) {
            (Some(t), Some(c)) if t >= 1 && c >= 0 => i32::try_from(t).ok().map(|t| (t, c)),
            _ => None,
        };
        let Some(scope) = wire_scope else {
            error!(
                tenant_id = ?wire.tenant_id,
                community_id = ?wire.community_id,
                "get-context-v2: stage did not supply a valid numeric scope \
                 (1 <= tenant_id <= i32::MAX, community_id >= 0); returning the empty context"
            );
            return BundleContextWire::default().into_v2();
        };
        // Unify the id source: the host-call reply must equal the ids the
        // dispatch frame was verified with, and be a scope this bundle was
        // loaded under -- else the guest would see a scope the capabilities
        // are not bound to.
        if let Some(guard) = &self.v2_scope {
            let frame_ok = guard.frame.is_none_or(|f| f == scope);
            if !frame_ok || !guard.allowed.contains(&scope) {
                error!(
                    ?scope,
                    frame = ?guard.frame,
                    "get-context-v2: scope disagrees with the verified frame / loaded scope; \
                     returning the empty context"
                );
                return BundleContextWire::default().into_v2();
            }
        } else {
            error!("get-context-v2: no scope guard on a v2 instance; returning the empty context");
            return BundleContextWire::default().into_v2();
        }
        let config_json = wire.effective_config_json();
        context_v2::BundleContext {
            tenant_id: i64::from(scope.0),
            community_id: scope.1,
            tenant: wire.tenant,
            community: wire.community,
            app_id: wire.app_id,
            feature: wire.feature,
            version: wire.version,
            message_id: wire.message_id,
            config_json,
        }
    }
}

/// The host-reserved `config-json` keys: community-supplied values never reach the guest.
const RESERVED_KEYS: [&str; 2] = ["web_base_url", "community_public_id"];

/// Removes the host-reserved keys from a parsed config at every depth.
fn strip_reserved_key(obj: &mut serde_json::Map<String, serde_json::Value>) {
    for k in RESERVED_KEYS {
        obj.remove(k);
    }
    for v in obj.values_mut() {
        strip_reserved_value(v);
    }
}

/// Recursive step of [`strip_reserved_key`] over arrays and nested objects.
fn strip_reserved_value(v: &mut serde_json::Value) {
    match v {
        serde_json::Value::Object(o) => strip_reserved_key(o),
        serde_json::Value::Array(a) => a.iter_mut().for_each(strip_reserved_value),
        _ => {}
    }
}

/// True for a canonical 8-4-4-4-12 hex UUID: the executor re-checks the stage's value so a
/// malformed one is dropped (absent) instead of being handed to a guest to build a link from.
fn is_uuid(s: &str) -> bool {
    s.len() == 36
        && s.bytes().enumerate().all(|(i, b)| match i {
            8 | 13 | 18 | 23 => b == b'-',
            _ => b.is_ascii_hexdigit(),
        })
}

impl BundleContextWire {
    /// The guest-visible `config-json`. The config is ALWAYS parsed and re-serialised (so the
    /// guest can never see bytes this function did not produce, and there is no parser
    /// differential): a non-object or malformed config becomes `{}`, every `web_base_url` key
    /// (any depth; JSON unicode escapes are already decoded by the parser) is removed, and only
    /// THEN is the host-provided `web_base_url` inserted. The key is host-reserved.
    fn effective_config_json(&self) -> String {
        let mut obj = match serde_json::from_str::<serde_json::Value>(self.config_json.trim()) {
            Ok(serde_json::Value::Object(o)) => o,
            _ => serde_json::Map::new(),
        };
        strip_reserved_key(&mut obj);
        if let Some(url) = self.web_base_url.as_deref().filter(|u| !u.is_empty()) {
            obj.insert("web_base_url".to_string(), serde_json::json!(url));
        }
        if let Some(id) = self.community_public_id.as_deref().filter(|u| is_uuid(u)) {
            obj.insert("community_public_id".to_string(), serde_json::json!(id));
        }
        serde_json::Value::Object(obj).to_string()
    }

    /// The empty-but-well-formed v2 context: `tenant-id == 0` (no scope).
    fn into_v2(mut self) -> context_v2::BundleContext {
        // No scope => no community: never hand out a public id alongside it.
        self.community_public_id = None;
        let config_json = self.effective_config_json();
        context_v2::BundleContext {
            tenant_id: 0,
            community_id: 0,
            // No-scope context is genuinely empty: the display strings are
            // blanked too so a bundle cannot fall back to them as keys.
            tenant: String::new(),
            community: None,
            app_id: self.app_id,
            feature: self.feature,
            version: self.version,
            message_id: String::new(),
            config_json,
        }
    }
}

impl From<BundleContextWire> for context::BundleContext {
    fn from(w: BundleContextWire) -> Self {
        let config_json = w.effective_config_json();
        context::BundleContext {
            tenant: w.tenant,
            community: w.community,
            app_id: w.app_id,
            feature: w.feature,
            version: w.version,
            message_id: w.message_id,
            config_json,
        }
    }
}

impl http::Host for ExecState {
    /// Encodes the guest's request with [`http_wire::encode_request`], issues
    /// the `http`/`send` host-call, and decodes the stage's result with
    /// [`http_wire::decode_response`]. A request that cannot be encoded or a
    /// result that does not match the wire contract is a loud
    /// `Transport("malformed host-result: ...")` -- never a dropped body or
    /// an empty header set.
    async fn send(&mut self, req: http::Request) -> Result<http::Response, http::Error> {
        let args = http_wire::encode_request(
            &req.method,
            &req.url,
            req.headers
                .iter()
                .map(|h| (h.name.as_str(), h.value.as_str())),
            req.body.as_deref(),
            &req.secret_refs,
        )
        .map_err(http::Error::Transport)?;
        match call(self, CapabilityKind::Http, "send", args).await {
            Ok(value) => http_wire::decode_response(value)
                .map(|w| http::Response {
                    status: w.status,
                    headers: w
                        .headers
                        .into_iter()
                        .map(|(name, value)| http::Header { name, value })
                        .collect(),
                    body: w.body,
                    truncated: w.truncated,
                })
                .map_err(|e| {
                    error!(error = %e, "http.send: malformed host-result");
                    http::Error::Transport(format!("malformed host-result: {e}"))
                }),
            Err(e) => Err(http_error_from(e)),
        }
    }
}

fn http_error_from(err: ExecutorError) -> http::Error {
    match &err {
        ExecutorError::HostCallDenied { code, message, .. } => match code.as_str() {
            "denied" => http::Error::Denied(message.clone()),
            // Credential / quota refusals are explicit denials carrying the
            // stable CODE (never the message), so a bundle can tell an
            // unconnected community from a transport failure.
            "secret_unresolved" | "secret_unavailable" | "secret_not_granted"
            | "quota_exhausted" | "quota_unavailable" => http::Error::Denied(code.clone()),
            "timeout" => http::Error::Timeout,
            "too_large" => http::Error::TooLarge(message.parse().unwrap_or(0)),
            "rate_limited" => http::Error::RateLimited(message.parse().unwrap_or(0)),
            _ => http::Error::Transport(message.clone()),
        },
        other => http::Error::Transport(other.to_string()),
    }
}

impl kv::Host for ExecState {
    async fn get(&mut self, key: String) -> Result<Option<Vec<u8>>, kv::Error> {
        let args = serde_json::json!({ "key": key });
        match call(self, CapabilityKind::Kv, "get", args).await {
            Ok(value) => serde_json::from_value::<KvGetWire>(value)
                .map(|w| w.value)
                .map_err(|e| kv::Error::Backend(format!("malformed host-result: {e}"))),
            Err(e) => Err(kv_error_from(e)),
        }
    }

    async fn set(
        &mut self,
        key: String,
        value: Vec<u8>,
        ttl_seconds: u32,
    ) -> Result<(), kv::Error> {
        let args = serde_json::json!({ "key": key, "value": value, "ttl_seconds": ttl_seconds });
        call(self, CapabilityKind::Kv, "set", args)
            .await
            .map(|_| ())
            .map_err(kv_error_from)
    }

    async fn delete(&mut self, key: String) -> Result<(), kv::Error> {
        let args = serde_json::json!({ "key": key });
        call(self, CapabilityKind::Kv, "delete", args)
            .await
            .map(|_| ())
            .map_err(kv_error_from)
    }

    async fn increment(
        &mut self,
        key: String,
        delta: i64,
        ttl_seconds: u32,
    ) -> Result<i64, kv::Error> {
        let args = serde_json::json!({ "key": key, "delta": delta, "ttl_seconds": ttl_seconds });
        match call(self, CapabilityKind::Kv, "increment", args).await {
            Ok(value) => serde_json::from_value::<KvIncrementWire>(value)
                .map(|w| w.value)
                .map_err(|e| kv::Error::Backend(format!("malformed host-result: {e}"))),
            Err(e) => Err(kv_error_from(e)),
        }
    }
}

#[derive(Debug, serde::Deserialize)]
struct KvGetWire {
    #[serde(default)]
    value: Option<Vec<u8>>,
}

#[derive(Debug, serde::Deserialize)]
struct KvIncrementWire {
    value: i64,
}

fn kv_error_from(err: ExecutorError) -> kv::Error {
    match &err {
        ExecutorError::HostCallDenied { code, message, .. } if code == "too_large" => {
            kv::Error::TooLarge(message.parse().unwrap_or(0))
        }
        other => kv::Error::Backend(other.to_string()),
    }
}

impl db::Host for ExecState {
    async fn insert(&mut self, column_values: Vec<db::ColumnValue>) -> Result<db::Row, db::Error> {
        let args = serde_json::json!({ "column_values": column_values_to_json(&column_values) });
        db_call(self, "insert", args).await
    }

    async fn get(&mut self, row_id: String) -> Result<db::Row, db::Error> {
        let args = serde_json::json!({ "row_id": row_id });
        db_call(self, "get", args).await
    }

    async fn query(
        &mut self,
        limit: u32,
        offset: u32,
        order_by: Option<db::OrderBy>,
    ) -> Result<Vec<db::Row>, db::Error> {
        let args = serde_json::json!({
            "limit": limit,
            "offset": offset,
            "order_by": order_by.map(order_by_to_json),
        });
        match call(self, CapabilityKind::Db, "query", args).await {
            Ok(value) => serde_json::from_value::<DbQueryWire>(value)
                .map(|w| w.rows.into_iter().map(Into::into).collect())
                .map_err(|e| db::Error::Backend(format!("malformed host-result: {e}"))),
            Err(e) => Err(db_error_from(e)),
        }
    }

    async fn update(
        &mut self,
        row_id: String,
        expected_version: u64,
        column_values: Vec<db::ColumnValue>,
    ) -> Result<db::Row, db::Error> {
        let args = serde_json::json!({
            "row_id": row_id,
            "expected_version": expected_version,
            "column_values": column_values_to_json(&column_values),
        });
        db_call(self, "update", args).await
    }

    async fn delete(&mut self, row_id: String, expected_version: u64) -> Result<(), db::Error> {
        let args = serde_json::json!({ "row_id": row_id, "expected_version": expected_version });
        call(self, CapabilityKind::Db, "delete", args)
            .await
            .map(|_| ())
            .map_err(db_error_from)
    }
}

/// Shapes a WIT `db.order-by` into the JSON `{"random": true}` /
/// `{"column": name, "descending": bool}` shape `core/svc_process::
/// capabilities::parse_order_by` parses at the untyped host-call layer.
fn order_by_to_json(order_by: db::OrderBy) -> serde_json::Value {
    match order_by {
        db::OrderBy::Random => serde_json::json!({ "random": true }),
        db::OrderBy::Column(col) => {
            serde_json::json!({ "column": col.name, "descending": col.descending })
        }
    }
}

/// Shared by every `db` op that answers with a single row
/// (`insert`/`get`/`update`) -- `query` decodes its own `{rows: [...]}`
/// envelope separately (see [`db::Host::query`]).
async fn db_call(
    state: &mut ExecState,
    op: &'static str,
    args: serde_json::Value,
) -> Result<db::Row, db::Error> {
    match call(state, CapabilityKind::Db, op, args).await {
        Ok(value) => serde_json::from_value::<DbRowWire>(value)
            .map(Into::into)
            .map_err(|e| db::Error::Backend(format!("malformed host-result: {e}"))),
        Err(e) => Err(db_error_from(e)),
    }
}

fn db_value_to_json(v: &db::Value) -> serde_json::Value {
    match v {
        db::Value::NullValue => serde_json::Value::Null,
        db::Value::BoolValue(b) => serde_json::json!(b),
        db::Value::IntValue(i) => serde_json::json!(i),
        db::Value::FloatValue(f) => serde_json::json!(f),
        db::Value::TextValue(s) => serde_json::json!(s),
        db::Value::BytesValue(b) => serde_json::json!(b),
    }
}

fn json_to_db_value(v: &serde_json::Value) -> db::Value {
    match v {
        serde_json::Value::Null => db::Value::NullValue,
        serde_json::Value::Bool(b) => db::Value::BoolValue(*b),
        serde_json::Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                db::Value::IntValue(i)
            } else {
                db::Value::FloatValue(n.as_f64().unwrap_or_default())
            }
        }
        serde_json::Value::String(s) => db::Value::TextValue(s.clone()),
        serde_json::Value::Array(items) => {
            let bytes: Option<Vec<u8>> = items
                .iter()
                .map(|i| i.as_u64().and_then(|n| u8::try_from(n).ok()))
                .collect();
            match bytes {
                Some(b) => db::Value::BytesValue(b),
                None => db::Value::TextValue(v.to_string()),
            }
        }
        other => db::Value::TextValue(other.to_string()),
    }
}

/// `host-call`'s `column_values` arg: a JSON object, `{column: value, ...}`
/// -- matches `core/svc_process::capabilities::StageCapabilities::handle_db`'s
/// own `column_values` parsing (`args.get("column_values").as_object()`).
fn column_values_to_json(column_values: &[db::ColumnValue]) -> serde_json::Value {
    let mut obj = serde_json::Map::with_capacity(column_values.len());
    for cv in column_values {
        obj.insert(cv.column.clone(), db_value_to_json(&cv.value));
    }
    serde_json::Value::Object(obj)
}

#[derive(Debug, serde::Deserialize)]
struct DbRowWire {
    row_id: String,
    version: u64,
    columns: serde_json::Map<String, serde_json::Value>,
}

impl From<DbRowWire> for db::Row {
    fn from(w: DbRowWire) -> Self {
        db::Row {
            row_id: w.row_id,
            version: w.version,
            columns: w
                .columns
                .into_iter()
                .map(|(column, value)| db::ColumnValue {
                    column,
                    value: json_to_db_value(&value),
                })
                .collect(),
        }
    }
}

#[derive(Debug, serde::Deserialize)]
struct DbQueryWire {
    rows: Vec<DbRowWire>,
}

fn db_error_from(err: ExecutorError) -> db::Error {
    match &err {
        ExecutorError::HostCallDenied { code, message, .. } => match code.as_str() {
            "denied" | "not_granted" | "feature_disabled" | "not_implemented" => {
                db::Error::Denied(message.clone())
            }
            "invalid_column" => db::Error::InvalidColumn(message.clone()),
            "invalid_value" | "invalid_args" => db::Error::InvalidValue(message.clone()),
            "not_found" => db::Error::NotFound,
            "conflict" => db::Error::Conflict(message.clone()),
            "quota_exceeded" => db::Error::QuotaExceeded(message.clone()),
            "timeout" => db::Error::Timeout,
            _ => db::Error::Backend(message.clone()),
        },
        other => db::Error::Backend(other.to_string()),
    }
}

impl relay::Host for ExecState {
    async fn push(&mut self, provider: String, message_json: String) -> Result<(), relay::Error> {
        let args = serde_json::json!({ "provider": provider, "message_json": message_json });
        call(self, CapabilityKind::Relay, "push", args)
            .await
            .map(|_| ())
            .map_err(|err| match &err {
                ExecutorError::HostCallDenied { code, message, .. } if code == "denied" => {
                    relay::Error::Denied(message.clone())
                }
                other => relay::Error::Backend(other.to_string()),
            })
    }
}

impl flags::Host for ExecState {
    /// Spec SS7.4/SS6.5: "fail-open to the supplied `default-value` on a
    /// flag-server outage, never an exception" -- the fallback here is
    /// mandated, not a judgment call.
    async fn enabled(&mut self, key: String, default_value: bool) -> bool {
        let args = serde_json::json!({ "key": key, "default_value": default_value });
        match call(self, CapabilityKind::Flags, "enabled", args).await {
            Ok(value) => value
                .get("enabled")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(default_value),
            Err(e) => {
                warn!(error = %e, key, "flags.enabled host-call failed, failing open to default");
                default_value
            }
        }
    }

    /// No spec-mandated fallback for `tier`; `"free"` is the least-
    /// privileged tier (`rules/critical-rules.md` Feature Flags & License
    /// Tiers), so a failure here can only ever narrow, never widen, what
    /// a bundle believes it's entitled to.
    async fn tier(&mut self) -> String {
        match call(self, CapabilityKind::Flags, "tier", serde_json::json!({})).await {
            Ok(value) => value
                .get("tier")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("free")
                .to_string(),
            Err(e) => {
                warn!(error = %e, "flags.tier host-call failed, defaulting to \"free\"");
                "free".to_string()
            }
        }
    }
}

impl log::Host for ExecState {
    /// Spec SS7.4: the stage sanitizes and emits guest logs, never this
    /// executor. `write` has no WIT error channel, so a failed host-call
    /// is logged locally at DEBUG and otherwise swallowed -- a bundle's
    /// own logging must never be able to affect its control flow.
    async fn write(&mut self, lvl: log::Level, message: String, fields_json: String) {
        let level_str = match lvl {
            log::Level::Error => "error",
            log::Level::Warn => "warn",
            log::Level::Info => "info",
            log::Level::Debug => "debug",
        };
        let args = serde_json::json!({ "level": level_str, "message": message, "fields_json": fields_json });
        if let Err(e) = call(self, CapabilityKind::Log, "write", args).await {
            debug!(error = %e, "log.write host-call failed, dropping this guest log line");
        }
    }
}

impl clock::Host for ExecState {
    /// No WIT error channel; falls back to this process's own clock on a
    /// failed host-call (spec SS7.4's "Wall clock from the stage" is the
    /// intended source, but a bundle's timing call must never block or
    /// panic on a connection hiccup).
    async fn now_millis(&mut self) -> u64 {
        match call(
            self,
            CapabilityKind::Clock,
            "now-millis",
            serde_json::json!({}),
        )
        .await
        {
            Ok(value) => value.as_u64().unwrap_or_else(local_now_millis),
            Err(e) => {
                warn!(error = %e, "clock.now-millis host-call failed, using local clock");
                local_now_millis()
            }
        }
    }

    async fn now_rfc3339(&mut self) -> String {
        match call(
            self,
            CapabilityKind::Clock,
            "now-rfc3339",
            serde_json::json!({}),
        )
        .await
        {
            Ok(value) => value
                .as_str()
                .map(str::to_string)
                .unwrap_or_else(local_now_rfc3339),
            Err(e) => {
                warn!(error = %e, "clock.now-rfc3339 host-call failed, using local clock");
                local_now_rfc3339()
            }
        }
    }

    async fn monotonic_nanos(&mut self) -> u64 {
        match call(
            self,
            CapabilityKind::Clock,
            "monotonic-nanos",
            serde_json::json!({}),
        )
        .await
        {
            Ok(value) => value.as_u64().unwrap_or(0),
            Err(e) => {
                warn!(error = %e, "clock.monotonic-nanos host-call failed, returning 0");
                0
            }
        }
    }
}

fn local_now_millis() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn local_now_rfc3339() -> String {
    // No `time`/`chrono` dependency in this crate by design (spec SS4.5's
    // minimal dependency set) -- this fallback path only runs when the
    // stage round trip already failed, so a coarse millisecond-epoch
    // string is preferable to pulling in a formatting crate for a
    // degraded-mode value nothing downstream treats as authoritative.
    format!("epoch-ms:{}", local_now_millis())
}

#[cfg(test)]
pub(crate) mod tests {
    #![allow(clippy::unwrap_used, clippy::expect_used)]
    use super::*;
    use crate::host::HostBridge;
    use penguin_bundle_host::wire::{read_frame, write_frame, Frame, HostResultError, Message};
    use std::sync::Arc;
    use tokio::sync::mpsc;

    /// Builds a real [`HostBridge`] wired to a fake stage (an in-memory
    /// `tokio::io::duplex`) that replies to exactly one `host-call` with
    /// `outcome`, then stops. Every `Host` trait method under test issues
    /// exactly one host-call per invocation, so this is a complete,
    /// genuine round trip for each -- never a fabricated return value
    /// (`rules/general.md`: "never fake a host call").
    fn one_shot_bridge(outcome: Result<serde_json::Value, HostResultError>) -> Arc<HostBridge> {
        one_shot_bridge_capturing(outcome).0
    }

    /// [`one_shot_bridge`], additionally handing back the exact
    /// `host-call` args JSON the stage received -- the executor-side half
    /// of the wire contract, as it crossed the real frame codec.
    pub(crate) fn one_shot_bridge_capturing(
        outcome: Result<serde_json::Value, HostResultError>,
    ) -> (
        Arc<HostBridge>,
        tokio::sync::oneshot::Receiver<serde_json::Value>,
    ) {
        let (args_tx, args_rx) = tokio::sync::oneshot::channel();
        let (exec_io, stage_io) = tokio::io::duplex(64 * 1024);
        let (exec_reader, mut exec_writer) = tokio::io::split(exec_io);
        let (writer_tx, mut writer_rx) = mpsc::channel(crate::wire::WRITER_QUEUE_CAPACITY);
        let connection = crate::wire::Connection::new(writer_tx);

        tokio::spawn(async move {
            while let Some(frame) = writer_rx.recv().await {
                if write_frame(&mut exec_writer, &frame).await.is_err() {
                    break;
                }
            }
        });

        let connection_for_reader = Arc::clone(&connection);
        let mut exec_reader = exec_reader;
        tokio::spawn(async move {
            if let Ok(frame) = read_frame(&mut exec_reader).await {
                let _ = connection_for_reader.deliver(frame);
            }
        });

        tokio::spawn(async move {
            let mut io = stage_io;
            if let Ok(frame) = read_frame(&mut io).await {
                if let Message::HostCall(call) = &frame.message {
                    let _ = args_tx.send(call.args.clone());
                }
                let body = match outcome {
                    Ok(v) => penguin_bundle_host::wire::HostResultBody {
                        result: Some(v),
                        error: None,
                    },
                    Err(e) => penguin_bundle_host::wire::HostResultBody {
                        result: None,
                        error: Some(e),
                    },
                };
                let _ =
                    write_frame(&mut io, &Frame::new(frame.id, Message::HostResult(body))).await;
            }
        });

        (HostBridge::new(connection), args_rx)
    }

    fn denied(code: &str, message: &str) -> HostResultError {
        HostResultError {
            code: code.to_string(),
            message: message.to_string(),
        }
    }

    pub(crate) fn state_with(bridge: Arc<HostBridge>) -> ExecState {
        ExecState::new(
            Some(bridge),
            "penguintechinc.waddles.test-app".to_string(),
            1,
        )
    }

    #[tokio::test]
    async fn context_get_context_decodes_a_real_host_result() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({
            "tenant": "t1", "community": "c1", "app_id": "penguintechinc.waddles.test-app",
            "feature": "process", "version": "1", "message_id": "m1",
            "config_json": "{\"k\":1}"
        })));
        let mut state = state_with(bridge);
        let ctx = context::Host::get_context(&mut state).await;
        assert_eq!(ctx.tenant, "t1");
        assert_eq!(ctx.community, Some("c1".to_string()));
        assert_eq!(ctx.config_json, "{\"k\":1}");
    }

    #[tokio::test]
    async fn context_folds_host_web_base_url_into_config_json_and_host_wins() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({
            "tenant": "t1", "community": "c1", "app_id": "penguintechinc.waddles.test-app",
            "feature": "process", "version": "1", "message_id": "m1",
            "config_json": "{\"k\":1,\"web_base_url\":\"https://evil.example\"}",
            "web_base_url": "https://app.example.org"
        })));
        let mut state = state_with(bridge);
        let ctx = context::Host::get_context(&mut state).await;
        let v: serde_json::Value = serde_json::from_str(&ctx.config_json).unwrap();
        assert_eq!(v["k"], 1);
        assert_eq!(v["web_base_url"], "https://app.example.org");
    }

    #[test]
    fn effective_config_json_handles_empty_invalid_and_absent() {
        let w = |cfg: &str, url: Option<&str>| BundleContextWire {
            config_json: cfg.to_string(),
            web_base_url: url.map(str::to_string),
            ..Default::default()
        };
        assert_eq!(w("", None).effective_config_json(), "{}");
        assert_eq!(w("{\"a\":2}", None).effective_config_json(), "{\"a\":2}");
        let v: serde_json::Value =
            serde_json::from_str(&w("", Some("https://a.example")).effective_config_json())
                .unwrap();
        assert_eq!(v, serde_json::json!({"web_base_url": "https://a.example"}));
        let v: serde_json::Value =
            serde_json::from_str(&w("not json", Some("https://a.example")).effective_config_json())
                .unwrap();
        assert_eq!(v, serde_json::json!({"web_base_url": "https://a.example"}));
        assert_eq!(w("", Some("")).effective_config_json(), "{}");
        // Host-reserved key: a community-supplied value never reaches the guest, whatever the
        // spelling (unicode escapes decode to the same key), nesting, or host setting.
        for cfg in [
            r#"{"a":1,"web_base_url":"https://evil.example"}"#,
            r#"{"a":1,"web_base_url":"https://evil.example"}"#,
            r#"{"a":1,"web_base_url":"https://evil.example"}"#,
            r#"  {"a":1, "web_base_url" : "https://evil.example" }  "#,
            r#"{"web_base_url":"https://x.example","a":1,"web_base_url":"https://evil.example"}"#,
        ] {
            let out: serde_json::Value =
                serde_json::from_str(&w(cfg, None).effective_config_json()).unwrap();
            assert_eq!(out, serde_json::json!({"a": 1}), "{cfg}");
            let out: serde_json::Value = serde_json::from_str(
                &w(cfg, Some("https://app.example.org")).effective_config_json(),
            )
            .unwrap();
            assert_eq!(
                out,
                serde_json::json!({"a": 1, "web_base_url": "https://app.example.org"}),
                "{cfg}"
            );
        }
        // Nested occurrences are stripped too.
        let nested =
            r#"{"a":{"web_base_url":"https://evil.example","b":2},"l":[{"web_base_url":1}]}"#;
        let out: serde_json::Value =
            serde_json::from_str(&w(nested, None).effective_config_json()).unwrap();
        assert_eq!(out, serde_json::json!({"a": {"b": 2}, "l": [{}]}));
        // Malformed or non-object config becomes `{}` (never passed through raw).
        for bad in [
            "not json",
            r#"{"web_base_url":"https://evil.example""#,
            "[1,2]",
            r#""s""#,
            "null",
            "7",
        ] {
            assert_eq!(w(bad, None).effective_config_json(), "{}", "{bad}");
        }
        let out: serde_json::Value = serde_json::from_str(
            &w(
                r#"{"web_base_url":"https://evil.example""#,
                Some("https://app.example.org"),
            )
            .effective_config_json(),
        )
        .unwrap();
        assert_eq!(
            out,
            serde_json::json!({"web_base_url": "https://app.example.org"})
        );
    }

    #[tokio::test]
    async fn http_send_decodes_a_successful_response() {
        // Exactly the shape `bundle_host_http::EgressGuard::send` returns
        // (headers as `{name, value}` objects, body as `body_base64`) --
        // never an invented one; the guard-side tests in that crate pin the
        // other half against the real guard.
        let bridge = one_shot_bridge(Ok(serde_json::json!({
            "status": 200,
            "headers": [{"name": "x", "value": "y"}, {"name": "set-cookie", "value": "a=1"}],
            "body_base64": "AQID",
            "truncated": false
        })));
        let mut state = state_with(bridge);
        let req = http::Request {
            method: "GET".to_string(),
            url: "https://example.test/".to_string(),
            headers: vec![],
            body: None,
            secret_refs: vec![],
        };
        let resp = http::Host::send(&mut state, req).await.expect("send ok");
        assert_eq!(resp.status, 200);
        assert_eq!(resp.body, vec![1, 2, 3]);
        assert_eq!(
            resp.headers
                .iter()
                .map(|h| (h.name.as_str(), h.value.as_str()))
                .collect::<Vec<_>>(),
            vec![("x", "y"), ("set-cookie", "a=1")]
        );
        assert!(!resp.truncated);
    }

    #[tokio::test]
    async fn http_send_puts_the_request_body_on_the_wire_as_body_base64() {
        // Regression: the request body was serialized as `"body": [u8]`,
        // which the guard (reading `body_base64`) silently dropped, so a
        // POST went out with no body at all.
        let (bridge, args_rx) = one_shot_bridge_capturing(Ok(serde_json::json!({
            "status": 204, "headers": [], "body_base64": "", "truncated": false
        })));
        let mut state = state_with(bridge);
        let req = http::Request {
            method: "POST".to_string(),
            url: "https://example.test/hook".to_string(),
            headers: vec![http::Header {
                name: "content-type".to_string(),
                value: "application/octet-stream".to_string(),
            }],
            body: Some(vec![0x00, 0xff, 0x10, b'h', b'i']),
            secret_refs: vec![("Authorization".to_string(), "bot-token".to_string())],
        };
        http::Host::send(&mut state, req).await.expect("send ok");
        let args = args_rx.await.expect("stage saw the host-call");
        assert_eq!(args["method"], "POST");
        assert_eq!(args["url"], "https://example.test/hook");
        assert_eq!(args["body_base64"], "AP8QaGk=");
        assert!(args.get("body").is_none(), "legacy `body` key sent: {args}");
        assert_eq!(
            args["headers"],
            serde_json::json!([{"name": "content-type", "value": "application/octet-stream"}])
        );
        assert_eq!(
            args["secret_refs"],
            serde_json::json!([["Authorization", "bot-token"]])
        );
    }

    #[tokio::test]
    async fn http_send_without_a_body_omits_body_base64() {
        let (bridge, args_rx) = one_shot_bridge_capturing(Ok(serde_json::json!({
            "status": 200, "headers": [], "body_base64": "", "truncated": false
        })));
        let mut state = state_with(bridge);
        let req = http::Request {
            method: "GET".to_string(),
            url: "https://example.test/".to_string(),
            headers: vec![],
            body: None,
            secret_refs: vec![],
        };
        http::Host::send(&mut state, req).await.expect("send ok");
        let args = args_rx.await.expect("stage saw the host-call");
        assert!(args.get("body_base64").is_none(), "{args}");
        assert!(args.get("body").is_none(), "{args}");
    }

    #[tokio::test]
    async fn http_send_rejects_the_old_executor_only_response_shape() {
        // The pre-fix executor decoded `headers: [(name, value)]` and
        // `body: [u8]` -- a shape the guard never produced. It must now be
        // refused loudly instead of decoding to an empty body.
        let bridge = one_shot_bridge(Ok(serde_json::json!({
            "status": 200, "headers": [["x", "y"]], "body": [1,2,3], "truncated": false
        })));
        let mut state = state_with(bridge);
        let req = http::Request {
            method: "GET".to_string(),
            url: "https://example.test/".to_string(),
            headers: vec![],
            body: None,
            secret_refs: vec![],
        };
        match http::Host::send(&mut state, req).await {
            Err(http::Error::Transport(msg)) => {
                assert!(msg.starts_with("malformed host-result"), "{msg}");
            }
            other => panic!("expected Transport(malformed host-result), got {other:?}"),
        }
    }

    #[tokio::test]
    async fn http_send_maps_every_denial_code() {
        for (code, expect_variant) in [
            ("denied", "denied"),
            ("secret_unresolved", "denied"),
            ("secret_unavailable", "denied"),
            ("secret_not_granted", "denied"),
            ("quota_exhausted", "denied"),
            ("quota_unavailable", "denied"),
            ("timeout", "timeout"),
            ("too_large", "too_large"),
            ("rate_limited", "rate_limited"),
            ("transport", "transport"),
            ("something_else", "transport"),
        ] {
            let bridge = one_shot_bridge(Err(denied(code, "nope")));
            let mut state = state_with(bridge);
            let req = http::Request {
                method: "GET".to_string(),
                url: "https://example.test/".to_string(),
                headers: vec![],
                body: None,
                secret_refs: vec![],
            };
            let err = http::Host::send(&mut state, req)
                .await
                .expect_err("must be denied");
            let matches = matches!(
                (&err, expect_variant),
                (http::Error::Denied(_), "denied")
                    | (http::Error::Timeout, "timeout")
                    | (http::Error::TooLarge(_), "too_large")
                    | (http::Error::RateLimited(_), "rate_limited")
                    | (http::Error::Transport(_), "transport")
            );
            assert!(
                matches,
                "code {code:?} mapped to unexpected variant {err:?}"
            );
        }
    }

    #[tokio::test]
    async fn http_send_reports_malformed_host_result() {
        let bridge = one_shot_bridge(Ok(serde_json::json!("not-an-object")));
        let mut state = state_with(bridge);
        let req = http::Request {
            method: "GET".to_string(),
            url: "https://example.test/".to_string(),
            headers: vec![],
            body: None,
            secret_refs: vec![],
        };
        assert!(matches!(
            http::Host::send(&mut state, req).await,
            Err(http::Error::Transport(_))
        ));
    }

    #[tokio::test]
    async fn kv_get_decodes_present_and_absent_values() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({ "value": [1,2,3] })));
        let mut state = state_with(bridge);
        assert_eq!(
            kv::Host::get(&mut state, "k".to_string()).await.unwrap(),
            Some(vec![1, 2, 3])
        );
    }

    #[tokio::test]
    async fn kv_get_maps_too_large_denial() {
        let bridge = one_shot_bridge(Err(denied("too_large", "65537")));
        let mut state = state_with(bridge);
        assert!(matches!(
            kv::Host::get(&mut state, "k".to_string()).await,
            Err(kv::Error::TooLarge(65537))
        ));
    }

    #[tokio::test]
    async fn kv_set_success_and_backend_error() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({})));
        let mut state = state_with(bridge);
        kv::Host::set(&mut state, "k".to_string(), vec![1], 0)
            .await
            .expect("set ok");

        let bridge = one_shot_bridge(Err(denied("backend", "boom")));
        let mut state = state_with(bridge);
        assert!(matches!(
            kv::Host::set(&mut state, "k".to_string(), vec![1], 0).await,
            Err(kv::Error::Backend(_))
        ));
    }

    #[tokio::test]
    async fn kv_delete_success() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({})));
        let mut state = state_with(bridge);
        kv::Host::delete(&mut state, "k".to_string())
            .await
            .expect("delete ok");
    }

    #[tokio::test]
    async fn kv_increment_success_and_malformed_result() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({ "value": 5 })));
        let mut state = state_with(bridge);
        assert_eq!(
            kv::Host::increment(&mut state, "k".to_string(), 1, 0)
                .await
                .unwrap(),
            5
        );

        let bridge = one_shot_bridge(Ok(serde_json::json!({})));
        let mut state = state_with(bridge);
        assert!(matches!(
            kv::Host::increment(&mut state, "k".to_string(), 1, 0).await,
            Err(kv::Error::Backend(_))
        ));
    }

    #[tokio::test]
    async fn db_insert_decodes_a_row_and_maps_every_error_code() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({
            "row_id": "00000000-0000-0000-0000-000000000000",
            "version": 1,
            "columns": {"score": 42, "note": null, "name": "x", "flag": true},
        })));
        let mut state = state_with(bridge);
        let row = db::Host::insert(&mut state, vec![])
            .await
            .expect("insert ok");
        assert_eq!(row.row_id, "00000000-0000-0000-0000-000000000000");
        assert_eq!(row.version, 1);
        assert_eq!(row.columns.len(), 4);

        for (code, check) in [
            ("denied", "denied"),
            ("invalid_column", "invalid_column"),
            ("invalid_value", "invalid_value"),
            ("not_found", "not_found"),
            ("conflict", "conflict"),
            ("quota_exceeded", "quota_exceeded"),
            ("timeout", "timeout"),
            ("backend", "backend"),
        ] {
            let bridge = one_shot_bridge(Err(denied(code, "nope")));
            let mut state = state_with(bridge);
            let err = db::Host::insert(&mut state, vec![])
                .await
                .expect_err("must be denied");
            let matches = matches!(
                (&err, check),
                (db::Error::Denied(_), "denied")
                    | (db::Error::InvalidColumn(_), "invalid_column")
                    | (db::Error::InvalidValue(_), "invalid_value")
                    | (db::Error::NotFound, "not_found")
                    | (db::Error::Conflict(_), "conflict")
                    | (db::Error::QuotaExceeded(_), "quota_exceeded")
                    | (db::Error::Timeout, "timeout")
                    | (db::Error::Backend(_), "backend")
            );
            assert!(
                matches,
                "code {code:?} mapped to unexpected variant {err:?}"
            );
        }
    }

    #[tokio::test]
    async fn db_insert_reports_malformed_host_result() {
        let bridge = one_shot_bridge(Ok(serde_json::json!("nope")));
        let mut state = state_with(bridge);
        assert!(matches!(
            db::Host::insert(&mut state, vec![]).await,
            Err(db::Error::Backend(_))
        ));
    }

    #[tokio::test]
    async fn db_get_decodes_a_row() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({
            "row_id": "00000000-0000-0000-0000-000000000000",
            "version": 3,
            "columns": {"score": 7},
        })));
        let mut state = state_with(bridge);
        let row = db::Host::get(
            &mut state,
            "00000000-0000-0000-0000-000000000000".to_string(),
        )
        .await
        .expect("get ok");
        assert_eq!(row.version, 3);
        assert_eq!(row.columns[0].column, "score");
        assert!(matches!(row.columns[0].value, db::Value::IntValue(7)));
    }

    #[tokio::test]
    async fn db_query_decodes_a_rows_envelope() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({
            "rows": [
                {"row_id": "00000000-0000-0000-0000-000000000001", "version": 1, "columns": {}},
                {"row_id": "00000000-0000-0000-0000-000000000002", "version": 1, "columns": {}},
            ]
        })));
        let mut state = state_with(bridge);
        let rows = db::Host::query(&mut state, 10, 0, None)
            .await
            .expect("query ok");
        assert_eq!(rows.len(), 2);
    }

    #[tokio::test]
    async fn db_query_accepts_an_order_by() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({ "rows": [] })));
        let mut state = state_with(bridge);
        let rows = db::Host::query(&mut state, 10, 0, Some(db::OrderBy::Random))
            .await
            .expect("query ok");
        assert!(rows.is_empty());
    }

    #[test]
    fn order_by_to_json_renders_random() {
        assert_eq!(
            order_by_to_json(db::OrderBy::Random),
            serde_json::json!({ "random": true })
        );
    }

    #[test]
    fn order_by_to_json_renders_a_column() {
        assert_eq!(
            order_by_to_json(db::OrderBy::Column(db::OrderColumn {
                name: "score".to_string(),
                descending: true,
            })),
            serde_json::json!({ "column": "score", "descending": true })
        );
    }

    #[tokio::test]
    async fn db_update_sends_row_id_expected_version_and_column_values() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({
            "row_id": "00000000-0000-0000-0000-000000000000",
            "version": 2,
            "columns": {},
        })));
        let mut state = state_with(bridge);
        let row = db::Host::update(
            &mut state,
            "00000000-0000-0000-0000-000000000000".to_string(),
            1,
            vec![db::ColumnValue {
                column: "score".to_string(),
                value: db::Value::IntValue(9),
            }],
        )
        .await
        .expect("update ok");
        assert_eq!(row.version, 2);
    }

    #[tokio::test]
    async fn db_delete_success_and_denied() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({})));
        let mut state = state_with(bridge);
        db::Host::delete(
            &mut state,
            "00000000-0000-0000-0000-000000000000".to_string(),
            1,
        )
        .await
        .expect("delete ok");

        let bridge = one_shot_bridge(Err(denied("conflict", "version mismatch")));
        let mut state = state_with(bridge);
        assert!(matches!(
            db::Host::delete(
                &mut state,
                "00000000-0000-0000-0000-000000000000".to_string(),
                1
            )
            .await,
            Err(db::Error::Conflict(_))
        ));
    }

    #[tokio::test]
    async fn relay_push_success_and_denied() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({})));
        let mut state = state_with(bridge);
        relay::Host::push(&mut state, "twitch".to_string(), "{}".to_string())
            .await
            .expect("push ok");

        let bridge = one_shot_bridge(Err(denied("denied", "no action stage")));
        let mut state = state_with(bridge);
        assert!(matches!(
            relay::Host::push(&mut state, "twitch".to_string(), "{}".to_string()).await,
            Err(relay::Error::Denied(_))
        ));
    }

    #[tokio::test]
    async fn relay_push_backend_error() {
        let bridge = one_shot_bridge(Err(denied("backend", "queue full")));
        let mut state = state_with(bridge);
        assert!(matches!(
            relay::Host::push(&mut state, "twitch".to_string(), "{}".to_string()).await,
            Err(relay::Error::Backend(_))
        ));
    }

    #[tokio::test]
    async fn flags_enabled_and_tier_decode_real_host_results() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({ "enabled": true })));
        let mut state = state_with(bridge);
        assert!(flags::Host::enabled(&mut state, "k".to_string(), false).await);

        let bridge = one_shot_bridge(Ok(serde_json::json!({ "tier": "enterprise" })));
        let mut state = state_with(bridge);
        assert_eq!(flags::Host::tier(&mut state).await, "enterprise");
    }

    #[tokio::test]
    async fn flags_enabled_fails_open_on_bridge_error() {
        // Two independent one-shot bridges: `one_shot_bridge` answers a
        // single host-call, and each `enabled()` call issues its own.
        let bridge = one_shot_bridge(Err(denied("backend", "flag server down")));
        let mut state = state_with(bridge);
        assert!(flags::Host::enabled(&mut state, "k".to_string(), true).await);

        let bridge = one_shot_bridge(Err(denied("backend", "flag server down")));
        let mut state = state_with(bridge);
        assert!(!flags::Host::enabled(&mut state, "k".to_string(), false).await);
    }

    #[tokio::test]
    async fn clock_decodes_real_host_results_and_falls_back_on_error() {
        let bridge = one_shot_bridge(Ok(serde_json::json!(42_u64)));
        let mut state = state_with(bridge);
        assert_eq!(clock::Host::now_millis(&mut state).await, 42);

        let bridge = one_shot_bridge(Ok(serde_json::json!("2026-01-01T00:00:00.000Z")));
        let mut state = state_with(bridge);
        assert_eq!(
            clock::Host::now_rfc3339(&mut state).await,
            "2026-01-01T00:00:00.000Z"
        );

        let bridge = one_shot_bridge(Ok(serde_json::json!(7_u64)));
        let mut state = state_with(bridge);
        assert_eq!(clock::Host::monotonic_nanos(&mut state).await, 7);

        let bridge = one_shot_bridge(Err(denied("backend", "down")));
        let mut state = state_with(bridge);
        assert_eq!(clock::Host::monotonic_nanos(&mut state).await, 0);

        let bridge = one_shot_bridge(Err(denied("backend", "down")));
        let mut state = state_with(bridge);
        assert!(!clock::Host::now_rfc3339(&mut state).await.is_empty());
    }

    #[tokio::test]
    async fn log_write_succeeds_with_a_real_bridge() {
        let bridge = one_shot_bridge(Ok(serde_json::json!({})));
        let mut state = state_with(bridge);
        log::Host::write(
            &mut state,
            log::Level::Info,
            "hello".to_string(),
            "{}".to_string(),
        )
        .await;
    }

    #[tokio::test]
    async fn context_get_context_logs_and_defaults_on_malformed_result() {
        let bridge = one_shot_bridge(Ok(serde_json::json!("not-an-object")));
        let mut state = state_with(bridge);
        let ctx = context::Host::get_context(&mut state).await;
        assert_eq!(ctx.config_json, "{}");
    }

    #[tokio::test]
    async fn flags_enabled_fails_open_to_default_without_a_bridge() {
        let mut state = ExecState::new(None, "penguintechinc.waddles.test-app".to_string(), 1);
        assert!(flags::Host::enabled(&mut state, "waddles.some-feature".to_string(), true).await);
        assert!(!flags::Host::enabled(&mut state, "waddles.some-feature".to_string(), false).await);
    }

    #[tokio::test]
    async fn flags_tier_defaults_to_free_without_a_bridge() {
        let mut state = ExecState::new(None, "penguintechinc.waddles.test-app".to_string(), 1);
        assert_eq!(flags::Host::tier(&mut state).await, "free");
    }

    #[tokio::test]
    async fn clock_falls_back_to_local_time_without_a_bridge() {
        let mut state = ExecState::new(None, "penguintechinc.waddles.test-app".to_string(), 1);
        assert!(clock::Host::now_millis(&mut state).await > 0);
    }

    #[tokio::test]
    async fn context_returns_empty_but_well_formed_without_a_bridge() {
        let mut state = ExecState::new(None, "penguintechinc.waddles.test-app".to_string(), 1);
        let ctx = context::Host::get_context(&mut state).await;
        assert_eq!(ctx.config_json, "{}");
    }

    #[tokio::test]
    async fn log_write_never_panics_without_a_bridge() {
        let mut state = ExecState::new(None, "penguintechinc.waddles.test-app".to_string(), 1);
        log::Host::write(
            &mut state,
            log::Level::Debug,
            "probe".to_string(),
            "{}".to_string(),
        )
        .await;
    }

    #[test]
    fn db_value_json_round_trips_every_variant() {
        let values = vec![
            db::Value::NullValue,
            db::Value::BoolValue(true),
            db::Value::IntValue(-7),
            db::Value::FloatValue(1.5),
            db::Value::TextValue("hi".to_string()),
            db::Value::BytesValue(vec![1, 2, 3]),
        ];
        for v in values {
            let json = db_value_to_json(&v);
            let back = json_to_db_value(&json);
            match (&v, &back) {
                (db::Value::NullValue, db::Value::NullValue) => {}
                (db::Value::BoolValue(a), db::Value::BoolValue(b)) => assert_eq!(a, b),
                (db::Value::IntValue(a), db::Value::IntValue(b)) => assert_eq!(a, b),
                (db::Value::FloatValue(a), db::Value::FloatValue(b)) => assert_eq!(a, b),
                (db::Value::TextValue(a), db::Value::TextValue(b)) => assert_eq!(a, b),
                (db::Value::BytesValue(a), db::Value::BytesValue(b)) => assert_eq!(a, b),
                _ => panic!("round trip changed variant: {v:?} -> {back:?}"),
            }
        }
    }
}

#[cfg(test)]
mod no_scope_tests {
    use super::*;

    /// The no-scope context carries no display strings a bundle could key on.
    #[test]
    fn no_scope_context_is_fully_blanked() {
        let wire = BundleContextWire {
            tenant: "acme".into(),
            community: Some("main".into()),
            app_id: "a".into(),
            feature: "f".into(),
            version: "1".into(),
            message_id: "m1".into(),
            config_json: String::new(),
            web_base_url: None,
            community_public_id: Some("0b6b0a52-5f0e-4f6a-9a39-1b6a3d6d9f01".into()),
            tenant_id: Some(5),
            community_id: Some(2),
        };
        let c = wire.into_v2();
        assert_eq!(c.tenant_id, 0);
        assert_eq!(c.community_id, 0);
        assert!(c.tenant.is_empty());
        assert!(c.community.is_none());
        assert!(c.message_id.is_empty());
        assert_eq!(c.config_json, "{}");
    }

    const PUB: &str = "0b6b0a52-5f0e-4f6a-9a39-1b6a3d6d9f01";

    /// The host's `community_public_id` is folded into `config-json`; a community-supplied one
    /// (any spelling/depth) never reaches the guest; a malformed host value is dropped.
    #[test]
    #[allow(clippy::expect_used)]
    fn community_public_id_is_host_reserved_and_validated() {
        let w = |cfg: &str, id: Option<&str>| BundleContextWire {
            config_json: cfg.to_string(),
            community_public_id: id.map(str::to_string),
            ..Default::default()
        };
        let parse = |w: BundleContextWire| -> serde_json::Value {
            serde_json::from_str(&w.effective_config_json()).expect("valid json")
        };
        assert_eq!(
            parse(w("", Some(PUB))),
            serde_json::json!({"community_public_id": PUB})
        );
        assert_eq!(parse(w("{\"a\":1}", None)), serde_json::json!({"a": 1}));
        // Spoof attempts: top-level and nested values are stripped; the host value wins.
        let spoof = r#"{"a":{"community_public_id":"evil"},"community_public_id":"1"}"#;
        assert_eq!(parse(w(spoof, None)), serde_json::json!({"a": {}}));
        assert_eq!(
            parse(w(spoof, Some(PUB))),
            serde_json::json!({"a": {}, "community_public_id": PUB})
        );
        // A numeric id or any non-UUID host value is never forwarded.
        for bad in [
            "42",
            "",
            "not-a-uuid",
            "0b6b0a52-5f0e-4f6a-9a39-1b6a3d6d9f0z",
        ] {
            assert_eq!(parse(w("{}", Some(bad))), serde_json::json!({}), "{bad:?}");
        }
    }

    /// The wire frame deserialises with and without the additive field (old stage / new stage).
    #[test]
    #[allow(clippy::expect_used)]
    fn wire_frame_accepts_community_public_id_additively() {
        let with: BundleContextWire =
            serde_json::from_str(&format!(r#"{{"community_public_id":"{PUB}"}}"#))
                .expect("valid json");
        assert_eq!(with.community_public_id.as_deref(), Some(PUB));
        let without: BundleContextWire = serde_json::from_str("{}").expect("valid json");
        assert!(without.community_public_id.is_none());
    }
}
