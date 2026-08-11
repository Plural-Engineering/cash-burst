#![forbid(unsafe_code)]
fn main() {
    std::process::exit(cash_burst::cli::run(std::env::args().collect()));
}
