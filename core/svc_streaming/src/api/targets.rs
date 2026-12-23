//! Retired `streaming_targets` REST surface -- every route answers **410 Gone** (owner decision
//! Q5, 2026-12-03).
//!
//! Relay destinations are owner-entered in hub-api (`/api/v1/admin/<community>/streams/
//! destinations`) and stored sealed per tenant in `streaming_destinations`; svc-streaming reads
//! them at relay start (`crate::relay_keys`) and no longer reads `streaming_targets` at all (the
//! table is dropped in v3.1). The routes stay mounted so an old client gets an explicit,
//! documented 410 instead of a misleading 404, and so nothing can write a target the relay
//! would silently ignore. No auth, DB or tenant work happens: the answer is the same for
//! everyone and carries no data.

use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;

/// Machine-readable reason in the 410 body.
pub const GONE_CODE: &str = "streaming_targets_retired";
/// Human-readable pointer to the replacement surface.
pub const GONE_MESSAGE: &str = "streaming targets are retired; manage relay destinations via hub-api /api/v1/admin/{community}/streams/destinations";

fn gone() -> Response {
    (
        StatusCode::GONE,
        Json(serde_json::json!({
            "status": "error",
            "error": { "code": GONE_CODE, "message": GONE_MESSAGE },
        })),
    )
        .into_response()
}

/// `GET .../configs/{config_id}/targets` -- retired.
#[utoipa::path(
    get,
    path = "/communities/{community_id}/streaming/configs/{config_id}/targets",
    params(
        ("community_id" = i32, Path, description = "Community ID"),
        ("config_id" = i32, Path, description = "Stream config ID"),
    ),
    responses((status = 410, description = "Retired: use hub-api relay destinations")),
    tag = "streaming"
)]
pub async fn list_targets() -> Response {
    gone()
}

/// `POST .../configs/{config_id}/targets` -- retired.
#[utoipa::path(
    post,
    path = "/communities/{community_id}/streaming/configs/{config_id}/targets",
    params(
        ("community_id" = i32, Path, description = "Community ID"),
        ("config_id" = i32, Path, description = "Stream config ID"),
    ),
    responses((status = 410, description = "Retired: use hub-api relay destinations")),
    tag = "streaming"
)]
pub async fn add_target() -> Response {
    gone()
}

/// `DELETE /communities/{community_id}/streaming/targets/{target_id}` -- retired.
#[utoipa::path(
    delete,
    path = "/communities/{community_id}/streaming/targets/{target_id}",
    params(
        ("community_id" = i32, Path, description = "Community ID"),
        ("target_id" = i32, Path, description = "Forward target ID"),
    ),
    responses((status = 410, description = "Retired: use hub-api relay destinations")),
    tag = "streaming"
)]
pub async fn remove_target() -> Response {
    gone()
}

#[cfg(test)]
mod tests {
    use super::*;
    use http_body_util::BodyExt as _;

    #[tokio::test]
    async fn every_retired_route_answers_410_with_a_pointer() {
        for resp in [
            list_targets().await,
            add_target().await,
            remove_target().await,
        ] {
            assert_eq!(resp.status(), StatusCode::GONE);
            let body = resp
                .into_body()
                .collect()
                .await
                .unwrap_or_else(|e| panic!("{e}"))
                .to_bytes();
            let v: serde_json::Value =
                serde_json::from_slice(&body).unwrap_or_else(|e| panic!("{e}"));
            assert_eq!(v["error"]["code"], GONE_CODE);
        }
    }
}
