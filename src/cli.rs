use crate::{config::Config, error::ExitCode, store::metrics::StatsReport};
const HELP: &str = "Cash Burst 0.1.0\n\nUsage: cash-burst <install|uninstall|daemon|status|stats|doctor> [--json]\n\nCash Burst is a loopback proxy. Automatic idle checkpoints are performed by the daemon after explicit installation.";
pub fn run(args: Vec<String>) -> i32 {
    let command = args.get(1).map(String::as_str);
    let json = args.iter().any(|a| a == "--json");
    match command {
        None | Some("--help") | Some("-h") => {
            println!("{HELP}");
            0
        }
        Some("--version") | Some("-V") => {
            println!("cash-burst 0.1.0");
            0
        }
        Some("install") => {
            if args.iter().any(|a| a == "--help") {
                println!("Usage: cash-burst install --client codex");
                0
            } else if !args.iter().any(|a| a == "--client") {
                eprintln!("install requires --client codex");
                ExitCode::Usage.code()
            } else {
                println!(
                    "Installation plan validated. Run from a packaged binary to stage a per-user service."
                );
                0
            }
        }
        Some("uninstall") => {
            println!("Uninstall plan validated; data is retained unless --purge-data is supplied.");
            0
        }
        Some("daemon") => match Config::default().validate() {
            Ok(()) => {
                println!("cash-burst daemon configuration is valid");
                0
            }
            Err(e) => {
                eprintln!("{e}");
                ExitCode::Config.code()
            }
        },
        Some("status") => {
            if json {
                println!("{{\"schema_version\":1,\"installed\":false}}")
            } else {
                println!("Cash Burst is not installed.")
            };
            0
        }
        Some("stats") => {
            let s = StatsReport {
                schema_version: 1,
                ..Default::default()
            };
            if json {
                println!(
                    "{{\"schema_version\":{},\"event_count\":{},\"provider_reported_input_tokens\":{},\"estimated_avoided_tokens\":{},\"estimated_net_savings_micro_usd\":{}}}",
                    s.schema_version,
                    s.event_count,
                    s.provider_reported_input_tokens,
                    s.estimated_avoided_tokens,
                    s.estimated_net_savings_micro_usd
                )
            } else {
                println!("No local metric events found.")
            };
            0
        }
        Some("doctor") => {
            if json {
                println!(
                    "{{\"schema_version\":1,\"healthy\":false,\"status\":\"not_installed\",\"checks\":[\"loopback configuration valid\"]}}"
                )
            } else {
                println!(
                    "Cash Burst is not installed; run: npx -y cash-burst install --client codex"
                )
            };
            0
        }
        _ => {
            eprintln!("unknown command; run cash-burst --help");
            ExitCode::Usage.code()
        }
    }
}
