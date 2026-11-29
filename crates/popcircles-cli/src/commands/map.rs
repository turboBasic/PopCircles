use std::fs;
use std::io::Write as _;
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

pub(crate) fn save_combined(
    document: &str,
    query_stem: &str,
    json_override: Option<&Path>,
    map_override: Option<&Path>,
    roots: &RuntimePaths,
) -> Result<PathBuf, Failure> {
    let stem = output_stem(document, query_stem)?;
    let json_output =
        json_override.map_or_else(|| PathBuf::from(format!("{stem}.json")), Path::to_path_buf);
    let map_output =
        map_override.map_or_else(|| PathBuf::from(format!("{stem}.png")), Path::to_path_buf);
    make_room_for(&json_output)?;
    make_room_for(&map_output)?;
    if same_destination(&json_output, &map_output)? {
        return Err(Failure::bad_input(
            "JSON and map outputs must be different paths".to_owned(),
        ));
    }
    refuse_existing(&json_output)?;
    refuse_existing(&map_output)?;

    let json_parent = output_parent(&json_output);
    let map_parent = output_parent(&map_output);
    let json_temporary = Builder::new()
        .prefix(".popcircles-result-")
        .tempdir_in(json_parent)
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    let map_temporary = Builder::new()
        .prefix(".popcircles-map-")
        .tempdir_in(map_parent)
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    let staged_json = json_temporary.path().join("result.json");
    fs::write(&staged_json, document).map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    let staged_document = map_temporary.path().join("result.json");
    let staged_map = map_temporary.path().join(format!(
        "map.{}",
        map_output.extension().map_or_else(
            || "png".to_owned(),
            |extension| extension.to_string_lossy().into_owned()
        )
    ));
    fs::write(&staged_document, document).map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    render_to_path(&staged_document, roots, &staged_map)?;
    if !staged_map.is_file() {
        return Err(Failure {
            code: EXIT_FAILURE,
            message: format!(
                "private Python map runtime did not create {}",
                staged_map.display()
            ),
        });
    }

    fs::hard_link(&staged_json, &json_output)
        .map_err(|error| publish_failure(&json_output, &error))?;
    if let Err(error) = fs::hard_link(&staged_map, &map_output) {
        let cleanup = fs::remove_file(&json_output);
        let failure = publish_failure(&map_output, &error);
        return match cleanup {
            Ok(()) => Err(failure),
            Err(cleanup_error) => Err(Failure {
                code: EXIT_FAILURE,
                message: format!(
                    "{}; could not remove JSON output {} after the map publish failed: {cleanup_error}",
                    failure.message,
                    json_output.display()
                ),
            }),
        };
    }
    Ok(map_output)
}

fn render_to_path(document: &Path, roots: &RuntimePaths, output: &Path) -> Result<(), Failure> {
    let result = Command::new(roots.private_runtime())
        .arg("render")
        .arg("--document")
        .arg(document)
        .arg("--support-root")
        .arg(&roots.support_root)
        .arg("--data-root")
        .arg(&roots.data_root)
        .arg("--output")
        .arg(output)
        .arg("--projection")
        .arg("plate-carree")
        .output()
        .map_err(|error| Failure {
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
    std::io::stderr()
        .write_all(&result.stderr)
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))
}

fn output_stem(document: &str, query_stem: &str) -> Result<String, Failure> {
    let document: serde_json::Value =
        serde_json::from_str(document).map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    let result = &document["result"];
    if result["country"].is_object() {
        let country = result["country"]["id"].as_str().ok_or_else(|| {
            Failure::bad_input("country result does not declare its resolved country ID")
        })?;
        let resolution = result["selection"]["resolution"].as_u64().ok_or_else(|| {
            Failure::bad_input("country result does not declare its effective resolution")
        })?;
        Ok(format!(
            "country-{}-{query_stem}-r{resolution}",
            filename_component(country)
        ))
    } else {
        let lon_step = document["provenance"]["grid"]["lon_step"]
            .as_f64()
            .ok_or_else(|| Failure::bad_input("result does not declare its effective grid"))?;
        let lat_step = document["provenance"]["grid"]["lat_step"]
            .as_f64()
            .ok_or_else(|| Failure::bad_input("result does not declare its effective grid"))?;
        let longitude = format_arcminutes(lon_step.abs() * 60.0);
        let latitude = format_arcminutes(lat_step.abs() * 60.0);
        let resolution = if longitude == latitude {
            format!("{longitude}arcmin")
        } else {
            format!("{longitude}x{latitude}arcmin")
        };
        Ok(format!("{query_stem}-{resolution}"))
    }
}

fn format_arcminutes(arcminutes: f64) -> String {
    arcminutes.to_string()
}

fn filename_component(value: &str) -> String {
    let mut encoded = String::with_capacity(value.len());
    for byte in value.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.') {
            encoded.push(char::from(byte));
        } else {
            use std::fmt::Write as _;
            let _ = write!(encoded, "%{byte:02X}");
        }
    }
    encoded
}

fn output_parent(path: &Path) -> &Path {
    path.parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."))
}

fn same_destination(left: &Path, right: &Path) -> Result<bool, Failure> {
    if left == right {
        return Ok(true);
    }
    let left_parent = fs::canonicalize(output_parent(left))
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    let right_parent = fs::canonicalize(output_parent(right))
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    Ok(left_parent == right_parent && left.file_name() == right.file_name())
}

fn publish_failure(path: &Path, error: &std::io::Error) -> Failure {
    if error.kind() == std::io::ErrorKind::AlreadyExists {
        Failure::bad_input(format!(
            "output already exists: {}; it was left unchanged",
            path.display()
        ))
    } else {
        Failure::new(EXIT_FAILURE, &error)
    }
}
