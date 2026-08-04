use cash_burst::{
    model::{Checkpoint, ModelProfile, ProviderKind, RequestFacts, UsagePricingSemantics},
    sessions::SessionRegistry,
    store::{
        CheckpointActivation, CheckpointRecoveryRequest, Store, StoreOptions,
        metrics::{MetricEvent, StatsFilter},
    },
};
use http::HeaderMap;
use rusqlite::Connection;
use std::{sync::Arc, thread, time::Duration};

fn event(session: &str, timestamp: i64) -> MetricEvent {
    MetricEvent {
        timestamp,
        session_id: Some(session.into()),
        provider: "openai".into(),
        model: "gpt-test".into(),
        input_tokens: 7,
        output_tokens: 3,
        estimated_avoided_tokens: 4,
        estimated_gross_savings_micro_usd: 11,
        checkpoint_cost_micro_usd: 2,
        ..Default::default()
    }
}
fn checkpoint() -> Checkpoint {
    Checkpoint {
        facts: vec!["fact".into()],
        decisions: vec![],
        constraints: vec![],
        open_tasks: vec![],
        artifacts: vec![],
        recent_context: "recent".into(),
        provider_native_output: Vec::new(),
    }
}
fn lineage() -> cash_burst::model::SourceLineage {
    cash_burst::provider::source_lineage(
        ProviderKind::OpenAiChat,
        &serde_json::json!({"messages":[{"role":"user","content":"base"}]}),
    )
    .unwrap()
}

fn recover(
    store: &Store,
    session_id: &str,
    provider: &str,
    model: &str,
    now: i64,
) -> Option<cash_burst::store::RecoveredCheckpoint> {
    store
        .recover_checkpoint(CheckpointRecoveryRequest {
            session_id: session_id.into(),
            provider: provider.into(),
            model: model.into(),
            now,
        })
        .unwrap()
}

fn facts(session_id: &str) -> RequestFacts {
    let canonical = serde_json::json!({"messages":[
        {"role":"user","content":"base"},
        {"role":"assistant","content":"extension"}
    ]});
    RequestFacts {
        provider: ProviderKind::OpenAiChat,
        model: "gpt-test".into(),
        session_id: session_id.into(),
        stream: false,
        ttl_secs: 60,
        whole_request_tokens: 1,
        cacheable_prefix_tokens: 0,
        estimated_compacted_input_tokens: 1,
        observed_total_input_tokens: Some(1),
        observed_cache_read_tokens: None,
        observed_cache_write_tokens: None,
        cache_write_price_known: true,
        profile: ModelProfile {
            name: "openai".into(),
            ttl_secs: 60,
            minimum_cacheable_tokens: 0,
            pricing_semantics: UsagePricingSemantics::OpenAiInputIncludesCacheSubsets,
            pricing_known: true,
            input_micro_usd_per_million_tokens: 0,
            output_micro_usd_per_million_tokens: 0,
            cache_read_micro_usd_per_million_tokens: 0,
            cache_write_micro_usd_per_million_tokens: 0,
            cache_write_price_known: true,
            estimated_checkpoint_uncached_input_tokens: 0,
            estimated_checkpoint_cache_write_tokens: 0,
            expected_output_tokens: 1,
            estimated_compacted_input_tokens: 1,
            expected_resume_cache_reads: 1,
            required_savings_micro_usd: 0,
            safety_margin_micro_usd: 0,
        },
        canonical,
        recent_turns: 0,
        source_lineage: cash_burst::provider::source_lineage(
            ProviderKind::OpenAiChat,
            &serde_json::json!({"messages":[
                {"role":"user","content":"base"},
                {"role":"assistant","content":"extension"}
            ]}),
        )
        .unwrap(),
        keep_warm_safe: false,
    }
}

#[test]
fn migrations_are_idempotent_and_wal_state_reopens() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let key = [9; 32];
    Store::open_with_key(&path, key).unwrap();
    let store = Store::open_with_key(&path, key).unwrap();
    store.record_usage(event("one", 100)).unwrap();
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 1);
    let conn = Connection::open(&path).unwrap();
    assert_eq!(
        conn.query_row::<i64, _, _>("PRAGMA user_version", [], |r| r.get(0))
            .unwrap(),
        5
    );
}

#[test]
fn v4_migration_invalidates_unbound_checkpoints_but_preserves_metrics() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let key = [23; 32];
    let store = Store::open_with_key(&path, key).unwrap();
    store
        .activate_checkpoint(
            CheckpointActivation {
                session_id: "legacy-lineage".into(),
                provider: "openai".into(),
                model: "gpt-test".into(),
                generation: 1,
                created_at: 1,
                expires_at: 100,
                checkpoint: checkpoint(),
                source_lineage: lineage(),
                provenance: "legacy".into(),
            },
            event("legacy-lineage", 1),
        )
        .unwrap();
    store.close_writer().unwrap();
    drop(store);

    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(
        "CREATE TABLE checkpoints_v4(session_hash BLOB PRIMARY KEY NOT NULL,provider TEXT NOT NULL,model TEXT NOT NULL,generation BLOB NOT NULL,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,checkpoint_json BLOB NOT NULL,checkpoint_hash BLOB NOT NULL,provenance TEXT NOT NULL);
INSERT INTO checkpoints_v4 SELECT session_hash,provider,model,generation,created_at,expires_at,checkpoint_json,checkpoint_hash,provenance FROM checkpoints;
DROP TABLE checkpoints;
ALTER TABLE checkpoints_v4 RENAME TO checkpoints;
PRAGMA user_version=4;",
    )
    .unwrap();
    drop(conn);

    let reopened = Store::open_with_key(&path, key).unwrap();
    assert_eq!(
        reopened.stats(StatsFilter::default()).unwrap().event_count,
        1
    );
    assert!(
        recover(&reopened, "legacy-lineage", "openai", "gpt-test", 2).is_none(),
        "a summary without a persisted source fingerprint must fail closed"
    );
    assert_eq!(
        Connection::open(&path)
            .unwrap()
            .query_row::<i64, _, _>("PRAGMA user_version", [], |row| row.get(0))
            .unwrap(),
        5
    );
}

#[test]
fn legacy_unversioned_ledger_is_migrated_once() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let legacy = Connection::open(&path).unwrap();
    legacy.execute_batch("CREATE TABLE metric_events(id INTEGER PRIMARY KEY,timestamp INTEGER NOT NULL,provider TEXT NOT NULL,model TEXT NOT NULL,input_tokens INTEGER NOT NULL,output_tokens INTEGER NOT NULL,cache_read_tokens INTEGER NOT NULL,cache_write_tokens INTEGER NOT NULL,avoided INTEGER NOT NULL,checkpoint_cost INTEGER NOT NULL,net INTEGER NOT NULL); INSERT INTO metric_events VALUES(1,7,'openai','old',2,3,4,5,6,7,8);").unwrap();
    let store = Store::open_with_key(&path, [8; 32]).unwrap();
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(
        (
            report.event_count,
            report.provider_reported_input_tokens,
            report.estimated_net_savings_micro_usd
        ),
        (1, 2, 8)
    );
    drop(store);
    assert_eq!(
        Store::open_with_key(&path, [8; 32])
            .unwrap()
            .stats(StatsFilter::default())
            .unwrap()
            .event_count,
        1
    );
}

#[test]
fn keyed_hashes_are_stable_per_key_and_plaintext_is_not_persisted() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let store = Store::open_with_key(&path, [1; 32]).unwrap();
    let same = Store::open_with_key(&path, [1; 32]).unwrap();
    let different = Store::open_with_key(&path, [2; 32]).unwrap();
    assert_eq!(
        store.session_hash("raw-session-secret"),
        same.session_hash("raw-session-secret")
    );
    assert_ne!(
        store.session_hash("raw-session-secret"),
        different.session_hash("raw-session-secret")
    );
    store
        .record_usage(event("raw-session-secret", 100))
        .unwrap();
    let bytes = std::fs::read(path).unwrap();
    assert!(
        !bytes
            .windows(b"raw-session-secret".len())
            .any(|v| v == b"raw-session-secret")
    );
}

#[test]
fn filters_and_exact_integer_cost_accounting_work() {
    let store = Store::memory_with_key([3; 32]);
    store.record_usage(event("alpha", 100)).unwrap();
    let mut other = event("beta", 200);
    other.provider = "anthropic".into();
    other.model = "claude".into();
    store.record_usage(other).unwrap();
    let report = store
        .stats(
            StatsFilter {
                provider: Some("openai".into()),
                ..Default::default()
            }
            .with_since(100),
        )
        .unwrap();
    assert_eq!(report.event_count, 1);
    assert_eq!(report.estimated_gross_savings_micro_usd, 11);
    assert_eq!(report.estimated_checkpoint_cost_micro_usd, 2);
    assert_eq!(report.estimated_net_savings_micro_usd, 9);
    let session = store
        .stats(StatsFilter {
            session: Some("alpha".into()),
            ..Default::default()
        })
        .unwrap();
    assert_eq!(session.event_count, 1);
}

#[test]
fn activation_is_atomic_and_survives_restart_beyond_provider_ttl() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let key = [4; 32];
    let store = Store::open_with_key(&path, key).unwrap();
    let activation = CheckpointActivation {
        session_id: "restartable".into(),
        provider: "openai".into(),
        model: "gpt-test".into(),
        generation: 8,
        created_at: 10,
        expires_at: 604_810,
        checkpoint: checkpoint(),
        source_lineage: lineage(),
        provenance: "opaque-operation-hash".into(),
    };
    let active = store
        .activate_checkpoint(activation, event("wrong-input-is-overridden", 11))
        .unwrap();
    assert_eq!(active.generation, 8);
    assert_eq!(
        store
            .stats(StatsFilter {
                session: Some("restartable".into()),
                ..Default::default()
            })
            .unwrap()
            .event_count,
        1
    );
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.checkpoint_outcomes[0].outcome, "success");
    assert_eq!(report.checkpoint_outcomes[0].event_count, 1);
    drop(store);
    let reopened = Store::open_with_key(&path, key).unwrap();
    assert_eq!(
        recover(&reopened, "restartable", "openai", "gpt-test", 99)
            .unwrap()
            .checkpoint
            .generation,
        8
    );
    let after_provider_ttl =
        recover(&reopened, "restartable", "openai", "gpt-test", 1_811).unwrap();
    assert_eq!(after_provider_ttl.checkpoint.source_lineage, lineage());
    assert!(
        recover(&reopened, "restartable", "openai", "gpt-test", 604_811).is_none(),
        "bounded local retention must eventually expire"
    );
    reopened
        .record_usage(event("cleanup-trigger", 604_812))
        .unwrap();
    assert_eq!(
        Connection::open(&path)
            .unwrap()
            .query_row::<i64, _, _>("SELECT count(*) FROM checkpoints", [], |row| row.get(0))
            .unwrap(),
        0,
        "later local activity must physically prune expired checkpoint rows"
    );
}

#[test]
fn checkpoint_generation_is_compare_and_set_and_equal_retries_are_idempotent() {
    let store = Store::memory_with_key([12; 32]);
    let activation = |generation| CheckpointActivation {
        session_id: "ordered".into(),
        provider: "openai".into(),
        model: "gpt-test".into(),
        generation,
        created_at: 1,
        expires_at: 10,
        checkpoint: checkpoint(),
        source_lineage: lineage(),
        provenance: "p".into(),
    };
    store
        .activate_checkpoint(activation(2), event("ordered", 1))
        .unwrap();
    // Replaying the same completed write neither regresses state nor double-counts it.
    store
        .activate_checkpoint(activation(2), event("ordered", 1))
        .unwrap();
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 1);
    assert_eq!(
        store
            .activate_checkpoint(activation(1), event("ordered", 1))
            .unwrap_err(),
        "stale checkpoint activation"
    );
    assert_eq!(
        recover(&store, "ordered", "openai", "gpt-test", 2)
            .unwrap()
            .checkpoint
            .generation,
        2
    );
}

#[test]
fn checkpoint_generations_use_unsigned_lexicographic_blobs() {
    let store = Store::memory_with_key([14; 32]);
    let activation = |generation, context: &str| CheckpointActivation {
        session_id: "u64".into(),
        provider: "openai".into(),
        model: "gpt-test".into(),
        generation,
        created_at: 1,
        expires_at: 10,
        checkpoint: Checkpoint {
            recent_context: context.into(),
            ..checkpoint()
        },
        source_lineage: lineage(),
        provenance: "p".into(),
    };
    store
        .activate_checkpoint(activation(u64::MAX - 1, "first"), event("u64", 1))
        .unwrap();
    assert_eq!(
        store
            .activate_checkpoint(activation(u64::MAX - 1, "different"), event("u64", 1))
            .unwrap_err(),
        "stale checkpoint activation"
    );
    store
        .activate_checkpoint(activation(u64::MAX, "last"), event("u64", 2))
        .unwrap();
    assert_eq!(
        recover(&store, "u64", "openai", "gpt-test", 2)
            .unwrap()
            .checkpoint
            .generation,
        u64::MAX
    );
}

#[test]
fn corrupted_checkpoint_fails_closed() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let store = Store::open_with_key(&path, [17; 32]).unwrap();
    let activation = CheckpointActivation {
        session_id: "corrupt".into(),
        provider: "openai".into(),
        model: "gpt-test".into(),
        generation: 1,
        created_at: 1,
        expires_at: 10,
        checkpoint: checkpoint(),
        source_lineage: lineage(),
        provenance: "p".into(),
    };
    store
        .activate_checkpoint(activation, event("corrupt", 1))
        .unwrap();
    Connection::open(&path)
        .unwrap()
        .execute("UPDATE checkpoints SET checkpoint_json=x'00'", [])
        .unwrap();
    assert_eq!(
        store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "corrupt".into(),
                provider: "openai".into(),
                model: "gpt-test".into(),
                now: 2
            })
            .unwrap_err(),
        "stored checkpoint corrupted"
    );
}

#[test]
fn recovery_requires_exact_provider_and_model_and_returns_provenance() {
    let store = Store::memory_with_key([19; 32]);
    store
        .activate_checkpoint(
            CheckpointActivation {
                session_id: "shared".into(),
                provider: "openai".into(),
                model: "gpt-test".into(),
                generation: 4,
                created_at: 1,
                expires_at: 10,
                checkpoint: checkpoint(),
                source_lineage: lineage(),
                provenance: "provider-structured-json".into(),
            },
            event("shared", 1),
        )
        .unwrap();
    let recovered = recover(&store, "shared", "openai", "gpt-test", 2).unwrap();
    assert_eq!(recovered.provenance, "provider-structured-json");
    assert_eq!(recovered.checkpoint.generation, 4);
    store
        .activate_checkpoint(
            CheckpointActivation {
                session_id: "anthropic-session".into(),
                provider: "anthropic".into(),
                model: "claude-test".into(),
                generation: 1,
                created_at: 1,
                expires_at: 10,
                checkpoint: checkpoint(),
                source_lineage: lineage(),
                provenance: "provider-structured-json".into(),
            },
            event("anthropic-session", 1),
        )
        .unwrap();
    assert!(recover(&store, "anthropic-session", "anthropic", "claude-test", 2).is_some());
    for (provider, model) in [("anthropic", "gpt-test"), ("openai", "other-model")] {
        assert_eq!(
            store
                .recover_checkpoint(CheckpointRecoveryRequest {
                    session_id: "shared".into(),
                    provider: provider.into(),
                    model: model.into(),
                    now: 2
                })
                .unwrap_err(),
            "stored checkpoint provider/model mismatch"
        );
    }
}

#[test]
fn recovery_rejects_tampered_hash_and_secret_bearing_json() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let store = Store::open_with_key(&path, [20; 32]).unwrap();
    let activation = CheckpointActivation {
        session_id: "tampered".into(),
        provider: "openai".into(),
        model: "gpt-test".into(),
        generation: 1,
        created_at: 1,
        expires_at: 10,
        checkpoint: checkpoint(),
        source_lineage: lineage(),
        provenance: "p".into(),
    };
    store
        .activate_checkpoint(activation, event("tampered", 1))
        .unwrap();
    let conn = Connection::open(&path).unwrap();
    conn.execute("UPDATE checkpoints SET checkpoint_hash=zeroblob(32)", [])
        .unwrap();
    assert_eq!(
        store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "tampered".into(),
                provider: "openai".into(),
                model: "gpt-test".into(),
                now: 2
            })
            .unwrap_err(),
        "stored checkpoint integrity invalid"
    );
    let secret = serde_json::to_vec(&Checkpoint {
        recent_context: "Bearer recovered-secret".into(),
        ..checkpoint()
    })
    .unwrap();
    conn.execute(
        "UPDATE checkpoints SET checkpoint_json=?1, checkpoint_hash=?2",
        rusqlite::params![&secret, blake3::hash(&secret).as_bytes()],
    )
    .unwrap();
    assert_eq!(
        store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "tampered".into(),
                provider: "openai".into(),
                model: "gpt-test".into(),
                now: 2
            })
            .unwrap_err(),
        "stored checkpoint corrupted"
    );
    let clean = serde_json::to_vec(&checkpoint()).unwrap();
    conn.execute(
        "UPDATE checkpoints SET checkpoint_json=?1, checkpoint_hash=?2, source_hash=zeroblob(32)",
        rusqlite::params![&clean, blake3::hash(&clean).as_bytes()],
    )
    .unwrap();
    assert_eq!(
        store
            .recover_checkpoint(CheckpointRecoveryRequest {
                session_id: "tampered".into(),
                provider: "openai".into(),
                model: "gpt-test".into(),
                now: 2
            })
            .unwrap_err(),
        "stored checkpoint integrity invalid"
    );
}

#[tokio::test]
async fn recovery_seeds_next_generation_after_restart_and_rejects_u64_max() {
    let store = Store::memory_with_key([21; 32]);
    store
        .activate_checkpoint(
            CheckpointActivation {
                session_id: "restart".into(),
                provider: "openai".into(),
                model: "gpt-test".into(),
                generation: 8,
                created_at: 1,
                expires_at: 10,
                checkpoint: checkpoint(),
                source_lineage: lineage(),
                provenance: "p".into(),
            },
            event("restart", 1),
        )
        .unwrap();
    let registry = SessionRegistry::default();
    let recovered = recover(&store, "restart", "openai", "gpt-test", 2)
        .unwrap()
        .checkpoint;
    let guard = registry
        .begin(
            "restart".into(),
            facts("restart"),
            HeaderMap::new(),
            Some(recovered),
        )
        .await
        .unwrap();
    assert_eq!(guard.generation(), 9);
    guard.complete();
    assert_eq!(
        registry
            .begin("restart".into(), facts("restart"), HeaderMap::new(), None)
            .await
            .unwrap()
            .generation(),
        10
    );

    store
        .activate_checkpoint(
            CheckpointActivation {
                session_id: "max".into(),
                provider: "openai".into(),
                model: "gpt-test".into(),
                generation: u64::MAX,
                created_at: 1,
                expires_at: 10,
                checkpoint: checkpoint(),
                source_lineage: lineage(),
                provenance: "p".into(),
            },
            event("max", 1),
        )
        .unwrap();
    let recovered = recover(&store, "max", "openai", "gpt-test", 2)
        .unwrap()
        .checkpoint;
    let result = SessionRegistry::default()
        .begin(
            "max".into(),
            facts("max"),
            HeaderMap::new(),
            Some(recovered),
        )
        .await;
    assert!(
        matches!(result, Err(ref error) if error == "recovered checkpoint generation exhausted")
    );
}

#[tokio::test]
async fn concurrent_first_recoveries_serialize_generation_assignment() {
    let registry = SessionRegistry::default();
    let recovered = cash_burst::model::ActiveCheckpoint {
        generation: 8,
        value: checkpoint(),
        source_lineage: lineage(),
    };
    let one = {
        let registry = registry.clone();
        let recovered = recovered.clone();
        tokio::spawn(async move {
            let guard = registry
                .begin(
                    "concurrent".into(),
                    facts("concurrent"),
                    HeaderMap::new(),
                    Some(recovered),
                )
                .await
                .unwrap();
            let generation = guard.generation();
            guard.complete();
            generation
        })
    };
    let two = {
        let registry = registry.clone();
        let recovered = recovered.clone();
        tokio::spawn(async move {
            let guard = registry
                .begin(
                    "concurrent".into(),
                    facts("concurrent"),
                    HeaderMap::new(),
                    Some(recovered),
                )
                .await
                .unwrap();
            let generation = guard.generation();
            guard.complete();
            generation
        })
    };
    let mut generations = [one.await.unwrap(), two.await.unwrap()];
    generations.sort_unstable();
    assert_eq!(generations, [9, 10]);
}

#[test]
fn failed_v1_migration_rolls_back_and_reopens_after_repair() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let conn = Connection::open(&path).unwrap();
    conn.execute_batch("CREATE TABLE checkpoints(session_hash BLOB PRIMARY KEY NOT NULL,provider TEXT NOT NULL,model TEXT NOT NULL,generation INTEGER NOT NULL,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,checkpoint_json BLOB NOT NULL,checkpoint_hash BLOB NOT NULL,provenance TEXT NOT NULL); PRAGMA user_version=1;").unwrap();
    assert!(Store::open_with_key(&path, [18; 32]).is_err());
    assert_eq!(
        conn.query_row::<i64, _, _>("PRAGMA user_version", [], |r| r.get(0))
            .unwrap(),
        1
    );
    assert!(conn.prepare("SELECT generation FROM checkpoints").is_ok());
    conn.execute_batch("CREATE TABLE daily_rollups(day INTEGER NOT NULL,provider TEXT NOT NULL,model TEXT NOT NULL,event_count INTEGER NOT NULL,input_tokens INTEGER NOT NULL,output_tokens INTEGER NOT NULL,cache_read_tokens INTEGER NOT NULL,cache_write_tokens INTEGER NOT NULL,avoided_tokens INTEGER NOT NULL,checkpoint_cost INTEGER NOT NULL,gross_savings INTEGER NOT NULL,net_savings INTEGER NOT NULL,PRIMARY KEY(day,provider,model));").unwrap();
    let store = Store::open_with_key(&path, [18; 32]).unwrap();
    drop(store);
    assert_eq!(
        Connection::open(&path)
            .unwrap()
            .query_row::<i64, _, _>("PRAGMA user_version", [], |r| r.get(0))
            .unwrap(),
        5
    );
}

#[test]
fn report_json_is_stable_and_ratio_is_absent_without_cache_data() {
    let store = Store::memory();
    store.record_usage(event("json", 1)).unwrap();
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.derived_cache_read_ratio, None);
    let json = serde_json::to_string(&report).unwrap();
    assert!(json.contains("\"derived_cache_read_ratio\":null"));
    assert!(!json.contains("provider_reported_cache_hit_ratio"));
}

#[test]
fn writer_queue_saturates_and_closed_writer_fails_explicitly() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let store = Arc::new(
        Store::open_with_options(
            &path,
            [15; 32],
            StoreOptions {
                busy_timeout: Duration::from_millis(300),
                writer_queue_capacity: 1,
                ..Default::default()
            },
        )
        .unwrap(),
    );
    let lock = Connection::open(&path).unwrap();
    lock.execute_batch("BEGIN IMMEDIATE;").unwrap();
    let first = {
        let store = store.clone();
        thread::spawn(move || store.record_usage(event("one", 1)))
    };
    thread::sleep(Duration::from_millis(20));
    let second = {
        let store = store.clone();
        thread::spawn(move || store.record_usage(event("two", 2)))
    };
    thread::sleep(Duration::from_millis(20));
    assert_eq!(
        store.record_usage(event("three", 3)).unwrap_err(),
        "persistence queue saturated"
    );
    lock.execute_batch("ROLLBACK;").unwrap();
    first.join().unwrap().unwrap();
    second.join().unwrap().unwrap();
    store.close_writer().unwrap();
    assert_eq!(
        store.record_usage(event("closed", 4)).unwrap_err(),
        "persistence writer closed"
    );
}

#[tokio::test]
async fn async_writer_api_and_wal_readers_work_while_writes_are_active() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let store = Arc::new(Store::open_with_key(&path, [16; 32]).unwrap());
    let writer = {
        let store = store.clone();
        thread::spawn(move || {
            for i in 0..100 {
                store.record_usage(event("wal", i)).unwrap();
            }
        })
    };
    store.record_usage_async(event("async", 101)).await.unwrap();
    while !writer.is_finished() {
        let _ = store.stats(StatsFilter::default()).unwrap();
    }
    writer.join().unwrap();
    assert_eq!(
        store.stats(StatsFilter::default()).unwrap().event_count,
        101
    );
}

#[test]
fn stats_break_down_provider_model_and_keep_session_opaque() {
    let store = Store::memory_with_key([13; 32]);
    let mut first = event("secret-session", 10);
    first.cache_read_tokens = 3;
    first.cache_write_tokens = 1;
    store.record_usage(first).unwrap();
    let mut second = event("other", 11);
    second.model = "gpt-other".into();
    store.record_usage(second).unwrap();
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.provider_model.len(), 2);
    assert_eq!(report.derived_cache_read_ratio, Some(0.75));
    assert_eq!(report.sessions.len(), 2);
    assert!(
        report
            .sessions
            .iter()
            .all(|session| session.session_hash.len() == 64)
    );
}

#[test]
fn invalid_activation_rolls_back_without_event_or_checkpoint() {
    let store = Store::memory();
    let mut bad = checkpoint();
    bad.recent_context = "Bearer secret".into();
    let activation = CheckpointActivation {
        session_id: "bad".into(),
        provider: "openai".into(),
        model: "gpt-test".into(),
        generation: 1,
        created_at: 1,
        expires_at: 2,
        checkpoint: bad,
        source_lineage: lineage(),
        provenance: "p".into(),
    };
    assert!(
        store
            .activate_checkpoint(activation, event("bad", 1))
            .is_err()
    );
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 0);
    assert!(recover(&store, "bad", "openai", "gpt-test", 1).is_none());
}

#[test]
fn retention_prunes_in_bounded_batches_but_keeps_rollups() {
    let store = Store::open_with_options(
        std::path::Path::new(":memory:"),
        [5; 32],
        StoreOptions {
            retention_days: 1,
            ..Default::default()
        },
    )
    .unwrap();
    for i in 0..300 {
        store.record_usage(event("old", i)).unwrap();
    }
    assert_eq!(store.prune_events(200_000).unwrap(), 256);
    assert_eq!(store.prune_events(200_000).unwrap(), 44);
    let report = store.stats(StatsFilter::default()).unwrap();
    assert_eq!(report.event_count, 300);
    assert_eq!(report.provider_reported_input_tokens, 2_100);
}

#[test]
fn authoritative_rollups_keep_partial_batches_exact_and_reject_inexact_filters() {
    let day = 172_800;
    let store = Store::open_with_options(
        std::path::Path::new(":memory:"),
        [19; 32],
        StoreOptions {
            retention_days: 1,
            ..Default::default()
        },
    )
    .unwrap();
    for offset in 0..257 {
        store
            .record_usage(event(&format!("openai-{offset}"), day + offset))
            .unwrap();
    }
    let mut other = event("anthropic", day + 257);
    other.provider = "anthropic".into();
    other.model = "claude".into();
    store.record_usage(other).unwrap();

    assert_eq!(store.prune_events(300_000).unwrap(), 256);
    assert_eq!(
        store.stats(StatsFilter::default()).unwrap().event_count,
        258
    );
    assert_eq!(
        store
            .stats(StatsFilter {
                provider: Some("openai".into()),
                model: Some("gpt-test".into()),
                ..Default::default()
            })
            .unwrap()
            .event_count,
        257
    );
    assert_eq!(
        store
            .stats(StatsFilter {
                provider: Some("anthropic".into()),
                model: Some("claude".into()),
                ..Default::default()
            })
            .unwrap()
            .event_count,
        1
    );
    assert_eq!(
        store
            .stats(StatsFilter::default().with_since(day))
            .unwrap()
            .event_count,
        258
    );
    assert_eq!(
        store
            .stats(StatsFilter::default().with_since(day + 1))
            .unwrap_err(),
        "stats since must be a UTC day boundary after archived daily rollups"
    );
    assert_eq!(
        store
            .stats(StatsFilter {
                session: Some("openai-0".into()),
                ..Default::default()
            })
            .unwrap_err(),
        "session stats are unavailable for archived daily rollups"
    );
}

#[test]
fn negative_timestamp_rollups_survive_partial_pruning() {
    let store = Store::open_with_options(
        std::path::Path::new(":memory:"),
        [20; 32],
        StoreOptions {
            retention_days: 1,
            ..Default::default()
        },
    )
    .unwrap();
    for offset in 0..257 {
        store
            .record_usage(event(&format!("negative-{offset}"), -1))
            .unwrap();
    }

    assert_eq!(store.prune_events(100_000).unwrap(), 256);
    assert_eq!(
        store.stats(StatsFilter::default()).unwrap().event_count,
        257
    );
    assert_eq!(
        store
            .stats(StatsFilter {
                provider: Some("openai".into()),
                ..Default::default()
            })
            .unwrap()
            .event_count,
        257
    );
    assert_eq!(
        store
            .stats(StatsFilter::default().with_since(-86_400))
            .unwrap()
            .event_count,
        257
    );
    assert_eq!(
        store
            .stats(StatsFilter::default().with_since(-1))
            .unwrap_err(),
        "stats since must be a UTC day boundary after archived daily rollups"
    );
}

#[test]
fn v3_mixed_negative_and_nonnegative_rollups_rebuild_exactly_and_reopen() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let key = [21; 32];
    let store = Store::open_with_key(&path, key).unwrap();
    store.record_usage(event("negative", -1)).unwrap();
    store.record_usage(event("nonnegative", 1)).unwrap();
    drop(store);

    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(
        "UPDATE daily_rollups SET event_count=2,input_tokens=14,output_tokens=6,cache_read_tokens=0,cache_write_tokens=0,avoided_tokens=8,checkpoint_cost=4,gross_savings=22,net_savings=18 WHERE day=0;
         DELETE FROM daily_rollups WHERE day=-1;
         PRAGMA user_version=3;",
    )
    .unwrap();
    drop(conn);

    let store = Store::open_with_key(&path, key).unwrap();
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 2);
    drop(store);

    let conn = Connection::open(&path).unwrap();
    let days: Vec<(i64, i64)> = conn
        .prepare("SELECT day,event_count FROM daily_rollups ORDER BY day")
        .unwrap()
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(days, vec![(-1, 1), (0, 1)]);
    assert_eq!(
        conn.query_row::<i64, _, _>("PRAGMA user_version", [], |r| r.get(0))
            .unwrap(),
        5
    );
    drop(conn);

    assert_eq!(
        Store::open_with_key(&path, key)
            .unwrap()
            .stats(StatsFilter::default())
            .unwrap()
            .event_count,
        2
    );
}

#[test]
fn v3_partially_archived_mixed_rollups_refuse_atomically() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let key = [21; 32];
    let store = Store::open_with_options(
        &path,
        key,
        StoreOptions {
            retention_days: 1,
            ..Default::default()
        },
    )
    .unwrap();
    for offset in 0..257 {
        store
            .record_usage(event(&format!("legacy-negative-{offset}"), -1))
            .unwrap();
    }
    store.record_usage(event("legacy-nonnegative", 1)).unwrap();
    assert_eq!(store.prune_events(100_000).unwrap(), 256);
    drop(store);

    let conn = Connection::open(&path).unwrap();
    conn.execute_batch(
        "UPDATE daily_rollups SET event_count=258,input_tokens=1806,output_tokens=774,cache_read_tokens=0,cache_write_tokens=0,avoided_tokens=1032,checkpoint_cost=516,gross_savings=2838,net_savings=2322 WHERE day=0;
         DELETE FROM daily_rollups WHERE day=-1;
         UPDATE archived_rollup_groups SET day=0 WHERE day=-1;
         PRAGMA user_version=3;",
    )
    .unwrap();
    drop(conn);

    let expected = (258_i64, 1_806_i64, 2_322_i64);
    let error = "incompatible legacy daily rollup: archived or missing metric_events prevent exact v3-to-v4 UTC-day reconstruction";
    assert_eq!(
        Store::open_with_key(&path, key).err().as_deref(),
        Some(error)
    );

    let conn = Connection::open(&path).unwrap();
    assert_eq!(
        conn.query_row::<i64, _, _>("PRAGMA user_version", [], |r| r.get(0))
            .unwrap(),
        3
    );
    assert_eq!(
        conn.query_row::<i64, _, _>("SELECT day FROM archived_rollup_groups", [], |r| r.get(0))
            .unwrap(),
        0
    );
    assert_eq!(
        conn.query_row::<(i64, i64, i64), _, _>(
            "SELECT event_count,input_tokens,net_savings FROM daily_rollups",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .unwrap(),
        expected
    );
    drop(conn);

    assert_eq!(
        Store::open_with_key(&path, key).err().as_deref(),
        Some(error)
    );
}

#[test]
fn serialized_writers_and_readers_remain_consistent() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let store = Arc::new(Store::open_with_key(&path, [6; 32]).unwrap());
    let workers: Vec<_> = (0..12)
        .map(|i| {
            let store = store.clone();
            thread::spawn(move || store.record_usage(event(&format!("s{i}"), 100)).unwrap())
        })
        .collect();
    for worker in workers {
        worker.join().unwrap();
    }
    assert_eq!(store.stats(StatsFilter::default()).unwrap().event_count, 12);
    let reader = Connection::open(&path).unwrap();
    reader.busy_timeout(Duration::from_secs(1)).unwrap();
    assert_eq!(
        reader
            .query_row::<i64, _, _>("SELECT count(*) FROM metric_events", [], |r| r.get(0))
            .unwrap(),
        12
    );
}

#[test]
fn a_busy_database_fails_closed_after_the_configured_timeout() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("metrics.sqlite");
    let store = Store::open_with_options(
        &path,
        [10; 32],
        StoreOptions {
            busy_timeout: Duration::from_millis(5),
            ..Default::default()
        },
    )
    .unwrap();
    let lock = Connection::open(&path).unwrap();
    lock.execute_batch("BEGIN IMMEDIATE;").unwrap();
    assert_eq!(
        store.record_usage(event("blocked", 1)).unwrap_err(),
        "persistence busy"
    );
    lock.execute_batch("ROLLBACK;").unwrap();
}
