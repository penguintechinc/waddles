//! SeaORM entity for `streaming_destinations` (alembic 0077 + 0146) -- owned and written by
//! hub-api; svc-streaming READS it (grant: SELECT, plus UPDATE on `last_result_code` /
//! `last_checked_at` only, `config/postgres/service-roles.yaml`).
//!
//! `rtmp_url_enc` / `stream_key_enc` are sealed: `seal_format = 2` rows are base64 envelopes
//! under the tenant `stream-relay` key (`crate::relay_keys`); `seal_format = 1` rows are the
//! legacy platform-key seal this service can never open and refuses loudly. The entity derives
//! `Debug` only over ciphertext, never plaintext.

use sea_orm::entity::prelude::*;
use sea_orm::{ConnectionTrait, DatabaseConnection, DbBackend, Statement};

/// `seal_format` int enum: legacy platform-key seal (hub-api only).
pub const SEAL_FORMAT_LEGACY: i16 = 1;
/// `seal_format` int enum: per-tenant `stream-relay` envelope.
pub const SEAL_FORMAT_TENANT: i16 = 2;

/// One owner-entered relay destination row (only the columns svc-streaming needs).
#[derive(Clone, Debug, PartialEq, Eq, DeriveEntityModel)]
#[sea_orm(table_name = "streaming_destinations")]
pub struct Model {
    #[sea_orm(primary_key)]
    pub id: i32,
    pub public_id: String,
    pub config_id: i32,
    pub rtmp_url_enc: String,
    pub stream_key_enc: String,
    pub enabled: bool,
    pub force_cut: bool,
    pub seal_format: i16,
    pub dek_version: Option<i32>,
    pub platform_code: Option<i16>,
    pub last_result_code: Option<i16>,
}

#[derive(Copy, Clone, Debug, EnumIter, DeriveRelation)]
pub enum Relation {}

impl ActiveModelBehavior for ActiveModel {}

/// Writes the relay health columns for one destination (the only UPDATE svc-streaming is
/// granted). `last_checked_at` is stamped by the database clock.
pub async fn record_result(
    db: &DatabaseConnection,
    destination_id: i32,
    result_code: i16,
) -> Result<(), DbErr> {
    let backend = db.get_database_backend();
    let sql = match backend {
        DbBackend::Postgres => {
            "UPDATE streaming_destinations SET last_result_code = $1, \
             last_checked_at = CURRENT_TIMESTAMP WHERE id = $2"
        }
        _ => {
            "UPDATE streaming_destinations SET last_result_code = ?, \
             last_checked_at = CURRENT_TIMESTAMP WHERE id = ?"
        }
    };
    db.execute_raw(Statement::from_sql_and_values(
        backend,
        sql,
        [result_code.into(), destination_id.into()],
    ))
    .await
    .map(|_| ())
}
