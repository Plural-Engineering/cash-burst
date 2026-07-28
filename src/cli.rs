use crate::{
    config::Config,
    error::ExitCode,
    store::{Store, metrics::StatsFilter},
};
use clap::{Parser, Subcommand};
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
pub fn run(args: Vec<String>) -> i32 {
    let cli = match Cli::try_parse_from(args) {
        Ok(v) => v,
        Err(e) => {
            let help = matches!(
                e.kind(),
                clap::error::ErrorKind::DisplayHelp | clap::error::ErrorKind::DisplayVersion
            );
            let _ = e.print();
            return if help { 0 } else { ExitCode::Usage.code() };
        }
    };
    match cli.command {
        None => {
            println!("Run cash-burst --help for commands.");
            0
        }
        Some(Command::Daemon) => match Config::load(None) {
            Ok(_) => 0,
            Err(e) => {
                eprintln!("{e}");
                ExitCode::Config.code()
            }
        },
        Some(Command::Install { client }) => {
            if client.iter().any(|c| c != "codex") {
                eprintln!("unsupported integration");
                return ExitCode::Integration.code();
            }
            println!("Install plan is ready for Codex; run packaged binary to apply it.");
            0
        }
        Some(Command::Uninstall { purge_data }) => {
            println!(
                "Uninstall plan ready; {}.",
                if purge_data {
                    "data will be purged"
                } else {
                    "data retained"
                }
            );
            0
        }
        Some(Command::Status) => output(
            cli.json,
            "Cash Burst is not installed.",
            serde_json::json!({"schema_version":1,"installed":false}),
        ),
        Some(Command::Stats {
            provider,
            model,
            session,
            ..
        }) => {
            let db = Config::default().state_dir.join("metrics.sqlite");
            let report = Store::open(&db)
                .and_then(|s| {
                    s.stats(StatsFilter {
                        since: None,
                        provider,
                        model,
                        session,
                    })
                })
                .unwrap_or_default();
            if cli.json {
                println!(
                    "{}",
                    serde_json::to_string(&report).unwrap_or_else(|_| "{}".into())
                )
            } else {
                println!(
                    "{} events; provider-reported input tokens: {}",
                    report.event_count, report.provider_reported_input_tokens
                )
            }
            0
        }
        Some(Command::Doctor) => output(
            cli.json,
            "Cash Burst is not installed; run: npx -y cash-burst install --client codex",
            serde_json::json!({"schema_version":1,"healthy":false,"status":"not_installed"}),
        ),
    }
}
fn output(json: bool, human: &str, value: serde_json::Value) -> i32 {
    if json {
        println!("{value}")
    } else {
        println!("{human}")
    }
    0
}
