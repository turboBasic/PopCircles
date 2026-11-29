use std::collections::BTreeSet;
use std::fs;
use std::path::{Component, Path};

use serde::Deserialize;
use tempfile::Builder;

use crate::commands::country::{self, download_file};
use crate::config::Configuration;
use crate::failure::Failure;
use crate::paths::RuntimePaths;
use crate::prepared::{PreparedManifest, fingerprint_file};
use crate::registry::Registry;

#[allow(
    clippy::too_many_lines,
    reason = "metadata validation, staging and atomic publication form one download transaction"
)]
pub(crate) fn get(roots: &RuntimePaths, dataset: Option<&str>) -> Result<String, Failure> {
    let registry = Registry::load_with_roots(&roots.registry_path(), roots)
        .map_err(|error| Failure::registry(&error))?;
    if let Some(dataset) = dataset {
        return get_registered(roots, &registry, dataset);
    }

    let configuration = Configuration::load_with_roots(None, roots)
        .map_err(|error| Failure::bad_input(error.to_string()))?;
    let (combination, resolution) = configuration
        .combination(None, None)
        .map_err(|error| Failure::bad_input(error.to_string()))?;
    let selection = default_selection(roots, &configuration, combination, &registry)?;
    let mut datasets = Vec::with_capacity(selection.len());
    for dataset in &selection {
        let report = get_registered(roots, &registry, dataset)?;
        datasets.push(
            serde_json::from_str::<serde_json::Value>(&report)
                .map_err(|error| Failure::bad_input(error.to_string()))?,
        );
    }
    let country_bundle =
        country::fetch(None, Some(&combination.id), Some(resolution), false, roots)?;
    let bundle_directory = combination.resolutions[&resolution]
        .local
        .as_deref()
        .ok_or_else(|| Failure::bad_input("default country bundle has no install directory"))?;
    let manifest_path = bundle_directory.join("manifest.json");
    let manifest_bytes = fs::read(&manifest_path).map_err(|error| {
        Failure::bad_input(format!(
            "could not read the installed country bundle manifest: {error}"
        ))
    })?;
    let manifest: PreparedManifest = serde_json::from_slice(&manifest_bytes).map_err(|error| {
        Failure::bad_input(format!("installed country bundle is invalid: {error}"))
    })?;
    let payload_bytes = manifest
        .features
        .iter()
        .filter_map(|feature| feature.table.as_ref())
        .map(|payload| payload.payload_length)
        .try_fold(0_u64, u64::checked_add)
        .ok_or_else(|| Failure::bad_input("country bundle byte count overflowed"))?;
    let manifest_length = u64::try_from(manifest_bytes.len()).map_err(|error| {
        Failure::bad_input(format!("country bundle manifest is too large: {error}"))
    })?;
    let bundle_bytes = manifest_length
        .checked_add(payload_bytes)
        .ok_or_else(|| Failure::bad_input("country bundle byte count overflowed"))?;
    let country_bundle = serde_json::from_str::<serde_json::Value>(&country_bundle)
        .map_err(|error| Failure::bad_input(error.to_string()))?;
    let credits = [&manifest.population_source, &manifest.boundary_source]
        .into_iter()
        .map(|source| {
            let dataset = source.name.strip_prefix("dataset:");
            let licence = dataset.and_then(|name| {
                registry
                    .rows()
                    .find(|(registered, _, _)| *registered == name)
                    .and_then(|(_, _, metadata)| metadata.licence.as_deref())
            });
            serde_json::json!({
                "source": &source.name,
                "licence": licence,
                "attribution": source.attribution.as_deref(),
            })
        })
        .collect::<Vec<_>>();
    Ok(serde_json::json!({
        "datasets": datasets,
        "country_bundle": {
            "install": country_bundle,
            "bytes": bundle_bytes,
            "credits": credits,
        },
    })
    .to_string())
}

fn default_selection(
    roots: &RuntimePaths,
    configuration: &Configuration,
    combination: &crate::config::Combination,
    registry: &Registry,
) -> Result<Vec<String>, Failure> {
    let text =
        fs::read_to_string(roots.support_root.join("data/presentation.toml")).map_err(|error| {
            Failure::bad_input(format!("could not read map dataset defaults: {error}"))
        })?;
    let presentation: PresentationSources = toml::from_str(&text).map_err(|error| {
        Failure::bad_input(format!("map dataset defaults are invalid: {error}"))
    })?;
    let mut datasets = BTreeSet::from([configuration.default_population_dataset.clone()]);
    let boundary_dataset = combination
        .boundary_source
        .strip_prefix("dataset:")
        .ok_or_else(|| {
            Failure::bad_input("the default country combination must use a registered boundary")
        })?;
    datasets.insert(boundary_dataset.to_owned());
    datasets.extend(presentation.map_sources.fetchable_defaults());

    for dataset in &datasets {
        let Some((_, _, metadata)) = registry.rows().find(|(name, _, _)| *name == dataset) else {
            return Err(Failure::bad_input(format!(
                "default dataset `{dataset}` is not registered"
            )));
        };
        if metadata.fetch_url.is_none() {
            return Err(Failure::bad_input(format!(
                "default dataset `{dataset}` has no downloadable source"
            )));
        }
    }
    Ok(datasets.into_iter().collect())
}

#[derive(Deserialize)]
struct PresentationSources {
    map_sources: MapSources,
}

#[derive(Deserialize)]
struct MapSources {
    terrain_default: String,
    lakes: String,
    rivers: String,
    roads: String,
    places: String,
}

impl MapSources {
    fn fetchable_defaults(&self) -> [String; 5] {
        [
            self.terrain_default.clone(),
            self.lakes.clone(),
            self.rivers.clone(),
            self.roads.clone(),
            self.places.clone(),
        ]
    }
}

#[allow(
    clippy::too_many_lines,
    reason = "metadata checks, verification and publication form one file transaction"
)]
fn get_registered(
    roots: &RuntimePaths,
    registry: &Registry,
    dataset: &str,
) -> Result<String, Failure> {
    let Some((_, path, metadata)) = registry.rows().find(|(name, _, _)| *name == dataset) else {
        return Err(Failure::bad_input(format!(
            "`{dataset}` is not a registered dataset"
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

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "the fixture asserts committed registry invariants"
)]
mod tests {
    use super::*;

    #[test]
    fn default_selection_includes_the_configured_boundary_and_default_map_sources() {
        let roots = RuntimePaths::discover();
        let configuration = Configuration::load_with_roots(None, &roots).unwrap();
        let (combination, _) = configuration.combination(None, None).unwrap();
        let registry = Registry::load_with_roots(&roots.registry_path(), &roots).unwrap();
        let selected = default_selection(&roots, &configuration, combination, &registry).unwrap();
        assert_eq!(
            selected,
            [
                "etopo-2022-60s",
                "gisco-countries-2024-1m",
                "natural-earth-10m-lakes-v5.0.0",
                "natural-earth-10m-rivers-lake-centerlines-v5.0.0",
                "natural-earth-10m-roads-v5.0.0",
                "populated-places-1to10m",
                "population-count-2020-10arcmin",
            ]
        );

        let mut bytes = 0_u64;
        for dataset in &selected {
            let (_, _, metadata) = registry
                .rows()
                .find(|(name, _, _)| *name == dataset)
                .unwrap();
            let row_bytes = metadata.bytes.unwrap();
            assert!(
                metadata
                    .fetch_url
                    .as_deref()
                    .unwrap()
                    .starts_with("https://")
            );
            assert_eq!(metadata.sha256.as_deref().unwrap().len(), 64);
            assert!(
                metadata
                    .licence
                    .as_deref()
                    .is_some_and(|text| !text.is_empty())
            );
            assert!(metadata.attribution.is_some());
            bytes = bytes.checked_add(row_bytes).unwrap();
        }
        assert_eq!(bytes, 609_364_793);
    }
}
