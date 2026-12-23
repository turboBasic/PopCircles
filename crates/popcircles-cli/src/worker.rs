use std::io::Read as _;
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Instant;

use clap::Parser;
use serde::Deserialize;

use crate::args::parse_log_level;
use crate::failure::{EXIT_BAD_INPUT, EXIT_FAILURE, Failure};
use crate::observe::StderrLog;
use crate::paths::RuntimePaths;
use crate::{Cli, Command};

const VERSION: u32 = 1;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    version: u32,
    args: Vec<String>,
    support_root: PathBuf,
    data_root: PathBuf,
    config: Option<PathBuf>,
    log_level: String,
}

pub(crate) fn run(started: Instant) -> ExitCode {
    match execute(started) {
        Ok(document) => {
            println!("{document}");
            ExitCode::SUCCESS
        }
        Err(failure) => {
            eprintln!("{}", failure.message);
            ExitCode::from(failure.code)
        }
    }
}

fn execute(started: Instant) -> Result<String, Failure> {
    if std::env::args_os().count() != 2 {
        return Err(Failure::bad_input(
            "worker mode accepts its operation only through stdin",
        ));
    }
    let mut bytes = Vec::new();
    std::io::stdin().read_to_end(&mut bytes).map_err(|error| {
        Failure::bad_input(format!("worker request could not be read: {error}"))
    })?;
    let request: Request = serde_json::from_slice(&bytes).map_err(|error| {
        Failure::bad_input(format!("worker request is not valid JSON: {error}"))
    })?;
    if request.version != VERSION {
        return Err(Failure::bad_input(format!(
            "unsupported worker request version {}; expected {VERSION}",
            request.version
        )));
    }
    if request.args.is_empty() {
        return Err(Failure::bad_input("worker request must name one operation"));
    }
    if request.args.iter().any(|arg| {
        arg == "--config"
            || arg.starts_with("--config=")
            || arg == "--log-level"
            || arg.starts_with("--log-level=")
    }) {
        return Err(Failure::bad_input(
            "worker config and log level must be supplied in the request fields",
        ));
    }
    let level = parse_log_level(&request.log_level).map_err(Failure::bad_input)?;
    if !request.support_root.is_absolute() || !request.data_root.is_absolute() {
        return Err(Failure::bad_input(
            "worker support_root and data_root must be absolute paths",
        ));
    }
    if !request.support_root.is_dir() {
        return Err(Failure::bad_input(format!(
            "worker support root does not exist: {}",
            request.support_root.display()
        )));
    }

    RuntimePaths::install_worker_roots(RuntimePaths {
        support_root: request.support_root,
        data_root: request.data_root,
        installed: true,
    })
    .map_err(|_| Failure::bad_input("worker roots were already configured"))?;

    let mut args = vec!["popcircles".to_owned()];
    args.extend(request.args);
    args.push("--log-level".to_owned());
    args.push(request.log_level);
    if let Some(config) = request.config {
        args.push("--config".to_owned());
        args.push(config.to_string_lossy().into_owned());
    }
    let cli = Cli::try_parse_from(args).map_err(|error| Failure {
        code: EXIT_BAD_INPUT,
        message: error.to_string(),
    })?;
    if matches!(cli.command, Command::Map { .. }) || has_map_output(&cli.command) {
        return Err(Failure::bad_input(
            "map rendering is not supported by the Rust worker",
        ));
    }
    StderrLog::install(started, level);
    let document = crate::run(
        cli.command,
        cli.config.as_deref(),
        &RuntimePaths::discover(),
        false,
    )?;
    validate_output(&document)?;
    Ok(document)
}

fn validate_output(document: &str) -> Result<(), Failure> {
    let shape: serde_json::Value = serde_json::from_str(document).map_err(|error| Failure {
        code: EXIT_FAILURE,
        message: format!("worker operation returned invalid JSON: {error}"),
    })?;
    if !shape.is_object() {
        return Err(Failure {
            code: EXIT_FAILURE,
            message: "worker operation returned an unexpected JSON shape".to_owned(),
        });
    }
    Ok(())
}

fn has_map_output(command: &Command) -> bool {
    match command {
        Command::MostPopulous { map_output, .. }
        | Command::SmallestForShare { map_output, .. }
        | Command::Country {
            command: crate::CountryCommand::Smallest { map_output, .. },
        } => map_output.map,
        _ => false,
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;

    #[test]
    fn worker_output_must_be_one_json_object() {
        assert!(validate_output(r#"{"document":"distance"}"#).is_ok());
        assert!(validate_output("[]").is_err());
        assert!(validate_output("{} {} ").is_err());
    }
}
