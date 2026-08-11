use crate::{
    config::Config,
    error::ExitCode,
    integrations::codex,
    proxy::{self, ProxyState},
    scheduler::Scheduler,
    service::{self, RealExecutor},
    sessions::SessionRegistry,
    store::{Store, metrics::StatsFilter},
};
use clap::{Parser, Subcommand};
use std::{
    fs::{self, OpenOptions},
    future::IntoFuture,
    io::{Read, Write},
    net::TcpStream,
    path::PathBuf,
    sync::{Arc, atomic::AtomicBool},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

#[derive(Parser)]
#[command(
    name = "cash-burst",
    version,
    about = "Privacy-preserving loopback AI checkpoint proxy"
)]
pub struct Cli {
    #[command(subcommand)]
    command: Option<Command>,
    #[arg(long, global = true)]
    json: bool,
}
#[derive(Subcommand)]
enum Command {
    Install {
        #[arg(long, required = true)]
        client: Vec<String>,
    },
    Uninstall {
        #[arg(long)]
        purge_data: bool,
    },
    Daemon,
    Status,
    Stats {
        #[command(subcommand)]
        scope: Option<StatsScope>,
        #[arg(long)]
        since: Option<String>,
        #[arg(long)]
        provider: Option<String>,
        #[arg(long)]
        model: Option<String>,
        #[arg(long)]
        session: Option<String>,
    },
    Doctor,
}
#[derive(Subcommand)]
enum StatsScope {
    Sessions,
}

pub fn run(args: Vec<String>) -> i32 {
    let cli = match Cli::try_parse_from(args) {
        Ok(v) => v,
        Err(e) => {
            let ok = matches!(
                e.kind(),
                clap::error::ErrorKind::DisplayHelp | clap::error::ErrorKind::DisplayVersion
            );
            let _ = e.print();
            return if ok { 0 } else { ExitCode::Usage.code() };
        }
    };
    match cli.command {
        None => output(
            cli.json,
            "Run cash-burst --help for commands.",
            serde_json::json!({"schema_version":1,"status":"usage"}),
            0,
        ),
        Some(Command::Install { client }) => install(cli.json, client),
        Some(Command::Uninstall { purge_data }) => uninstall(cli.json, purge_data),
        Some(Command::Daemon) => daemon(cli.json),
        Some(Command::Status) => status(cli.json),
        Some(Command::Stats {
            scope,
            since,
            provider,
            model,
            session,
        }) => stats(cli.json, scope, since, provider, model, session),
        Some(Command::Doctor) => doctor(cli.json),
    }
}
fn root() -> PathBuf {
    Config::default().state_dir
}
fn receipt_path() -> PathBuf {
    root().join("install-receipt.json")
}
#[derive(Clone, serde::Serialize, serde::Deserialize)]
struct Receipt {
    schema_version: u32,
    service: service::InstallReceipt,
    codex: codex::Receipt,
}
#[derive(serde::Serialize, serde::Deserialize)]
struct WorkflowJournal {
    schema_version: u32,
    kind: String,
    phase: String,
    purge_data: bool,
    service: Option<service::InstallReceipt>,
    codex: Option<codex::Receipt>,
}
fn workflow_journal_path() -> PathBuf {
    root().join(".install-workflow-journal.json")
}
fn write_durable(path: &std::path::Path, bytes: &[u8]) -> Result<(), String> {
    let parent = path.parent().ok_or("invalid transaction path")?;
    fs::create_dir_all(parent).map_err(|_| "unable to create transaction directory")?;
    let temporary = path.with_extension(format!("{}.new", std::process::id()));
    let mut file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&temporary)
        .map_err(|_| "unable to create transaction record")?;
    file.write_all(bytes)
        .and_then(|_| file.sync_all())
        .map_err(|_| "unable to write transaction record")?;
    fs::rename(&temporary, path).map_err(|_| "unable to commit transaction record")?;
    fs::File::open(parent)
        .and_then(|f| f.sync_all())
        .map_err(|_| "unable to sync transaction directory".to_owned())
}
fn write_workflow(journal: &WorkflowJournal) -> Result<(), String> {
    write_durable(
        &workflow_journal_path(),
        &serde_json::to_vec(journal).map_err(|_| "unable to encode transaction journal")?,
    )
}
fn clear_workflow() -> Result<(), String> {
    let path = workflow_journal_path();
    if path.exists() {
        fs::remove_file(&path).map_err(|_| "unable to clear transaction journal")?;
        fs::File::open(path.parent().ok_or("invalid transaction path")?)
            .and_then(|f| f.sync_all())
            .map_err(|_| "unable to sync transaction directory")?;
    }
    Ok(())
}
fn recover_workflow() -> Result<(), String> {
    let path = workflow_journal_path();
    let Ok(bytes) = fs::read(&path) else {
        return Ok(());
    };
    let journal: WorkflowJournal =
        serde_json::from_slice(&bytes).map_err(|_| "invalid installation transaction journal")?;
    if journal.schema_version != 2 {
        return Err("unsupported installation transaction journal".into());
    }
    validate_workflow_journal(&journal)?;
    if journal.kind == "uninstall" {
        let receipt = journal
            .service
            .ok_or("uninstall transaction missing service receipt")?;
        let codex = journal
            .codex
            .ok_or("uninstall transaction missing Codex receipt")?;
        // The journal is written before either destructive mutation.  Finish
        // the requested removal; restore refuses changed Cash Burst-owned
        // fields, so a real conflict remains fail-closed.
        codex::restore(&codex)?;
        service::uninstall_locked(&receipt, journal.purge_data, &RealExecutor)?;
        if receipt_path().exists() {
            fs::remove_file(receipt_path()).map_err(|_| "unable to clear installation receipt")?;
        }
        return clear_workflow();
    }
    if journal.kind != "install" {
        return Err("invalid installation transaction journal".into());
    }
    if journal.phase == "committed" && receipt_path().exists() {
        return clear_workflow();
    }
    if let Some(codex) = &journal.codex {
        codex::restore(codex)?;
    }
    if let Some(service) = &journal.service {
        service::uninstall_locked(service, false, &RealExecutor)?;
    }
    clear_workflow()
}
fn validate_workflow_journal(journal: &WorkflowJournal) -> Result<(), String> {
    if !matches!(journal.kind.as_str(), "install" | "uninstall")
        || !matches!(
            journal.phase.as_str(),
            "prepared" | "service" | "codex" | "committed"
        )
        || (journal.kind == "uninstall" && journal.phase != "prepared")
        || (journal.kind == "install" && journal.purge_data)
    {
        return Err("invalid installation transaction journal".into());
    }
    if let Some(service) = &journal.service {
        service::validate_receipt(service)?;
    }
    if let Some(codex) = &journal.codex {
        codex::validate_receipt_paths(codex)?;
    }
    if journal.kind == "uninstall" && (journal.service.is_none() || journal.codex.is_none()) {
        return Err("uninstall transaction missing receipt".into());
    }
    Ok(())
}
fn write_receipt(receipt: &Receipt) -> Result<(), String> {
    write_durable(
        &receipt_path(),
        &serde_json::to_vec(receipt).map_err(|_| "unable to encode installation receipt")?,
    )
}
fn install(json: bool, clients: Vec<String>) -> i32 {
    if clients.iter().any(|c| c != "codex") {
        return output(
            json,
            "unsupported integration",
            serde_json::json!({"schema_version":1,"error":"unsupported_integration"}),
            ExitCode::Integration.code(),
        );
    }
    // This lock intentionally starts before workflow recovery and remains
    // held through service, Codex, receipt and rollback work.  Service's
    // locked variants avoid taking the same advisory lock a second time.
    let _lifecycle_lock = match service::acquire_lifecycle_lock(&root()) {
        Ok(lock) => lock,
        Err(e) => {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"lock_failed"}),
                ExitCode::Config.code(),
            );
        }
    };
    if let Err(e) = recover_workflow() {
        return output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"error":"recovery_failed"}),
            ExitCode::Config.code(),
        );
    }
    // The first receipt is the only record of the pre-Cash-Burst
    // configuration and must remain intact for a faithful uninstall.  A
    // valid, still-owned integration can nevertheless safely upgrade the
    // service: service::install_locked has its own crash-safe replacement
    // transaction and preserves an existing install key.
    if receipt_path().exists() {
        let existing: Receipt = match fs::read(receipt_path())
            .ok()
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
        {
            Some(receipt) => receipt,
            None => {
                return output(
                    json,
                    "invalid installation receipt",
                    serde_json::json!({"schema_version":1,"error":"receipt_invalid"}),
                    ExitCode::Config.code(),
                );
            }
        };
        if existing.schema_version != 1
            || service::validate_receipt(&existing.service).is_err()
            || codex::validate_receipt(&existing.codex).is_err()
        {
            return output(
                json,
                "invalid installation receipt",
                serde_json::json!({"schema_version":1,"error":"receipt_invalid"}),
                ExitCode::Config.code(),
            );
        }
        let source = match std::env::current_exe() {
            Ok(x) => x,
            Err(_) => {
                return output(
                    json,
                    "packaged binary is unavailable",
                    serde_json::json!({"schema_version":1,"error":"binary_unavailable"}),
                    ExitCode::Config.code(),
                );
            }
        };
        let ctx = service::InstallContext {
            root: root(),
            source_binary: source,
        };
        if let Err(e) = service::install_locked(&ctx, &RealExecutor) {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"install_failed"}),
                ExitCode::Config.code(),
            );
        }
        return output(
            json,
            "Cash Burst upgraded for Codex.",
            serde_json::json!({"schema_version":1,"installed":true}),
            0,
        );
    }
    let source = match std::env::current_exe() {
        Ok(x) => x,
        Err(_) => {
            return output(
                json,
                "packaged binary is unavailable",
                serde_json::json!({"schema_version":1,"error":"binary_unavailable"}),
                ExitCode::Config.code(),
            );
        }
    };
    let ctx = service::InstallContext {
        root: root(),
        source_binary: source,
    };
    let executor = RealExecutor;
    let mut journal = WorkflowJournal {
        schema_version: 2,
        kind: "install".into(),
        phase: "prepared".into(),
        purge_data: false,
        service: None,
        codex: None,
    };
    if let Err(e) = write_workflow(&journal) {
        return output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"error":"journal_failed"}),
            ExitCode::Config.code(),
        );
    }
    let receipt = match service::install_locked(&ctx, &executor) {
        Ok(x) => x,
        Err(e) => {
            let _ = clear_workflow();
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"install_failed"}),
                ExitCode::Config.code(),
            );
        }
    };
    journal.phase = "service".into();
    journal.service = Some(receipt.clone());
    if let Err(e) = write_workflow(&journal) {
        let rollback = recover_workflow();
        return output(
            json,
            &format!(
                "{e}{}",
                rollback
                    .err()
                    .map(|r| format!("; rollback failed: {r}"))
                    .unwrap_or_default()
            ),
            serde_json::json!({"schema_version":1,"error":"journal_failed"}),
            ExitCode::Config.code(),
        );
    }
    let config = codex::config_path(None);
    let integration = match codex::apply(&config, "http://127.0.0.1:8787/v1") {
        Ok(x) => x,
        Err(e) => {
            let rollback = recover_workflow();
            return output(
                json,
                &format!(
                    "{e}{}",
                    rollback
                        .err()
                        .map(|r| format!("; rollback failed: {r}"))
                        .unwrap_or_default()
                ),
                serde_json::json!({"schema_version":1,"error":"integration_failed"}),
                ExitCode::Integration.code(),
            );
        }
    };
    journal.phase = "codex".into();
    journal.codex = Some(integration.clone());
    if let Err(e) = write_workflow(&journal) {
        let rollback = recover_workflow();
        return output(
            json,
            &format!(
                "{e}{}",
                rollback
                    .err()
                    .map(|r| format!("; rollback failed: {r}"))
                    .unwrap_or_default()
            ),
            serde_json::json!({"schema_version":1,"error":"journal_failed"}),
            ExitCode::Config.code(),
        );
    }
    if write_receipt(&Receipt {
        schema_version: 1,
        service: receipt.clone(),
        codex: integration.clone(),
    })
    .is_err()
    {
        let rollback = recover_workflow();
        return output(
            json,
            &format!(
                "unable to write installation receipt{}",
                rollback
                    .err()
                    .map(|r| format!("; rollback failed: {r}"))
                    .unwrap_or_default()
            ),
            serde_json::json!({"schema_version":1,"error":"receipt_failed"}),
            ExitCode::Config.code(),
        );
    }
    journal.phase = "committed".into();
    if let Err(e) = write_workflow(&journal).and_then(|_| clear_workflow()) {
        return output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"error":"commit_failed"}),
            ExitCode::Config.code(),
        );
    }
    output(
        json,
        "Cash Burst installed for Codex.",
        serde_json::json!({"schema_version":1,"installed":true}),
        0,
    )
}
fn uninstall(json: bool, purge: bool) -> i32 {
    let _lifecycle_lock = match service::acquire_lifecycle_lock(&root()) {
        Ok(lock) => lock,
        Err(e) => {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"lock_failed"}),
                ExitCode::Config.code(),
            );
        }
    };
    if let Err(e) = recover_workflow() {
        return output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"error":"recovery_failed"}),
            ExitCode::Config.code(),
        );
    }
    let receipt: Receipt = match std::fs::read(receipt_path())
        .ok()
        .and_then(|x| serde_json::from_slice(&x).ok())
    {
        Some(v) => v,
        None => {
            return output(
                json,
                "Cash Burst is not installed.",
                serde_json::json!({"schema_version":1,"installed":false}),
                ExitCode::Config.code(),
            );
        }
    };
    if receipt.schema_version != 1 || service::validate_receipt(&receipt.service).is_err() {
        return output(
            json,
            "invalid installation receipt",
            serde_json::json!({"schema_version":1,"error":"receipt_invalid"}),
            ExitCode::Config.code(),
        );
    }
    let journal = WorkflowJournal {
        schema_version: 2,
        kind: "uninstall".into(),
        phase: "prepared".into(),
        purge_data: purge,
        service: Some(receipt.service.clone()),
        codex: Some(receipt.codex.clone()),
    };
    if let Err(e) = write_workflow(&journal) {
        return output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"error":"journal_failed"}),
            ExitCode::Config.code(),
        );
    }
    if let Err(e) = recover_workflow() {
        return output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"error":"uninstall_failed"}),
            ExitCode::Config.code(),
        );
    }
    output(
        json,
        if purge {
            "Cash Burst uninstalled; data purged."
        } else {
            "Cash Burst uninstalled; data retained."
        },
        serde_json::json!({"schema_version":1,"installed":false,"data_purged":purge}),
        0,
    )
}
fn daemon(json: bool) -> i32 {
    let runtime = match tokio::runtime::Runtime::new() {
        Ok(v) => v,
        Err(_) => {
            return output(
                json,
                "daemon runtime unavailable",
                serde_json::json!({"schema_version":1,"healthy":false,"error":"runtime"}),
                ExitCode::DaemonUnavailable.code(),
            );
        }
    };
    runtime.block_on(serve_daemon(json))
}

async fn serve_daemon(json: bool) -> i32 {
    // A stream is bounded by its configured idle interval, not a wall-clock
    // cap. This is the finite last-resort drain bound for SIGINT/SIGTERM;
    // after it expires, runtime teardown force-cancels remaining I/O.
    const SHUTDOWN_DRAIN_BOUND: Duration = Duration::from_secs(32);
    let config = match Config::load(None) {
        Ok(v) => Arc::new(v),
        Err(e) => {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"healthy":false,"error":"configuration"}),
                ExitCode::Config.code(),
            );
        }
    };
    let store = match Store::open(&config.state_dir.join("metrics.sqlite")) {
        Ok(v) => v,
        Err(e) => {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"healthy":false,"error":"persistence"}),
                ExitCode::Persistence.code(),
            );
        }
    };
    let listener = match tokio::net::TcpListener::bind(&config.listen).await {
        Ok(v) => v,
        Err(_) => {
            return output(
                json,
                "loopback listener unavailable",
                serde_json::json!({"schema_version":1,"healthy":false,"error":"listener"}),
                ExitCode::DaemonUnavailable.code(),
            );
        }
    };
    let shutdown = tokio_util::sync::CancellationToken::new();
    let sessions = match SessionRegistry::with_limits(config.max_sessions, config.max_session_bytes)
    {
        Ok(sessions) => sessions,
        Err(error) => {
            return output(
                json,
                &error,
                serde_json::json!({"schema_version":1,"healthy":false,"error":"configuration"}),
                ExitCode::Config.code(),
            );
        }
    };
    let state = ProxyState {
        config,
        client: reqwest::Client::new(),
        sessions,
        scheduler: Scheduler::default(),
        store,
        shutdown: shutdown.clone(),
        codex_identity: true,
        persistence_healthy: Arc::new(AtomicBool::new(true)),
    };
    let scheduler = state.scheduler.clone();
    let store = state.store.clone();
    if json {
        println!(
            "{}",
            serde_json::json!({"schema_version":1,"healthy":true,"listening":true})
        );
    }
    let graceful = shutdown.clone();
    let server = axum::serve(listener, proxy::router(state))
        .with_graceful_shutdown(async move {
            graceful.cancelled().await;
        })
        .into_future();
    tokio::pin!(server);
    let exit = tokio::select! {
        result = &mut server => {
            if result.is_err() {
                ExitCode::DaemonUnavailable.code()
            } else {
                0
            }
        }
        _ = shutdown_signal() => {
            shutdown.cancel();
            match tokio::time::timeout(SHUTDOWN_DRAIN_BOUND, &mut server).await {
                Ok(Ok(())) => 0,
                Ok(Err(_)) | Err(_) => ExitCode::DaemonUnavailable.code(),
            }
        }
    };
    scheduler.cancel_all().await;
    let closed = tokio::task::spawn_blocking(move || store.close_writer()).await;
    if !matches!(closed, Ok(Ok(()))) {
        return ExitCode::Persistence.code();
    }
    exit
}

async fn shutdown_signal() {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{SignalKind, signal};

        let mut interrupt = signal(SignalKind::interrupt()).expect("install SIGINT handler");
        let mut terminate = signal(SignalKind::terminate()).expect("install SIGTERM handler");
        tokio::select! {
            _ = interrupt.recv() => {}
            _ = terminate.recv() => {}
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}
fn status(json: bool) -> i32 {
    let receipt = fs::read(receipt_path())
        .ok()
        .and_then(|x| serde_json::from_slice::<Receipt>(&x).ok());
    let installed = receipt.as_ref().is_some_and(|r| {
        r.schema_version == 1
            && service::validate_receipt(&r.service).is_ok()
            && codex::validate_receipt(&r.codex).is_ok()
            && service::inspect_current(&r.service.binary).is_valid()
    });
    let config = Config::load(None);
    let loopback = config.as_ref().is_ok_and(loopback_health);
    let compaction_policy = config
        .as_ref()
        .map(|c| c.compaction_policy.as_str())
        .unwrap_or("invalid");
    output(
        json,
        if installed {
            "Cash Burst is installed."
        } else {
            "Cash Burst is not installed."
        },
        serde_json::json!({"schema_version":1,"installed":installed,"loopback_healthy":loopback,"compaction_policy":compaction_policy}),
        if installed && loopback {
            0
        } else {
            ExitCode::DaemonUnavailable.code()
        },
    )
}
fn stats(
    json: bool,
    scope: Option<StatsScope>,
    since: Option<String>,
    provider: Option<String>,
    model: Option<String>,
    session: Option<String>,
) -> i32 {
    let since = match since.map(|x| parse_since(&x)) {
        Some(Ok(x)) => Some(x),
        Some(Err(e)) => {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"invalid_since"}),
                ExitCode::Usage.code(),
            );
        }
        None => None,
    };
    let db = root().join("metrics.sqlite");
    let store = match Store::open(&db) {
        Ok(s) => s,
        Err(e) => {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"persistence"}),
                ExitCode::Persistence.code(),
            );
        }
    };
    let report = match store.stats(StatsFilter {
        since,
        provider,
        model,
        session,
    }) {
        Ok(x) => x,
        Err(e) => {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"persistence"}),
                ExitCode::Persistence.code(),
            );
        }
    };
    if json {
        println!(
            "{}",
            serde_json::to_string(&report).unwrap_or_else(|_| "{}".into())
        );
    } else if matches!(scope, Some(StatsScope::Sessions)) {
        for s in report.sessions {
            println!("{}: {} events", s.session_hash, s.event_count);
        }
    } else {
        println!(
            "{} events; provider-reported input tokens: {}; estimated net savings (micro-USD): {}",
            report.event_count,
            report.provider_reported_input_tokens,
            report.estimated_net_savings_micro_usd
        );
    }
    0
}
fn doctor(json: bool) -> i32 {
    let receipt = fs::read(receipt_path())
        .ok()
        .and_then(|x| serde_json::from_slice::<Receipt>(&x).ok());
    let installed = receipt.as_ref().is_some_and(|r| {
        r.schema_version == 1
            && service::validate_receipt(&r.service).is_ok()
            && codex::validate_receipt(&r.codex).is_ok()
            && service::inspect_current(&r.service.binary).is_valid()
    });
    let key = root().join("install.key");
    let db = root().join("metrics.sqlite");
    let config = codex::config_path(None);
    let loopback = Config::load(None).ok().is_some_and(|c| loopback_health(&c));
    let migrations = Store::open(&db).is_ok();
    let healthy = installed && key.exists() && migrations && config.exists() && loopback;
    output(
        json,
        if healthy {
            "Cash Burst checks passed."
        } else {
            "Cash Burst is not installed or incomplete; run: npx -y cash-burst install --client codex"
        },
        serde_json::json!({"schema_version":1,"healthy":healthy,"installed":installed,"key_present":key.exists(),"database_healthy":migrations,"loopback_healthy":loopback,"codex_config_present":config.exists()}),
        if healthy {
            0
        } else {
            ExitCode::DaemonUnavailable.code()
        },
    )
}

fn loopback_health(config: &Config) -> bool {
    let Ok(address) = config.listen.parse() else {
        return false;
    };
    let Ok(mut stream) =
        TcpStream::connect_timeout(&address, std::time::Duration::from_millis(250))
    else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(std::time::Duration::from_millis(250)));
    if stream
        .write_all(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        .is_err()
    {
        return false;
    }
    let mut response = String::new();
    stream.read_to_string(&mut response).is_ok()
        && response.starts_with("HTTP/1.1 200")
        && response.contains("\"persistence\":true")
        && response.contains("\"profile_ready\":true")
        && response.contains(env!("CARGO_PKG_VERSION"))
        && response.contains(&config.fingerprint())
        && response.contains(
            &config
                .state_dir
                .join("metrics.sqlite")
                .display()
                .to_string(),
        )
}
fn parse_since(input: &str) -> Result<i64, String> {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| "clock unavailable")?
        .as_secs() as i64;
    if let Some(n) = input.strip_suffix('d').and_then(|n| n.parse::<i64>().ok()) {
        return n
            .checked_mul(86_400)
            .and_then(|x| now.checked_sub(x))
            .ok_or("invalid --since".into());
    }
    if let Some(n) = input.strip_suffix('h').and_then(|n| n.parse::<i64>().ok()) {
        return n
            .checked_mul(3_600)
            .and_then(|x| now.checked_sub(x))
            .ok_or("invalid --since".into());
    }
    input
        .parse::<i64>()
        .map_err(|_| "--since must be Unix seconds, Nd, or Nh".into())
}
fn output(json: bool, human: &str, value: serde_json::Value, code: i32) -> i32 {
    if json && (code == 0 || code == ExitCode::DaemonUnavailable.code()) {
        println!("{value}");
    } else if json {
        eprintln!("{value}");
    } else if code == 0 {
        println!("{human}");
    } else {
        eprintln!("{human}");
    }
    code
}
