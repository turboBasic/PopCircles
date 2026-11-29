use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use tempfile::Builder;

use crate::commands::make_room_for;
use crate::coverage::enrich_document;
use crate::failure::{EXIT_FAILURE, Failure};
use crate::paths::RuntimePaths;

pub(crate) struct MapArgs {
    pub(crate) input: PathBuf,
    pub(crate) output: Option<PathBuf>,
    pub(crate) projection: String,
    pub(crate) no_coastlines: bool,
}

pub(crate) fn render(args: &MapArgs, roots: &RuntimePaths) -> Result<String, Failure> {
    let input = fs::read_to_string(&args.input).map_err(|error| {
        Failure::bad_input(format!(
            "could not read result document {}: {error}",
            args.input.display()
        ))
    })?;
    let output = args
        .output
        .clone()
        .unwrap_or_else(|| args.input.with_extension("png"));
    make_room_for(&output)?;
    refuse_existing(&output)?;

    let parent = output
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let temporary = Builder::new()
        .prefix(".popcircles-map-")
        .tempdir_in(parent)
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    let document_path = temporary.path().join("result.json");
    let extension = output.extension().map_or_else(
        || "png".to_owned(),
        |extension| extension.to_string_lossy().into_owned(),
    );
    let staged_output = temporary.path().join(format!("map.{extension}"));
    let enriched = enrich_document(&input, &roots.private_runtime(), roots)?;
    fs::write(&document_path, enriched).map_err(|error| Failure::new(EXIT_FAILURE, &error))?;

    let mut command = Command::new(roots.private_runtime());
    command
        .arg("render")
        .arg("--document")
        .arg(&document_path)
        .arg("--support-root")
        .arg(&roots.support_root)
        .arg("--data-root")
        .arg(&roots.data_root)
        .arg("--output")
        .arg(&staged_output)
        .arg("--projection")
        .arg(&args.projection);
    if args.no_coastlines {
        command.arg("--no-coastlines");
    }
    let result = command.output().map_err(|error| Failure {
        code: EXIT_FAILURE,
        message: format!(
            "could not run private Python map runtime at {}: {error}; install it with `mise run package:python`",
            roots.private_runtime().display()
        ),
    })?;
    if !result.status.success() {
        let stderr = String::from_utf8_lossy(&result.stderr).trim().to_owned();
        let detail = if stderr.is_empty() {
            format!("exit status {}", result.status)
        } else {
            stderr
        };
        return Err(Failure {
            code: EXIT_FAILURE,
            message: format!("private Python map runtime failed: {detail}"),
        });
    }
    if !staged_output.is_file() {
        return Err(Failure {
            code: EXIT_FAILURE,
            message: format!(
                "private Python map runtime did not create {}",
                staged_output.display()
            ),
        });
    }
    fs::hard_link(&staged_output, &output).map_err(|error| {
        if error.kind() == std::io::ErrorKind::AlreadyExists {
            Failure::bad_input(format!(
                "map output already exists: {}; it was left unchanged",
                output.display()
            ))
        } else {
            Failure::new(EXIT_FAILURE, &error)
        }
    })?;

    Ok(output.display().to_string())
}

fn refuse_existing(path: &Path) -> Result<(), Failure> {
    match fs::symlink_metadata(path) {
        Ok(_) => Err(Failure::bad_input(format!(
            "map output already exists: {}; it was left unchanged",
            path.display()
        ))),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(Failure::new(EXIT_FAILURE, &error)),
    }
}
