//! Durable, privacy-preserving local state.  SQLite is the single writer;
//! callers are serialized by a bounded mutex rather than an unbounded queue.
pub mod metrics;

use crate::{
    checkpoint,
    model::{ActiveCheckpoint, Checkpoint},
    store::metrics::{MetricEvent, StatsFilter, StatsReport},
};
use blake3::Hash;
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use std::{
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::Duration,
};

const SCHEMA_VERSION: i64 = 1;
const DEFAULT_RETENTION_DAYS: i64 = 90;
const PRUNE_BATCH: usize = 256;

#[derive(Debug, Clone)]
pub struct StoreOptions {
    pub retention_days: i64,
    pub busy_timeout: Duration,
}
impl Default for StoreOptions {
    fn default() -> Self {
        Self {
            retention_days: DEFAULT_RETENTION_DAYS,
            busy_timeout: Duration::from_secs(5),
        }
    }
}

/// Data accepted only after checkpoint validation has succeeded.
#[derive(Debug, Clone)]
pub struct CheckpointActivation {
    pub session_id: String,
    pub provider: String,
    pub model: String,
    pub generation: u64,
    pub created_at: i64,
    pub expires_at: i64,
    pub checkpoint: Checkpoint,
    /// Hash or opaque identifier of the provider operation that produced it.
    pub provenance: String,
}

#[derive(Clone)]
pub struct Store {
    conn: Arc<Mutex<Connection>>,
    install_key: [u8; 32],
    retention_days: i64,
}

impl Store {
    /// Opens a state database using the explicit installation-scoped key.
    pub fn open_with_key(path: &Path, install_key: [u8; 32]) -> Result<Self, String> {
        Self::open_with_options(path, install_key, StoreOptions::default())
    }

    pub fn open_with_options(
        path: &Path,
        install_key: [u8; 32],
        options: StoreOptions,
    ) -> Result<Self, String> {
        if options.retention_days < 0 {
            return Err("retention days must be non-negative".into());
        }
        let conn = Connection::open(path).map_err(|_| "persistence unavailable")?;
        configure(&conn, options.busy_timeout)?;
        migrate(&conn)?;
        Ok(Self {
            conn: Arc::new(Mutex::new(conn)),
            install_key,
            retention_days: options.retention_days,
        })
    }

    /// Compatibility constructor. Production callers must provision the adjacent
    /// 32-byte installation key during installation before opening the database.
    pub fn open(path: &Path) -> Result<Self, String> {
        let key_path = key_path(path);
        let key = std::fs::read(key_path).map_err(|_| "installation key unavailable")?;
        let key: [u8; 32] = key.try_into().map_err(|_| "installation key invalid")?;
        Self::open_with_key(path, key)
    }

    pub fn memory() -> Self {
        Self::memory_with_key([7; 32])
    }
    pub fn memory_with_key(install_key: [u8; 32]) -> Self {
        Self::open_with_key(Path::new(":memory:"), install_key).expect("in-memory sqlite must open")
    }

    pub fn session_hash(&self, session_id: &str) -> String {
        self.hash(session_id).to_hex().to_string()
    }

    /// Writes one event and both rollup dimensions atomically.
    pub fn record_usage(&self, event: MetricEvent) -> Result<(), String> {
        let event = event.normalized()?;
        self.write_event(event)
    }

    /// Atomically persists a validated checkpoint, its provenance, its checkpoint
    /// cost event, and the corresponding rollups.  An activatable value is never
    /// returned if any durable write failed.
    pub fn activate_checkpoint(
        &self,
        activation: CheckpointActivation,
        event: MetricEvent,
    ) -> Result<ActiveCheckpoint, String> {
        if activation.session_id.is_empty()
            || activation.provider.is_empty()
            || activation.model.is_empty()
            || activation.expires_at < activation.created_at
        {
            return Err("invalid checkpoint activation metadata".into());
        }
        let checkpoint_bytes = serde_json::to_vec(&activation.checkpoint)
            .map_err(|_| "checkpoint serialization failed")?;
        checkpoint::validate(&checkpoint_bytes, 256 * 1024, 16 * 1024)?;
        let mut event = event.normalized()?;
        event.session_id = Some(activation.session_id.clone());
        let session_hash = self.hash(&activation.session_id);
        let checkpoint_hash = blake3::hash(&checkpoint_bytes);
        let mut conn = self.conn.lock().map_err(|_| "persistence unavailable")?;
        let tx = conn
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(|_| "persistence busy")?;
        let changed = tx.execute("INSERT INTO checkpoints(session_hash,provider,model,generation,created_at,expires_at,checkpoint_json,checkpoint_hash,provenance) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9) ON CONFLICT(session_hash) DO UPDATE SET provider=excluded.provider,model=excluded.model,generation=excluded.generation,created_at=excluded.created_at,expires_at=excluded.expires_at,checkpoint_json=excluded.checkpoint_json,checkpoint_hash=excluded.checkpoint_hash,provenance=excluded.provenance WHERE excluded.generation > checkpoints.generation",
            params![session_hash.as_bytes(), activation.provider, activation.model, activation.generation as i64, activation.created_at, activation.expires_at, checkpoint_bytes, checkpoint_hash.as_bytes(), activation.provenance]).map_err(|_| "checkpoint persistence failed")?;
        if changed == 0 {
            let existing: Option<(i64, Vec<u8>)> = tx
                .query_row(
                    "SELECT generation,checkpoint_hash FROM checkpoints WHERE session_hash=?1",
                    params![session_hash.as_bytes()],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .optional()
                .map_err(|_| "checkpoint persistence failed")?;
            if matches!(existing, Some((generation, hash)) if generation == activation.generation as i64 && hash == checkpoint_hash.as_bytes())
            {
                return Ok(ActiveCheckpoint {
                    generation: activation.generation,
                    value: activation.checkpoint,
                });
            }
            return Err("stale checkpoint activation".into());
        }
        insert_event_and_rollups(&tx, &self.hash_for_event(&event), &event)?;
        tx.commit().map_err(|_| "checkpoint activation failed")?;
        Ok(ActiveCheckpoint {
            generation: activation.generation,
            value: activation.checkpoint,
        })
    }

    /// Restores only a non-expired validated checkpoint.  The plaintext session
    /// identifier is hashed before the read and never reaches SQLite.
    pub fn checkpoint_for_session(
        &self,
        session_id: &str,
        now: i64,
    ) -> Result<Option<ActiveCheckpoint>, String> {
        let hash = self.hash(session_id);
        let conn = self.conn.lock().map_err(|_| "persistence unavailable")?;
        let row: Option<(i64, Vec<u8>)> = conn.query_row("SELECT generation,checkpoint_json FROM checkpoints WHERE session_hash=?1 AND expires_at>=?2", params![hash.as_bytes(), now], |row| Ok((row.get(0)?, row.get(1)?))).optional().map_err(|_| "persistence read failed")?;
        row.map(|(generation, bytes)| {
            serde_json::from_slice::<Checkpoint>(&bytes)
                .map(|value| ActiveCheckpoint {
                    generation: generation as u64,
                    value,
                })
                .map_err(|_| "stored checkpoint corrupted".into())
        })
        .transpose()
    }

    /// Deletes at most one small batch; callers can run this opportunistically.
    pub fn prune_events(&self, now: i64) -> Result<usize, String> {
        let cutoff = now.saturating_sub(self.retention_days.saturating_mul(86_400));
        let conn = self.conn.lock().map_err(|_| "persistence unavailable")?;
        conn.execute("DELETE FROM metric_events WHERE id IN (SELECT id FROM metric_events WHERE timestamp < ?1 ORDER BY id LIMIT ?2)", params![cutoff, PRUNE_BATCH as i64]).map_err(|_| "retention prune failed".to_string())
    }

    pub fn stats(&self, filter: StatsFilter) -> Result<StatsReport, String> {
        let session_hash = filter.session.as_deref().map(|id| self.hash(id));
        let conn = self.conn.lock().map_err(|_| "persistence unavailable")?;
        let mut report = conn.query_row("SELECT count(*),coalesce(sum(input_tokens),0),coalesce(sum(output_tokens),0),coalesce(sum(cache_read_tokens),0),coalesce(sum(cache_write_tokens),0),coalesce(sum(avoided_tokens),0),coalesce(sum(checkpoint_cost),0),coalesce(sum(gross_savings),0),coalesce(sum(net_savings),0) FROM metric_events WHERE (?1 IS NULL OR timestamp >= ?1) AND (?2 IS NULL OR provider = ?2) AND (?3 IS NULL OR model = ?3) AND (?4 IS NULL OR session_hash = ?4)", params![filter.since(), filter.provider, filter.model, session_hash.as_ref().map(Hash::as_bytes)], |r| Ok(StatsReport { schema_version: 1, event_count: r.get::<_, i64>(0)? as usize, provider_reported_input_tokens: r.get(1)?, provider_reported_output_tokens: r.get(2)?, provider_reported_cache_read_tokens: r.get(3)?, provider_reported_cache_write_tokens: r.get(4)?, estimated_avoided_tokens: r.get(5)?, estimated_checkpoint_cost_micro_usd: r.get(6)?, estimated_gross_savings_micro_usd: r.get(7)?, estimated_net_savings_micro_usd: r.get(8)?, ..StatsReport::default() })).map_err(|_| "persistence read failed")?;
        let denominator = report.provider_reported_cache_read_tokens
            + report.provider_reported_cache_write_tokens;
        report.provider_reported_cache_hit_ratio = (denominator > 0)
            .then(|| report.provider_reported_cache_read_tokens as f64 / denominator as f64);
        let mut statement = conn.prepare("SELECT provider,model,count(*),sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),sum(cache_write_tokens),sum(net_savings) FROM metric_events WHERE (?1 IS NULL OR timestamp >= ?1) AND (?2 IS NULL OR provider = ?2) AND (?3 IS NULL OR model = ?3) AND (?4 IS NULL OR session_hash = ?4) GROUP BY provider,model ORDER BY provider,model").map_err(|_| "persistence read failed")?;
        report.provider_model = statement
            .query_map(
                params![
                    filter.since(),
                    filter.provider,
                    filter.model,
                    session_hash.as_ref().map(Hash::as_bytes)
                ],
                |r| {
                    Ok(crate::store::metrics::ProviderModelStats {
                        provider: r.get(0)?,
                        model: r.get(1)?,
                        event_count: r.get::<_, i64>(2)? as usize,
                        provider_reported_input_tokens: r.get(3)?,
                        provider_reported_output_tokens: r.get(4)?,
                        provider_reported_cache_read_tokens: r.get(5)?,
                        provider_reported_cache_write_tokens: r.get(6)?,
                        estimated_net_savings_micro_usd: r.get(7)?,
                    })
                },
            )
            .map_err(|_| "persistence read failed")?
            .collect::<Result<_, _>>()
            .map_err(|_| "persistence read failed")?;
        Ok(report)
    }

    fn write_event(&self, event: MetricEvent) -> Result<(), String> {
        let hash = self.hash_for_event(&event);
        let mut conn = self.conn.lock().map_err(|_| "persistence unavailable")?;
        let tx = conn
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(|_| "persistence busy")?;
        insert_event_and_rollups(&tx, &hash, &event)?;
        tx.commit().map_err(|_| "persistence write failed".into())
    }
    fn hash(&self, session_id: &str) -> Hash {
        blake3::keyed_hash(&self.install_key, session_id.as_bytes())
    }
    fn hash_for_event(&self, event: &MetricEvent) -> Hash {
        self.hash(event.session_id.as_deref().unwrap_or(""))
    }
}

fn key_path(db: &Path) -> PathBuf {
    PathBuf::from(format!("{}.key", db.display()))
}
fn configure(conn: &Connection, timeout: Duration) -> Result<(), String> {
    conn.busy_timeout(timeout)
        .map_err(|_| "persistence unavailable")?;
    conn.execute_batch(
        "PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA synchronous=NORMAL;",
    )
    .map_err(|_| "persistence unavailable".to_string())
}
fn migrate(conn: &Connection) -> Result<(), String> {
    let version: i64 = conn
        .query_row("PRAGMA user_version", [], |row| row.get(0))
        .map_err(|_| "persistence migration failed")?;
    if version > SCHEMA_VERSION {
        return Err("persistence schema is newer than this binary".into());
    }
    if version == 0 {
        let legacy_ledger = table_has_column(conn, "metric_events", "id")
            && !table_has_column(conn, "metric_events", "session_hash");
        // Everything, including copying and retiring the old ledger, is one
        // transaction. A crash therefore retries the migration safely.
        conn.execute_batch("BEGIN IMMEDIATE;")
            .map_err(|_| "persistence migration failed")?;
        if legacy_ledger {
            conn.execute_batch("ALTER TABLE metric_events RENAME TO metric_events_v0;")
                .map_err(|_| migration_rollback(conn))?;
        }
        conn.execute_batch("CREATE TABLE IF NOT EXISTS checkpoints(session_hash BLOB PRIMARY KEY NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, generation INTEGER NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, checkpoint_json BLOB NOT NULL, checkpoint_hash BLOB NOT NULL, provenance TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS metric_events(id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL, session_hash BLOB NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, event_kind TEXT NOT NULL, outcome TEXT NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, uncompacted_tokens INTEGER NOT NULL, forwarded_tokens INTEGER NOT NULL, avoided_tokens INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, gross_savings INTEGER NOT NULL, net_savings INTEGER NOT NULL, counting_method TEXT NOT NULL, pricing_profile TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS session_rollups(session_hash BLOB PRIMARY KEY NOT NULL, event_count INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, avoided_tokens INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, gross_savings INTEGER NOT NULL, net_savings INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS daily_rollups(day INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, event_count INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, avoided_tokens INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, gross_savings INTEGER NOT NULL, net_savings INTEGER NOT NULL, PRIMARY KEY(day,provider,model));
CREATE INDEX IF NOT EXISTS metric_events_time_idx ON metric_events(timestamp);
CREATE INDEX IF NOT EXISTS metric_events_session_idx ON metric_events(session_hash);
CREATE INDEX IF NOT EXISTS metric_events_provider_model_idx ON metric_events(provider,model);
 ").map_err(|_| migration_rollback(conn))?;
        if legacy_ledger {
            conn.execute_batch("INSERT INTO metric_events(timestamp,session_hash,provider,model,event_kind,outcome,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,uncompacted_tokens,forwarded_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings,counting_method,pricing_profile) SELECT timestamp,zeroblob(32),provider,model,'legacy','success',input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,0,0,avoided,checkpoint_cost,net+checkpoint_cost,net,'legacy','legacy' FROM metric_events_v0;
INSERT INTO session_rollups SELECT session_hash,count(*),sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),sum(cache_write_tokens),sum(avoided_tokens),sum(checkpoint_cost),sum(gross_savings),sum(net_savings) FROM metric_events GROUP BY session_hash;
INSERT INTO daily_rollups SELECT timestamp / 86400,provider,model,count(*),sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),sum(cache_write_tokens),sum(avoided_tokens),sum(checkpoint_cost),sum(gross_savings),sum(net_savings) FROM metric_events GROUP BY timestamp / 86400,provider,model;
DROP TABLE metric_events_v0;").map_err(|_| migration_rollback(conn))?;
        }
        conn.execute_batch("PRAGMA user_version=1; COMMIT;")
            .map_err(|_| migration_rollback(conn))?;
    }
    Ok(())
}
fn migration_rollback(conn: &Connection) -> String {
    let _ = conn.execute_batch("ROLLBACK;");
    "persistence migration failed".into()
}
fn table_has_column(conn: &Connection, table: &str, column: &str) -> bool {
    let query = format!("PRAGMA table_info({table})");
    let Ok(mut statement) = conn.prepare(&query) else {
        return false;
    };
    let Ok(columns) = statement.query_map([], |row| row.get::<_, String>(1)) else {
        return false;
    };
    columns.filter_map(Result::ok).any(|name| name == column)
}
fn insert_event_and_rollups(
    tx: &rusqlite::Transaction<'_>,
    hash: &Hash,
    event: &MetricEvent,
) -> Result<(), String> {
    let day = event.timestamp.div_euclid(86_400);
    tx.execute("INSERT INTO metric_events(timestamp,session_hash,provider,model,event_kind,outcome,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,uncompacted_tokens,forwarded_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings,counting_method,pricing_profile) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17,?18)", params![event.timestamp,hash.as_bytes(),event.provider,event.model,event.event_kind,event.outcome,event.input_tokens,event.output_tokens,event.cache_read_tokens,event.cache_write_tokens,event.estimated_uncompacted_input_tokens,event.estimated_forwarded_input_tokens,event.estimated_avoided_tokens,event.checkpoint_cost_micro_usd,event.estimated_gross_savings_micro_usd,event.estimated_net_savings_micro_usd,event.counting_method,event.pricing_profile_version]).map_err(|_| "persistence write failed")?;
    let values = params![
        hash.as_bytes(),
        event.input_tokens,
        event.output_tokens,
        event.cache_read_tokens,
        event.cache_write_tokens,
        event.estimated_avoided_tokens,
        event.checkpoint_cost_micro_usd,
        event.estimated_gross_savings_micro_usd,
        event.estimated_net_savings_micro_usd
    ];
    tx.execute("INSERT INTO session_rollups(session_hash,event_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings) VALUES(?1,1,?2,?3,?4,?5,?6,?7,?8,?9) ON CONFLICT(session_hash) DO UPDATE SET event_count=event_count+1,input_tokens=input_tokens+excluded.input_tokens,output_tokens=output_tokens+excluded.output_tokens,cache_read_tokens=cache_read_tokens+excluded.cache_read_tokens,cache_write_tokens=cache_write_tokens+excluded.cache_write_tokens,avoided_tokens=avoided_tokens+excluded.avoided_tokens,checkpoint_cost=checkpoint_cost+excluded.checkpoint_cost,gross_savings=gross_savings+excluded.gross_savings,net_savings=net_savings+excluded.net_savings", values).map_err(|_| "rollup write failed")?;
    tx.execute("INSERT INTO daily_rollups(day,provider,model,event_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings) VALUES(?1,?2,?3,1,?4,?5,?6,?7,?8,?9,?10,?11) ON CONFLICT(day,provider,model) DO UPDATE SET event_count=event_count+1,input_tokens=input_tokens+excluded.input_tokens,output_tokens=output_tokens+excluded.output_tokens,cache_read_tokens=cache_read_tokens+excluded.cache_read_tokens,cache_write_tokens=cache_write_tokens+excluded.cache_write_tokens,avoided_tokens=avoided_tokens+excluded.avoided_tokens,checkpoint_cost=checkpoint_cost+excluded.checkpoint_cost,gross_savings=gross_savings+excluded.gross_savings,net_savings=net_savings+excluded.net_savings", params![day,event.provider,event.model,event.input_tokens,event.output_tokens,event.cache_read_tokens,event.cache_write_tokens,event.estimated_avoided_tokens,event.checkpoint_cost_micro_usd,event.estimated_gross_savings_micro_usd,event.estimated_net_savings_micro_usd]).map_err(|_| "rollup write failed")?;
    Ok(())
}
