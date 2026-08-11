//! Durable, privacy-preserving local state.
//!
//! A dedicated thread owns SQLite writes. Reads use independent read-only
//! connections, so WAL readers never contend on the writer queue.
pub mod metrics;

use crate::{
    checkpoint,
    model::{ActiveCheckpoint, Checkpoint, SourceLineage},
    store::metrics::{
        BackgroundOutcome, CheckpointOutcome, MetricEvent, ProviderModelStats, SessionStats,
        StatsFilter, StatsReport,
    },
};
use blake3::Hash;
use rusqlite::{Connection, OpenFlags, OptionalExtension, TransactionBehavior, params};
use std::{
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, Ordering},
        mpsc::{self, SyncSender},
    },
    time::Duration,
};

const SCHEMA_VERSION: i64 = 5;
const DEFAULT_RETENTION_DAYS: i64 = 90;
const DEFAULT_QUEUE_CAPACITY: usize = 128;
const PRUNE_BATCH: usize = 256;
// SQLite integer division truncates toward zero; Unix days must floor negative timestamps.
const UTC_DAY_SQL: &str = "timestamp / 86400 - (timestamp < 0 AND timestamp % 86400 != 0)";
static MEMORY_DATABASE: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Clone)]
pub struct StoreOptions {
    pub retention_days: i64,
    pub busy_timeout: Duration,
    pub writer_queue_capacity: usize,
}
impl Default for StoreOptions {
    fn default() -> Self {
        Self {
            retention_days: DEFAULT_RETENTION_DAYS,
            busy_timeout: Duration::from_secs(5),
            writer_queue_capacity: DEFAULT_QUEUE_CAPACITY,
        }
    }
}

#[derive(Debug, Clone)]
pub struct CheckpointActivation {
    pub session_id: String,
    pub provider: String,
    pub model: String,
    pub generation: u64,
    pub created_at: i64,
    pub expires_at: i64,
    pub checkpoint: Checkpoint,
    pub source_lineage: SourceLineage,
    pub provenance: String,
}

/// The immutable identity of the request that is allowed to recover a checkpoint.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CheckpointRecoveryRequest {
    pub session_id: String,
    pub provider: String,
    pub model: String,
    pub now: i64,
}

/// A checkpoint returned only after its durable bytes and request provenance match.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecoveredCheckpoint {
    pub checkpoint: ActiveCheckpoint,
    pub provider: String,
    pub model: String,
    pub provenance: String,
}
type StoredCheckpoint = (
    String,
    String,
    Vec<u8>,
    Vec<u8>,
    Vec<u8>,
    Vec<u8>,
    i64,
    String,
);
type ExistingCheckpoint = (Vec<u8>, Vec<u8>, Vec<u8>, i64);

enum Command {
    Record(Box<MetricEvent>, mpsc::Sender<Result<(), String>>),
    Activate(Box<ActivationCommand>),
    InvalidateCheckpoint {
        session_hash: Hash,
        provider: String,
        model: String,
        reply: mpsc::Sender<Result<usize, String>>,
    },
    Prune(i64, mpsc::Sender<Result<usize, String>>),
    Probe(mpsc::Sender<Result<(), String>>),
    Close(mpsc::Sender<()>),
}

struct ActivationCommand {
    activation: CheckpointActivation,
    event: Option<MetricEvent>,
    bytes: Vec<u8>,
    checkpoint_hash: Hash,
    reply: mpsc::Sender<Result<ActiveCheckpoint, String>>,
}

#[derive(Clone)]
pub struct Store {
    writer: SyncSender<Command>,
    database: String,
    uri: bool,
    install_key: [u8; 32],
    busy_timeout: Duration,
    #[cfg(feature = "test-hooks")]
    fail_writer_commands: std::sync::Arc<std::sync::atomic::AtomicU64>,
}

impl Store {
    pub fn open_with_key(path: &Path, install_key: [u8; 32]) -> Result<Self, String> {
        Self::open_with_options(path, install_key, StoreOptions::default())
    }

    pub fn open_with_options(
        path: &Path,
        install_key: [u8; 32],
        options: StoreOptions,
    ) -> Result<Self, String> {
        if options.retention_days < 0 || options.writer_queue_capacity == 0 {
            return Err("invalid store options".into());
        }
        let (database, uri) = if path == Path::new(":memory:") {
            (
                format!(
                    "file:cash-burst-memory-{}?mode=memory&cache=shared",
                    MEMORY_DATABASE.fetch_add(1, Ordering::Relaxed)
                ),
                true,
            )
        } else {
            (path.to_string_lossy().into_owned(), false)
        };
        let conn = open_writer(&database, uri)?;
        configure(&conn, options.busy_timeout)?;
        migrate(&conn)?;
        let (writer, receiver) = mpsc::sync_channel(options.writer_queue_capacity);
        let retention_days = options.retention_days;
        #[cfg(feature = "test-hooks")]
        let fail_writer_commands = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
        #[cfg(feature = "test-hooks")]
        let writer_failures = fail_writer_commands.clone();
        std::thread::Builder::new()
            .name("cash-burst-store".into())
            .spawn(move || {
                writer_loop(
                    conn,
                    receiver,
                    install_key,
                    retention_days,
                    #[cfg(feature = "test-hooks")]
                    writer_failures,
                )
            })
            .map_err(|_| "persistence unavailable")?;
        Ok(Self {
            writer,
            database,
            uri,
            install_key,
            busy_timeout: options.busy_timeout,
            #[cfg(feature = "test-hooks")]
            fail_writer_commands,
        })
    }

    pub fn open(path: &Path) -> Result<Self, String> {
        let key: [u8; 32] = std::fs::read(key_path(path))
            .map_err(|_| "installation key unavailable")?
            .try_into()
            .map_err(|_| "installation key invalid")?;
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

    pub fn record_usage(&self, event: MetricEvent) -> Result<(), String> {
        let event = event.normalized()?;
        self.call(|reply| Command::Record(Box::new(event), reply))
    }
    pub async fn record_usage_async(&self, event: MetricEvent) -> Result<(), String> {
        let store = self.clone();
        tokio::task::spawn_blocking(move || store.record_usage(event))
            .await
            .map_err(|_| "persistence writer closed")?
    }

    pub fn activate_checkpoint(
        &self,
        activation: CheckpointActivation,
        mut event: MetricEvent,
    ) -> Result<ActiveCheckpoint, String> {
        if activation.session_id.is_empty()
            || activation.provider.is_empty()
            || activation.model.is_empty()
            || activation.provenance.is_empty()
            || activation.expires_at < activation.created_at
            || activation.source_lineage.item_count == 0
        {
            return Err("invalid checkpoint activation metadata".into());
        }
        let checkpoint_bytes = serde_json::to_vec(&activation.checkpoint)
            .map_err(|_| "checkpoint serialization failed")?;
        checkpoint::validate(&checkpoint_bytes, 256 * 1024, 16 * 1024)?;
        event = event.normalized()?;
        event.session_id = Some(activation.session_id.clone());
        event.event_kind = "checkpoint".into();
        self.call(|reply| {
            let checkpoint_hash =
                checkpoint_integrity(&checkpoint_bytes, &activation.source_lineage);
            Command::Activate(Box::new(ActivationCommand {
                activation,
                event: Some(event),
                bytes: checkpoint_bytes.clone(),
                checkpoint_hash,
                reply,
            }))
        })
    }
    /// Async callers can await persistence without blocking a Tokio worker.
    pub async fn activate_checkpoint_async(
        &self,
        activation: CheckpointActivation,
        event: MetricEvent,
    ) -> Result<ActiveCheckpoint, String> {
        let store = self.clone();
        tokio::task::spawn_blocking(move || store.activate_checkpoint(activation, event))
            .await
            .map_err(|_| "persistence writer closed")?
    }

    /// Persist a validated checkpoint without creating another usage-ledger
    /// row. Foreground native compaction is accounted by its ordinary request
    /// event; a second event would double-count tokens and cost.
    pub async fn activate_checkpoint_without_event(
        &self,
        activation: CheckpointActivation,
    ) -> Result<ActiveCheckpoint, String> {
        let store = self.clone();
        tokio::task::spawn_blocking(move || {
            store.activate_checkpoint_without_event_sync(activation)
        })
        .await
        .map_err(|_| "persistence writer closed")?
    }

    /// Remove a checkpoint after a sensitive request has extended or replaced
    /// its source transcript.  This is a durable safety boundary: clearing
    /// only volatile session state would allow the old opaque checkpoint to
    /// reappear after a daemon restart.
    pub async fn invalidate_checkpoint(
        &self,
        session_id: &str,
        provider: &str,
        model: &str,
    ) -> Result<usize, String> {
        if session_id.is_empty() || provider.is_empty() || model.is_empty() {
            return Err("invalid checkpoint invalidation request".into());
        }
        let store = self.clone();
        let session_id = session_id.to_owned();
        let provider = provider.to_owned();
        let model = model.to_owned();
        tokio::task::spawn_blocking(move || {
            store.invalidate_checkpoint_sync(&session_id, &provider, &model)
        })
        .await
        .map_err(|_| "persistence writer closed")?
    }

    pub fn invalidate_checkpoint_sync(
        &self,
        session_id: &str,
        provider: &str,
        model: &str,
    ) -> Result<usize, String> {
        if session_id.is_empty() || provider.is_empty() || model.is_empty() {
            return Err("invalid checkpoint invalidation request".into());
        }
        let session_hash = self.hash(session_id);
        self.call(|reply| Command::InvalidateCheckpoint {
            session_hash,
            provider: provider.to_owned(),
            model: model.to_owned(),
            reply,
        })
    }

    pub fn activate_checkpoint_without_event_sync(
        &self,
        activation: CheckpointActivation,
    ) -> Result<ActiveCheckpoint, String> {
        if activation.session_id.is_empty()
            || activation.provider.is_empty()
            || activation.model.is_empty()
            || activation.provenance.is_empty()
            || activation.expires_at < activation.created_at
            || activation.source_lineage.item_count == 0
        {
            return Err("invalid checkpoint activation metadata".into());
        }
        let checkpoint_bytes = serde_json::to_vec(&activation.checkpoint)
            .map_err(|_| "checkpoint serialization failed")?;
        checkpoint::validate(&checkpoint_bytes, 256 * 1024, 16 * 1024)?;
        self.call(|reply| {
            let checkpoint_hash =
                checkpoint_integrity(&checkpoint_bytes, &activation.source_lineage);
            Command::Activate(Box::new(ActivationCommand {
                activation,
                event: None,
                bytes: checkpoint_bytes,
                checkpoint_hash,
                reply,
            }))
        })
    }

    pub fn recover_checkpoint(
        &self,
        request: CheckpointRecoveryRequest,
    ) -> Result<Option<RecoveredCheckpoint>, String> {
        if request.session_id.is_empty() || request.provider.is_empty() || request.model.is_empty()
        {
            return Err("invalid checkpoint recovery request".into());
        }
        let hash = self.hash(&request.session_id);
        let conn = self.read_connection()?;
        let row: Option<StoredCheckpoint> = conn
            .query_row(
                "SELECT provider,model,generation,checkpoint_json,checkpoint_hash,source_hash,source_items,provenance FROM checkpoints WHERE session_hash=?1 AND expires_at>=?2",
                params![hash.as_bytes(), request.now],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?, row.get(6)?, row.get(7)?)),
            )
            .optional()
            .map_err(|_| "persistence read failed")?;
        row.map(
            |(
                provider,
                model,
                generation,
                bytes,
                stored_hash,
                source_hash,
                source_items,
                provenance,
            )| {
                if provider != request.provider || model != request.model {
                    return Err("stored checkpoint provider/model mismatch".into());
                }
                let generation: [u8; 8] = generation
                    .try_into()
                    .map_err(|_| "stored checkpoint corrupted")?;
                let value = checkpoint::validate(&bytes, 256 * 1024, 16 * 1024)
                    .map_err(|_| "stored checkpoint corrupted".to_owned())?;
                if provenance.is_empty()
                    || stored_hash.len() != blake3::OUT_LEN
                    || source_hash.len() != blake3::OUT_LEN
                    || source_items <= 0
                {
                    return Err("stored checkpoint integrity invalid".into());
                }
                let source_digest: [u8; blake3::OUT_LEN] = source_hash
                    .try_into()
                    .map_err(|_| "stored checkpoint integrity invalid")?;
                let source_items = usize::try_from(source_items)
                    .map_err(|_| "stored checkpoint integrity invalid")?;
                let source_lineage = SourceLineage {
                    digest: source_digest,
                    item_count: source_items,
                };
                if stored_hash.as_slice()
                    != checkpoint_integrity(&bytes, &source_lineage).as_bytes()
                {
                    return Err("stored checkpoint integrity invalid".into());
                }
                Ok(RecoveredCheckpoint {
                    checkpoint: ActiveCheckpoint {
                        generation: u64::from_be_bytes(generation),
                        value,
                        source_lineage,
                    },
                    provider,
                    model,
                    provenance,
                })
            },
        )
        .transpose()
    }

    /// Kept only to fail closed for callers that have not supplied request identity.
    pub fn checkpoint_for_session(
        &self,
        _session_id: &str,
        _now: i64,
    ) -> Result<Option<ActiveCheckpoint>, String> {
        Err("request-scoped checkpoint recovery required".into())
    }

    pub fn prune_events(&self, now: i64) -> Result<usize, String> {
        self.call(|reply| Command::Prune(now, reply))
    }
    pub fn stats(&self, filter: StatsFilter) -> Result<StatsReport, String> {
        read_stats(
            &self.read_connection()?,
            &filter,
            filter.session.as_deref().map(|id| self.hash(id)),
        )
    }
    pub fn close_writer(&self) -> Result<(), String> {
        let (reply, done) = mpsc::channel();
        match self.writer.try_send(Command::Close(reply)) {
            Ok(()) => done.recv().map_err(|_| "persistence writer closed".into()),
            Err(mpsc::TrySendError::Full(_)) => Err("persistence queue saturated".into()),
            Err(mpsc::TrySendError::Disconnected(_)) => Err("persistence writer closed".into()),
        }
    }
    /// Writer-only health probe.  Read connections must never clear a
    /// degraded writer state because WAL reads can succeed after writes fail.
    pub fn writer_probe(&self) -> Result<(), String> {
        self.call(Command::Probe)
    }
    pub async fn writer_probe_async(&self) -> Result<(), String> {
        let store = self.clone();
        tokio::task::spawn_blocking(move || store.writer_probe())
            .await
            .map_err(|_| "persistence writer closed")?
    }
    #[cfg(feature = "test-hooks")]
    pub fn fail_next_writer_commands_for_test(&self, count: u64) {
        self.fail_writer_commands.store(count, Ordering::Release);
    }

    fn read_connection(&self) -> Result<Connection, String> {
        let flags = OpenFlags::SQLITE_OPEN_READ_ONLY
            | if self.uri {
                OpenFlags::SQLITE_OPEN_URI
            } else {
                OpenFlags::empty()
            };
        let conn = Connection::open_with_flags(&self.database, flags)
            .map_err(|_| "persistence read failed")?;
        conn.busy_timeout(self.busy_timeout)
            .map_err(|_| "persistence read failed")?;
        Ok(conn)
    }
    fn call<T>(
        &self,
        make: impl FnOnce(mpsc::Sender<Result<T, String>>) -> Command,
    ) -> Result<T, String> {
        let (reply, result) = mpsc::channel();
        match self.writer.try_send(make(reply)) {
            Ok(()) => result.recv().map_err(|_| "persistence writer closed")?,
            Err(mpsc::TrySendError::Full(_)) => Err("persistence queue saturated".into()),
            Err(mpsc::TrySendError::Disconnected(_)) => Err("persistence writer closed".into()),
        }
    }
    fn hash(&self, session_id: &str) -> Hash {
        blake3::keyed_hash(&self.install_key, session_id.as_bytes())
    }
}

fn checkpoint_integrity(bytes: &[u8], source_lineage: &SourceLineage) -> Hash {
    let mut hasher = blake3::Hasher::new();
    hasher.update(b"cash-burst/checkpoint-integrity/v1\0");
    hasher.update(source_lineage.digest.as_slice());
    hasher.update(
        &u64::try_from(source_lineage.item_count)
            .unwrap_or(u64::MAX)
            .to_be_bytes(),
    );
    hasher.update(bytes);
    hasher.finalize()
}

fn writer_loop(
    mut conn: Connection,
    receiver: mpsc::Receiver<Command>,
    key: [u8; 32],
    retention_days: i64,
    #[cfg(feature = "test-hooks")] fail_writer_commands: std::sync::Arc<
        std::sync::atomic::AtomicU64,
    >,
) {
    while let Ok(command) = receiver.recv() {
        #[cfg(feature = "test-hooks")]
        let injected_failure = fail_writer_commands
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| n.checked_sub(1))
            .is_ok();
        #[cfg(not(feature = "test-hooks"))]
        let injected_failure = false;
        match command {
            Command::Record(event, reply) => {
                if injected_failure {
                    let _ = reply.send(Err("injected persistence failure".into()));
                    continue;
                }
                let hash =
                    blake3::keyed_hash(&key, event.session_id.as_deref().unwrap_or("").as_bytes());
                let _ = reply.send(write_event(&mut conn, &hash, &event));
            }
            Command::Activate(command) => {
                let ActivationCommand {
                    activation,
                    event,
                    bytes,
                    checkpoint_hash,
                    reply,
                } = *command;
                let hash = blake3::keyed_hash(&key, activation.session_id.as_bytes());
                let _ = reply.send(if injected_failure {
                    Err("injected persistence failure".into())
                } else {
                    write_activation(&mut conn, activation, event, hash, bytes, checkpoint_hash)
                });
            }
            Command::InvalidateCheckpoint {
                session_hash,
                provider,
                model,
                reply,
            } => {
                let _ = reply.send(if injected_failure {
                    Err("injected persistence failure".into())
                } else {
                    invalidate_checkpoint(&mut conn, &session_hash, &provider, &model)
                });
            }
            Command::Prune(now, reply) => {
                let cutoff = now.saturating_sub(retention_days.saturating_mul(86_400));
                let _ = reply.send(prune_events(&mut conn, cutoff, now));
            }
            Command::Probe(reply) => {
                let result = if injected_failure {
                    Err("injected persistence failure".into())
                } else {
                    conn.transaction_with_behavior(TransactionBehavior::Immediate)
                        .map_err(|_| "persistence writer unavailable".to_owned())
                        .and_then(|tx| {
                            tx.commit()
                                .map_err(|_| "persistence writer unavailable".to_owned())
                        })
                };
                let _ = reply.send(result);
            }
            Command::Close(reply) => {
                let _ = reply.send(());
                break;
            }
        }
    }
}

fn invalidate_checkpoint(
    conn: &mut Connection,
    session_hash: &Hash,
    provider: &str,
    model: &str,
) -> Result<usize, String> {
    let tx = conn
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(|_| "checkpoint invalidation failed")?;
    let changed = tx
        .execute(
            "DELETE FROM checkpoints WHERE session_hash=?1 AND provider=?2 AND model=?3",
            params![session_hash.as_bytes(), provider, model],
        )
        .map_err(|_| "checkpoint invalidation failed")?;
    tx.commit().map_err(|_| "checkpoint invalidation failed")?;
    Ok(changed)
}

fn prune_events(conn: &mut Connection, cutoff: i64, now: i64) -> Result<usize, String> {
    let tx = conn
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(|_| "retention prune failed")?;
    tx.execute(
        "DELETE FROM checkpoints WHERE expires_at < ?1",
        params![now],
    )
    .map_err(|_| "retention prune failed")?;
    let batch = "SELECT id FROM metric_events WHERE timestamp < ?1 ORDER BY id LIMIT ?2";
    tx.execute(
        &format!(
            "INSERT OR IGNORE INTO archived_rollup_groups(day,provider,model) \
             SELECT DISTINCT {UTC_DAY_SQL},provider,model FROM metric_events WHERE id IN ({batch})"
        ),
        params![cutoff, PRUNE_BATCH as i64],
    )
    .map_err(|_| "retention prune failed")?;
    let deleted = tx
        .execute(
            &format!("DELETE FROM metric_events WHERE id IN ({batch})"),
            params![cutoff, PRUNE_BATCH as i64],
        )
        .map_err(|_| "retention prune failed")?;
    tx.commit().map_err(|_| "retention prune failed")?;
    Ok(deleted)
}

fn write_event(conn: &mut Connection, hash: &Hash, event: &MetricEvent) -> Result<(), String> {
    let tx = conn
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(|_| "persistence busy")?;
    // A successful foreground ledger write also bounds durable checkpoint
    // storage. Expired summaries are never needed for accounting rollups.
    tx.execute(
        "DELETE FROM checkpoints WHERE expires_at < ?1",
        params![event.timestamp],
    )
    .map_err(|_| "persistence write failed")?;
    insert_event_and_rollups(&tx, hash, event)?;
    tx.commit().map_err(|_| "persistence write failed".into())
}
fn write_activation(
    conn: &mut Connection,
    activation: CheckpointActivation,
    event: Option<MetricEvent>,
    hash: Hash,
    bytes: Vec<u8>,
    checkpoint_hash: Hash,
) -> Result<ActiveCheckpoint, String> {
    let tx = conn
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(|_| "persistence busy")?;
    let generation = activation.generation.to_be_bytes();
    let source_items = i64::try_from(activation.source_lineage.item_count)
        .map_err(|_| "checkpoint source lineage too large")?;
    let changed = tx.execute("INSERT INTO checkpoints(session_hash,provider,model,generation,created_at,expires_at,checkpoint_json,checkpoint_hash,source_hash,source_items,provenance) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11) ON CONFLICT(session_hash) DO UPDATE SET provider=excluded.provider,model=excluded.model,generation=excluded.generation,created_at=excluded.created_at,expires_at=excluded.expires_at,checkpoint_json=excluded.checkpoint_json,checkpoint_hash=excluded.checkpoint_hash,source_hash=excluded.source_hash,source_items=excluded.source_items,provenance=excluded.provenance WHERE excluded.generation > checkpoints.generation", params![hash.as_bytes(), activation.provider, activation.model, generation.as_slice(), activation.created_at, activation.expires_at, bytes, checkpoint_hash.as_bytes(), activation.source_lineage.digest.as_slice(), source_items, activation.provenance]).map_err(|_| "checkpoint persistence failed")?;
    if changed == 0 {
        let existing: Option<ExistingCheckpoint> = tx
            .query_row(
                "SELECT generation,checkpoint_hash,source_hash,source_items FROM checkpoints WHERE session_hash=?1",
                params![hash.as_bytes()],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .optional()
            .map_err(|_| "checkpoint persistence failed")?;
        if matches!(existing, Some((ref existing_generation, ref existing_hash, ref existing_source, existing_items)) if existing_generation == &generation && existing_hash == checkpoint_hash.as_bytes() && existing_source == activation.source_lineage.digest.as_slice() && existing_items == source_items)
        {
            return Ok(ActiveCheckpoint {
                generation: activation.generation,
                value: activation.checkpoint,
                source_lineage: activation.source_lineage,
            });
        }
        return Err("stale checkpoint activation".into());
    }
    if let Some(event) = event {
        insert_event_and_rollups(&tx, &hash, &event)?;
    }
    tx.commit().map_err(|_| "checkpoint activation failed")?;
    Ok(ActiveCheckpoint {
        generation: activation.generation,
        value: activation.checkpoint,
        source_lineage: activation.source_lineage,
    })
}

/// The installation key is state-directory scoped, not database-name scoped.
/// Keeping this public lets installation and diagnostics use the same invariant.
pub fn key_path(db: &Path) -> PathBuf {
    db.parent()
        .unwrap_or_else(|| Path::new("."))
        .join("install.key")
}
fn open_writer(database: &str, uri: bool) -> Result<Connection, String> {
    Connection::open_with_flags(
        database,
        OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_CREATE
            | if uri {
                OpenFlags::SQLITE_OPEN_URI
            } else {
                OpenFlags::empty()
            },
    )
    .map_err(|_| "persistence unavailable".into())
}
fn configure(conn: &Connection, timeout: Duration) -> Result<(), String> {
    conn.busy_timeout(timeout)
        .map_err(|_| "persistence unavailable")?;
    conn.execute_batch(
        "PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA synchronous=NORMAL;",
    )
    .map_err(|_| "persistence unavailable".into())
}
fn migrate(conn: &Connection) -> Result<(), String> {
    let version: i64 = conn
        .query_row("PRAGMA user_version", [], |row| row.get(0))
        .map_err(|_| "persistence migration failed")?;
    if version > SCHEMA_VERSION {
        return Err("persistence schema is newer than this binary".into());
    }
    let legacy_ledger = version == 0
        && table_has_column(conn, "metric_events", "id")
        && !table_has_column(conn, "metric_events", "session_hash");
    conn.execute_batch("BEGIN IMMEDIATE;")
        .map_err(|_| "persistence migration failed")?;
    let result = (|| {
        if version == 0 {
            if legacy_ledger {
                conn.execute_batch("ALTER TABLE metric_events RENAME TO metric_events_v0;")
                    .map_err(|_| "persistence migration failed")?;
            }
            conn.execute_batch("CREATE TABLE IF NOT EXISTS checkpoints(session_hash BLOB PRIMARY KEY NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, generation BLOB NOT NULL CHECK(length(generation)=8), created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, checkpoint_json BLOB NOT NULL, checkpoint_hash BLOB NOT NULL, source_hash BLOB NOT NULL CHECK(length(source_hash)=32), source_items INTEGER NOT NULL CHECK(source_items>0), provenance TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS metric_events(id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL, session_hash BLOB NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, event_kind TEXT NOT NULL, outcome TEXT NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, uncompacted_tokens INTEGER NOT NULL, forwarded_tokens INTEGER NOT NULL, avoided_tokens INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, gross_savings INTEGER NOT NULL, net_savings INTEGER NOT NULL, counting_method TEXT NOT NULL, pricing_profile TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS session_rollups(session_hash BLOB PRIMARY KEY NOT NULL, event_count INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, avoided_tokens INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, gross_savings INTEGER NOT NULL, net_savings INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS daily_rollups(day INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, event_kind TEXT NOT NULL, outcome TEXT NOT NULL, event_count INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, avoided_tokens INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, gross_savings INTEGER NOT NULL, net_savings INTEGER NOT NULL, PRIMARY KEY(day,provider,model,event_kind,outcome));
CREATE TABLE IF NOT EXISTS archived_rollup_groups(day INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, PRIMARY KEY(day,provider,model));
CREATE INDEX IF NOT EXISTS metric_events_time_idx ON metric_events(timestamp);
CREATE INDEX IF NOT EXISTS metric_events_session_idx ON metric_events(session_hash);
CREATE INDEX IF NOT EXISTS metric_events_provider_model_idx ON metric_events(provider,model);").map_err(|_| "persistence migration failed")?;
            if legacy_ledger {
                conn.execute_batch(&format!("INSERT INTO metric_events(timestamp,session_hash,provider,model,event_kind,outcome,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,uncompacted_tokens,forwarded_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings,counting_method,pricing_profile) SELECT timestamp,zeroblob(32),provider,model,'legacy','success',input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,0,0,avoided,checkpoint_cost,net+checkpoint_cost,net,'legacy','legacy' FROM metric_events_v0; INSERT INTO session_rollups SELECT session_hash,count(*),sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),sum(cache_write_tokens),sum(avoided_tokens),sum(checkpoint_cost),sum(gross_savings),sum(net_savings) FROM metric_events GROUP BY session_hash; INSERT INTO daily_rollups SELECT {UTC_DAY_SQL},provider,model,event_kind,outcome,count(*),sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),sum(cache_write_tokens),sum(avoided_tokens),sum(checkpoint_cost),sum(gross_savings),sum(net_savings) FROM metric_events GROUP BY {UTC_DAY_SQL},provider,model,event_kind,outcome; DROP TABLE metric_events_v0;")).map_err(|_| "persistence migration failed")?;
            }
        } else if version == 1 {
            conn.execute_batch("ALTER TABLE checkpoints RENAME TO checkpoints_v1; ALTER TABLE daily_rollups RENAME TO daily_rollups_v1; CREATE TABLE checkpoints(session_hash BLOB PRIMARY KEY NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, generation BLOB NOT NULL CHECK(length(generation)=8), created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, checkpoint_json BLOB NOT NULL, checkpoint_hash BLOB NOT NULL, provenance TEXT NOT NULL); CREATE TABLE daily_rollups(day INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, event_kind TEXT NOT NULL, outcome TEXT NOT NULL, event_count INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, avoided_tokens INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, gross_savings INTEGER NOT NULL, net_savings INTEGER NOT NULL, PRIMARY KEY(day,provider,model,event_kind,outcome));").map_err(|_| "persistence migration failed")?;
            let mut source = conn.prepare("SELECT session_hash,provider,model,generation,created_at,expires_at,checkpoint_json,checkpoint_hash,provenance FROM checkpoints_v1").map_err(|_| "persistence migration failed")?;
            let rows = source
                .query_map([], |r| {
                    Ok((
                        r.get::<_, Vec<u8>>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, String>(2)?,
                        r.get::<_, i64>(3)?,
                        r.get::<_, i64>(4)?,
                        r.get::<_, i64>(5)?,
                        r.get::<_, Vec<u8>>(6)?,
                        r.get::<_, Vec<u8>>(7)?,
                        r.get::<_, String>(8)?,
                    ))
                })
                .map_err(|_| "persistence migration failed")?
                .collect::<Result<Vec<_>, _>>()
                .map_err(|_| "persistence migration failed")?;
            drop(source);
            for (session, provider, model, generation, created, expires, json, hash, provenance) in
                rows
            {
                conn.execute(
                    "INSERT INTO checkpoints VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9)",
                    params![
                        session,
                        provider,
                        model,
                        generation.to_be_bytes().as_slice(),
                        created,
                        expires,
                        json,
                        hash,
                        provenance
                    ],
                )
                .map_err(|_| "persistence migration failed")?;
            }
            conn.execute_batch("INSERT INTO daily_rollups SELECT day,provider,model,'legacy','unknown',event_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings FROM daily_rollups_v1; DROP TABLE checkpoints_v1; DROP TABLE daily_rollups_v1;").map_err(|_| "persistence migration failed")?;
        }
        if version == 3 {
            migrate_v3_daily_rollups(conn)?;
        }
        if version < 4 {
            conn.execute_batch("CREATE TABLE IF NOT EXISTS archived_rollup_groups(day INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, PRIMARY KEY(day,provider,model));")
                .map_err(|_| "persistence migration failed")?;
            if table_has_column(conn, "metric_events", "id") {
                conn.execute_batch(&format!("DELETE FROM archived_rollup_groups; INSERT INTO archived_rollup_groups(day,provider,model) SELECT d.day,d.provider,d.model FROM daily_rollups d LEFT JOIN (SELECT {UTC_DAY_SQL} day,provider,model,count(*) event_count FROM metric_events GROUP BY day,provider,model) e ON e.day=d.day AND e.provider=d.provider AND e.model=d.model GROUP BY d.day,d.provider,d.model HAVING coalesce(max(e.event_count),0)<sum(d.event_count);"))
                    .map_err(|_| "persistence migration failed")?;
            }
        }
        if version < 5 && !table_has_column(conn, "checkpoints", "source_hash") {
            // Legacy summaries were not bound to a source transcript. They
            // cannot be upgraded safely, so invalidate only those summaries
            // while retaining the metrics ledger and rollups.
            conn.execute_batch(
                "ALTER TABLE checkpoints RENAME TO checkpoints_without_lineage;
CREATE TABLE checkpoints(session_hash BLOB PRIMARY KEY NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, generation BLOB NOT NULL CHECK(length(generation)=8), created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, checkpoint_json BLOB NOT NULL, checkpoint_hash BLOB NOT NULL, source_hash BLOB NOT NULL CHECK(length(source_hash)=32), source_items INTEGER NOT NULL CHECK(source_items>0), provenance TEXT NOT NULL);
DROP TABLE checkpoints_without_lineage;",
            )
            .map_err(|_| "persistence migration failed")?;
        }
        conn.execute_batch("PRAGMA user_version=5; COMMIT;")
            .map_err(|_| "persistence migration failed")?;
        Ok(())
    })();
    if result.is_err() {
        let _ = conn.execute_batch("ROLLBACK;");
    }
    result
}

fn migrate_v3_daily_rollups(conn: &Connection) -> Result<(), String> {
    // Before SQLite 3.42, `/` truncated negative timestamps toward zero. Every
    // non-positive legacy day may therefore contain events from two UTC days.
    // Rebuild only when the legacy aggregate exactly matches its live sources.
    let incompatible: i64 = conn
        .query_row(
            "SELECT EXISTS(
                SELECT 1 FROM daily_rollups d
                WHERE d.day <= 0
                  AND NOT EXISTS(
                    SELECT 1 FROM metric_events e
                    WHERE e.timestamp / 86400 = d.day
                      AND e.provider = d.provider
                      AND e.model = d.model
                      AND e.event_kind = d.event_kind
                      AND e.outcome = d.outcome
                    GROUP BY e.provider,e.model,e.event_kind,e.outcome
                    HAVING count(*) = d.event_count
                       AND sum(e.input_tokens) = d.input_tokens
                       AND sum(e.output_tokens) = d.output_tokens
                       AND sum(e.cache_read_tokens) = d.cache_read_tokens
                       AND sum(e.cache_write_tokens) = d.cache_write_tokens
                       AND sum(e.avoided_tokens) = d.avoided_tokens
                       AND sum(e.checkpoint_cost) = d.checkpoint_cost
                       AND sum(e.gross_savings) = d.gross_savings
                       AND sum(e.net_savings) = d.net_savings
                  )
            )",
            [],
            |row| row.get(0),
        )
        .map_err(|_| "persistence migration failed")?;
    if incompatible != 0 {
        return Err(
            "incompatible legacy daily rollup: archived or missing metric_events prevent exact v3-to-v4 UTC-day reconstruction"
                .into(),
        );
    }
    conn.execute_batch(&format!(
        "ALTER TABLE daily_rollups RENAME TO daily_rollups_v3;
CREATE TABLE daily_rollups(day INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, event_kind TEXT NOT NULL, outcome TEXT NOT NULL, event_count INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, avoided_tokens INTEGER NOT NULL, checkpoint_cost INTEGER NOT NULL, gross_savings INTEGER NOT NULL, net_savings INTEGER NOT NULL, PRIMARY KEY(day,provider,model,event_kind,outcome));
INSERT INTO daily_rollups SELECT day,provider,model,event_kind,outcome,event_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings FROM daily_rollups_v3 WHERE day > 0;
INSERT INTO daily_rollups SELECT {UTC_DAY_SQL},provider,model,event_kind,outcome,count(*),sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),sum(cache_write_tokens),sum(avoided_tokens),sum(checkpoint_cost),sum(gross_savings),sum(net_savings) FROM metric_events WHERE timestamp / 86400 <= 0 GROUP BY {UTC_DAY_SQL},provider,model,event_kind,outcome;
DROP TABLE daily_rollups_v3;"
    ))
    .map_err(|_| "persistence migration failed".into())
}

fn table_has_column(conn: &Connection, table: &str, column: &str) -> bool {
    let Ok(mut statement) = conn.prepare(&format!("PRAGMA table_info({table})")) else {
        return false;
    };
    statement
        .query_map([], |row| row.get::<_, String>(1))
        .ok()
        .into_iter()
        .flatten()
        .filter_map(Result::ok)
        .any(|name| name == column)
}

fn insert_event_and_rollups(
    tx: &rusqlite::Transaction<'_>,
    hash: &Hash,
    event: &MetricEvent,
) -> Result<(), String> {
    let day = event.timestamp.div_euclid(86_400);
    tx.execute("INSERT INTO metric_events(timestamp,session_hash,provider,model,event_kind,outcome,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,uncompacted_tokens,forwarded_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings,counting_method,pricing_profile) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17,?18)", params![event.timestamp,hash.as_bytes(),event.provider,event.model,event.event_kind,event.outcome,event.input_tokens,event.output_tokens,event.cache_read_tokens,event.cache_write_tokens,event.estimated_uncompacted_input_tokens,event.estimated_forwarded_input_tokens,event.estimated_avoided_tokens,event.checkpoint_cost_micro_usd,event.estimated_gross_savings_micro_usd,event.estimated_net_savings_micro_usd,event.counting_method,event.pricing_profile_version]).map_err(|_| "persistence write failed")?;
    tx.execute("INSERT INTO session_rollups(session_hash,event_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings) VALUES(?1,1,?2,?3,?4,?5,?6,?7,?8,?9) ON CONFLICT(session_hash) DO UPDATE SET event_count=event_count+1,input_tokens=input_tokens+excluded.input_tokens,output_tokens=output_tokens+excluded.output_tokens,cache_read_tokens=cache_read_tokens+excluded.cache_read_tokens,cache_write_tokens=cache_write_tokens+excluded.cache_write_tokens,avoided_tokens=avoided_tokens+excluded.avoided_tokens,checkpoint_cost=checkpoint_cost+excluded.checkpoint_cost,gross_savings=gross_savings+excluded.gross_savings,net_savings=net_savings+excluded.net_savings", params![hash.as_bytes(),event.input_tokens,event.output_tokens,event.cache_read_tokens,event.cache_write_tokens,event.estimated_avoided_tokens,event.checkpoint_cost_micro_usd,event.estimated_gross_savings_micro_usd,event.estimated_net_savings_micro_usd]).map_err(|_| "rollup write failed")?;
    tx.execute("INSERT INTO daily_rollups(day,provider,model,event_kind,outcome,event_count,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,avoided_tokens,checkpoint_cost,gross_savings,net_savings) VALUES(?1,?2,?3,?4,?5,1,?6,?7,?8,?9,?10,?11,?12,?13) ON CONFLICT(day,provider,model,event_kind,outcome) DO UPDATE SET event_count=event_count+1,input_tokens=input_tokens+excluded.input_tokens,output_tokens=output_tokens+excluded.output_tokens,cache_read_tokens=cache_read_tokens+excluded.cache_read_tokens,cache_write_tokens=cache_write_tokens+excluded.cache_write_tokens,avoided_tokens=avoided_tokens+excluded.avoided_tokens,checkpoint_cost=checkpoint_cost+excluded.checkpoint_cost,gross_savings=gross_savings+excluded.gross_savings,net_savings=net_savings+excluded.net_savings", params![day,event.provider,event.model,event.event_kind,event.outcome,event.input_tokens,event.output_tokens,event.cache_read_tokens,event.cache_write_tokens,event.estimated_avoided_tokens,event.checkpoint_cost_micro_usd,event.estimated_gross_savings_micro_usd,event.estimated_net_savings_micro_usd]).map_err(|_| "rollup write failed")?;
    Ok(())
}

fn read_stats(
    conn: &Connection,
    filter: &StatsFilter,
    session_hash: Option<Hash>,
) -> Result<StatsReport, String> {
    let session = session_hash.as_ref().map(Hash::as_bytes);
    let since_day = filter.since().map(|since| since.div_euclid(86_400));
    let archived_in_scope = "EXISTS(SELECT 1 FROM archived_rollup_groups a WHERE (?1 IS NULL OR a.day>=?5) AND (?2 IS NULL OR a.provider=?2) AND (?3 IS NULL OR a.model=?3))";
    if session.is_some()
        && conn
            .query_row(
                &format!("SELECT {archived_in_scope}"),
                params![
                    filter.since(),
                    filter.provider,
                    filter.model,
                    session,
                    since_day
                ],
                |row| row.get::<_, bool>(0),
            )
            .map_err(|_| "persistence read failed")?
    {
        return Err("session stats are unavailable for archived daily rollups".into());
    }
    if let Some(since) = filter.since().filter(|since| since.rem_euclid(86_400) != 0) {
        let authoritative_day = since.div_euclid(86_400);
        let unavailable = conn
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM archived_rollup_groups WHERE day=?1 AND (?2 IS NULL OR provider=?2) AND (?3 IS NULL OR model=?3))",
                params![authoritative_day, filter.provider, filter.model],
                |row| row.get::<_, bool>(0),
            )
            .map_err(|_| "persistence read failed")?;
        if unavailable {
            return Err(
                "stats since must be a UTC day boundary after archived daily rollups".into(),
            );
        }
    }
    let event_day_sql = UTC_DAY_SQL.replace("timestamp", "e.timestamp");
    let ledger = format!(
        "SELECT {UTC_DAY_SQL} day,provider,model,event_kind,outcome,count(*) event_count,sum(input_tokens) input_tokens,sum(output_tokens) output_tokens,sum(cache_read_tokens) cache_read_tokens,sum(cache_write_tokens) cache_write_tokens,sum(avoided_tokens) avoided_tokens,sum(checkpoint_cost) checkpoint_cost,sum(gross_savings) gross_savings,sum(net_savings) net_savings FROM metric_events e WHERE (?1 IS NULL OR timestamp>=?1) AND (?2 IS NULL OR provider=?2) AND (?3 IS NULL OR model=?3) AND (?4 IS NULL OR session_hash=?4) AND NOT EXISTS(SELECT 1 FROM archived_rollup_groups a WHERE a.day={event_day_sql} AND a.provider=e.provider AND a.model=e.model) GROUP BY day,provider,model,event_kind,outcome"
    );
    let rollups = "SELECT d.day,d.provider,d.model,d.event_kind,d.outcome,d.event_count,d.input_tokens,d.output_tokens,d.cache_read_tokens,d.cache_write_tokens,d.avoided_tokens,d.checkpoint_cost,d.gross_savings,d.net_savings FROM daily_rollups d JOIN archived_rollup_groups a ON a.day=d.day AND a.provider=d.provider AND a.model=d.model WHERE ?4 IS NULL AND (?1 IS NULL OR d.day > ?5 OR (?6 = 0 AND d.day = ?5)) AND (?2 IS NULL OR d.provider=?2) AND (?3 IS NULL OR d.model=?3)";
    let sql = format!(
        "WITH rows AS ({ledger} UNION ALL {rollups}), totals AS (SELECT count(*) FROM rows) SELECT coalesce(sum(event_count),0),coalesce(sum(input_tokens),0),coalesce(sum(output_tokens),0),coalesce(sum(cache_read_tokens),0),coalesce(sum(cache_write_tokens),0),coalesce(sum(avoided_tokens),0),coalesce(sum(checkpoint_cost),0),coalesce(sum(gross_savings),0),coalesce(sum(net_savings),0) FROM rows"
    );
    let since_remainder = filter.since().map(|since| since.rem_euclid(86_400));
    let mut report = conn
        .query_row(
            &sql,
            params![
                filter.since(),
                filter.provider,
                filter.model,
                session,
                since_day,
                since_remainder
            ],
            |r| {
                Ok(StatsReport {
                    schema_version: SCHEMA_VERSION as u8,
                    event_count: r.get::<_, i64>(0)? as usize,
                    provider_reported_input_tokens: r.get(1)?,
                    provider_reported_output_tokens: r.get(2)?,
                    provider_reported_cache_read_tokens: r.get(3)?,
                    provider_reported_cache_write_tokens: r.get(4)?,
                    estimated_avoided_tokens: r.get(5)?,
                    estimated_checkpoint_cost_micro_usd: r.get(6)?,
                    estimated_gross_savings_micro_usd: r.get(7)?,
                    estimated_net_savings_micro_usd: r.get(8)?,
                    ..Default::default()
                })
            },
        )
        .map_err(|_| "persistence read failed")?;
    let denominator =
        report.provider_reported_cache_read_tokens + report.provider_reported_cache_write_tokens;
    report.derived_cache_read_ratio = (denominator > 0)
        .then(|| report.provider_reported_cache_read_tokens as f64 / denominator as f64);
    let combined = format!("WITH rows AS ({ledger} UNION ALL {rollups}) ");
    let aggregate_params = params![
        filter.since(),
        filter.provider,
        filter.model,
        session,
        since_day,
        since_remainder
    ];
    let mut models = conn.prepare(&(combined.clone()+"SELECT provider,model,sum(event_count),sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),sum(cache_write_tokens),sum(net_savings) FROM rows GROUP BY provider,model ORDER BY provider,model")).map_err(|_| "persistence read failed")?;
    report.provider_model = models
        .query_map(aggregate_params, |r| {
            Ok(ProviderModelStats {
                provider: r.get(0)?,
                model: r.get(1)?,
                event_count: r.get::<_, i64>(2)? as usize,
                provider_reported_input_tokens: r.get(3)?,
                provider_reported_output_tokens: r.get(4)?,
                provider_reported_cache_read_tokens: r.get(5)?,
                provider_reported_cache_write_tokens: r.get(6)?,
                estimated_net_savings_micro_usd: r.get(7)?,
            })
        })
        .map_err(|_| "persistence read failed")?
        .collect::<Result<_, _>>()
        .map_err(|_| "persistence read failed")?;
    let mut outcomes = conn.prepare(&(combined.clone()+"SELECT outcome,sum(event_count) FROM rows WHERE event_kind='checkpoint' GROUP BY outcome ORDER BY outcome")).map_err(|_| "persistence read failed")?;
    report.checkpoint_outcomes = outcomes
        .query_map(
            params![
                filter.since(),
                filter.provider,
                filter.model,
                session,
                since_day,
                since_remainder
            ],
            |r| {
                Ok(CheckpointOutcome {
                    outcome: r.get(0)?,
                    event_count: r.get::<_, i64>(1)? as usize,
                })
            },
        )
        .map_err(|_| "persistence read failed")?
        .collect::<Result<_, _>>()
        .map_err(|_| "persistence read failed")?;
    let mut background = conn.prepare(&(combined+"SELECT event_kind,outcome,sum(event_count) FROM rows WHERE event_kind IN ('checkpoint','keep_warm') GROUP BY event_kind,outcome ORDER BY event_kind,outcome")).map_err(|_| "persistence read failed")?;
    report.background_outcomes = background
        .query_map(
            params![
                filter.since(),
                filter.provider,
                filter.model,
                session,
                since_day,
                since_remainder
            ],
            |r| {
                Ok(BackgroundOutcome {
                    event_kind: r.get(0)?,
                    outcome: r.get(1)?,
                    event_count: r.get::<_, i64>(2)? as usize,
                })
            },
        )
        .map_err(|_| "persistence read failed")?
        .collect::<Result<_, _>>()
        .map_err(|_| "persistence read failed")?;
    if filter.session.is_none()
        && filter.since.is_none()
        && filter.provider.is_none()
        && filter.model.is_none()
    {
        let mut sessions = conn
            .prepare(
                "SELECT hex(session_hash),event_count FROM session_rollups ORDER BY session_hash",
            )
            .map_err(|_| "persistence read failed")?;
        report.sessions = sessions
            .query_map([], |r| {
                Ok(SessionStats {
                    session_hash: r.get(0)?,
                    event_count: r.get::<_, i64>(1)? as usize,
                })
            })
            .map_err(|_| "persistence read failed")?
            .collect::<Result<_, _>>()
            .map_err(|_| "persistence read failed")?;
    }
    Ok(report)
}
