use std::fs;
use std::path::{Component, Path};

use tempfile::Builder;

use crate::commands::country::download_file;
use crate::failure::Failure;
use crate::paths::RuntimePaths;
use crate::prepared::fingerprint_file;
use crate::registry::Registry;

#[allow(
    clippy::too_many_lines,
    reason = "metadata validation, staging and atomic publication form one download transaction"
)]
pub(crate) fn get(roots: &RuntimePaths, dataset: &str) -> Result<String, Failure> {
    let registry = Registry::load_with_roots(&roots.registry_path(), roots)
        .map_err(|error| Failure::registry(&error))?;
    let Some((_, path, metadata)) = registry.rows().find(|(name, _, _)| *name == dataset) else {
        let known = registry
            .rows()
            .map(|(name, _, _)| name)
            .collect::<Vec<_>>()
            .join(", ");
        return Err(Failure::bad_input(format!(
            "`{dataset}` is not a registered dataset; the registered ones are {known}"
        )));
    };
    let Some(url) = metadata.fetch_url.as_deref() else {
        return Err(Failure::bad_input(format!(
            "dataset `{dataset}` is already included with the installed support files"
        )));
    };
    let Some(expected_bytes) = metadata.bytes else {
        return Err(Failure::bad_input(format!(
            "dataset `{dataset}` has no registered byte length"
        )));
    };
    let Some(expected_digest) = metadata.sha256.as_deref() else {
        return Err(Failure::bad_input(format!(
            "dataset `{dataset}` has no registered SHA-256"
        )));
    };
    let Some(licence) = metadata
        .licence
        .as_deref()
        .filter(|value| !value.trim().is_empty())
    else {
        return Err(Failure::bad_input(format!(
            "dataset `{dataset}` has no registered licence"
        )));
    };
    let Some(attribution) = metadata.attribution.as_deref() else {
        return Err(Failure::bad_input(format!(
            "dataset `{dataset}` has no registered attribution"
        )));
    };
    if path
        .strip_prefix(&roots.data_root)
        .map_or(true, |relative| {
            !relative
                .components()
                .all(|component| matches!(component, Component::Normal(_)))
        })
    {
        return Err(Failure::bad_input(format!(
            "dataset `{dataset}` has an unsafe registered path"
        )));
    }
    let allow_http = validate_download_url(url)?;

    fs::create_dir_all(&roots.data_root)
        .map_err(|error| Failure::bad_input(format!("could not create the data root: {error}")))?;
    let parent = path.parent().ok_or_else(|| {
        Failure::bad_input(format!(
            "dataset `{dataset}` has no registered parent directory"
        ))
    })?;
    fs::create_dir_all(parent).map_err(|error| {
        Failure::bad_input(format!("could not create {}: {error}", parent.display()))
    })?;
    let data_root = fs::canonicalize(&roots.data_root)
        .map_err(|error| Failure::bad_input(format!("could not resolve the data root: {error}")))?;
    let canonical_parent = fs::canonicalize(parent).map_err(|error| {
        Failure::bad_input(format!("could not resolve {}: {error}", parent.display()))
    })?;
    if !canonical_parent.starts_with(&data_root) {
        return Err(Failure::bad_input(format!(
            "dataset `{dataset}` resolves outside the application data root"
        )));
    }

    if let Ok(existing) = fs::symlink_metadata(path) {
        if existing.file_type().is_symlink() || !existing.is_file() {
            return Err(Failure::bad_input(format!(
                "{} already exists and is not a regular dataset file; it was left unchanged",
                path.display()
            )));
        }
        let existing_matches = existing.len() == expected_bytes
            && fingerprint_file(path)
                .is_ok_and(|digest| digest.eq_ignore_ascii_case(expected_digest));
        if !existing_matches {
            return Err(Failure::bad_input(format!(
                "{} already exists but does not match the registered dataset; it was left unchanged",
                path.display()
            )));
        }
        return Ok(download_report(
            dataset,
            path,
            expected_bytes,
            licence,
            attribution,
            "already present",
        ));
    }

    let staging = Builder::new()
        .prefix(".data-download-")
        .tempdir_in(parent)
        .map_err(|error| Failure::bad_input(format!("could not stage dataset: {error}")))?;
    let staged_path = staging.path().join("dataset");
    let (actual_bytes, actual_digest) =
        download_file(url, &staged_path, expected_bytes, allow_http)?;
    if actual_bytes != expected_bytes || !actual_digest.eq_ignore_ascii_case(expected_digest) {
        return Err(Failure::bad_input(format!(
            "downloaded dataset `{dataset}` failed its registered byte-length or SHA-256 check"
        )));
    }
    fs::hard_link(&staged_path, path).map_err(|error| {
        Failure::bad_input(format!(
            "could not publish verified dataset at {}: {error}; any existing file was left unchanged",
            path.display()
        ))
    })?;
    let _ = staging.close();

    Ok(download_report(
        dataset,
        path,
        actual_bytes,
        licence,
        attribution,
        "downloaded",
    ))
}

fn validate_download_url(url: &str) -> Result<bool, Failure> {
    let secure_remainder = url.strip_prefix("https://");
    let loopback_remainder = url.strip_prefix("http://");
    let authority = secure_remainder
        .or(loopback_remainder)
        .and_then(|rest| rest.split(['/', '?', '#']).next());
    let local_http = loopback_remainder.is_some_and(|_| {
        authority.is_some_and(|authority| {
            let authority = authority.to_ascii_lowercase();
            matches!(authority.as_str(), "localhost" | "127.0.0.1" | "[::1]")
                || ["localhost:", "127.0.0.1:", "[::1]:"]
                    .iter()
                    .any(|prefix| authority.starts_with(prefix))
        })
    });
    if authority.is_none_or(|authority| authority.is_empty() || authority.contains('@'))
        || url.contains(['?', '#'])
        || (secure_remainder.is_none() && !local_http)
    {
        return Err(Failure::bad_input(format!(
            "dataset URL must be HTTPS without credentials, query or fragment: {url}"
        )));
    }
    Ok(local_http)
}

fn download_report(
    dataset: &str,
    path: &Path,
    bytes: u64,
    licence: &str,
    attribution: &str,
    status: &str,
) -> String {
    serde_json::json!({
        "dataset": dataset,
        "path": path,
        "bytes": bytes,
        "licence": licence,
        "attribution": attribution,
        "status": status,
    })
    .to_string()
}
