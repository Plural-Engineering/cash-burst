use crate::{
    config::Config,
    error::ExitCode,
    integrations::codex,
    service::{self, RealExecutor},
    store::{Store, metrics::StatsFilter},
};
use clap::{Parser, Subcommand};
use std::{
    fs,
    net::TcpStream,
    path::PathBuf,
    time::{SystemTime, UNIX_EPOCH},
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
#[derive(serde::Serialize, serde::Deserialize)]
struct Receipt {
    schema_version: u32,
    service: service::InstallReceipt,
    codex: codex::Receipt,
}
fn write_receipt(receipt: &Receipt) -> Result<(), String> {
    let path = receipt_path();
    let parent = path.parent().ok_or("invalid receipt path")?;
    fs::create_dir_all(parent).map_err(|_| "unable to create receipt directory")?;
    let temporary = path.with_extension("new");
    fs::write(
        &temporary,
        serde_json::to_vec(receipt).map_err(|_| "unable to encode installation receipt")?,
    )
    .map_err(|_| "unable to write installation receipt")?;
    fs::rename(temporary, path).map_err(|_| "unable to commit installation receipt".to_owned())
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
    let receipt = match service::install(&ctx, &executor) {
        Ok(x) => x,
        Err(e) => {
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"install_failed"}),
                ExitCode::Config.code(),
            );
        }
    };
    let config = codex::config_path(None);
    let integration = match codex::apply(&config, "http://127.0.0.1:8787") {
        Ok(x) => x,
        Err(e) => {
            let _ = service::uninstall(&receipt, false, &RealExecutor);
            return output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"error":"integration_failed"}),
                ExitCode::Integration.code(),
            );
        }
    };
    if write_receipt(&Receipt {
        schema_version: 1,
        service: receipt.clone(),
        codex: integration.clone(),
    })
    .is_err()
    {
        let _ = codex::restore(&integration);
        let _ = service::uninstall(&receipt, false, &RealExecutor);
        return output(
            json,
            "unable to write installation receipt",
            serde_json::json!({"schema_version":1,"error":"receipt_failed"}),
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
    if let Err(e) = codex::restore(&receipt.codex) {
        return output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"error":"integration_conflict"}),
            ExitCode::Integration.code(),
        );
    }
    if let Err(e) = service::uninstall(&receipt.service, purge, &RealExecutor) {
        return output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"error":"uninstall_failed"}),
            ExitCode::Config.code(),
        );
    }
    fs::remove_file(receipt_path()).map_err(|_| ()).ok();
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
    match Config::load(None) {
        Ok(c) => match Store::open(&c.state_dir.join("metrics.sqlite")) {
            Ok(_) => output(
                json,
                "Daemon configuration is valid.",
                serde_json::json!({"schema_version":1,"healthy":true}),
                0,
            ),
            Err(e) => output(
                json,
                &e,
                serde_json::json!({"schema_version":1,"healthy":false,"error":"persistence"}),
                ExitCode::Persistence.code(),
            ),
        },
        Err(e) => output(
            json,
            &e,
            serde_json::json!({"schema_version":1,"healthy":false,"error":"configuration"}),
            ExitCode::Config.code(),
        ),
    }
}
fn status(json: bool) -> i32 {
    let installed = receipt_path().exists();
    let loopback = TcpStream::connect_timeout(
        &"127.0.0.1:8787".parse().unwrap(),
        std::time::Duration::from_millis(100),
    )
    .is_ok();
    output(
        json,
        if installed {
            "Cash Burst is installed."
        } else {
            "Cash Burst is not installed."
        },
        serde_json::json!({"schema_version":1,"installed":installed,"loopback_healthy":loopback}),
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
    let installed = receipt_path().exists();
    let key = root().join("install.key");
    let db = root().join("metrics.sqlite");
    let config = codex::config_path(None);
    let loopback = TcpStream::connect_timeout(
        &"127.0.0.1:8787".parse().unwrap(),
        std::time::Duration::from_millis(100),
    )
    .is_ok();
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
