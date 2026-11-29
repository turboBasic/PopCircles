// The four search commands run for real, against a cache this file builds. What only a real invocation
// can check is here and nothing else: that stdout is one JSON document, that stderr stays out of it, that
// the exit code is the class the failure falls in, and that the document names the table it was answered
// from. The wire format itself is snapshotted in the library, over `report`'s own types — see ADR 0004
// and `FU-03`, whose tripwire watches `crates/popcircles/src/snapshots/` and would not see a
// snapshot kept here.
//
// Synthetic caches need no raster. `Synthetic` is public and unconditional, so the fixture streams into a real cache
// through the writer a build uses, and the suite passes on a checkout with no raster in it.

// unwrap/expect are warn at workspace level and lint:rust runs --all-targets, so tests need this narrow
// exemption; docs/ai/code.md allows both in tests. cast_precision_loss likewise — the largest cell is 648,
// which u32 -> f32 holds exactly.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::cast_precision_loss)]

use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt as _;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use popcircles::geodesy::LatLon;
use popcircles::grid::Grid;
use popcircles::raster::Synthetic;
use popcircles::table::cache::Cache;
use popcircles::table::{Decimation, build};
use sha2::{Digest, Sha256};
use tempfile::TempDir;

const WIDTH: u32 = 36;
const HEIGHT: u32 = 18;

/// The registry raster's sentinel, so the fixture reaches the table by the path a real raster takes.
const NODATA: f32 = -3.402_823e38;

/// Distinct at every cell, so a payload read at the wrong offset shows up as a wrong sum.
fn dense(row: u32, col: u32) -> f32 {
    (row * WIDTH + col + 1) as f32
}

/// The library's spelling of a digest, which is what a build prints and a flag takes back.
fn hexadecimal(digest: u64) -> String {
    format!("{digest:#018x}")
}

/// A cache built from a synthetic raster, under a directory that goes away with the test.
struct Fixture {
    directory: TempDir,
    digest: u64,
}

impl Fixture {
    /// Ten degrees a side and closing in longitude, which is `report.rs`'s fixture and `circle.rs`'s: the
    /// smallest whole-globe shape a kernel accepts.
    fn grid() -> Grid {
        Grid::new(
            WIDTH,
            HEIGHT,
            LatLon {
                lat: 90.0,
                lon: -180.0,
            },
            10.0,
            -10.0,
        )
        .expect("a 36 x 18 whole-globe grid is valid")
    }

    fn build() -> Self {
        Self::named("population-count-2020-30arcsec")
    }

    /// The same cache, published under a dataset name — which is what `table build --dataset` writes and
    /// what a document answered from such a table has to carry.
    fn named(dataset: &str) -> Self {
        Self::over(dense, Some(dataset))
    }

    /// Everyone in a four-cell patch and the sentinel everywhere else, which is the shape whose answer the
    /// arithmetic cannot separate: every circle holding the four holds the same 400 people, so every
    /// reaching probe's margin against a target of everyone is zero.
    ///
    /// `NODATA` rather than a plain zero outside the patch, so the fixture reaches the ambiguous case
    /// through the nodata-to-zero conversion a real raster takes rather than around it. The library's own
    /// tests build this shape with a helper private to them; this is the same four cells, rebuilt.
    fn clustered() -> Self {
        Self::over(
            |row, col| {
                let inside = (8..=9).contains(&row) && (15..=16).contains(&col);
                if inside { 100.0 } else { NODATA }
            },
            Some("population-count-2020-30arcsec"),
        )
    }

    fn over(cell: impl Fn(u32, u32) -> f32, dataset: Option<&str>) -> Self {
        let directory = TempDir::new().expect("a temporary directory");
        let fixture = Self {
            directory,
            digest: 0,
        };
        let grid = Self::grid();
        let rows: Vec<Vec<f32>> = (0..HEIGHT)
            .map(|row| (0..WIDTH).map(|col| cell(row, col)).collect())
            .collect();
        fixture.register_settlements(&rows);
        fixture.refresh_boundary_digest();
        let source = Synthetic::new(grid, NODATA, rows).expect("the rows are the grid's shape");

        let cache = Cache::new(fixture.directory.path().join("table"));
        let mut writer = cache.writer().expect("a writer under a fresh directory");
        let built = build(source, Decimation::none(grid), &mut (), |row| {
            writer.write_row(row)
        })
        .expect("a synthetic source and a fresh cache cannot fail");
        writer
            .publish(&built, dataset)
            .expect("the cache publishes");

        let fixture = Self {
            digest: built.digest,
            ..fixture
        };
        install_fake_coverage_runtime(&fixture, false);
        fixture
    }

    fn cache_base(&self) -> PathBuf {
        self.directory.path().join("table")
    }

    fn write_places(&self, places: &[(&str, &str, f64, f64)]) {
        let features: Vec<_> = places
            .iter()
            .map(|(name, country, lat, lon)| {
                serde_json::json!({
                    "type": "Feature",
                    "properties": {"NAME": name, "ADM0NAME": country},
                    "geometry": {"type": "Point", "coordinates": [lon, lat]},
                })
            })
            .collect();
        self.write_place_features(&features);
    }

    fn write_centres(&self, centres: &[[f64; 2]]) {
        let features: Vec<_> = centres
            .iter()
            .enumerate()
            .map(|(index, centre)| {
                serde_json::json!({
                    "type": "Feature",
                    "properties": {
                        "NAME": format!("Place {index}"),
                        "ADM0NAME": "Fixture",
                    },
                    "geometry": {"type": "Point", "coordinates": [centre[1], centre[0]]},
                })
            })
            .collect();
        self.write_place_features(&features);
    }

    fn write_place_features(&self, features: &[serde_json::Value]) {
        let path = self
            .directory
            .path()
            .join("data/settlements/populated-places-1to10m.geojson");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(
            path,
            serde_json::to_vec(&serde_json::json!({
                "type": "FeatureCollection",
                "features": features,
            }))
            .unwrap(),
        )
        .unwrap();
    }

    fn register_settlements(&self, rows: &[Vec<f32>]) {
        let data = self.directory.path().join("data");
        std::fs::create_dir_all(&data).unwrap();
        std::fs::create_dir_all(data.join("population")).unwrap();
        std::fs::write(
            data.join("population/population-count-2020-30arcsec.tif"),
            synthetic_tiff_with(|row, col| rows[row as usize][col as usize]),
        )
        .unwrap();
        std::fs::create_dir_all(data.join("boundaries")).unwrap();
        std::fs::write(
            data.join("boundaries/gisco-countries-2024-1m.geojson"),
            r#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"CNTR_ID":"XX","NAME_ENGL":"Fixture"},"geometry":{"type":"Polygon","coordinates":[[[-50,-50],[50,-50],[50,70],[-50,70],[-50,-50]]]}}]}"#,
        ).unwrap();
        std::fs::write(
            data.join("registry.toml"),
            r#"
[datasets.population-count-2020-30arcsec]
kind = "population-raster"
path = "data/population/population-count-2020-30arcsec.tif"
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38

[datasets.gisco-countries-2024-1m]
kind = "boundary-vector"
path = "data/boundaries/gisco-countries-2024-1m.geojson"
sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
format = "GeoJSON"
crs = "EPSG:4326"
axis_order = "longitude-latitude"
feature_count = 1
revision = "fixture"
source_id_field = "CNTR_ID"
identity_policy = "fixture"
attribution = "Fixture boundary credit"

[datasets.populated-places-1to10m]
kind = "settlement-vector"
path = "data/settlements/populated-places-1to10m.geojson"
"#,
        )
        .unwrap();
        std::fs::write(
            data.join("config.toml"),
            r#"
[defaults]
population_dataset = "population-count-2020-30arcsec"
country_combination = "fixture"

[combinations.fixture]
population_source = "dataset:population-count-2020-30arcsec"
boundary_source = "dataset:gisco-countries-2024-1m"
default_resolution = 1

[combinations.fixture.resolutions.1]
local = "out/countries/fixture/1"
"#,
        )
        .unwrap();
        self.write_places(&[
            ("Resolved centre", "Fixture", 45.0, 15.0),
            ("Requested point", "Fixture", 48.0, 11.0),
        ]);
    }

    fn register_two_countries(&self) {
        let data = self.directory.path().join("data");
        std::fs::write(
            data.join("boundaries/gisco-countries-2024-1m.geojson"),
            r#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"CNTR_ID":"AA","NAME_ENGL":"Alpha"},"geometry":{"type":"Polygon","coordinates":[[[-180,-90],[0,-90],[0,90],[-180,90],[-180,-90]]]}},{"type":"Feature","properties":{"CNTR_ID":"BB","NAME_ENGL":"Beta"},"geometry":{"type":"Polygon","coordinates":[[[0,-90],[180,-90],[180,90],[0,90],[0,-90]]]}}]}"#,
        )
        .unwrap();
        let registry = data.join("registry.toml");
        let contents = std::fs::read_to_string(&registry).unwrap();
        std::fs::write(
            registry,
            contents.replace("feature_count = 1", "feature_count = 2"),
        )
        .unwrap();
        self.refresh_boundary_digest();
    }

    fn register_empty_country(&self) {
        let path = self
            .directory
            .path()
            .join("data/boundaries/gisco-countries-2024-1m.geojson");
        let mut boundary: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        boundary["features"].as_array_mut().unwrap().push(serde_json::json!({
            "type": "Feature",
            "properties": {"CNTR_ID": "EMPTY", "NAME_ENGL": "No unique cells"},
            "geometry": {"type": "Polygon", "coordinates": [[[-180,-90],[-170,-90],[-170,90],[-180,90],[-180,-90]]]}
        }));
        std::fs::write(&path, serde_json::to_vec(&boundary).unwrap()).unwrap();
        let registry = self.directory.path().join("data/registry.toml");
        let contents = std::fs::read_to_string(&registry).unwrap();
        std::fs::write(
            registry,
            contents.replace("feature_count = 2", "feature_count = 3"),
        )
        .unwrap();
        self.refresh_boundary_digest();
    }

    fn refresh_boundary_digest(&self) {
        let boundary = self
            .directory
            .path()
            .join("data/boundaries/gisco-countries-2024-1m.geojson");
        let digest = hex::encode(Sha256::digest(std::fs::read(boundary).unwrap()));
        let registry = self.directory.path().join("data/registry.toml");
        let contents = std::fs::read_to_string(&registry).unwrap();
        let old = contents
            .lines()
            .find_map(|line| {
                line.strip_prefix("sha256 = \"")
                    .and_then(|rest| rest.strip_suffix('\"'))
            })
            .unwrap();
        std::fs::write(registry, contents.replace(old, &digest)).unwrap();
    }

    fn prepare_country_data(&self) {
        let output = run_with(self.directory.path(), &[], "country prepare", &[]);
        assert_eq!(output.status.code(), Some(0), "{output:?}");
    }

    fn register_path_like_country(&self) {
        let feature = serde_json::json!({
            "type": "Feature",
            "properties": {"CNTR_ID": "../victim", "NAME_ENGL": "Path-like ID"},
            "geometry": {"type": "Polygon", "coordinates": [[[-50,-50],[50,-50],[50,70],[-50,70],[-50,-50]]]},
        });
        std::fs::write(
            self.directory
                .path()
                .join("data/boundaries/gisco-countries-2024-1m.geojson"),
            serde_json::to_vec(&serde_json::json!({
                "type": "FeatureCollection",
                "features": [feature],
            }))
            .unwrap(),
        )
        .unwrap();
        self.refresh_boundary_digest();
    }

    fn ledger(&self, name: &str) -> PathBuf {
        self.directory.path().join(name)
    }

    /// Explicit cache inputs, with `digest` so a case can pass one that names another table.
    ///
    /// `--log-level error` because `info` is the default and narrates: it is what keeps the success cases
    /// silent, and with it `one_document_naming_the_fixture`'s emptiness assertion is strictly stronger
    /// than dropping the assertion would be. `narration_follows_the_level_and_stdout_does_not` is where
    /// the narration itself is checked.
    fn flags(&self, digest: &str) -> Vec<String> {
        self.flags_at(digest, "error")
    }

    /// The same at a level the caller names. Substituted rather than appended, because a global argument is
    /// refused a second occurrence and no case wants two.
    fn flags_at(&self, digest: &str, level: &str) -> Vec<String> {
        [
            "--width",
            "36",
            "--height",
            "18",
            "--origin-lat",
            "90",
            "--origin-lon",
            "-180",
            "--lon-step",
            "10",
            "--lat-step",
            "-10",
        ]
        .iter()
        .map(|flag| (*flag).to_string())
        .chain([
            "--cache".to_string(),
            self.cache_base().to_string_lossy().into_owned(),
            "--digest".to_string(),
            digest.to_string(),
            "--log-level".to_string(),
            level.to_string(),
        ])
        .collect()
    }

    fn run(&self, command: &str, digest: &str, rest: &[&str]) -> Output {
        run_with(self.directory.path(), &self.flags(digest), command, rest)
    }

    /// The command with this fixture's own digest, which is the case every success below is.
    fn run_ok(&self, command: &str, rest: &[&str]) -> Output {
        self.run(command, &hexadecimal(self.digest), rest)
    }

    fn run_inferred(&self, command: &str, rest: &[&str]) -> Output {
        let mut flags = self.flags(&hexadecimal(self.digest));
        let at = flags.iter().position(|flag| flag == "--digest").unwrap();
        flags.drain(at..at + 2);
        run_with(self.directory.path(), &flags, command, rest)
    }

    /// The command with this fixture's own digest, at a level of the caller's choosing.
    fn run_at_level(&self, level: &str, command: &str, rest: &[&str]) -> Output {
        let flags = self.flags_at(&hexadecimal(self.digest), level);
        run_with(self.directory.path(), &flags, command, rest)
    }

    /// The same invocation with one number substituted, so a case declaring another grid differs from a
    /// success case in that number and nothing else — not in the digest, the dimensions or the steps.
    fn run_at_origin_lon(&self, lon: &str, command: &str, rest: &[&str]) -> Output {
        let mut flags = self.flags(&hexadecimal(self.digest));
        let at = flags
            .iter()
            .position(|flag| flag == "--origin-lon")
            .expect("the flag list declares an origin longitude");
        flags[at + 1] = lon.to_string();
        run_with(self.directory.path(), &flags, command, rest)
    }
}

fn run_with(directory: &std::path::Path, flags: &[String], command: &str, rest: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(directory)
        .args(command.split_whitespace())
        .args(flags)
        .args(rest)
        .output()
        .expect("the binary cargo just built runs")
}

fn install_fake_coverage_runtime(fixture: &Fixture, fail: bool) {
    let runtime = fixture
        .directory
        .path()
        .join("build/private-runtime/popcircles-python/popcircles-python");
    write_fake_coverage_runtime(&runtime, fail);
}

fn write_fake_coverage_runtime(runtime: &std::path::Path, fail: bool) {
    std::fs::create_dir_all(runtime.parent().unwrap()).unwrap();
    let script = if fail {
        "#!/bin/sh\necho injected coverage failure >&2\nexit 7\n"
    } else {
        r#"#!/bin/sh
if [ "$1" != "coverage" ]; then exit 11; fi
shift
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--document" ]; then document=$2; shift 2; else shift; fi
done
python3 - "$document" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
document = json.loads(path.read_text(encoding="utf-8"))
result = document["result"]
circle = result.get("circle", result)
if circle.get("radius_km") != 0.0:
    circle["territory_share"] = 0.625
else:
    circle.pop("territory_share", None)
path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
"#
    };
    std::fs::write(runtime, script).unwrap();
    let mut permissions = std::fs::metadata(runtime).unwrap().permissions();
    permissions.set_mode(0o755);
    std::fs::set_permissions(runtime, permissions).unwrap();
}

fn write_fake_map_runtime(runtime: &std::path::Path) {
    std::fs::create_dir_all(runtime.parent().unwrap()).unwrap();
    std::fs::write(
        runtime,
        r#"#!/bin/sh
set -e
operation=$1
shift
if [ -n "${MAP_RUNTIME_LOG:-}" ]; then
  printf 'operation=%s\n' "$operation" >> "$MAP_RUNTIME_LOG"
  printf '%s\n' "$@" >> "$MAP_RUNTIME_LOG"
  printf '\n' >> "$MAP_RUNTIME_LOG"
fi
document=
output=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --document) document=$2; shift 2 ;;
    --output) output=$2; shift 2 ;;
    *) shift ;;
  esac
done
if [ "$operation" = "coverage" ]; then
  if [ "${MAP_RUNTIME_FAIL_COVERAGE:-0}" = "1" ]; then
    echo "injected coverage failure" >&2
    exit 7
  fi
  python3 - "$document" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
document = json.loads(path.read_text(encoding="utf-8"))
if document.get("document") not in {"most-populous", "smallest", "smallest-circle", "country-smallest"}:
    print("unsupported circle result document", file=sys.stderr)
    raise SystemExit(2)
result = document["result"]
circle = result.get("circle", result)
circle["territory_share"] = 0.625
path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
elif [ "$operation" = "render" ]; then
  if [ "${MAP_RUNTIME_FAIL_RENDER:-0}" = "1" ]; then
    echo "injected map rendering failure" >&2
    exit 7
  fi
  printf '\211PNG\r\n\032\n' > "$output"
else
  echo "unexpected map runtime operation: $operation" >&2
  exit 11
fi
"#,
    )
    .unwrap();
    let mut permissions = std::fs::metadata(runtime).unwrap().permissions();
    permissions.set_mode(0o755);
    std::fs::set_permissions(runtime, permissions).unwrap();
}

/// What every success case asserts, and it is the whole of what running the binary adds over a unit test:
/// stdout is exactly one JSON document, stderr is empty so stdout stays machine-readable, the exit code is
/// zero, and `provenance.digest` names the table the fixture built.
///
/// The emptiness now holds because [`Fixture::flags`] asks for `error`, where it used to hold because
/// nothing emitted. What moved is the reason, not the claim.
fn one_document_naming_the_fixture(fixture: &Fixture, output: &Output) -> serde_json::Value {
    assert!(
        output.stderr.is_empty(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(output.status.code(), Some(0), "{output:?}");

    // `from_slice` refuses trailing content, so a second document on stdout fails here rather than being
    // read as the first.
    let document: serde_json::Value =
        serde_json::from_slice(&output.stdout).expect("stdout is one JSON document");
    assert_eq!(document["schema_version"], 2);
    assert_eq!(
        document["provenance"]["digest"],
        serde_json::Value::from(hexadecimal(fixture.digest))
    );
    assert!(document["provenance"]["dataset"].as_str().is_some());
    document
}

#[test]
fn population_at_answers_from_the_cache() {
    let fixture = Fixture::build();
    let output = fixture.run_ok(
        "population-at",
        &["--lat", "48", "--lon", "11", "--radius-km", "1200"],
    );
    let document = one_document_naming_the_fixture(&fixture, &output);
    // The figure `report.rs`'s snapshot pins, reached this time through the parser and a real cache.
    assert_eq!(document["result"]["population"], 820.0);
    assert_eq!(document["result"]["requested"]["lat"], 48.0);
    assert_eq!(document["result"]["centre"]["lat"], 45.0);
    assert_eq!(
        document["result"]["nearest_settlement"]["name"],
        "Resolved centre"
    );
    assert_eq!(document["result"]["nearest_settlement"]["distance_km"], 0.0);
}

#[test]
fn every_circle_command_publishes_country_accounting_from_registered_inputs() {
    let fixture = Fixture::build();
    let population_at = successful_document(&fixture.run_ok(
        "population-at",
        &["--lat", "45", "--lon", "15", "--radius-km", "1"],
    ));
    assert_no_territory_share(&population_at["result"]);
    assert_eq!(
        population_at["result"]["country_breakdown"]["entries"][0]["id"],
        "XX"
    );

    let most_populous =
        successful_document(&fixture.run_ok("most-populous", &["--radius-km", "0"]));
    assert_no_territory_share(&most_populous["result"]);
    assert!(most_populous["result"]["country_breakdown"].is_object());

    let smallest_args = ["--share", "10", "--ledger", "smallest.json"];
    let smallest = successful_document(&fixture.run_ok("smallest-for-share", &smallest_args));
    assert_eq!(smallest["result"]["circle"]["territory_share"], 0.625);
    assert!(smallest["result"]["circle"]["country_breakdown"].is_object());
    let warm = successful_document(&fixture.run_ok("smallest-for-share", &smallest_args));
    for field in ["radius_km", "centre", "population", "country_breakdown"] {
        assert_eq!(
            smallest["result"]["circle"][field],
            warm["result"]["circle"][field]
        );
    }

    let sweep = successful_document(&fixture.run_ok(
        "sweep",
        &[
            "--from",
            "10",
            "--to",
            "20",
            "--step",
            "10",
            "--ledger",
            "sweep.json",
        ],
    ));
    assert!(
        sweep["result"]["records"]
            .as_array()
            .unwrap()
            .iter()
            .all(|record| record["country_breakdown"].is_object())
    );
    assert!(
        sweep["result"]["records"]
            .as_array()
            .unwrap()
            .iter()
            .all(|record| record.get("territory_share").is_none())
    );
}

#[test]
fn world_searches_build_a_missing_local_table_and_reuse_it() {
    let fixture = Fixture::build();
    let cache = Cache::new(fixture.cache_base());
    std::fs::remove_file(cache.header_path()).unwrap();
    std::fs::remove_file(cache.payload_path()).unwrap();

    let cold = successful_document(&fixture.run_ok("most-populous", &["--radius-km", "0"]));
    assert_eq!(cold["provenance"]["digest"], hexadecimal(fixture.digest));
    assert_eq!(
        cold["provenance"]["dataset"],
        "population-count-2020-30arcsec"
    );
    let header = std::fs::read(cache.header_path()).unwrap();
    let payload = std::fs::read(cache.payload_path()).unwrap();

    let warm = successful_document(&fixture.run_ok(
        "smallest-for-share",
        &["--share", "10", "--ledger", "auto-built-ledger.json"],
    ));
    assert_eq!(warm["provenance"]["digest"], cold["provenance"]["digest"]);
    assert_eq!(std::fs::read(cache.header_path()).unwrap(), header);
    assert_eq!(std::fs::read(cache.payload_path()).unwrap(), payload);
}

#[test]
fn world_search_with_missing_raster_gives_download_guidance_without_answer_json() {
    let fixture = Fixture::build();
    let cache = Cache::new(fixture.cache_base());
    std::fs::remove_file(cache.header_path()).unwrap();
    std::fs::remove_file(cache.payload_path()).unwrap();
    std::fs::remove_file(
        fixture
            .directory
            .path()
            .join("data/population/population-count-2020-30arcsec.tif"),
    )
    .unwrap();

    let output = fixture.run_ok("most-populous", &["--radius-km", "0"]);
    assert_ne!(output.status.code(), Some(0), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stderr)
            .contains("popcircles data get --dataset population-count-2020-30arcsec"),
        "{output:?}"
    );
}

#[test]
fn world_search_rebuilds_a_stale_default_cache() {
    let fixture = Fixture::build();
    let flags = ["--log-level".to_owned(), "error".to_owned()];
    let query = || {
        successful_document(&run_with(
            fixture.directory.path(),
            &flags,
            "most-populous",
            &["--radius-km", "0"],
        ))
    };

    let original = query();
    let alternate_path = fixture
        .directory
        .path()
        .join("data/population/alternate-population.tif");
    std::fs::write(&alternate_path, synthetic_tiff()).unwrap();
    let registry = fixture.directory.path().join("data/registry.toml");
    let mut registry_text = std::fs::read_to_string(&registry).unwrap();
    registry_text.push_str(
        r#"

[datasets.alternate-population]
kind = "population-raster"
path = "data/population/alternate-population.tif"
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38
"#,
    );
    std::fs::write(registry, registry_text).unwrap();
    let config = fixture.directory.path().join("data/config.toml");
    let config_text = std::fs::read_to_string(&config).unwrap();
    std::fs::write(
        config,
        config_text.replace(
            "population_dataset = \"population-count-2020-30arcsec\"",
            "population_dataset = \"alternate-population\"",
        ),
    )
    .unwrap();
    let rebuilt = query();
    assert_eq!(
        original["provenance"]["dataset"],
        "population-count-2020-30arcsec"
    );
    assert_eq!(rebuilt["provenance"]["dataset"], "alternate-population");
}

#[test]
fn circle_searches_publish_coverage_enriched_world_and_country_answers() {
    let fixture = Fixture::build();
    install_fake_coverage_runtime(&fixture, false);

    for (command, arguments, country) in [
        ("most-populous", vec!["--radius-km", "1000"], false),
        (
            "smallest-for-share",
            vec!["--share", "10", "--ledger", "coverage-ledger.json"],
            false,
        ),
        (
            "country smallest",
            vec![
                "--country",
                "XX",
                "--share",
                "10",
                "--ledger",
                "country-coverage-ledger.json",
            ],
            true,
        ),
    ] {
        let output = if country {
            run_with(
                fixture.directory.path(),
                &["--log-level".to_owned(), "error".to_owned()],
                command,
                &arguments,
            )
        } else {
            fixture.run_ok(command, &arguments)
        };
        let document = successful_document(&output);
        let circle = document["result"]
            .get("circle")
            .unwrap_or(&document["result"]);
        assert_eq!(circle["territory_share"], 0.625, "{document}");
        assert!(output.stdout.ends_with(b"\n"), "{output:?}");
        assert!(String::from_utf8_lossy(&output.stdout).contains("\n  \"result\""));
    }
}

#[test]
fn map_enabled_searches_save_coverage_json_maps_and_query_derived_names() {
    let world = Fixture::build();
    write_fake_map_runtime(
        &world
            .directory
            .path()
            .join("build/private-runtime/popcircles-python/popcircles-python"),
    );
    for (command, arguments, stem) in [
        (
            "most-populous",
            vec!["--radius-km", "1000", "--map"],
            "most-populous-1000km-600arcmin",
        ),
        (
            "smallest-for-share",
            vec!["--share", "10", "--ledger", "map-ledger.json", "--map"],
            "smallest-for-share-10-600arcmin",
        ),
    ] {
        let output = world.run_ok(command, &arguments);
        assert_eq!(output.status.code(), Some(0), "{output:?}");
        let document: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        let circle = document["result"]
            .get("circle")
            .unwrap_or(&document["result"]);
        assert_eq!(circle["territory_share"], 0.625);
        let json_path = world.directory.path().join(format!("{stem}.json"));
        let map_path = world.directory.path().join(format!("{stem}.png"));
        let saved: serde_json::Value =
            serde_json::from_slice(&std::fs::read(json_path).expect("saved JSON")).unwrap();
        assert_eq!(saved["document"], document["document"]);
        let saved_circle = saved["result"].get("circle").unwrap_or(&saved["result"]);
        assert_eq!(saved_circle["territory_share"], 0.625);
        assert!(
            std::fs::read(map_path)
                .unwrap()
                .starts_with(b"\x89PNG\r\n\x1a\n")
        );
        assert!(
            String::from_utf8_lossy(&output.stderr).contains(&format!("Map saved to {stem}.png"))
        );
    }

    let country = Fixture::build();
    write_fake_map_runtime(
        &country
            .directory
            .path()
            .join("build/private-runtime/popcircles-python/popcircles-python"),
    );
    let output = run_with(
        country.directory.path(),
        &["--log-level".to_owned(), "error".to_owned()],
        "country smallest",
        &[
            "--country",
            "XX",
            "--share",
            "10",
            "--ledger",
            "country-map-ledger.json",
            "--map",
        ],
    );
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    let document: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(document["document"], "country-smallest");
    assert_eq!(document["result"]["circle"]["territory_share"], 0.625);
    let stem = "country-XX-smallest-for-share-10-r1";
    assert!(
        country
            .directory
            .path()
            .join(format!("{stem}.json"))
            .is_file()
    );
    assert!(
        country
            .directory
            .path()
            .join(format!("{stem}.png"))
            .is_file()
    );
    assert!(String::from_utf8_lossy(&output.stderr).contains(&format!("Map saved to {stem}.png")));
}

#[test]
fn combined_search_honours_both_output_overrides_and_keeps_json_only_behavior() {
    let fixture = Fixture::build();
    write_fake_map_runtime(
        &fixture
            .directory
            .path()
            .join("build/private-runtime/popcircles-python/popcircles-python"),
    );
    let json_only = fixture.run_ok("most-populous", &["--radius-km", "1000"]);
    let combined = fixture.run_ok(
        "most-populous",
        &[
            "--radius-km",
            "1000",
            "--map",
            "--output",
            "answers/result.json",
            "--map-output",
            "figures/result.png",
        ],
    );
    assert_eq!(
        successful_document(&json_only),
        serde_json::from_slice::<serde_json::Value>(&combined.stdout).unwrap()
    );
    assert_eq!(combined.status.code(), Some(0), "{combined:?}");
    assert!(!String::from_utf8_lossy(&json_only.stderr).contains("Map saved to"));
    assert!(
        fixture
            .directory
            .path()
            .join("answers/result.json")
            .is_file()
    );
    assert!(
        fixture
            .directory
            .path()
            .join("figures/result.png")
            .is_file()
    );
    assert!(String::from_utf8_lossy(&combined.stderr).contains("Map saved to figures/result.png"));
}

#[test]
fn combined_search_failures_leave_stdout_and_outputs_empty() {
    let coverage = Fixture::build();
    install_fake_coverage_runtime(&coverage, true);
    let output = coverage.run_ok("most-populous", &["--radius-km", "1000", "--map"]);
    assert_ne!(output.status.code(), Some(0));
    assert_eq!(output.stdout.as_slice(), b"");
    assert!(
        !coverage
            .directory
            .path()
            .join("most-populous-1000km-600arcmin.json")
            .exists()
    );

    let rendering = Fixture::build();
    write_fake_map_runtime(
        &rendering
            .directory
            .path()
            .join("build/private-runtime/popcircles-python/popcircles-python"),
    );
    let output = Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(rendering.directory.path())
        .env("MAP_RUNTIME_FAIL_RENDER", "1")
        .args(rendering.flags(&hexadecimal(rendering.digest)))
        .args(["most-populous", "--radius-km", "1000", "--map"])
        .output()
        .unwrap();
    assert_ne!(output.status.code(), Some(0));
    assert_eq!(output.stdout.as_slice(), b"");
    assert!(
        !rendering
            .directory
            .path()
            .join("most-populous-1000km-600arcmin.json")
            .exists()
    );
    assert!(
        !rendering
            .directory
            .path()
            .join("most-populous-1000km-600arcmin.png")
            .exists()
    );

    let collision = Fixture::build();
    let existing_json = collision
        .directory
        .path()
        .join("most-populous-1000km-600arcmin.json");
    std::fs::write(&existing_json, b"keep this result").unwrap();
    let output = collision.run_ok("most-populous", &["--radius-km", "1000", "--map"]);
    assert_ne!(output.status.code(), Some(0));
    assert_eq!(output.stdout.as_slice(), b"");
    assert_eq!(std::fs::read(existing_json).unwrap(), b"keep this result");
    assert!(
        !collision
            .directory
            .path()
            .join("most-populous-1000km-600arcmin.png")
            .exists()
    );
}

#[test]
fn required_coverage_failure_leaves_world_query_stdout_empty() {
    let fixture = Fixture::build();
    install_fake_coverage_runtime(&fixture, true);

    let output = fixture.run_ok("most-populous", &["--radius-km", "0"]);
    assert_ne!(output.status.code(), Some(0), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stderr).contains("injected coverage failure"),
        "{output:?}"
    );
}

fn assert_no_territory_share(result: &serde_json::Value) {
    assert!(result.get("territory_share").is_none(), "{result}");
}

fn assert_country_sweep_omits_coverage(records: &[serde_json::Value]) {
    for record in records {
        assert_no_territory_share(&record["circle"]);
    }
}

#[test]
fn all_four_commands_match_the_country_breakdown_oracle() {
    let fixture = Fixture::over(
        |row, col| match (row, col) {
            (4, 19) => 30.0,
            (4, 18 | 20 | 10) => 10.0,
            (4, 25 | 30) => 35.0,
            _ => NODATA,
        },
        Some("population-count-2020-30arcsec"),
    );
    let boundary = fixture
        .directory
        .path()
        .join("data/boundaries/gisco-countries-2024-1m.geojson");
    std::fs::write(
        &boundary,
        r#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"CNTR_ID":"A","NAME_ENGL":"Alpha"},"geometry":{"type":"MultiPolygon","coordinates":[[[[10,40],[20,40],[20,50],[10,50],[10,40]]],[[[70,40],[80,40],[80,50],[70,50],[70,40]]],[[[120,40],[130,40],[130,50],[120,50],[120,40]]]]}},{"type":"Feature","properties":{"CNTR_ID":"B","NAME_ENGL":"Beta"},"geometry":{"type":"MultiPolygon","coordinates":[[[[0,40],[10,40],[10,50],[0,50],[0,40]]],[[[-80,40],[-70,40],[-70,50],[-80,50],[-80,40]]]]}}]}"#,
    )
    .unwrap();
    let registry = fixture.directory.path().join("data/registry.toml");
    let text = std::fs::read_to_string(&registry).unwrap();
    std::fs::write(
        &registry,
        text.replace("feature_count = 1", "feature_count = 2"),
    )
    .unwrap();

    let population_at = successful_document(&fixture.run_ok(
        "population-at",
        &["--lat", "45", "--lon", "15", "--radius-km", "800"],
    ));
    assert_oracle(&population_at["result"]["country_breakdown"]);

    let most_populous =
        successful_document(&fixture.run_ok("most-populous", &["--radius-km", "800"]));
    assert_oracle(&most_populous["result"]["country_breakdown"]);

    let smallest = successful_document(&fixture.run_ok(
        "smallest-for-share",
        &["--share", "38", "--ledger", "oracle-smallest.json"],
    ));
    assert_oracle(&smallest["result"]["circle"]["country_breakdown"]);

    let sweep = successful_document(&fixture.run_ok(
        "sweep",
        &[
            "--from",
            "38",
            "--to",
            "38",
            "--step",
            "1",
            "--ledger",
            "oracle-sweep.json",
        ],
    ));
    assert_oracle(&sweep["result"]["records"][0]["country_breakdown"]);
}

fn assert_oracle(breakdown: &serde_json::Value) {
    let entries = breakdown["entries"].as_array().unwrap();
    assert_eq!(entries.len(), 2, "{breakdown}");
    assert_eq!(entries[0]["id"], "A");
    assert_eq!(entries[0]["population_inside"], 30.0);
    assert_eq!(entries[0]["country_total_population"], 100.0);
    assert_eq!(entries[0]["fraction_of_country_population"], 0.3);
    assert_eq!(entries[0]["fraction_of_circle_population"], 0.6);
    assert_eq!(entries[1]["id"], "B");
    assert_eq!(entries[1]["population_inside"], 10.0);
    assert_eq!(entries[1]["country_total_population"], 20.0);
    assert_eq!(entries[1]["fraction_of_country_population"], 0.5);
    assert_eq!(entries[1]["fraction_of_circle_population"], 0.2);
    assert_eq!(breakdown["reconciliation"]["unassigned_population"], 10.0);
}

#[test]
fn country_list_reads_only_registered_boundaries_and_sorts_the_json_result() {
    let fixture = Fixture::build();
    fixture.register_two_countries();
    let output = run_with(fixture.directory.path(), &[], "country list", &[]);
    assert!(output.status.success(), "{output:?}");
    assert!(
        output.stderr.is_empty(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let document: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(document["schema_version"], 2);
    assert_eq!(document["document"], "country-list");
    assert_eq!(document["result"]["selection"]["combination_id"], "fixture");
    assert_eq!(document["result"]["selection"]["resolution"], 1);
    assert_eq!(document["result"]["countries"][0]["id"], "AA");
    assert_eq!(document["result"]["countries"][1]["id"], "BB");
    insta::assert_json_snapshot!("country-list-command", document);
}

#[test]
fn country_list_uses_the_explicit_combinations_boundary_source() {
    let fixture = Fixture::build();
    let boundary_path = fixture
        .directory
        .path()
        .join("data/boundaries/alternate.geojson");
    std::fs::write(
        &boundary_path,
        r#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"CNTR_ID":"ZZ","NAME_ENGL":"Alternate"},"geometry":{"type":"Polygon","coordinates":[[[-10,-10],[10,-10],[10,10],[-10,10],[-10,-10]]]}}]}"#,
    )
    .unwrap();
    let config = fixture.directory.path().join("list-alternate.toml");
    std::fs::write(
        &config,
        format!(
            r#"
[combinations.alternate-list]
population_source = "dataset:population-count-2020-30arcsec"
boundary_source = "file:{}"
default_resolution = 1

[combinations.alternate-list.resolutions.1]
local = "out/alternate-list/1"

[combinations.alternate-list.boundary_metadata]
source_id_field = "CNTR_ID"
"#,
            boundary_path.display()
        ),
    )
    .unwrap();
    let flags = vec!["--config".to_owned(), config.display().to_string()];
    let output = run_with(
        fixture.directory.path(),
        &flags,
        "country list",
        &["--combination", "alternate-list"],
    );
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    let document: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(document["result"]["countries"].as_array().unwrap().len(), 1);
    assert_eq!(document["result"]["countries"][0]["id"], "ZZ");
    assert_eq!(
        document["result"]["selection"]["combination_id"],
        "alternate-list"
    );
    assert_eq!(document["result"]["selection"]["resolution"], 1);
    assert_eq!(
        document["result"]["selection"]["boundary_source"]["sha256"],
        hex::encode(Sha256::digest(std::fs::read(boundary_path).unwrap()))
    );
}

fn country_prepare_fixture() -> (Fixture, PathBuf, Vec<String>, PathBuf, PathBuf, String) {
    let fixture = Fixture::build();
    fixture.register_two_countries();
    fixture.register_empty_country();
    let data = fixture.directory.path().join("data");
    std::fs::write(
        data.join("config.toml"),
        r#"
[defaults]
population_dataset = "population-count-2020-30arcsec"
country_combination = "baseline"

[combinations.baseline]
population_source = "dataset:population-count-2020-30arcsec"
boundary_source = "dataset:gisco-countries-2024-1m"
default_resolution = 1

[combinations.baseline.resolutions.1]
local = "out/baseline/1"
"#,
    )
    .unwrap();
    let population = data.join("population/population-count-2020-30arcsec.tif");
    let boundary = data.join("boundaries/gisco-countries-2024-1m.geojson");
    let boundary_digest = hex::encode(Sha256::digest(std::fs::read(&boundary).unwrap()));
    let registry_path = data.join("registry.toml");
    let registry = std::fs::read_to_string(&registry_path).unwrap();
    std::fs::write(
        &registry_path,
        registry.replace(&"a".repeat(64), &boundary_digest),
    )
    .unwrap();
    let user_config = fixture.directory.path().join("local-preview.toml");
    std::fs::write(
        &user_config,
        format!(
            r#"
[defaults]
country_combination = "local-preview"

[combinations.local-preview]
population_source = "file:{}"
boundary_source = "file:{}"
default_resolution = 2

[combinations.local-preview.population_metadata]
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38

[combinations.local-preview.boundary_metadata]
source_id_field = "CNTR_ID"

[combinations.local-preview.resolutions.1]
local = "out/local-preview/1"

[combinations.local-preview.resolutions.2]
local = "out/local-preview/2"
"#,
            population.display(),
            boundary.display(),
        ),
    )
    .unwrap();

    let flags = vec!["--config".to_owned(), user_config.display().to_string()];
    (
        fixture,
        user_config,
        flags,
        population,
        registry_path,
        boundary_digest,
    )
}

#[test]
fn country_prepare_uses_configured_defaults_and_explicit_replacement() {
    let (fixture, user_config, flags, population, _, _) = country_prepare_fixture();
    let default = run_with(fixture.directory.path(), &flags, "country prepare", &[]);
    let document = successful_document(&default);
    assert_eq!(document["document"], "country-prepared");
    assert_eq!(document["result"]["combination_id"], "local-preview");
    assert_eq!(document["result"]["resolution"], 2);
    let manifest_path = fixture
        .directory
        .path()
        .join("out/local-preview/2/manifest.json");
    let manifest: serde_json::Value =
        serde_json::from_slice(&std::fs::read(manifest_path).unwrap()).unwrap();
    assert_eq!(manifest["population_source"]["epsg"], 4326);
    assert_eq!(manifest["population_source"]["nodata"], -3.402_823e38_f32);
    assert_eq!(manifest["boundary_source"]["source_id_field"], "CNTR_ID");
    assert_eq!(manifest["features"][0]["id"], "AA");
    assert_eq!(manifest["features"][0]["table"]["total"], 96_696.0);
    assert_eq!(manifest["features"][1]["id"], "BB");
    assert_eq!(manifest["features"][1]["table"]["total"], 108_054.0);
    assert_eq!(manifest["features"][2]["id"], "EMPTY");
    assert!(manifest["features"][2]["table"].is_null());

    let missing_population = fixture.directory.path().join("missing-population.tif");
    let missing_config = fixture.directory.path().join("missing-source.toml");
    std::fs::write(
        &missing_config,
        std::fs::read_to_string(&user_config).unwrap().replace(
            &population.display().to_string(),
            &missing_population.display().to_string(),
        ),
    )
    .unwrap();
    let missing_flags = vec!["--config".to_owned(), missing_config.display().to_string()];
    let missing = run_with(
        fixture.directory.path(),
        &missing_flags,
        "country prepare",
        &["--resolution", "1"],
    );
    assert_eq!(missing.status.code(), Some(3), "{missing:?}");
    assert!(String::from_utf8_lossy(&missing.stderr).contains("population_source"));
    assert!(
        !fixture
            .directory
            .path()
            .join("out/local-preview/1/manifest.json")
            .exists()
    );

    let explicit = run_with(
        fixture.directory.path(),
        &flags,
        "country prepare",
        &["--combination", "local-preview", "--resolution", "1"],
    );
    assert_eq!(explicit.status.code(), Some(0), "{explicit:?}");
    let refused = run_with(
        fixture.directory.path(),
        &flags,
        "country prepare",
        &["--combination", "local-preview", "--resolution", "1"],
    );
    assert_eq!(refused.status.code(), Some(2), "{refused:?}");
    let replaced = run_with(
        fixture.directory.path(),
        &flags,
        "country prepare",
        &[
            "--combination",
            "local-preview",
            "--resolution",
            "1",
            "--replace",
        ],
    );
    assert_eq!(replaced.status.code(), Some(0), "{replaced:?}");
}

#[test]
fn configured_country_combination_prepares_local_sources_and_reuses_the_result() {
    let (fixture, _, flags, _, _, _) = country_prepare_fixture();
    let flags = [flags, vec!["--log-level".to_owned(), "error".to_owned()]].concat();
    let query = [
        "--country",
        "AA",
        "--share",
        "10",
        "--spacing",
        "4",
        "--ledger",
        "configured-country.json",
    ];
    let cold = run_with(fixture.directory.path(), &flags, "country smallest", &query);
    let cold = successful_document(&cold);
    assert_eq!(cold["result"]["country"]["id"], "AA");
    assert!(
        cold["result"]["population_dataset"]
            .as_str()
            .unwrap()
            .starts_with("file:"),
        "{cold:?}"
    );
    assert_eq!(cold["result"]["decimation"], 2);
    assert!(
        fixture
            .directory
            .path()
            .join("out/local-preview/2/manifest.json")
            .exists()
    );
    let warm = successful_document(&run_with(
        fixture.directory.path(),
        &flags,
        "country smallest",
        &query,
    ));
    for field in ["country", "population_dataset", "decimation"] {
        assert_eq!(cold["result"][field], warm["result"][field]);
    }
    for field in ["centre", "population", "radius_km", "target"] {
        assert_eq!(
            cold["result"]["circle"][field],
            warm["result"]["circle"][field]
        );
    }

    let local_boundary = fixture
        .directory
        .path()
        .join("data/boundaries/gisco-countries-2024-1m.geojson");
    let missing_boundary = fixture.directory.path().join("missing-boundary.geojson");
    let config = fixture.directory.path().join("missing-boundary.toml");
    std::fs::write(
        &config,
        std::fs::read_to_string(fixture.directory.path().join("local-preview.toml"))
            .unwrap()
            .replace(
                &local_boundary.display().to_string(),
                &missing_boundary.display().to_string(),
            ),
    )
    .unwrap();
    let flags = vec![
        "--config".to_owned(),
        config.display().to_string(),
        "--log-level".to_owned(),
        "error".to_owned(),
    ];
    let missing = run_with(fixture.directory.path(), &flags, "country smallest", &query);
    assert_eq!(missing.status.code(), Some(3), "{missing:?}");
    assert!(
        String::from_utf8_lossy(&missing.stderr).contains("provide or fix the configured file"),
        "{missing:?}"
    );
    assert_eq!(
        String::from_utf8_lossy(&missing.stderr)
            .matches("could not be read")
            .count(),
        1,
        "{missing:?}"
    );
}

#[test]
fn country_smallest_can_choose_a_centre_outside_the_selected_country() {
    let fixture = Fixture::build();
    let boundary = fixture
        .directory
        .path()
        .join("data/boundaries/gisco-countries-2024-1m.geojson");
    std::fs::write(
        &boundary,
        r#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"CNTR_ID":"AA","NAME_ENGL":"Alpha"},"geometry":{"type":"MultiPolygon","coordinates":[[[[-76,-6],[-74,-6],[-74,-4],[-76,-4],[-76,-6]]],[[[84,-6],[86,-6],[86,-4],[84,-4],[84,-6]]]]}}]}"#,
    )
    .unwrap();
    fixture.refresh_boundary_digest();

    let output = run_with(
        fixture.directory.path(),
        &["--log-level".to_owned(), "error".to_owned()],
        "country smallest",
        &[
            "--country",
            "AA",
            "--share",
            "100",
            "--ledger",
            "outside.json",
        ],
    );
    let document = successful_document(&output);
    let centre_lon = document["result"]["circle"]["centre"]["lon"]
        .as_f64()
        .unwrap();
    assert!(centre_lon > -74.0 && centre_lon < 84.0, "{document}");
    assert_eq!(document["result"]["circle"]["population"], 686.0);
    assert_eq!(document["result"]["circle"]["target"]["total"], 686.0);
}

#[test]
fn country_smallest_does_not_fetch_missing_sources_implicitly() {
    let fixture = Fixture::build();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let remote = format!("http://{}/prepared", listener.local_addr().unwrap());
    let config_path = fixture.directory.path().join("data/config.toml");
    let config = std::fs::read_to_string(&config_path).unwrap();
    std::fs::write(
        &config_path,
        config.replace(
            "local = \"out/countries/fixture/1\"",
            &format!("local = \"out/countries/fixture/1\"\nremote = \"{remote}\""),
        ),
    )
    .unwrap();
    std::fs::remove_file(
        fixture
            .directory
            .path()
            .join("data/population/population-count-2020-30arcsec.tif"),
    )
    .unwrap();

    let output = run_with(
        fixture.directory.path(),
        &["--log-level".to_owned(), "error".to_owned()],
        "country smallest",
        &[
            "--country",
            "XX",
            "--share",
            "10",
            "--ledger",
            "missing.json",
        ],
    );
    assert_eq!(output.status.code(), Some(3), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stderr).contains("popcircles country fetch"),
        "{output:?}"
    );
    assert!(
        !fixture
            .directory
            .path()
            .join("out/countries/fixture/1/manifest.json")
            .exists()
    );
    assert!(matches!(
        listener.accept(),
        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock
    ));
}

#[test]
fn configured_country_combination_override_uses_its_prepared_table_and_refuses_relabeling() {
    let (fixture, user_config, _, _, _, _) = country_prepare_fixture();
    let query = [
        "--country",
        "AA",
        "--share",
        "10",
        "--spacing",
        "4",
        "--ledger",
        "configured-country.json",
    ];
    let alternate_config = fixture.directory.path().join("alternate.toml");
    let mut alternate = std::fs::read_to_string(&user_config).unwrap();
    alternate.push_str(
        r#"

[combinations.alternate]
population_source = "file:data/population/population-count-2020-30arcsec.tif"
boundary_source = "file:data/boundaries/gisco-countries-2024-1m.geojson"
default_resolution = 1

[combinations.alternate.population_metadata]
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38

[combinations.alternate.boundary_metadata]
source_id_field = "CNTR_ID"

[combinations.alternate.resolutions.1]
local = "out/alternate/1"
"#,
    );
    std::fs::write(&alternate_config, &alternate).unwrap();
    let alternate_flags = vec![
        "--config".to_owned(),
        alternate_config.display().to_string(),
        "--log-level".to_owned(),
        "error".to_owned(),
    ];
    let alternate_prepared = run_with(
        fixture.directory.path(),
        &alternate_flags,
        "country prepare",
        &["--combination", "alternate"],
    );
    assert_eq!(
        alternate_prepared.status.code(),
        Some(0),
        "{alternate_prepared:?}"
    );
    let mut alternate_query_args = vec!["--combination", "alternate", "--resolution", "1"];
    alternate_query_args.extend(query[..6].iter().copied());
    alternate_query_args.extend(["--ledger", "alternate-country.json"]);
    let alternate_query = run_with(
        fixture.directory.path(),
        &alternate_flags,
        "country smallest",
        &alternate_query_args,
    );
    assert_eq!(
        alternate_query.status.code(),
        Some(0),
        "{alternate_query:?}"
    );
    let alternate_result: serde_json::Value =
        serde_json::from_slice(&alternate_query.stdout).unwrap();
    assert_eq!(alternate_result["result"]["decimation"], 1);
    assert_eq!(
        alternate_result["result"]["circle"]["territory_share"],
        0.625
    );
    assert!(alternate_query.stderr.is_empty(), "{alternate_query:?}");
    assert!(String::from_utf8_lossy(&alternate_query.stdout).contains("\n  \"result\""));

    let mismatch_config = fixture.directory.path().join("mismatch.toml");
    let mismatch = alternate.replace("[combinations.alternate]", "[combinations.mismatch]");
    let mismatch = mismatch.replace("[combinations.alternate.", "[combinations.mismatch.");
    std::fs::write(&mismatch_config, mismatch).unwrap();
    let mismatch_flags = vec!["--config".to_owned(), mismatch_config.display().to_string()];
    let mut mismatch_args = vec!["--combination", "mismatch", "--resolution", "1"];
    mismatch_args.extend(query);
    let mismatch = run_with(
        fixture.directory.path(),
        &mismatch_flags,
        "country smallest",
        &mismatch_args,
    );
    assert_eq!(mismatch.status.code(), Some(2), "{mismatch:?}");
    assert!(
        String::from_utf8_lossy(&mismatch.stderr).contains("combination ID"),
        "{mismatch:?}"
    );
}

#[test]
fn country_fetch_resolves_configuration_and_refuses_local_only_or_unknown_targets() {
    let (fixture, _, flags, _, _, _) = country_prepare_fixture();
    let local_only = run_with(fixture.directory.path(), &flags, "country fetch", &[]);
    assert_eq!(local_only.status.code(), Some(2), "{local_only:?}");
    assert!(
        String::from_utf8_lossy(&local_only.stderr).contains("no remote URL"),
        "{local_only:?}"
    );
    assert!(String::from_utf8_lossy(&local_only.stderr).contains("resolution 2"));
    assert!(
        !fixture
            .directory
            .path()
            .join("out/local-preview/2")
            .exists()
    );

    let explicit_resolution = run_with(
        fixture.directory.path(),
        &flags,
        "country fetch",
        &["--resolution", "1"],
    );
    assert_eq!(explicit_resolution.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&explicit_resolution.stderr).contains("resolution 1"));

    let unavailable_resolution = run_with(
        fixture.directory.path(),
        &flags,
        "country fetch",
        &["--resolution", "99"],
    );
    assert_eq!(unavailable_resolution.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&unavailable_resolution.stderr).contains("no resolution 99"));

    let unknown = run_with(
        fixture.directory.path(),
        &flags,
        "country fetch",
        &["--combination", "unknown"],
    );
    assert_eq!(unknown.status.code(), Some(2), "{unknown:?}");
    assert!(String::from_utf8_lossy(&unknown.stderr).contains("unknown country combination"));
}

#[test]
fn country_prepare_fingerprints_registered_sources_and_refuses_checksum_mismatch() {
    let (fixture, _, _, population, registry_path, boundary_digest) = country_prepare_fixture();
    let registered = run_with(
        fixture.directory.path(),
        &[],
        "country prepare",
        &["--combination", "baseline"],
    );
    assert_eq!(registered.status.code(), Some(0), "{registered:?}");
    let registered_path = fixture
        .directory
        .path()
        .join("out/baseline/1/manifest.json");
    let registered_manifest = std::fs::read(&registered_path).unwrap();
    let registered_manifest_json: serde_json::Value =
        serde_json::from_slice(&registered_manifest).unwrap();
    assert_eq!(
        registered_manifest_json["population_source"]["sha256"],
        hex::encode(Sha256::digest(std::fs::read(&population).unwrap()))
    );
    assert_eq!(
        registered_manifest_json["boundary_source"]["sha256"],
        boundary_digest
    );
    std::fs::write(
        &registry_path,
        std::fs::read_to_string(&registry_path)
            .unwrap()
            .replace(&boundary_digest, &"b".repeat(64)),
    )
    .unwrap();
    let mismatch = run_with(
        fixture.directory.path(),
        &[],
        "country prepare",
        &["--combination", "baseline", "--replace"],
    );
    assert_eq!(mismatch.status.code(), Some(2), "{mismatch:?}");
    assert!(String::from_utf8_lossy(&mismatch.stderr).contains("registered SHA-256"));
    assert_eq!(std::fs::read(registered_path).unwrap(), registered_manifest);
}

#[test]
fn country_smallest_publishes_identity_and_refuses_a_mismatched_ledger() {
    let fixture = Fixture::build();
    fixture.register_two_countries();
    fixture.prepare_country_data();
    let invoke = |country: &str| {
        run_with(
            fixture.directory.path(),
            &["--log-level".to_owned(), "error".to_owned()],
            "country smallest",
            &[
                "--country",
                country,
                "--share",
                "10",
                "--spacing",
                "4",
                "--ledger",
                "shared-country.json",
            ],
        )
    };
    let first = invoke("AA");
    assert!(
        first.stderr.is_empty(),
        "{}",
        String::from_utf8_lossy(&first.stderr)
    );
    assert_eq!(first.status.code(), Some(0), "{first:?}");
    let mut document: serde_json::Value = serde_json::from_slice(&first.stdout).unwrap();
    assert_eq!(document["document"], "country-smallest");
    assert_eq!(document["schema_version"], 2);
    assert_eq!(document["result"]["country"]["id"], "AA");
    assert_eq!(document["result"]["country"]["name"], "Alpha");
    assert_eq!(
        document["result"]["country"]["boundary_dataset"],
        "gisco-countries-2024-1m"
    );
    assert_eq!(
        document["result"]["country"]["boundary_revision"],
        "fixture"
    );
    assert_eq!(
        document["result"]["country"]["boundary_digest"],
        hex::encode(Sha256::digest(
            std::fs::read(
                fixture
                    .directory
                    .path()
                    .join("data/boundaries/gisco-countries-2024-1m.geojson")
            )
            .unwrap(),
        ))
    );
    assert_eq!(
        document["result"]["population_dataset"],
        "population-count-2020-30arcsec"
    );
    assert_eq!(document["result"]["decimation"], 1);
    assert_eq!(document["result"]["circle"]["territory_share"], 0.625);
    document["result"]["ledger"]["path"] = "shared-country.json".into();
    insta::assert_json_snapshot!("country-smallest-command", document);

    let second = invoke("BB");
    assert_eq!(second.status.code(), Some(3), "{second:?}");
    assert!(
        String::from_utf8_lossy(&second.stderr).contains("does not describe the country wanted"),
        "{second:?}"
    );
    assert!(second.stdout.is_empty(), "{second:?}");
}

#[test]
fn country_smallest_labels_its_own_result_centre_without_changing_the_answer() {
    let fixture = Fixture::build();
    fixture.register_two_countries();
    fixture.prepare_country_data();
    let invoke = |ledger: &str| {
        run_with(
            fixture.directory.path(),
            &["--log-level".to_owned(), "error".to_owned()],
            "country smallest",
            &[
                "--country",
                "AA",
                "--share",
                "10",
                "--spacing",
                "4",
                "--ledger",
                ledger,
            ],
        )
    };
    let baseline = invoke("country-baseline.json");
    assert!(baseline.status.success(), "{baseline:?}");
    let baseline: serde_json::Value = serde_json::from_slice(&baseline.stdout).unwrap();
    let centre = &baseline["result"]["circle"]["centre"];

    fixture.write_centres(&[[
        centre["lat"].as_f64().unwrap(),
        centre["lon"].as_f64().unwrap(),
    ]]);
    let nearby = invoke("country-nearby.json");
    assert!(nearby.status.success(), "{nearby:?}");
    let nearby: serde_json::Value = serde_json::from_slice(&nearby.stdout).unwrap();
    assert_fields_unchanged(
        &baseline["result"]["circle"],
        &nearby["result"]["circle"],
        &[
            "centre",
            "row",
            "col",
            "radius_km",
            "population",
            "target",
            "share_achieved",
        ],
    );
    assert_eq!(
        nearby["result"]["circle"]["nearest_settlement"]["name"],
        "Place 0"
    );
    assert_eq!(
        nearby["result"]["circle"]["nearest_settlement"]["country"],
        "Fixture"
    );
    assert_eq!(
        nearby["result"]["circle"]["nearest_settlement"]["distance_km"],
        0.0
    );

    fixture.write_places(&[("Remote", "Fixture", -80.0, 0.0)]);
    let remote = invoke("country-remote.json");
    assert!(remote.status.success(), "{remote:?}");
    let remote: serde_json::Value = serde_json::from_slice(&remote.stdout).unwrap();
    assert_fields_unchanged(
        &baseline["result"]["circle"],
        &remote["result"]["circle"],
        &[
            "centre",
            "row",
            "col",
            "radius_km",
            "population",
            "target",
            "share_achieved",
        ],
    );
    assert!(
        remote["result"]["circle"]
            .get("nearest_settlement")
            .is_none()
    );
}

#[test]
fn country_id_cannot_redirect_the_default_ledger_path() {
    let fixture = Fixture::build();
    fixture.register_path_like_country();
    fixture.prepare_country_data();
    let output = run_with(
        fixture.directory.path(),
        &["--log-level".to_owned(), "error".to_owned()],
        "country smallest",
        &["--country", "../victim", "--share", "10"],
    );
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    let document: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let ledger = document["result"]["ledger"]["path"].as_str().unwrap();
    assert_eq!(ledger, "out/countries/2e2e2f76696374696d.json");
    assert!(fixture.directory.path().join(ledger).is_file());
    assert!(!fixture.directory.path().join("out/victim.json").exists());
}

#[test]
fn country_smallest_leaves_world_command_bytes_unchanged() {
    let fixture = Fixture::build();
    fixture.prepare_country_data();
    let args = ["--lat", "45", "--lon", "15", "--radius-km", "0"];
    let before = fixture.run_ok("population-at", &args);
    let country = run_with(
        fixture.directory.path(),
        &["--log-level".to_owned(), "error".to_owned()],
        "country smallest",
        &[
            "--country",
            "XX",
            "--share",
            "10",
            "--ledger",
            "country.json",
        ],
    );
    assert!(country.status.success(), "{country:?}");
    let after = fixture.run_ok("population-at", &args);
    assert_eq!(before.stdout, after.stdout);
    assert_eq!(before.stderr, after.stderr);
    let mut document: serde_json::Value = serde_json::from_slice(&after.stdout).unwrap();
    document["provenance"]["cache"]["header"] = "out/table.header.json".into();
    document["provenance"]["cache"]["payload"] = "out/table.payload.bin".into();
    insta::assert_json_snapshot!("country-smallest-world-compatibility", document);
}

#[test]
fn country_sweep_is_ordered_resumable_and_keeps_country_ledgers_separate() {
    let fixture = Fixture::build();
    fixture.register_two_countries();
    fixture.register_empty_country();
    fixture.prepare_country_data();
    let invoke = |countries: &[&str], ledger_dir: &str| {
        let flags = vec!["--log-level".to_owned(), "info".to_owned()];
        let mut rest: Vec<&str> = countries
            .iter()
            .flat_map(|country| ["--country", *country])
            .collect();
        rest.extend([
            "--from",
            "10",
            "--to",
            "20",
            "--step",
            "10",
            "--spacing",
            "4",
            "--ledger-dir",
            ledger_dir,
        ]);
        run_with(fixture.directory.path(), &flags, "country sweep", &rest)
    };

    let cold = invoke(&["AA", "EMPTY", "BB"], "out/cold-ledgers");
    assert_eq!(cold.status.code(), Some(0), "{cold:?}");
    let mut cold_doc: serde_json::Value = serde_json::from_slice(&cold.stdout).unwrap();
    let cold_countries = cold_doc["result"]["countries"].as_array().unwrap();
    assert_eq!(cold_countries.len(), 2);
    assert_eq!(cold_countries[0]["country"]["id"], "AA");
    assert_eq!(cold_countries[1]["country"]["id"], "BB");
    assert_eq!(
        cold_doc["result"]["countries_without_population_cells"],
        serde_json::json!([{"id": "EMPTY", "name": "No unique cells"}])
    );
    let stderr = String::from_utf8_lossy(&cold.stderr);
    assert!(
        stderr.contains("EMPTY: no owned population cells"),
        "{stderr}"
    );
    for id in ["AA", "BB"] {
        assert!(stderr.contains(&format!("{id}: completed in ")), "{stderr}");
        assert!(stderr.contains("(crop "), "{stderr}");
    }

    let partial = invoke(&["AA"], "out/country-ledgers");
    assert_eq!(partial.status.code(), Some(0), "{partial:?}");
    let partial_doc: serde_json::Value = serde_json::from_slice(&partial.stdout).unwrap();
    assert_eq!(partial_doc["document"], "country-sweep");
    assert!(String::from_utf8_lossy(&partial.stderr).contains("AA"));

    let resumed = invoke(&["BB", "AA"], "out/country-ledgers");
    assert_eq!(resumed.status.code(), Some(0), "{resumed:?}");
    let mut resumed_doc: serde_json::Value = serde_json::from_slice(&resumed.stdout).unwrap();
    let countries = resumed_doc["result"]["countries"].as_array().unwrap();
    assert_eq!(countries.len(), 2);
    assert_eq!(countries[0]["country"]["id"], "AA");
    assert_eq!(countries[1]["country"]["id"], "BB");
    for country in countries {
        let records = country["records"].as_array().unwrap();
        assert_eq!(records.len(), 2);
        assert_eq!(records[0]["share"], 0.1);
        assert_eq!(records[1]["share"], 0.2);
        assert_country_sweep_omits_coverage(records);
    }
    let aa_ledger = countries[0]["ledger"]["path"].as_str().unwrap();
    let bb_ledger = countries[1]["ledger"]["path"].as_str().unwrap();
    assert_ne!(aa_ledger, bb_ledger);
    assert!(fixture.directory.path().join(aa_ledger).is_file());
    assert!(fixture.directory.path().join(bb_ledger).is_file());
    let aa_state: serde_json::Value =
        serde_json::from_slice(&std::fs::read(fixture.directory.path().join(aa_ledger)).unwrap())
            .unwrap();
    let bb_state: serde_json::Value =
        serde_json::from_slice(&std::fs::read(fixture.directory.path().join(bb_ledger)).unwrap())
            .unwrap();
    assert_eq!(aa_state["identity"]["value"]["feature_id"], "AA");
    assert_eq!(bb_state["identity"]["value"]["feature_id"], "BB");
    let stderr = String::from_utf8_lossy(&resumed.stderr);
    assert!(stderr.contains("AA") && stderr.contains("BB"), "{stderr}");

    let warm = invoke(&["AA", "BB"], "out/country-ledgers");
    assert_eq!(warm.status.code(), Some(0), "{warm:?}");
    let mut warm_doc: serde_json::Value = serde_json::from_slice(&warm.stdout).unwrap();
    assert_eq!(
        resumed_doc["result"]["countries_without_population_cells"],
        serde_json::json!([])
    );
    assert_eq!(
        warm_doc["result"]["countries_without_population_cells"],
        serde_json::json!([])
    );
    for document in [&mut cold_doc, &mut resumed_doc, &mut warm_doc] {
        document["result"]["countries_without_population_cells"] = serde_json::json!([]);
        for country in document["result"]["countries"].as_array_mut().unwrap() {
            country["ledger"].as_object_mut().unwrap().remove("path");
            for record in country["records"].as_array_mut().unwrap() {
                record["circle"].as_object_mut().unwrap().remove("stats");
            }
        }
    }
    assert_eq!(cold_doc, resumed_doc);
    assert_eq!(warm_doc, resumed_doc);
}

#[test]
fn country_coverage_is_no_longer_a_rust_subcommand() {
    let fixture = Fixture::build();
    let result = run_with(
        fixture.directory.path(),
        &[],
        "country coverage",
        &["--input", "saved-country-sweep.json"],
    );
    assert_eq!(result.status.code(), Some(2), "{result:?}");
    assert!(String::from_utf8_lossy(&result.stderr).contains("unrecognized subcommand"));
}

#[test]
fn country_sweep_emits_zero_total_circles_without_search_and_keeps_other_country_resumable() {
    let fixture = Fixture::over(
        |row, col| {
            if col < WIDTH / 2 {
                0.0
            } else {
                dense(row, col)
            }
        },
        Some("population-count-2020-30arcsec"),
    );
    fixture.register_two_countries();
    fixture.prepare_country_data();

    let listed = run_with(fixture.directory.path(), &[], "country list", &[]);
    assert_eq!(listed.status.code(), Some(0), "{listed:?}");
    let list: serde_json::Value = serde_json::from_slice(&listed.stdout).unwrap();
    assert!(
        list["result"]["countries"]
            .as_array()
            .unwrap()
            .iter()
            .any(|country| country["id"] == "AA" && country["name"] == "Alpha")
    );

    let flags = vec!["--log-level".to_owned(), "info".to_owned()];
    let sweep = || {
        run_with(
            fixture.directory.path(),
            &flags,
            "country sweep",
            &[
                "--country",
                "AA",
                "--country",
                "BB",
                "--from",
                "10",
                "--to",
                "20",
                "--step",
                "10",
                "--spacing",
                "4",
                "--ledger-dir",
                "out/zero-total-ledgers",
            ],
        )
    };

    let cold = sweep();
    assert_eq!(cold.status.code(), Some(0), "{cold:?}");
    let cold_doc: serde_json::Value = serde_json::from_slice(&cold.stdout).unwrap();
    let countries = cold_doc["result"]["countries"].as_array().unwrap();
    assert_eq!(countries.len(), 2);
    assert_eq!(countries[0]["country"]["id"], "AA");
    assert_eq!(countries[1]["country"]["id"], "BB");
    let zero_records = countries[0]["records"].as_array().unwrap();
    assert_eq!(zero_records.len(), 2);
    for record in zero_records {
        assert_eq!(record["circle"]["radius_km"], 0);
        assert_eq!(record["circle"]["population"], 0.0);
        assert_eq!(record["circle"]["target"]["total"], 0.0);
        assert_eq!(record["circle"]["stats"]["radii_evaluated"], 0);
        assert_eq!(record["circle"]["stats"]["radii_reused"], 0);
    }
    assert_eq!(countries[0]["ledger"]["radii"], 0);
    assert!(
        !fixture
            .directory
            .path()
            .join("out/zero-total-ledgers/4141.json")
            .exists()
    );

    let mut records = countries[1]["records"].clone();
    let records_array = records.as_array().unwrap();
    assert_eq!(records_array.len(), 2);
    assert_eq!(records_array[0]["share"], 0.1);
    assert_eq!(records_array[1]["share"], 0.2);
    assert!(
        fixture
            .directory
            .path()
            .join("out/zero-total-ledgers/4242.json")
            .is_file()
    );

    let resumed = sweep();
    assert_eq!(resumed.status.code(), Some(0), "{resumed:?}");
    let resumed_doc: serde_json::Value = serde_json::from_slice(&resumed.stdout).unwrap();
    let mut resumed_records = resumed_doc["result"]["countries"][1]["records"].clone();
    for record in records.as_array_mut().unwrap() {
        record["circle"].as_object_mut().unwrap().remove("stats");
    }
    for record in resumed_records.as_array_mut().unwrap() {
        record["circle"].as_object_mut().unwrap().remove("stats");
    }
    assert_eq!(resumed_records, records);
    assert!(String::from_utf8_lossy(&resumed.stderr).contains("from the ledger"));
}

#[test]
fn country_input_errors_are_clear_and_non_circle_commands_do_not_read_them() {
    let fixture = Fixture::build();
    let boundary = fixture
        .directory
        .path()
        .join("data/boundaries/gisco-countries-2024-1m.geojson");
    std::fs::remove_file(&boundary).unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    // cspell:ignore nonblocking
    listener.set_nonblocking(true).unwrap();
    let fetch_url = format!("http://{}/fixture-data", listener.local_addr().unwrap());
    let registry = fixture.directory.path().join("data/registry.toml");
    let contents = std::fs::read_to_string(&registry).unwrap();
    std::fs::write(
        &registry,
        contents.replace(
            "attribution = \"Fixture boundary credit\"",
            &format!(
                "bytes = 1\nfetch_url = \"{fetch_url}\"\nlicence = \"Fixture licence\"\nattribution = \"Fixture boundary credit\""
            ),
        ),
    )
    .unwrap();
    let missing = fixture.run_ok(
        "population-at",
        &["--lat", "45", "--lon", "15", "--radius-km", "0"],
    );
    assert_eq!(missing.status.code(), Some(3), "{missing:?}");
    assert_eq!(missing.stdout, [] as [u8; 0]);
    assert!(
        String::from_utf8_lossy(&missing.stderr)
            .contains("popcircles data get --dataset gisco-countries-2024-1m")
    );
    assert!(
        matches!(listener.accept(), Err(error) if error.kind() == std::io::ErrorKind::WouldBlock)
    );

    std::fs::write(&boundary, "not GeoJSON").unwrap();
    let malformed = fixture.run_ok(
        "population-at",
        &["--lat", "45", "--lon", "15", "--radius-km", "0"],
    );
    assert_eq!(malformed.status.code(), Some(2), "{malformed:?}");
    assert_eq!(malformed.stdout, [] as [u8; 0]);

    let table = fixture.run_ok("table query", &[]);
    assert!(table.status.success(), "{table:?}");
}

#[test]
fn most_populous_answers_from_the_cache() {
    let fixture = Fixture::build();
    let output = fixture.run_ok("most-populous", &["--radius-km", "3000", "--spacing", "4"]);
    let document = one_document_naming_the_fixture(&fixture, &output);
    assert!(
        document["result"]["stats"]["blocks_pruned"]
            .as_u64()
            .unwrap()
            > 0
    );
}

#[test]
fn smallest_for_share_answers_from_the_cache_and_writes_its_ledger() {
    let fixture = Fixture::build();
    let ledger = fixture.ledger("radii.json");
    let output = fixture.run_ok(
        "smallest-for-share",
        &[
            "--share",
            "25",
            "--spacing",
            "4",
            "--ledger",
            &ledger.to_string_lossy(),
        ],
    );
    let document = one_document_naming_the_fixture(&fixture, &output);
    // The ledger block is a claim about a file, so the file is what checks it.
    assert!(ledger.is_file(), "the ledger was not written");
    assert!(document["result"]["ledger"]["radii"].as_u64().unwrap() > 0);
}

#[test]
fn sweep_answers_every_share_over_one_ledger() {
    let fixture = Fixture::build();
    let ledger = fixture.ledger("sweep-radii.json");
    let output = fixture.run_ok(
        "sweep",
        &[
            "--from",
            "10",
            "--to",
            "30",
            "--step",
            "10",
            "--spacing",
            "4",
            "--ledger",
            &ledger.to_string_lossy(),
        ],
    );
    let document = one_document_naming_the_fixture(&fixture, &output);
    let records = document["result"]["records"]
        .as_array()
        .expect("the sweep publishes records");
    assert_eq!(records.len(), 3);
    // Ascending and exact, which is the contract `SweepDocument::new` holds and the reason for the percent
    // flags — read here off a document a real invocation produced.
    let shares: Vec<f64> = records
        .iter()
        .map(|record| record["target"]["share"].as_f64().unwrap())
        .collect();
    assert_eq!(shares, vec![0.1, 0.2, 0.3]);
}

#[test]
fn most_populous_labels_its_own_result_centre() {
    let fixture = Fixture::build();
    let most_args = ["--radius-km", "3000", "--spacing", "4"];
    let before =
        one_document_naming_the_fixture(&fixture, &fixture.run_ok("most-populous", &most_args));
    let centre = &before["result"]["centre"];
    fixture.write_centres(&[[
        centre["lat"].as_f64().unwrap(),
        centre["lon"].as_f64().unwrap(),
    ]]);
    let after =
        one_document_naming_the_fixture(&fixture, &fixture.run_ok("most-populous", &most_args));
    assert_fields_unchanged(
        &before["result"],
        &after["result"],
        &[
            "centre",
            "row",
            "col",
            "radius_km",
            "population",
            "total_population",
            "share_of_total",
        ],
    );
    assert_eq!(after["result"]["nearest_settlement"]["name"], "Place 0");
    assert_eq!(after["result"]["nearest_settlement"]["distance_km"], 0.0);
}

#[test]
fn smallest_for_share_labels_its_own_result_centre() {
    let fixture = Fixture::build();
    let before = one_document_naming_the_fixture(
        &fixture,
        &fixture.run_ok(
            "smallest-for-share",
            &[
                "--share",
                "25",
                "--spacing",
                "4",
                "--ledger",
                "smallest-before.json",
            ],
        ),
    );
    let circle = &before["result"]["circle"];
    fixture.write_centres(&[[
        circle["centre"]["lat"].as_f64().unwrap(),
        circle["centre"]["lon"].as_f64().unwrap(),
    ]]);
    let after = one_document_naming_the_fixture(
        &fixture,
        &fixture.run_ok(
            "smallest-for-share",
            &[
                "--share",
                "25",
                "--spacing",
                "4",
                "--ledger",
                "smallest-after.json",
            ],
        ),
    );
    assert_fields_unchanged(
        &before["result"]["circle"],
        &after["result"]["circle"],
        &[
            "centre",
            "row",
            "col",
            "radius_km",
            "population",
            "target",
            "share_achieved",
        ],
    );
    assert_eq!(
        after["result"]["circle"]["nearest_settlement"]["name"],
        "Place 0"
    );
    assert_eq!(
        after["result"]["circle"]["nearest_settlement"]["distance_km"],
        0.0
    );
}

#[test]
fn sweep_labels_each_record_at_its_own_result_centre() {
    let fixture = Fixture::build();
    let before = one_document_naming_the_fixture(
        &fixture,
        &fixture.run_ok(
            "sweep",
            &[
                "--from",
                "25",
                "--to",
                "50",
                "--step",
                "25",
                "--spacing",
                "4",
                "--ledger",
                "sweep-before.json",
            ],
        ),
    );
    let centres: Vec<_> = before["result"]["records"]
        .as_array()
        .unwrap()
        .iter()
        .map(|record| {
            [
                record["centre"]["lat"].as_f64().unwrap(),
                record["centre"]["lon"].as_f64().unwrap(),
            ]
        })
        .collect();
    fixture.write_centres(&centres);
    let after = one_document_naming_the_fixture(
        &fixture,
        &fixture.run_ok(
            "sweep",
            &[
                "--from",
                "25",
                "--to",
                "50",
                "--step",
                "25",
                "--spacing",
                "4",
                "--ledger",
                "sweep-after.json",
            ],
        ),
    );
    let before_records = before["result"]["records"].as_array().unwrap();
    let after_records = after["result"]["records"].as_array().unwrap();
    assert_eq!(before_records.len(), after_records.len());
    for (before, after) in before_records.iter().zip(after_records) {
        assert_fields_unchanged(
            before,
            after,
            &[
                "centre",
                "row",
                "col",
                "radius_km",
                "population",
                "target",
                "share_achieved",
            ],
        );
        assert_eq!(after["nearest_settlement"]["distance_km"], 0.0);
    }
}

fn assert_fields_unchanged(before: &serde_json::Value, after: &serde_json::Value, fields: &[&str]) {
    for field in fields {
        assert_eq!(before[*field], after[*field], "{field}");
    }
}

#[test]
fn missing_or_remote_settlements_do_not_affect_non_circle_commands() {
    let fixture = Fixture::named("tiny");
    register_fixture(&fixture);
    std::fs::write(
        fixture.directory.path().join("data/tiny.tif"),
        synthetic_tiff(),
    )
    .unwrap();
    let built = build_command(&fixture, "out/no-places", &["--origin-lon", "-180"]);
    assert_eq!(built.status.code(), Some(0), "{built:?}");
    let places_path = fixture
        .directory
        .path()
        .join("data/settlements/populated-places-1to10m.geojson");
    std::fs::remove_file(&places_path).unwrap();

    let missing = fixture.run_ok(
        "population-at",
        &["--lat", "48", "--lon", "11", "--radius-km", "1200"],
    );
    assert_eq!(missing.status.code(), Some(3), "{missing:?}");
    assert!(missing.stdout.is_empty(), "{missing:?}");
    assert!(
        String::from_utf8_lossy(&missing.stderr)
            .contains("popcircles data get --dataset populated-places-1to10m"),
        "{}",
        String::from_utf8_lossy(&missing.stderr)
    );

    let grid = Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(fixture.directory.path())
        .args([
            "grid",
            "describe",
            "--width",
            "36",
            "--height",
            "18",
            "--origin-lat",
            "90",
            "--origin-lon",
            "-180",
            "--lon-step",
            "10",
            "--lat-step",
            "-10",
        ])
        .output()
        .unwrap();
    assert_eq!(grid.status.code(), Some(0), "{grid:?}");
    let table_query = fixture.run_ok("table query", &[]);
    assert_eq!(table_query.status.code(), Some(0), "{table_query:?}");
    let distance = Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(fixture.directory.path())
        .args(["distance", "0", "0", "1", "1"])
        .output()
        .unwrap();
    assert_eq!(distance.status.code(), Some(0), "{distance:?}");

    fixture.write_places(&[("Remote", "Fixture", 0.0, 0.0)]);
    let ocean = fixture.run_ok(
        "population-at",
        &["--lat", "48", "--lon", "11", "--radius-km", "1200"],
    );
    let ocean = one_document_naming_the_fixture(&fixture, &ocean);
    assert!(ocean["result"].get("nearest_settlement").is_none());
}

fn search_parameters<'a>(command: &str, ledger: &'a str) -> Vec<&'a str> {
    match command {
        "most-populous" => vec!["--radius-km", "3000"],
        "smallest-for-share" => vec!["--share", "100", "--ledger", ledger],
        "sweep" => vec![
            "--from", "25", "--to", "100", "--step", "75", "--ledger", ledger,
        ],
        _ => panic!("a searching command"),
    }
}

const CACHE_READERS: [&str; 5] = [
    "table query",
    "population-at",
    "most-populous",
    "smallest-for-share",
    "sweep",
];

fn cached_parameters<'a>(command: &str, ledger: &'a str) -> Vec<&'a str> {
    match command {
        "table query" => vec![],
        "population-at" => vec!["--lat", "48", "--lon", "11", "--radius-km", "1200"],
        _ => search_parameters(command, ledger),
    }
}

fn successful_document(output: &Output) -> serde_json::Value {
    assert_eq!(output.status.code(), Some(0), "{output:?}");
    assert!(output.stderr.is_empty(), "{output:?}");
    serde_json::from_slice(&output.stdout).expect("stdout is one JSON document")
}

#[test]
fn every_cache_reader_infers_the_same_digest_and_answers() {
    let fixture = Fixture::named("population-count-2020-30arcsec");
    for command in CACHE_READERS {
        let inferred_path = fixture.ledger(&format!("{command}-inferred.json"));
        let explicit_path = fixture.ledger(&format!("{command}-explicit.json"));
        let inferred_path = inferred_path.to_string_lossy();
        let explicit_path = explicit_path.to_string_lossy();
        let parameters = cached_parameters(command, &inferred_path);
        let mut inferred = successful_document(&fixture.run_inferred(command, &parameters));
        let mut explicit = successful_document(
            &fixture.run_ok(command, &cached_parameters(command, &explicit_path)),
        );
        if command == "table query" {
            assert_eq!(inferred["result"]["digest"], hexadecimal(fixture.digest));
        } else {
            assert_eq!(
                inferred["provenance"]["digest"],
                hexadecimal(fixture.digest)
            );
            assert_eq!(
                inferred["provenance"]["dataset"],
                "population-count-2020-30arcsec"
            );
        }

        if matches!(command, "smallest-for-share" | "sweep") {
            let warm = successful_document(&fixture.run_inferred(command, &parameters));
            assert_same_answers(&warm, &inferred);
            for answer in answers(&warm) {
                assert_eq!(answer["stats"]["radii_evaluated"], 0);
                assert!(answer["stats"]["radii_reused"].as_u64().unwrap() > 0);
            }
            inferred["result"]["ledger"]["path"] = serde_json::Value::Null;
            explicit["result"]["ledger"]["path"] = serde_json::Value::Null;
        }
        assert_same_bits(&inferred, &explicit);
    }
}

#[test]
fn inferred_digests_still_refuse_another_tables_ledger() {
    let fixture = Fixture::build();
    let other = Fixture::clustered();
    assert_ne!(fixture.digest, other.digest);
    for command in ["smallest-for-share", "sweep"] {
        let ledger = fixture.ledger(&format!("{command}.json"));
        let path = ledger.to_string_lossy();
        let parameters = cached_parameters(command, &path);
        successful_document(&fixture.run_inferred(command, &parameters));
        let before = std::fs::read(&ledger).unwrap();
        let output = other.run_inferred(command, &parameters);
        assert_eq!(output.status.code(), Some(3), "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        let complaint = String::from_utf8_lossy(&output.stderr);
        assert!(complaint.contains("ledger"), "{complaint}");
        assert!(complaint.contains("digest"), "{complaint}");
        assert_eq!(std::fs::read(&ledger).unwrap(), before);
    }
}

fn answers(document: &serde_json::Value) -> Vec<&serde_json::Value> {
    let result = &document["result"];
    if let Some(records) = result["records"].as_array() {
        records.iter().collect()
    } else {
        vec![result.get("circle").unwrap_or(result)]
    }
}

fn assert_same_bits(actual: &serde_json::Value, expected: &serde_json::Value) {
    match (actual, expected) {
        (serde_json::Value::Number(a), serde_json::Value::Number(b)) => {
            assert_eq!(a.as_f64().unwrap().to_bits(), b.as_f64().unwrap().to_bits());
        }
        (serde_json::Value::Object(a), serde_json::Value::Object(b)) => {
            assert_eq!(a.len(), b.len());
            for (key, value) in a {
                assert_same_bits(value, &b[key]);
            }
        }
        _ => assert_eq!(actual, expected),
    }
}

fn assert_same_answers(actual: &serde_json::Value, expected: &serde_json::Value) {
    let actual = answers(actual);
    let expected = answers(expected);
    assert_eq!(actual.len(), expected.len());
    for (a, b) in actual.iter().zip(expected) {
        for field in [
            "centre",
            "row",
            "col",
            "radius_km",
            "population",
            "total_population",
            "share_of_total",
            "target",
            "share_achieved",
            "short_below",
            "covers_whole_grid",
            "predicate_slack_persons",
            "tolerance_persons",
            "ambiguity",
        ] {
            assert_same_bits(&a[field], &b[field]);
        }
    }
}

#[test]
fn commands_derive_spacing_and_reuse_ledgers_across_policies() {
    for fixture in [Fixture::build(), Fixture::clustered()] {
        for command in ["most-populous", "smallest-for-share", "sweep"] {
            let auto_ledger = fixture.ledger(&format!("{command}-auto.json"));
            let explicit_ledger = fixture.ledger(&format!("{command}-explicit.json"));
            let auto_path = auto_ledger.to_string_lossy();
            let explicit_path = explicit_ledger.to_string_lossy();
            let auto_flags = search_parameters(command, &auto_path);
            let mut explicit_flags = search_parameters(command, &explicit_path);
            explicit_flags.extend(["--spacing", "4"]);
            let automatic =
                one_document_naming_the_fixture(&fixture, &fixture.run_ok(command, &auto_flags));
            let explicit = one_document_naming_the_fixture(
                &fixture,
                &fixture.run_ok(command, &explicit_flags),
            );
            assert_same_answers(&automatic, &explicit);
            if command == "most-populous" {
                continue;
            }
            let mut override_auto_ledger = auto_flags.clone();
            override_auto_ledger.extend(["--spacing", "4"]);
            let explicit_warm = one_document_naming_the_fixture(
                &fixture,
                &fixture.run_ok(command, &override_auto_ledger),
            );
            let auto_warm = one_document_naming_the_fixture(
                &fixture,
                &fixture.run_ok(command, &search_parameters(command, &explicit_path)),
            );
            for warm in [&explicit_warm, &auto_warm] {
                assert_same_answers(warm, &automatic);
                for answer in answers(warm) {
                    assert_eq!(answer["stats"]["radii_evaluated"], 0);
                    assert!(answer["stats"]["radii_reused"].as_u64().unwrap() > 0);
                    for value in answer["stats"]["searched"].as_object().unwrap().values() {
                        assert_eq!(value, 0);
                    }
                }
            }
        }
    }
}

#[test]
fn zero_spacing_is_refused_before_cache_access_on_every_search_command() {
    let fixture = Fixture::build();
    for command in ["most-populous", "smallest-for-share", "sweep"] {
        let mut parameters = search_parameters(command, "unused-ledger.json");
        parameters.extend(["--spacing", "0"]);
        let output = fixture.run(command, "0x0000000000000001", &parameters);
        assert_eq!(output.status.code(), Some(2));
        assert_eq!(output.stdout, [] as [u8; 0]);
        assert!(String::from_utf8_lossy(&output.stderr).contains("--spacing"));
    }
}

/// One invocation at two levels, which is what makes the flag rather than the code path the thing being
/// checked.
#[test]
fn narration_follows_the_level_and_stdout_does_not() {
    let fixture = Fixture::build();
    let circle = ["--lat", "48", "--lon", "11", "--radius-km", "1200"];

    let narrated = fixture.run_at_level("info", "population-at", &circle);
    assert_eq!(narrated.status.code(), Some(0), "{narrated:?}");
    let narration = String::from_utf8_lossy(&narrated.stderr);
    assert_eq!(narration.lines().count(), 3, "{narration}");
    assert!(narration.contains("opened from"), "{narration}");
    assert!(
        narration.contains("country accounting 1/1: XX"),
        "{narration}"
    );
    assert!(narration.contains("holds 820"), "{narration}");

    let silent = fixture.run_at_level("warn", "population-at", &circle);
    assert_eq!(silent.status.code(), Some(0), "{silent:?}");
    assert!(
        silent.stderr.is_empty(),
        "stderr: {}",
        String::from_utf8_lossy(&silent.stderr)
    );

    // Byte for byte, which is the property box 6 exists to protect: the level governs stderr and reaches
    // the document not at all.
    assert_eq!(narrated.stdout, silent.stdout);
}

/// The `warn` and its absence, one command at one level over two caches, so what differs is the answer
/// rather than the flags.
#[test]
fn an_unseparated_answer_warns_on_stderr_and_a_separated_one_says_nothing() {
    let clustered = Fixture::clustered();
    let ledger = clustered.ledger("clustered-radii.json");
    let warned = clustered.run_at_level(
        "warn",
        "smallest-for-share",
        &[
            "--share",
            "100",
            "--spacing",
            "4",
            "--ledger",
            &ledger.to_string_lossy(),
        ],
    );
    assert_eq!(warned.status.code(), Some(0), "{warned:?}");
    let record = String::from_utf8_lossy(&warned.stderr);
    // One record, not one per probe: the span is a property of the answer.
    assert_eq!(record.lines().count(), 1, "{record}");
    assert!(record.contains("1572"), "{record}");
    assert!(record.contains("2048"), "{record}");
    // And the document is still exactly one document, which is what keeps the record a second surface
    // rather than a second answer.
    let document: serde_json::Value =
        serde_json::from_slice(&warned.stdout).expect("stdout is one JSON document");
    assert_eq!(document["result"]["circle"]["radius_km"], 1572);

    // The ordinary answer at the same level over the dense cache: 485 people clear of the target, so there
    // is nothing to disclose and stderr stays empty.
    let dense = Fixture::build();
    let quiet = dense.run_at_level(
        "warn",
        "smallest-for-share",
        &[
            "--share",
            "25",
            "--spacing",
            "4",
            "--ledger",
            &dense.ledger("dense-radii.json").to_string_lossy(),
        ],
    );
    one_document_naming_the_fixture(&dense, &quiet);
}

#[test]
fn a_digest_naming_another_table_is_missing_data_and_prints_nothing() {
    let fixture = Fixture::build();
    for command in CACHE_READERS {
        let ledger = fixture.ledger("unused.json");
        let path = ledger.to_string_lossy();
        let output = fixture.run(
            command,
            "0x0000000000000001",
            &cached_parameters(command, &path),
        );
        assert_eq!(output.status.code(), Some(3), "{output:?}");
        // Nothing on stdout, which is what makes a consumer's parse failure impossible rather than confusing.
        assert!(output.stdout.is_empty(), "{output:?}");
        let complaint = String::from_utf8_lossy(&output.stderr);
        assert!(complaint.contains("digest"), "{complaint}");
        assert!(!ledger.exists());
    }
}

#[test]
fn a_grid_the_cache_was_not_built_over_is_missing_data_and_prints_nothing() {
    // The whole of the grid attestation in one invocation: every flag a success case passes, with the columns half a
    // turn from where the table's are. The digest is the one the build reported, the width, the height,
    // the steps and the factor all agree, and before this the command answered with a population.
    let fixture = Fixture::build();
    let output = fixture.run_at_origin_lon(
        "0",
        "population-at",
        &["--lat", "48", "--lon", "11", "--radius-km", "1200"],
    );
    assert_eq!(output.status.code(), Some(3), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    // And the refusal names the number that differed rather than sending its reader to a hex editor.
    let complaint = String::from_utf8_lossy(&output.stderr);
    assert!(complaint.contains("origin longitude"), "{complaint}");
}

#[test]
fn a_coordinate_off_the_grid_is_bad_input() {
    let fixture = Fixture::build();
    // The outer southern boundary lies in no cell, and the cache opens cleanly first — so this is the
    // coordinate being refused rather than the table.
    let output = fixture.run_ok(
        "population-at",
        &["--lat", "-90", "--lon", "0", "--radius-km", "1200"],
    );
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
}

#[test]
fn a_build_naming_no_registered_dataset_is_refused_before_any_raster_is_opened() {
    // The one case that reaches the registry, and it is here rather than in a unit test because what it
    // asserts is the exit code and the sentence a person sees. From the repository root, because the
    // registry path is resolved against the working directory and a test's is its own package.
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    let output = Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(&root)
        .args(["table", "build", "--dataset", "nonesuch"])
        .output()
        .expect("the binary cargo just built runs");

    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    let complaint = String::from_utf8_lossy(&output.stderr);
    assert!(
        complaint.contains("not a registered population raster"),
        "{complaint}"
    );
    assert!(
        complaint.contains("population-count-2020-30arcsec"),
        "{complaint}"
    );
}

#[test]
fn a_document_answered_from_a_named_table_names_that_dataset() {
    // The other side of the assertion in `one_document_naming_the_fixture`, and the only thing that pins
    // the name reaching a document at all: the four search commands publish the header name, so what they
    // publish comes off the header of the table they opened. A command that stopped reading it would leave
    // every other case in this file green.
    let fixture = Fixture::named("population-count-2020-30arcsec");
    let output = fixture.run_ok(
        "population-at",
        &["--lat", "48", "--lon", "11", "--radius-km", "1200"],
    );

    assert_eq!(output.status.code(), Some(0), "{output:?}");
    let document: serde_json::Value =
        serde_json::from_slice(&output.stdout).expect("stdout is one JSON document");
    assert_eq!(
        document["provenance"]["dataset"],
        serde_json::Value::from("population-count-2020-30arcsec")
    );
}

#[test]
fn configured_world_dataset_is_published_in_result_provenance() {
    let dataset = "population-count-2020-30arcsec";
    let fixture = Fixture::named(dataset);
    let output = fixture.run_ok(
        "population-at",
        &["--lat", "48", "--lon", "11", "--radius-km", "1200"],
    );
    let document = successful_document(&output);
    assert_eq!(document["provenance"]["dataset"], dataset);
}

#[test]
fn configured_world_dataset_selects_coarse_and_names_results() {
    let dataset = "population-count-2020-10arcmin";
    let fixture = Fixture::named(dataset);
    let registry = fixture.directory.path().join("data/registry.toml");
    let contents = std::fs::read_to_string(&registry).unwrap();
    let row = r#"
[datasets.population-count-2020-10arcmin]
kind = "population-raster"
path = "data/population/population-count-2020-10arcmin.tif"
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38
"#;
    std::fs::write(registry, format!("{contents}\n{row}")).unwrap();
    std::fs::write(
        fixture
            .directory
            .path()
            .join("data/population/population-count-2020-10arcmin.tif"),
        synthetic_tiff_with(dense),
    )
    .unwrap();

    let output = fixture.run_ok(
        "population-at",
        &[
            "--dataset",
            dataset,
            "--lat",
            "48",
            "--lon",
            "11",
            "--radius-km",
            "1200",
        ],
    );
    let document = successful_document(&output);
    assert_eq!(document["provenance"]["dataset"], dataset);
}

#[test]
fn world_searches_name_configured_defaults_and_explicit_finer_sources() {
    let fixture = Fixture::build();
    let data = fixture.directory.path().join("data");
    let registry = data.join("registry.toml");
    let contents = std::fs::read_to_string(&registry).unwrap();
    let row = r#"
[datasets.population-count-2020-10arcmin]
kind = "population-raster"
path = "data/population/population-count-2020-10arcmin.tif"
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38
"#;
    std::fs::write(registry, format!("{contents}\n{row}")).unwrap();
    std::fs::write(
        data.join("population/population-count-2020-10arcmin.tif"),
        synthetic_tiff_with(dense),
    )
    .unwrap();
    let config = data.join("config.toml");
    let contents = std::fs::read_to_string(&config).unwrap();
    std::fs::write(
        config,
        contents.replace(
            "population_dataset = \"population-count-2020-30arcsec\"",
            "population_dataset = \"population-count-2020-10arcmin\"",
        ),
    )
    .unwrap();

    let coarse_cache = fixture.directory.path().join("coarse-world-table");
    let coarse_args = [
        "--radius-km",
        "1000",
        "--cache",
        coarse_cache.to_str().unwrap(),
    ];
    let flags = ["--log-level".to_owned(), "error".to_owned()];
    let default = run_with(
        fixture.directory.path(),
        &flags,
        "most-populous",
        &coarse_args,
    );
    let default = successful_document(&default);
    assert_eq!(
        default["provenance"]["dataset"],
        "population-count-2020-10arcmin"
    );
    assert_eq!(default["provenance"]["decimation"], 1);
    let cache = Cache::new(&coarse_cache);
    let header = std::fs::read(cache.header_path()).unwrap();
    let payload = std::fs::read(cache.payload_path()).unwrap();
    let warm = successful_document(&run_with(
        fixture.directory.path(),
        &flags,
        "most-populous",
        &coarse_args,
    ));
    assert_eq!(warm, default);
    assert_eq!(std::fs::read(cache.header_path()).unwrap(), header);
    assert_eq!(std::fs::read(cache.payload_path()).unwrap(), payload);

    let fine_cache = fixture.directory.path().join("fine-world-table");
    let fine_ledger = fixture.directory.path().join("fine-world-ledger.json");
    let fine_args = [
        "--dataset",
        "population-count-2020-30arcsec",
        "--share",
        "10",
        "--cache",
        fine_cache.to_str().unwrap(),
        "--ledger",
        fine_ledger.to_str().unwrap(),
    ];
    let fine = successful_document(&run_with(
        fixture.directory.path(),
        &flags,
        "smallest-for-share",
        &fine_args,
    ));
    assert_eq!(
        fine["provenance"]["dataset"],
        "population-count-2020-30arcsec"
    );
    assert_eq!(fine["provenance"]["decimation"], 1);
}

#[test]
fn configured_world_dataset_refuses_a_cache_without_source_identity() {
    let fixture = Fixture::over(dense, None);
    let output = fixture.run_ok(
        "population-at",
        &["--lat", "48", "--lon", "11", "--radius-km", "1200"],
    );
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stderr)
            .contains("cached table has no population dataset identity; rebuild it with `table build --dataset population-count-2020-30arcsec`"),
        "{output:?}"
    );
}

#[test]
fn a_cached_table_cannot_be_claimed_for_a_different_selected_dataset() {
    let fixture = Fixture::named("population-count-2020-30arcsec");
    let registry = fixture.directory.path().join("data/registry.toml");
    let mut text = std::fs::read_to_string(&registry).unwrap();
    text.push_str(
        r#"

[datasets.tiny]
kind = "population-raster"
path = "data/population/tiny.tif"
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38
"#,
    );
    std::fs::write(registry, text).unwrap();

    let output = fixture.run_ok(
        "population-at",
        &[
            "--dataset",
            "tiny",
            "--lat",
            "48",
            "--lon",
            "11",
            "--radius-km",
            "1200",
        ],
    );
    assert_eq!(output.status.code(), Some(2), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stderr)
            .contains("cached table names population dataset `population-count-2020-30arcsec`, but `tiny` was selected"),
        "{output:?}"
    );
}

struct TiffTag {
    id: u16,
    kind: u16,
    count: u32,
    bytes: Vec<u8>,
}

fn tiff_tag(id: u16, kind: u16, count: usize, bytes: Vec<u8>) -> TiffTag {
    TiffTag {
        id,
        kind,
        count: u32::try_from(count).expect("fixture tag count fits TIFF"),
        bytes,
    }
}

fn tiff_short(id: u16, value: u16) -> TiffTag {
    tiff_tag(id, 3, 1, value.to_le_bytes().to_vec())
}

fn tiff_long(id: u16, value: u32) -> TiffTag {
    tiff_tag(id, 4, 1, value.to_le_bytes().to_vec())
}

fn tiff_doubles(id: u16, values: &[f64]) -> TiffTag {
    tiff_tag(
        id,
        12,
        values.len(),
        values
            .iter()
            .flat_map(|value| value.to_le_bytes())
            .collect(),
    )
}

fn assemble_tiff(mut tags: Vec<TiffTag>, pixels: &[u8]) -> Vec<u8> {
    tags.sort_by_key(|entry| entry.id);
    let ifd_end = 8 + 2 + tags.len() * 12 + 4;
    let mut cursor = ifd_end;
    let offsets: Vec<_> = tags
        .iter()
        .map(|entry| {
            if entry.bytes.len() <= 4 {
                None
            } else {
                if !cursor.is_multiple_of(2) {
                    cursor += 1;
                }
                let offset = u32::try_from(cursor).expect("fixture TIFF offset fits");
                cursor += entry.bytes.len();
                Some(offset)
            }
        })
        .collect();
    let strip = tags
        .iter()
        .position(|entry| entry.id == 273)
        .expect("fixture has strip offset");
    tags[strip].bytes = u32::try_from(cursor)
        .expect("fixture TIFF offset fits")
        .to_le_bytes()
        .to_vec();

    let mut out = Vec::new();
    out.extend_from_slice(b"II");
    out.extend_from_slice(&42u16.to_le_bytes());
    out.extend_from_slice(&8u32.to_le_bytes());
    out.extend_from_slice(
        &u16::try_from(tags.len())
            .expect("fixture has few tags")
            .to_le_bytes(),
    );
    for (entry, offset) in tags.iter().zip(offsets) {
        out.extend_from_slice(&entry.id.to_le_bytes());
        out.extend_from_slice(&entry.kind.to_le_bytes());
        out.extend_from_slice(&entry.count.to_le_bytes());
        if let Some(offset) = offset {
            out.extend_from_slice(&offset.to_le_bytes());
        } else {
            let mut inline = entry.bytes.clone();
            inline.resize(4, 0);
            out.extend_from_slice(&inline);
        }
    }
    out.extend_from_slice(&0u32.to_le_bytes());
    for entry in &tags {
        if entry.bytes.len() > 4 {
            if !out.len().is_multiple_of(2) {
                out.push(0);
            }
            out.extend_from_slice(&entry.bytes);
        }
    }
    assert_eq!(out.len(), cursor);
    out.extend_from_slice(pixels);
    out
}

fn synthetic_tiff() -> Vec<u8> {
    synthetic_tiff_with(dense)
}

fn synthetic_tiff_with(cell: impl Fn(u32, u32) -> f32) -> Vec<u8> {
    let mut pixels = Vec::new();
    for row in 0..HEIGHT {
        for col in 0..WIDTH {
            pixels.extend_from_slice(&cell(row, col).to_le_bytes());
        }
    }
    let mut nodata = b"-3.40282306073709653e+38".to_vec();
    nodata.push(0);
    let keys: Vec<u16> = [1, 1, 0, 3, 1024, 0, 1, 2, 1025, 0, 1, 1, 2048, 0, 1, 4326].into();
    let tags = vec![
        tiff_long(256, WIDTH),
        tiff_long(257, HEIGHT),
        tiff_short(258, 32),
        tiff_short(259, 1),
        tiff_short(262, 1),
        tiff_long(273, 0),
        tiff_short(277, 1),
        tiff_long(278, HEIGHT),
        tiff_long(279, u32::try_from(pixels.len()).expect("fixture fits TIFF")),
        tiff_short(284, 1),
        tiff_doubles(33550, &[10.0, 10.0, 0.0]),
        tiff_doubles(33922, &[0.0, 0.0, 0.0, -180.0, 90.0, 0.0]),
        tiff_short(339, 3),
        tiff_tag(
            34735,
            3,
            keys.len(),
            keys.iter().flat_map(|value| value.to_le_bytes()).collect(),
        ),
        tiff_tag(42113, 2, nodata.len(), nodata),
    ];
    assemble_tiff(tags, &pixels)
}

fn register_fixture(fixture: &Fixture) {
    std::fs::create_dir_all(fixture.directory.path().join("data")).unwrap();
    std::fs::create_dir_all(fixture.directory.path().join("data/boundaries")).unwrap();
    std::fs::write(
        fixture.directory.path().join("data/boundaries/gisco-countries-2024-1m.geojson"),
        r#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"CNTR_ID":"XX","NAME_ENGL":"Fixture"},"geometry":{"type":"Polygon","coordinates":[[[-50,-50],[50,-50],[50,70],[-50,70],[-50,-50]]]}}]}"#,
    ).unwrap();
    std::fs::write(
        fixture.directory.path().join("data/registry.toml"),
        r#"
[datasets.tiny]
kind = "population-raster"
path = "data/tiny.tif"
width = 36
height = 18
origin_lat = 90.0
origin_lon = 0.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38
[datasets.gisco-countries-2024-1m]
kind = "boundary-vector"
path = "data/boundaries/gisco-countries-2024-1m.geojson"
sha256 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
format = "GeoJSON"
crs = "EPSG:4326"
axis_order = "longitude-latitude"
feature_count = 1
revision = "fixture"
source_id_field = "CNTR_ID"
identity_policy = "fixture"
attribution = "Fixture boundary credit"

[datasets.populated-places-1to10m]
kind = "settlement-vector"
path = "data/settlements/populated-places-1to10m.geojson"
"#,
    )
    .unwrap();
    std::fs::write(
        fixture.directory.path().join("data/config.toml"),
        r#"
[defaults]
population_dataset = "tiny"
country_combination = "fixture"

[combinations.fixture]
population_source = "dataset:tiny"
boundary_source = "dataset:gisco-countries-2024-1m"
default_resolution = 1

[combinations.fixture.resolutions.1]
local = "out/countries/fixture/1"
"#,
    )
    .unwrap();
    fixture.write_places(&[("Fixture", "Fixture", 0.0, 0.0)]);
}

fn named_command(fixture: &Fixture, command: &str, rest: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(fixture.directory.path())
        .args(command.split_whitespace())
        .args(["--dataset", "tiny", "--log-level", "error"])
        .args(rest)
        .output()
        .unwrap()
}

#[test]
fn circle_commands_use_registered_country_inputs_alongside_dataset_grid_defaults() {
    let fixture = Fixture::named("tiny");
    register_fixture(&fixture);
    std::fs::write(
        fixture.directory.path().join("data/tiny.tif"),
        synthetic_tiff(),
    )
    .unwrap();
    assert!(
        fixture
            .directory
            .path()
            .join("data/population/population-count-2020-30arcsec.tif")
            .exists()
    );
    let cache = fixture.cache_base();
    let cache = cache.to_str().unwrap();
    let described = named_command(&fixture, "grid describe", &[]);
    assert!(described.status.success(), "{described:?}");
    let overridden = named_command(&fixture, "grid describe", &["--origin-lon", "-180"]);
    let explicit = run_with(
        fixture.directory.path(),
        &fixture.flags(&hexadecimal(fixture.digest))[..12],
        "grid describe",
        &[],
    );
    assert_eq!(overridden.stdout, explicit.stdout);
    assert_ne!(described.stdout, overridden.stdout);
    for command in CACHE_READERS {
        let ledger = fixture.ledger(&format!("named-{command}.json"));
        let ledger = ledger.to_str().unwrap();
        let params = cached_parameters(command, ledger);
        let mut rest = vec!["--cache", cache, "--origin-lon", "-180"];
        rest.extend_from_slice(&params);
        let output = named_command(&fixture, command, &rest);
        assert!(output.status.success(), "{command}: {output:?}");
        let explicit_ledger = fixture.ledger(&format!("explicit-{command}.json"));
        let explicit = fixture.run_inferred(
            command,
            &cached_parameters(command, explicit_ledger.to_str().unwrap()),
        );
        let mut named: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        let mut explicit: serde_json::Value = serde_json::from_slice(&explicit.stdout).unwrap();
        named["result"]["ledger"] = serde_json::Value::Null;
        explicit["result"]["ledger"] = serde_json::Value::Null;
        assert_eq!(named, explicit, "{command}");
        if command != "table query" {
            assert_eq!(named["provenance"]["dataset"], "tiny");
        }
        let registry = fixture.directory.path().join("data/registry.toml");
        let text = std::fs::read_to_string(&registry).unwrap();
        std::fs::write(
            &registry,
            text.replace("origin_lon = 0.0", "origin_lon = -180.0"),
        )
        .unwrap();
        let mut defaults = vec!["--cache", cache];
        defaults.extend_from_slice(&params);
        let dataset_only = named_command(&fixture, command, &defaults);
        assert!(dataset_only.status.success(), "{command}: {dataset_only:?}");
        std::fs::write(&registry, text).unwrap();
        let mut wrong = vec!["--cache", cache];
        wrong.extend_from_slice(&params);
        let output = named_command(&fixture, command, &wrong);
        assert_eq!(output.status.code(), Some(3), "{command}: {output:?}");
        assert_eq!(output.stdout, [] as [u8; 0]);
    }
}

#[test]
fn dataset_and_explicit_grid_refusals_keep_their_error_classes() {
    let fixture = Fixture::build();
    let run = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_popcircles"))
            .current_dir(fixture.directory.path())
            .args(args)
            .output()
            .unwrap()
    };
    let missing = run(&["grid", "describe", "--width", "36"]);
    assert_eq!(missing.status.code(), Some(2));
    let complaint = String::from_utf8_lossy(&missing.stderr);
    for flag in [
        "--height",
        "--origin-lat",
        "--origin-lon",
        "--lon-step",
        "--lat-step",
    ] {
        assert!(complaint.contains(flag), "{complaint}");
    }
    let explicit = Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(fixture.directory.path())
        .args(["grid", "describe"])
        .args(&fixture.flags(&hexadecimal(fixture.digest))[..12])
        .output()
        .unwrap();
    assert!(explicit.status.success(), "{explicit:?}");
    std::fs::remove_file(fixture.directory.path().join("data/registry.toml")).unwrap();
    let absent = named_command(&fixture, "grid describe", &[]);
    assert_eq!(absent.status.code(), Some(3));
    register_fixture(&fixture);
    for name in ["unknown", "vector"] {
        let output = run(&["grid", "describe", "--dataset", name]);
        assert_eq!(output.status.code(), Some(2));
        let complaint = String::from_utf8_lossy(&output.stderr);
        assert!(
            complaint.contains("the registered ones are tiny"),
            "{complaint}"
        );
    }
    for flags in [
        vec!["--width", "0"],
        vec!["--lat-step", "0"],
        vec!["--origin-lat", "100"],
    ] {
        let output = named_command(&fixture, "grid describe", &flags);
        assert_eq!(output.status.code(), Some(2), "{output:?}");
    }
    for factor in ["0", "7"] {
        let output = named_command(&fixture, "table query", &["--decimate", factor]);
        assert_eq!(output.status.code(), Some(2), "{output:?}");
        assert_eq!(output.stdout, [] as [u8; 0]);
    }
    std::fs::write(
        fixture.directory.path().join("data/registry.toml"),
        "malformed [",
    )
    .unwrap();
    let malformed = named_command(&fixture, "grid describe", &[]);
    assert_eq!(malformed.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&malformed.stderr).contains("not the TOML document"));
}

fn build_command(fixture: &Fixture, cache: &str, extra: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(fixture.directory.path())
        .args([
            "table",
            "build",
            "--dataset",
            "tiny",
            "--cache",
            cache,
            "--log-level",
            "error",
        ])
        .args(extra)
        .output()
        .unwrap()
}

fn each_bad_registry_value_is_refused_and_corrected_alone(
    fixture: &Fixture,
    registry: &std::path::Path,
    matching: &str,
) {
    let cases = [
        (
            "grid",
            matching.replace("origin_lon = -180.0", "origin_lon = 0.0"),
            vec!["--origin-lon", "-180"],
        ),
        (
            "epsg",
            matching.replace("epsg = 4326", "epsg = 3857"),
            vec!["--epsg", "4326"],
        ),
        (
            "nodata",
            matching.replace("nodata = -3.402823e38", "nodata = 0.0"),
            vec!["--nodata", "-3.402823e38"],
        ),
    ];
    for (field, incorrect, correction) in cases {
        std::fs::write(registry, incorrect).unwrap();
        let refused = build_command(fixture, &format!("out/{field}-refused"), &[]);
        assert_ne!(refused.status.code(), Some(0), "{field}: {refused:?}");
        assert_eq!(refused.stdout, [] as [u8; 0]);
        let corrected = build_command(fixture, &format!("out/{field}-corrected"), &correction);
        assert!(
            corrected.status.success(),
            "{field}: {}",
            String::from_utf8_lossy(&corrected.stderr)
        );
    }
}

#[test]
fn dataset_build_and_all_cached_commands_agree_with_explicit_inputs() {
    let fixture = Fixture::named("tiny");
    register_fixture(&fixture);
    let registry = fixture.directory.path().join("data/registry.toml");
    let text = std::fs::read_to_string(&registry).unwrap();
    std::fs::write(
        &registry,
        text.replace("origin_lon = 0.0", "origin_lon = -180.0"),
    )
    .unwrap();
    std::fs::write(
        fixture.directory.path().join("data/tiny.tif"),
        synthetic_tiff(),
    )
    .unwrap();
    let built = build_command(&fixture, "out/short-form", &["--decimate", "2"]);
    let built = successful_document(&built);
    let cache = fixture.directory.path().join("out/short-form");
    let cache = cache.to_str().unwrap();
    let mut flags = fixture.flags(built["result"]["digest"].as_str().unwrap());
    let at = flags.iter().position(|flag| flag == "--cache").unwrap();
    flags[at + 1] = cache.to_string();
    flags.extend(["--decimate".to_string(), "2".to_string()]);

    for command in CACHE_READERS {
        let named_ledger = fixture.ledger(&format!("short-{command}.json"));
        let explicit_ledger = fixture.ledger(&format!("long-{command}.json"));
        let mut rest = vec!["--cache", cache, "--decimate", "2"];
        rest.extend(cached_parameters(command, named_ledger.to_str().unwrap()));
        let mut named = successful_document(&named_command(&fixture, command, &rest));
        let mut explicit = successful_document(&run_with(
            fixture.directory.path(),
            &flags,
            command,
            &cached_parameters(command, explicit_ledger.to_str().unwrap()),
        ));
        if matches!(command, "smallest-for-share" | "sweep") {
            named["result"]["ledger"]["path"] = serde_json::Value::Null;
            explicit["result"]["ledger"]["path"] = serde_json::Value::Null;
        }
        assert_same_bits(&named, &explicit);
        if command == "table query" {
            assert_eq!(named["result"]["digest"], built["result"]["digest"]);
        } else {
            assert_eq!(named["provenance"]["dataset"], "tiny");
            assert_eq!(named["provenance"]["digest"], built["result"]["digest"]);
        }
    }
}

#[test]
fn installed_cli_resolves_resources_after_its_prefix_is_relocated() {
    let temporary = tempfile::tempdir().unwrap();
    let fixture = InstalledCliFixture::new(temporary.path());

    let run = |binary: &std::path::Path, args: &[&str]| {
        Command::new(binary)
            .current_dir(&fixture.unrelated)
            .env("XDG_DATA_HOME", &fixture.xdg_data_home)
            .args([
                "--config",
                fixture.config.to_str().unwrap(),
                "--log-level",
                "error",
            ])
            .args(args)
            .output()
            .unwrap()
    };
    let prepare = run(
        &fixture.executable,
        &["country", "prepare", "--combination", "relocation-fixture"],
    );
    assert!(prepare.status.success(), "{prepare:?}");
    let search = run(
        &fixture.executable,
        &[
            "country",
            "smallest",
            "--combination",
            "relocation-fixture",
            "--country",
            "XX",
            "--share",
            "50",
        ],
    );
    assert!(search.status.success(), "{search:?}");
    assert!(fixture.data_root.join("out/countries/5858.json").exists());
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&search.stdout).unwrap()["document"],
        "country-smallest"
    );

    let relocated_executable = fixture.relocate();
    let prepare = run(
        &relocated_executable,
        &[
            "country",
            "prepare",
            "--combination",
            "relocation-fixture",
            "--replace",
        ],
    );
    assert!(prepare.status.success(), "{prepare:?}");
    let search = run(
        &relocated_executable,
        &[
            "country",
            "smallest",
            "--combination",
            "relocation-fixture",
            "--country",
            "XX",
            "--share",
            "50",
            "--ledger",
            fixture
                .data_root
                .join("relocated fixture ledger.json")
                .to_str()
                .unwrap(),
        ],
    );
    assert!(search.status.success(), "{search:?}");
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&search.stdout).unwrap()["document"],
        "country-smallest"
    );
}

struct InstalledCliFixture {
    prefix: PathBuf,
    executable: PathBuf,
    data_root: PathBuf,
    xdg_data_home: PathBuf,
    unrelated: PathBuf,
    config: PathBuf,
}

impl InstalledCliFixture {
    fn new(root: &std::path::Path) -> Self {
        let prefix = root.join("installed prefix");
        let executable = prefix.join("bin/popcircles");
        let xdg_data_home = root.join("user data");
        let data_root = xdg_data_home.join("popcircles");
        let unrelated = root.join("unrelated working directory");
        std::fs::create_dir_all(executable.parent().unwrap()).unwrap();
        std::fs::create_dir_all(&data_root).unwrap();
        std::fs::create_dir_all(&unrelated).unwrap();
        stage_support_tree(&prefix);
        std::fs::copy(env!("CARGO_BIN_EXE_popcircles"), &executable).unwrap();
        write_fake_coverage_runtime(
            &prefix.join("libexec/popcircles-python/popcircles-python"),
            false,
        );
        write_relocation_inputs(&data_root);
        let config = write_relocation_config(&data_root);
        Self {
            prefix,
            executable,
            data_root,
            xdg_data_home,
            unrelated,
            config,
        }
    }

    fn relocate(&self) -> PathBuf {
        let relocated = self.prefix.with_file_name("relocated prefix");
        std::fs::rename(&self.prefix, &relocated).unwrap();
        relocated.join("bin/popcircles")
    }
}

fn run_installed_map(
    fixture: &InstalledCliFixture,
    arguments: &[&str],
    runtime_log: &std::path::Path,
    fail_render: bool,
) -> Output {
    Command::new(&fixture.executable)
        .current_dir(&fixture.unrelated)
        .env("XDG_DATA_HOME", &fixture.xdg_data_home)
        .env("MAP_RUNTIME_LOG", runtime_log)
        .env(
            "MAP_RUNTIME_FAIL_RENDER",
            if fail_render { "1" } else { "0" },
        )
        .env("MAP_RUNTIME_FAIL_COVERAGE", "0")
        .args(["--log-level", "error", "map"])
        .args(arguments)
        .output()
        .unwrap()
}

fn run_installed_command(
    fixture: &InstalledCliFixture,
    arguments: &[&str],
    runtime_log: &std::path::Path,
    fail_coverage: bool,
    fail_render: bool,
) -> Output {
    let (callback_bin, callback_marker) = installed_rust_callback_canary(fixture);
    let mut path_entries = vec![callback_bin];
    if let Some(path) = std::env::var_os("PATH") {
        path_entries.extend(std::env::split_paths(&path));
    }
    let path = std::env::join_paths(path_entries).unwrap();
    Command::new(&fixture.executable)
        .current_dir(&fixture.unrelated)
        .env("XDG_DATA_HOME", &fixture.xdg_data_home)
        .env("PATH", path)
        .env("POP_CIRCLES_CALLBACK_MARKER", callback_marker)
        .env("MAP_RUNTIME_LOG", runtime_log)
        .env(
            "MAP_RUNTIME_FAIL_COVERAGE",
            if fail_coverage { "1" } else { "0" },
        )
        .env(
            "MAP_RUNTIME_FAIL_RENDER",
            if fail_render { "1" } else { "0" },
        )
        .args(["--log-level", "error"])
        .args(arguments)
        .output()
        .unwrap()
}

fn installed_rust_callback_canary(fixture: &InstalledCliFixture) -> (PathBuf, PathBuf) {
    let bin = fixture
        .prefix
        .parent()
        .unwrap()
        .join("Rust callback canary bin");
    std::fs::create_dir_all(&bin).unwrap();
    let callback = bin.join("popcircles");
    std::fs::write(
        &callback,
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$POP_CIRCLES_CALLBACK_MARKER\"\nexit 97\n",
    )
    .unwrap();
    let mut permissions = std::fs::metadata(&callback).unwrap().permissions();
    permissions.set_mode(0o755);
    std::fs::set_permissions(&callback, permissions).unwrap();
    (
        bin,
        fixture
            .prefix
            .parent()
            .unwrap()
            .join("Rust callback called"),
    )
}

fn install_installed_search_data(
    fixture: &InstalledCliFixture,
    source: &Fixture,
    prepared_remote: &str,
) {
    let support = fixture.prefix.join("share/popcircles/data");
    let source_data = source.directory.path().join("data");
    let user_data = fixture.data_root.join("data");
    std::fs::create_dir_all(support.join("population")).unwrap();
    std::fs::create_dir_all(support.join("boundaries")).unwrap();
    std::fs::create_dir_all(support.join("settlements")).unwrap();
    std::fs::copy(
        source_data.join("population/population-count-2020-30arcsec.tif"),
        support.join("population/fixture-population.tif"),
    )
    .unwrap();
    let boundary_source = source_data.join("boundaries/gisco-countries-2024-1m.geojson");
    let boundary_target = support.join("boundaries/gisco-countries-2024-1m.geojson");
    std::fs::copy(&boundary_source, &boundary_target).unwrap();
    std::fs::create_dir_all(user_data.join("boundaries")).unwrap();
    std::fs::copy(
        &boundary_source,
        user_data.join("boundaries/gisco-countries-2024-1m.geojson"),
    )
    .unwrap();
    std::fs::copy(
        source_data.join("settlements/populated-places-1to10m.geojson"),
        support.join("settlements/populated-places-1to10m.geojson"),
    )
    .unwrap();
    std::fs::create_dir_all(user_data.join("settlements")).unwrap();
    std::fs::copy(
        source_data.join("settlements/populated-places-1to10m.geojson"),
        user_data.join("settlements/populated-places-1to10m.geojson"),
    )
    .unwrap();

    let mut registry = std::fs::read_to_string(support.join("registry.toml")).unwrap();
    let boundary_digest = hex::encode(Sha256::digest(std::fs::read(boundary_target).unwrap()));
    set_toml_value(
        &mut registry,
        "datasets.gisco-countries-2024-1m",
        "sha256",
        format!("\"{boundary_digest}\""),
    );
    set_toml_value(
        &mut registry,
        "datasets.gisco-countries-2024-1m",
        "feature_count",
        "1",
    );
    registry.push_str(
        r#"

[datasets.fixture-population]
kind = "population-raster"
path = "data/population/fixture-population.tif"
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38
"#,
    );
    std::fs::write(support.join("registry.toml"), registry).unwrap();
    std::fs::write(
        support.join("config.toml"),
        format!(
            "[defaults]\npopulation_dataset = \"fixture-population\"\ncountry_combination = \"fixture\"\n\n[combinations.fixture]\npopulation_source = \"dataset:fixture-population\"\nboundary_source = \"dataset:gisco-countries-2024-1m\"\ndefault_resolution = 1\n\n[combinations.fixture.resolutions.1]\nlocal = \"out/countries/fixture/1\"\nremote = \"{prepared_remote}/country-bundle\"\n"
        ),
    )
    .unwrap();
}

#[test]
fn installed_map_renders_saved_world_and_country_results_without_changing_inputs() {
    let temporary = tempfile::tempdir().unwrap();
    let fixture = InstalledCliFixture::new(temporary.path());
    let runtime = fixture
        .prefix
        .join("libexec/popcircles-python/popcircles-python");
    write_fake_map_runtime(&runtime);

    let world_fixture = Fixture::build();
    let world = world_fixture.run_ok("most-populous", &["--radius-km", "800"]);
    let world_input = fixture.unrelated.join("saved world.json");
    std::fs::write(&world_input, &world.stdout).unwrap();
    let world_input_bytes = std::fs::read(&world_input).unwrap();
    let world_output = world_input.with_extension("png");

    let country_fixture = Fixture::build();
    country_fixture.register_empty_country();
    country_fixture.prepare_country_data();
    let country = run_with(
        country_fixture.directory.path(),
        &["--log-level".to_owned(), "error".to_owned()],
        "country smallest",
        &[
            "--country",
            "XX",
            "--share",
            "10",
            "--ledger",
            "map-country-ledger.json",
        ],
    );
    assert!(country.status.success(), "{country:?}");
    let country_input = fixture.unrelated.join("saved country.json");
    std::fs::write(&country_input, &country.stdout).unwrap();
    let country_input_bytes = std::fs::read(&country_input).unwrap();
    let country_output = fixture.unrelated.join("country map override.png");
    let runtime_log = temporary.path().join("runtime arguments.txt");

    let world_map = run_installed_map(
        &fixture,
        &[
            "--input",
            world_input.to_str().unwrap(),
            "--projection",
            "orthographic",
            "--no-coastlines",
        ],
        &runtime_log,
        false,
    );
    assert!(world_map.status.success(), "{world_map:?}");
    assert_eq!(
        String::from_utf8_lossy(&world_map.stdout).trim(),
        world_output.display().to_string()
    );
    assert_eq!(std::fs::read(&world_input).unwrap(), world_input_bytes);
    assert!(
        std::fs::read(&world_output)
            .unwrap()
            .starts_with(b"\x89PNG\r\n\x1a\n")
    );

    let country_map = run_installed_map(
        &fixture,
        &[
            "--input",
            country_input.to_str().unwrap(),
            "--output",
            country_output.to_str().unwrap(),
        ],
        &runtime_log,
        false,
    );
    assert!(country_map.status.success(), "{country_map:?}");
    assert_eq!(
        String::from_utf8_lossy(&country_map.stdout).trim(),
        country_output.display().to_string()
    );
    assert_eq!(std::fs::read(&country_input).unwrap(), country_input_bytes);
    assert!(
        std::fs::read(&country_output)
            .unwrap()
            .starts_with(b"\x89PNG\r\n\x1a\n")
    );

    let arguments = std::fs::read_to_string(runtime_log).unwrap();
    let roots = format!(
        "--support-root\n{}\n--data-root\n{}\n",
        fixture.prefix.join("share/popcircles").display(),
        fixture.data_root.display()
    );
    assert!(arguments.contains(&roots), "{arguments}");
    assert!(arguments.contains("--projection\northographic\n--no-coastlines\n"));
    assert!(arguments.contains("--projection\nplate-carree\n"));
    assert!(arguments.contains("--output\n"), "{arguments}");
}

#[test]
#[allow(clippy::too_many_lines)] // One installed-layout contract covers both searches and saved maps.
fn installed_combined_searches_and_saved_maps_stay_local_and_preserve_outputs() {
    let temporary = tempfile::tempdir().unwrap();
    let fixture = InstalledCliFixture::new(temporary.path());
    let mut network = LocalDatasetCatalog::start(BTreeMap::new());
    let synthetic = Fixture::build();
    install_installed_search_data(&fixture, &synthetic, &network.url);
    let (_, callback_marker) = installed_rust_callback_canary(&fixture);
    let runtime = fixture
        .prefix
        .join("libexec/popcircles-python/popcircles-python");
    write_fake_map_runtime(&runtime);
    let runtime_log = temporary.path().join("combined runtime calls.txt");

    let prepared = run_installed_command(
        &fixture,
        &["country", "prepare"],
        &runtime_log,
        false,
        false,
    );
    assert!(prepared.status.success(), "{prepared:?}");
    assert_eq!(network.request_count(), 0);

    let world = run_installed_command(
        &fixture,
        &[
            "most-populous",
            "--dataset",
            "fixture-population",
            "--radius-km",
            "800",
            "--map",
        ],
        &runtime_log,
        false,
        false,
    );
    assert!(world.status.success(), "{world:?}");
    let world_document: serde_json::Value = serde_json::from_slice(&world.stdout).unwrap();
    assert_eq!(world_document["document"], "most-populous");
    assert_eq!(world_document["result"]["territory_share"], 0.625);
    assert!(
        String::from_utf8_lossy(&world.stderr)
            .contains("Map saved to most-populous-800km-600arcmin.png")
    );
    let world_json = fixture.unrelated.join("most-populous-800km-600arcmin.json");
    let world_png = fixture.unrelated.join("most-populous-800km-600arcmin.png");
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&std::fs::read(&world_json).unwrap()).unwrap(),
        world_document
    );
    assert!(
        std::fs::read(&world_png)
            .unwrap()
            .starts_with(b"\x89PNG\r\n\x1a\n")
    );

    let country = run_installed_command(
        &fixture,
        &[
            "country",
            "smallest",
            "--country",
            "XX",
            "--share",
            "10",
            "--map",
        ],
        &runtime_log,
        false,
        false,
    );
    assert!(country.status.success(), "{country:?}");
    let country_document: serde_json::Value = serde_json::from_slice(&country.stdout).unwrap();
    assert_eq!(country_document["document"], "country-smallest");
    assert_eq!(
        country_document["result"]["circle"]["territory_share"],
        0.625
    );
    assert!(
        String::from_utf8_lossy(&country.stderr)
            .contains("Map saved to country-XX-smallest-for-share-10-r1.png")
    );
    let country_json = fixture
        .unrelated
        .join("country-XX-smallest-for-share-10-r1.json");
    let country_png = fixture
        .unrelated
        .join("country-XX-smallest-for-share-10-r1.png");
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&std::fs::read(&country_json).unwrap())
            .unwrap(),
        country_document
    );
    assert!(
        std::fs::read(&country_png)
            .unwrap()
            .starts_with(b"\x89PNG\r\n\x1a\n")
    );

    for (input, output) in [
        (&world_json, fixture.unrelated.join("world saved map.png")),
        (
            &country_json,
            fixture.unrelated.join("country saved map.png"),
        ),
    ] {
        let input_before = std::fs::read(input).unwrap();
        let rendered = run_installed_command(
            &fixture,
            &[
                "map",
                "--input",
                input.to_str().unwrap(),
                "--output",
                output.to_str().unwrap(),
            ],
            &runtime_log,
            false,
            false,
        );
        assert!(rendered.status.success(), "{rendered:?}");
        assert_eq!(std::fs::read(input).unwrap(), input_before);
        assert!(
            std::fs::read(output)
                .unwrap()
                .starts_with(b"\x89PNG\r\n\x1a\n")
        );
    }

    let existing_map = fixture.unrelated.join("preserved existing map.png");
    let existing_bytes = b"keep this installed user's map";
    std::fs::write(&existing_map, existing_bytes).unwrap();
    let collision_json = fixture.unrelated.join("collision result.json");
    let collision = run_installed_command(
        &fixture,
        &[
            "most-populous",
            "--dataset",
            "fixture-population",
            "--radius-km",
            "850",
            "--map",
            "--output",
            collision_json.to_str().unwrap(),
            "--map-output",
            existing_map.to_str().unwrap(),
        ],
        &runtime_log,
        false,
        false,
    );
    assert!(!collision.status.success(), "{collision:?}");
    assert!(collision.stdout.is_empty(), "{collision:?}");
    assert_eq!(std::fs::read(&existing_map).unwrap(), existing_bytes);
    assert!(!collision_json.exists());

    for (radius, fail_coverage, fail_render) in [(900, true, false), (950, false, true)] {
        let stem = format!("most-populous-{radius}km-600arcmin");
        let failed = run_installed_command(
            &fixture,
            &[
                "most-populous",
                "--dataset",
                "fixture-population",
                "--radius-km",
                if radius == 900 { "900" } else { "950" },
                "--map",
            ],
            &runtime_log,
            fail_coverage,
            fail_render,
        );
        assert!(!failed.status.success(), "{failed:?}");
        assert!(failed.stdout.is_empty(), "{failed:?}");
        assert!(!fixture.unrelated.join(format!("{stem}.json")).exists());
        assert!(!fixture.unrelated.join(format!("{stem}.png")).exists());
    }

    let operations = std::fs::read_to_string(runtime_log)
        .unwrap()
        .lines()
        .filter_map(|line| line.strip_prefix("operation="))
        .map(str::to_owned)
        .collect::<Vec<_>>();
    assert_eq!(
        operations,
        [
            "coverage", "render", "coverage", "render", "coverage", "render", "coverage", "render",
            "coverage", "coverage", "coverage", "render"
        ]
    );
    assert_eq!(network.request_count(), 0);
    assert!(!callback_marker.exists(), "Python called Rust through PATH");
    network.stop();
}

#[test]
fn installed_map_rejects_incompatible_documents_runtime_failures_and_collisions() {
    let temporary = tempfile::tempdir().unwrap();
    let fixture = InstalledCliFixture::new(temporary.path());
    let runtime = fixture
        .prefix
        .join("libexec/popcircles-python/popcircles-python");
    write_fake_map_runtime(&runtime);
    let runtime_log = temporary.path().join("runtime arguments.txt");
    let input = fixture.unrelated.join("saved circle.json");
    let fixture_result = Fixture::build();
    let world = fixture_result.run_ok("most-populous", &["--radius-km", "800"]);
    std::fs::write(&input, &world.stdout).unwrap();
    let input_bytes = std::fs::read(&input).unwrap();

    let incompatible = fixture.unrelated.join("incompatible.json");
    std::fs::write(&incompatible, br#"{"document":"table-query"}"#).unwrap();
    let incompatible_map = run_installed_map(
        &fixture,
        &["--input", incompatible.to_str().unwrap()],
        &runtime_log,
        false,
    );
    assert_ne!(
        incompatible_map.status.code(),
        Some(0),
        "{incompatible_map:?}"
    );
    assert!(incompatible_map.stdout.is_empty(), "{incompatible_map:?}");
    assert!(!incompatible.with_extension("png").exists());

    let output = input.with_extension("png");
    let failed = run_installed_map(
        &fixture,
        &["--input", input.to_str().unwrap()],
        &runtime_log,
        true,
    );
    assert_ne!(failed.status.code(), Some(0), "{failed:?}");
    assert!(failed.stdout.is_empty(), "{failed:?}");
    assert!(String::from_utf8_lossy(&failed.stderr).contains("injected map rendering failure"));
    assert!(!output.exists());
    assert_eq!(std::fs::read(&input).unwrap(), input_bytes);

    let existing = b"leave the existing map alone";
    std::fs::write(&output, existing).unwrap();
    let log_before_collision = std::fs::read(&runtime_log).unwrap();
    let collision = run_installed_map(
        &fixture,
        &["--input", input.to_str().unwrap()],
        &runtime_log,
        false,
    );
    assert_ne!(collision.status.code(), Some(0), "{collision:?}");
    assert!(collision.stdout.is_empty(), "{collision:?}");
    assert_eq!(std::fs::read(&output).unwrap(), existing);
    assert_eq!(std::fs::read(&runtime_log).unwrap(), log_before_collision);
}

fn local_dataset_server(body: &[u8]) -> (String, JoinHandle<()>) {
    local_dataset_response(200, body.to_vec(), body.len(), false)
}

fn local_dataset_response(
    status: u16,
    body: Vec<u8>,
    declared_length: usize,
    reset: bool,
) -> (String, JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let server = thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut request = Vec::new();
        let mut buffer = [0; 1024];
        while !request.windows(4).any(|window| window == b"\r\n\r\n") {
            let count = stream.read(&mut buffer).unwrap();
            assert_ne!(count, 0);
            request.extend_from_slice(&buffer[..count]);
        }
        assert!(String::from_utf8_lossy(&request).starts_with("GET /fixture-data "));
        let reason = if status == 200 { "OK" } else { "Not Found" };
        write!(stream, "HTTP/1.1 {status} {reason}\r\nContent-Length: {declared_length}\r\nConnection: close\r\n\r\n").unwrap();
        stream.write_all(&body).unwrap();
        if reset {
            socket2::SockRef::from(&stream)
                .set_linger(Some(Duration::ZERO))
                .unwrap();
        }
    });
    (format!("http://{address}/fixture-data"), server)
}

struct LocalDatasetCatalog {
    url: String,
    requests: Arc<AtomicUsize>,
    stop: Arc<AtomicBool>,
    server: Option<JoinHandle<()>>,
}

impl LocalDatasetCatalog {
    fn start(responses: BTreeMap<String, Vec<u8>>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let address = listener.local_addr().unwrap();
        let requests = Arc::new(AtomicUsize::new(0));
        let stop = Arc::new(AtomicBool::new(false));
        let server_requests = Arc::clone(&requests);
        let server_stop = Arc::clone(&stop);
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(60);
            while !server_stop.load(Ordering::Relaxed) && Instant::now() < deadline {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        stream.set_nonblocking(false).unwrap();
                        stream
                            .set_read_timeout(Some(Duration::from_secs(5)))
                            .unwrap();
                        let mut request = Vec::new();
                        let mut buffer = [0; 1024];
                        while !request.windows(4).any(|window| window == b"\r\n\r\n") {
                            let count = stream.read(&mut buffer).unwrap_or_else(|error| {
                                panic!("could not read local request {request:?}: {error}")
                            });
                            assert_ne!(count, 0, "request ended before its headers");
                            request.extend_from_slice(&buffer[..count]);
                        }
                        let request_line = String::from_utf8_lossy(&request);
                        let path = request_line
                            .split_whitespace()
                            .nth(1)
                            .expect("HTTP request has a target")
                            .trim_start_matches('/');
                        server_requests.fetch_add(1, Ordering::Relaxed);
                        let (status, body) = responses
                            .get(path)
                            .map_or((404, b"not found".as_slice()), |body| (200, body));
                        write!(
                            stream,
                            "HTTP/1.1 {status} OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        )
                        .unwrap();
                        stream.write_all(body).unwrap();
                    }
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(5));
                    }
                    Err(error) => panic!("local dataset server failed: {error}"),
                }
            }
        });
        Self {
            url: format!("http://{address}"),
            requests,
            stop,
            server: Some(server),
        }
    }

    fn request_count(&self) -> usize {
        self.requests.load(Ordering::Relaxed)
    }

    fn stop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(server) = self.server.take() {
            server.join().unwrap();
        }
    }
}

impl Drop for LocalDatasetCatalog {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(server) = self.server.take() {
            let _ = server.join();
        }
    }
}

fn https_reset_listener() -> (String, Arc<AtomicBool>, JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let address = listener.local_addr().unwrap();
    let reached = Arc::new(AtomicBool::new(false));
    let server_reached = Arc::clone(&reached);
    let server = thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            match listener.accept() {
                Ok((mut stream, _)) => {
                    stream.set_nonblocking(false).unwrap();
                    stream
                        .set_read_timeout(Some(Duration::from_secs(5)))
                        .unwrap();
                    let mut tls_record = [0; 5];
                    stream.read_exact(&mut tls_record).unwrap();
                    assert_eq!(tls_record[0], 0x16, "expected a TLS handshake record");
                    server_reached.store(true, Ordering::Relaxed);
                    socket2::SockRef::from(&stream)
                        .set_linger(Some(Duration::ZERO))
                        .unwrap();
                    return;
                }
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    assert!(
                        Instant::now() < deadline,
                        "HTTPS listener received no request"
                    );
                    thread::sleep(Duration::from_millis(5));
                }
                Err(error) => panic!("local HTTPS listener failed: {error}"),
            }
        }
    });
    (format!("https://{address}/prepared"), reached, server)
}

fn replace_toml_field(document: &mut String, section: &str, field: &str, value: &str) {
    let header = format!("[{section}]");
    let start = document
        .find(&header)
        .unwrap_or_else(|| panic!("fixture TOML section {header} exists"));
    let body_start = start + header.len();
    let end = document[body_start..]
        .find("\n[")
        .map_or(document.len(), |offset| body_start + offset);
    let mut lines = document[start..end]
        .lines()
        .map(str::to_owned)
        .collect::<Vec<_>>();
    let prefix = format!("{field} = ");
    if let Some(line) = lines.iter_mut().find(|line| line.starts_with(&prefix)) {
        *line = format!("{prefix}{value}");
    } else {
        lines.insert(1, format!("{prefix}{value}"));
    }
    document.replace_range(start..end, &lines.join("\n"));
}

#[allow(clippy::needless_pass_by_value)] // TOML fixture values are normalized through ToString.
fn set_toml_value(document: &mut String, section: &str, field: &str, value: impl ToString) {
    replace_toml_field(document, section, field, &value.to_string());
}

#[allow(clippy::too_many_lines)] // Keep the installed registry fixture's seven rows together.
fn update_installed_default_registry(
    fixture: &InstalledCliFixture,
    catalog_url: &str,
    raster: &[u8],
    boundary: &[u8],
    terrain: &[u8],
    vector: &[u8],
    places: &[u8],
) {
    let path = fixture.prefix.join("share/popcircles/data/registry.toml");
    let mut registry = std::fs::read_to_string(&path).unwrap();
    let raster_digest = hex::encode(Sha256::digest(raster));
    let boundary_digest = hex::encode(Sha256::digest(boundary));
    let terrain_digest = hex::encode(Sha256::digest(terrain));
    let vector_digest = hex::encode(Sha256::digest(vector));

    let update = |registry: &mut String, key: &str, bytes: &[u8], digest: &str, url: &str| {
        let section = if key.contains('.') {
            format!("datasets.\"{key}\"")
        } else {
            format!("datasets.{key}")
        };
        set_toml_value(
            registry,
            &section,
            "bytes",
            i64::try_from(bytes.len()).unwrap(),
        );
        set_toml_value(registry, &section, "sha256", format!("\"{digest}\""));
        set_toml_value(registry, &section, "fetch_url", format!("\"{url}\""));
    };
    let population_url = format!("{catalog_url}/population-count-2020-10arcmin");
    update(
        &mut registry,
        "population-count-2020-10arcmin",
        raster,
        &raster_digest,
        &population_url,
    );
    let population_fields = [
        ("width", i64::from(WIDTH).to_string()),
        ("height", i64::from(HEIGHT).to_string()),
        ("origin_lat", "90.0".to_owned()),
        ("origin_lon", "-180.0".to_owned()),
        ("lat_step", "-10.0".to_owned()),
        ("lon_step", "10.0".to_owned()),
        ("nodata", format!("{:e}", f64::from(NODATA))),
    ];
    for key in [
        "population-count-2020-10arcmin",
        "population-count-2020-30arcsec",
    ] {
        let section = format!("datasets.{key}");
        for (field, value) in &population_fields {
            set_toml_value(&mut registry, &section, field, value);
        }
    }
    set_toml_value(
        &mut registry,
        "datasets.population-count-2020-10arcmin",
        "derived_from_sha256",
        format!("\"{raster_digest}\""),
    );
    update(
        &mut registry,
        "population-count-2020-30arcsec",
        raster,
        &raster_digest,
        &format!("{catalog_url}/unused-30arcsec"),
    );
    let boundary_url = format!("{catalog_url}/gisco-countries-2024-1m");
    update(
        &mut registry,
        "gisco-countries-2024-1m",
        boundary,
        &boundary_digest,
        &boundary_url,
    );
    set_toml_value(
        &mut registry,
        "datasets.gisco-countries-2024-1m",
        "feature_count",
        "1",
    );
    let terrain_url = format!("{catalog_url}/etopo-2022-60s");
    update(
        &mut registry,
        "etopo-2022-60s",
        terrain,
        &terrain_digest,
        &terrain_url,
    );
    let terrain_fields = [
        ("width", i64::from(WIDTH).to_string()),
        ("height", i64::from(HEIGHT).to_string()),
        ("epsg", "4326".to_owned()),
        ("x_origin", "-180.0".to_owned()),
        ("y_origin", "90.0".to_owned()),
        ("x_step", "10.0".to_owned()),
        ("y_step", "-10.0".to_owned()),
        ("nodata", format!("{:e}", f64::from(NODATA))),
    ];
    for (field, value) in terrain_fields {
        set_toml_value(&mut registry, "datasets.etopo-2022-60s", field, value);
    }
    for key in [
        "natural-earth-10m-lakes-v5.0.0",
        "natural-earth-10m-rivers-lake-centerlines-v5.0.0",
        "natural-earth-10m-roads-v5.0.0",
    ] {
        update(
            &mut registry,
            key,
            vector,
            &vector_digest,
            &format!("{catalog_url}/{key}"),
        );
    }
    update(
        &mut registry,
        "populated-places-1to10m",
        places,
        &hex::encode(Sha256::digest(places)),
        &format!("{catalog_url}/populated-places-1to10m"),
    );
    std::fs::write(path, registry).unwrap();
}

fn seed_default_country_bundle(destination: &std::path::Path) -> Vec<u8> {
    let fixture = Fixture::build();
    let boundary_path = fixture
        .directory
        .path()
        .join("data/boundaries/gisco-countries-2024-1m.geojson");
    let mut boundary_json: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&boundary_path).unwrap()).unwrap();
    boundary_json["features"][0]["properties"]["CNTR_NAME"] =
        serde_json::Value::String("Fixture".to_owned());
    std::fs::write(&boundary_path, serde_json::to_vec(&boundary_json).unwrap()).unwrap();
    fixture.refresh_boundary_digest();
    let raster = std::fs::read(
        fixture
            .directory
            .path()
            .join("data/population/population-count-2020-30arcsec.tif"),
    )
    .unwrap();
    let boundary = std::fs::read(
        fixture
            .directory
            .path()
            .join("data/boundaries/gisco-countries-2024-1m.geojson"),
    )
    .unwrap();
    let registry_path = fixture.directory.path().join("data/registry.toml");
    let mut registry = std::fs::read_to_string(&registry_path).unwrap();
    for (key, bytes) in [
        ("population-count-2020-30arcsec", raster.as_slice()),
        ("gisco-countries-2024-1m", boundary.as_slice()),
    ] {
        let digest = hex::encode(Sha256::digest(bytes));
        let section = format!("datasets.{key}");
        set_toml_value(
            &mut registry,
            &section,
            "bytes",
            i64::try_from(bytes.len()).unwrap(),
        );
        set_toml_value(&mut registry, &section, "sha256", format!("\"{digest}\""));
    }
    std::fs::write(&registry_path, registry).unwrap();
    std::fs::write(
        fixture.directory.path().join("data/config.toml"),
        r#"
[defaults]
population_dataset = "population-count-2020-30arcsec"
country_combination = "gpw-2020-gisco-2024"

[combinations.gpw-2020-gisco-2024]
population_source = "dataset:population-count-2020-30arcsec"
boundary_source = "dataset:gisco-countries-2024-1m"
default_resolution = 2

[combinations.gpw-2020-gisco-2024.resolutions.2]
local = "out/countries/gpw-2020-gisco-2024/2"
"#,
    )
    .unwrap();
    let prepared = run_with(fixture.directory.path(), &[], "country prepare", &[]);
    assert_eq!(prepared.status.code(), Some(0), "{prepared:?}");
    let source = fixture
        .directory
        .path()
        .join("out/countries/gpw-2020-gisco-2024/2");
    copy_directory(&source, destination);
    boundary
}

fn configure_default_bundle_remote(fixture: &InstalledCliFixture, remote: &str) {
    let path = fixture.prefix.join("share/popcircles/data/config.toml");
    let mut configuration = std::fs::read_to_string(&path).unwrap();
    replace_toml_field(
        &mut configuration,
        "defaults",
        "coastline_dataset",
        "\"coastline-1to110m\"",
    );
    replace_toml_field(
        &mut configuration,
        "combinations.gpw-2020-gisco-2024.resolutions.2",
        "remote",
        &format!("\"{remote}\""),
    );
    std::fs::write(path, configuration).unwrap();
}

fn copy_directory(source: &std::path::Path, destination: &std::path::Path) {
    std::fs::create_dir_all(destination).unwrap();
    for entry in std::fs::read_dir(source).unwrap() {
        let entry = entry.unwrap();
        let target = destination.join(entry.file_name());
        if entry.file_type().unwrap().is_dir() {
            copy_directory(&entry.path(), &target);
        } else {
            std::fs::copy(entry.path(), target).unwrap();
        }
    }
}

fn clear_directory(directory: &std::path::Path) {
    for entry in std::fs::read_dir(directory).unwrap() {
        let entry = entry.unwrap();
        if entry.file_type().unwrap().is_dir() {
            std::fs::remove_dir_all(entry.path()).unwrap();
        } else {
            std::fs::remove_file(entry.path()).unwrap();
        }
    }
}

fn stage_support_tree(prefix: &std::path::Path) {
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .join("data");
    let support = prefix.join("share/popcircles/data");
    std::fs::create_dir_all(support.join("boundaries")).unwrap();
    for name in ["registry.toml", "config.toml", "presentation.toml"] {
        std::fs::copy(source.join(name), support.join(name)).unwrap();
    }
    std::fs::copy(
        source.join("boundaries/coastline-1to110m.geojson"),
        support.join("boundaries/coastline-1to110m.geojson"),
    )
    .unwrap();
}

#[test]
fn installed_data_get_fetches_one_registered_fixture_to_the_user_data_root() {
    let temporary = tempfile::tempdir().unwrap();
    let fixture = InstalledCliFixture::new(temporary.path());
    let bytes = b"fixture dataset bytes";
    let digest = hex::encode(Sha256::digest(bytes));
    let (url, server) = local_dataset_server(bytes);
    let registry = fixture.prefix.join("share/popcircles/data/registry.toml");
    let mut contents = std::fs::read_to_string(&registry).unwrap();
    write!(
        contents,
        "\n[datasets.fixture-data]\nkind = \"settlement-vector\"\npath = \"data/settlements/fixture-data.geojson\"\nbytes = {}\nsha256 = \"{digest}\"\nfetch_url = \"{url}\"\nlicence = \"Fixture licence\"\nattribution = \"Fixture credit\"\n",
        bytes.len()
    )
    .unwrap();
    std::fs::write(&registry, &contents).unwrap();

    let output = Command::new(&fixture.executable)
        .current_dir(&fixture.unrelated)
        .env("XDG_DATA_HOME", &fixture.xdg_data_home)
        .args(["data", "get", "--dataset", "fixture-data"])
        .output()
        .unwrap();
    server.join().unwrap();

    assert!(output.status.success(), "{output:?}");
    assert!(
        output.stderr.is_empty(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(report["dataset"], "fixture-data");
    assert_eq!(report["licence"], "Fixture licence");
    assert_eq!(report["attribution"], "Fixture credit");
    assert_eq!(report["status"], "downloaded");
    let downloaded = fixture
        .data_root
        .join("data/settlements/fixture-data.geojson");
    assert_eq!(std::fs::read(&downloaded).unwrap(), bytes);
    assert!(
        !fixture
            .prefix
            .join("share/popcircles/data/settlements/fixture-data.geojson")
            .exists()
    );
    assert_eq!(std::fs::read_to_string(registry).unwrap(), contents);
}

#[test]
#[allow(clippy::too_many_lines)] // The end-to-end contract spans download, search, and map rendering.
fn installed_default_data_reuses_the_bundle_and_searches_and_maps_offline() {
    let temporary = tempfile::tempdir().unwrap();
    let fixture = InstalledCliFixture::new(temporary.path());
    clear_directory(&fixture.data_root);

    let bundle_directory = fixture
        .data_root
        .join("out/countries/gpw-2020-gisco-2024/2");
    let boundary = seed_default_country_bundle(&bundle_directory);
    let raster = synthetic_tiff();
    let terrain = raster.clone();
    let vector = br#"{"type":"FeatureCollection","features":[]}"#.to_vec();
    let places = br#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"NAME":"Fixture town","ADM0NAME":"Fixture","FEATURECLA":"Populated place","POP_MAX":1000000},"geometry":{"type":"Point","coordinates":[15,45]}}]}"#.to_vec();
    let responses = BTreeMap::from([
        ("population-count-2020-10arcmin".to_owned(), raster.clone()),
        ("gisco-countries-2024-1m".to_owned(), boundary.clone()),
        ("etopo-2022-60s".to_owned(), terrain.clone()),
        ("natural-earth-10m-lakes-v5.0.0".to_owned(), vector.clone()),
        (
            "natural-earth-10m-rivers-lake-centerlines-v5.0.0".to_owned(),
            vector.clone(),
        ),
        ("natural-earth-10m-roads-v5.0.0".to_owned(), vector.clone()),
        ("populated-places-1to10m".to_owned(), places.clone()),
    ]);
    let mut catalog = LocalDatasetCatalog::start(responses);
    update_installed_default_registry(
        &fixture,
        &catalog.url,
        &raster,
        &boundary,
        &terrain,
        &vector,
        &places,
    );
    configure_default_bundle_remote(&fixture, "https://127.0.0.1:1/prepared");

    let download = Command::new(&fixture.executable)
        .current_dir(&fixture.unrelated)
        .env("XDG_DATA_HOME", &fixture.xdg_data_home)
        .args(["data", "get"])
        .output()
        .unwrap();
    assert!(download.status.success(), "{download:?}");
    assert_eq!(catalog.request_count(), 7);
    let report: serde_json::Value = serde_json::from_slice(&download.stdout).unwrap();
    assert_eq!(report["datasets"].as_array().unwrap().len(), 7);
    assert!(report["country_bundle"]["bytes"].as_u64().unwrap() > 0);
    assert!(bundle_directory.join("manifest.json").is_file());
    assert!(
        !fixture
            .data_root
            .join("data/population/population-count-2020-30arcsec.tif")
            .exists()
    );

    let ledger = fixture.data_root.join("offline country ledger.json");
    let search = Command::new(&fixture.executable)
        .current_dir(&fixture.unrelated)
        .env("XDG_DATA_HOME", &fixture.xdg_data_home)
        .args([
            "country",
            "smallest",
            "--country",
            "XX",
            "--share",
            "50",
            "--ledger",
            ledger.to_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert!(search.status.success(), "{search:?}");
    assert_eq!(catalog.request_count(), 7);
    let search_document: serde_json::Value = serde_json::from_slice(&search.stdout).unwrap();
    assert_eq!(search_document["document"], "country-smallest");
    let input = fixture.unrelated.join("country result.json");
    std::fs::write(&input, &search.stdout).unwrap();

    let workspace = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap();
    let python = r#"
import json
import socket
import sys
from pathlib import Path

from population_circles.application.use_cases.render_map import (
    RenderMapFileRequest,
    render_file,
)
from population_circles.composition import render_map_collaborators
from population_circles.documents.result_document import circle_of

input_path, output_path, support_root, data_root, checkout = map(Path, sys.argv[1:6])
document = json.loads(input_path.read_text(encoding="utf-8"))
answer = circle_of(document)

def refuse_network(*_args, **_kwargs):
    raise AssertionError("map rendering made a network connection")

socket.socket.connect = refuse_network
socket.create_connection = refuse_network

def refuse_checkout_data(event, arguments):
    if event == "open" and arguments:
        path = arguments[0]
        if isinstance(path, (str, bytes)):
            candidate = Path(path)
            if candidate.is_absolute() and candidate.is_relative_to(checkout / "data"):
                raise AssertionError(f"read checkout data: {candidate}")

sys.addaudithook(refuse_checkout_data)
collaborators = render_map_collaborators(support_root, data_root)
layers = collaborators.load_layers(answer, None)
assert layers.drawing.root == data_root
render_file(
    RenderMapFileRequest(input_path, output_path, "plate-carree"), collaborators
)
assert output_path.is_file()
"#;
    let output_map = fixture.unrelated.join("offline country map.png");
    let rendered = Command::new("uv")
        .current_dir(&fixture.unrelated)
        .env("PYTHONPATH", workspace.join("python/src"))
        .args([
            "run",
            "--offline",
            "--project",
            workspace.to_str().unwrap(),
            "python",
            "-c",
            python,
        ])
        .arg(&input)
        .arg(&output_map)
        .arg(fixture.prefix.join("share/popcircles").to_str().unwrap())
        .arg(&fixture.data_root)
        .arg(&workspace)
        .output()
        .unwrap();
    assert!(rendered.status.success(), "{rendered:?}");
    assert!(output_map.is_file());
    assert_eq!(catalog.request_count(), 7);
    catalog.stop();
}

#[test]
fn installed_default_data_reaches_https_bundle_fetch_and_publishes_nothing_on_reset() {
    let temporary = tempfile::tempdir().unwrap();
    let fixture = InstalledCliFixture::new(temporary.path());
    clear_directory(&fixture.data_root);

    let raster = synthetic_tiff();
    let boundary = br#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"CNTR_ID":"XX","CNTR_NAME":"Fixture","NAME_ENGL":"Fixture"},"geometry":{"type":"Polygon","coordinates":[[[-50,-50],[50,-50],[50,70],[-50,70],[-50,-50]]]}}]}"#.to_vec();
    let terrain = raster.clone();
    let vector = br#"{"type":"FeatureCollection","features":[]}"#.to_vec();
    let places = br#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"NAME":"Fixture town","ADM0NAME":"Fixture","FEATURECLA":"Populated place","POP_MAX":1000000},"geometry":{"type":"Point","coordinates":[15,45]}}]}"#.to_vec();
    let responses = BTreeMap::from([
        ("population-count-2020-10arcmin".to_owned(), raster.clone()),
        ("gisco-countries-2024-1m".to_owned(), boundary.clone()),
        ("etopo-2022-60s".to_owned(), terrain.clone()),
        ("natural-earth-10m-lakes-v5.0.0".to_owned(), vector.clone()),
        (
            "natural-earth-10m-rivers-lake-centerlines-v5.0.0".to_owned(),
            vector.clone(),
        ),
        ("natural-earth-10m-roads-v5.0.0".to_owned(), vector.clone()),
        ("populated-places-1to10m".to_owned(), places.clone()),
    ]);
    let mut catalog = LocalDatasetCatalog::start(responses);
    update_installed_default_registry(
        &fixture,
        &catalog.url,
        &raster,
        &boundary,
        &terrain,
        &vector,
        &places,
    );
    let (remote, reached, tls_server) = https_reset_listener();
    configure_default_bundle_remote(&fixture, &remote);

    let download = Command::new(&fixture.executable)
        .current_dir(&fixture.unrelated)
        .env("XDG_DATA_HOME", &fixture.xdg_data_home)
        .args(["data", "get"])
        .output()
        .unwrap();
    assert!(!download.status.success(), "{download:?}");
    assert_eq!(catalog.request_count(), 7);
    tls_server.join().unwrap();
    assert!(reached.load(Ordering::Relaxed));
    let bundle_directory = fixture
        .data_root
        .join("out/countries/gpw-2020-gisco-2024/2");
    assert!(!bundle_directory.exists());
    let bundle_parent = bundle_directory.parent().unwrap();
    assert!(std::fs::read_dir(bundle_parent).unwrap().all(|entry| {
        !entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .starts_with(".country-fetch-")
    }));
    catalog.stop();
}

#[test]
fn installed_data_get_does_not_publish_failed_or_unverified_transfers() {
    let cases = [
        ("failed-status", 404, b"not found".as_slice(), 9, 9),
        ("length-mismatch", 200, b"short".as_slice(), 5, 8),
        ("checksum-mismatch", 200, b"wrong".as_slice(), 5, 5),
        ("truncated", 200, b"part".as_slice(), 9, 9),
        ("interrupted", 200, b"part".as_slice(), 9, 9),
    ];

    for (key, status, body, declared_length, expected_bytes) in cases {
        let temporary = tempfile::tempdir().unwrap();
        let fixture = InstalledCliFixture::new(temporary.path());
        let valid_bytes = b"valid";
        let expected_digest = if key == "checksum-mismatch" {
            hex::encode(Sha256::digest(valid_bytes))
        } else {
            hex::encode(Sha256::digest(body))
        };
        let (url, server) =
            local_dataset_response(status, body.to_vec(), declared_length, key == "interrupted");
        let relative = format!("data/settlements/{key}.geojson");
        let registered = fixture.prefix.join("share/popcircles/data/registry.toml");
        let mut contents = std::fs::read_to_string(&registered).unwrap();
        write!(
            contents,
            "\n[datasets.{key}]\nkind = \"settlement-vector\"\npath = \"{relative}\"\nbytes = {expected_bytes}\nsha256 = \"{expected_digest}\"\nfetch_url = \"{url}\"\nlicence = \"Fixture licence\"\nattribution = \"Fixture credit\"\n"
        )
        .unwrap();
        std::fs::write(&registered, contents).unwrap();

        let destination = fixture.data_root.join(relative);
        let output = Command::new(&fixture.executable)
            .current_dir(&fixture.unrelated)
            .env("XDG_DATA_HOME", &fixture.xdg_data_home)
            .args(["data", "get", "--dataset", key])
            .output()
            .unwrap();
        server.join().unwrap();

        assert!(!output.status.success(), "{key}: {output:?}");
        assert!(!destination.exists(), "{key} published unverified bytes");
        let parent = destination.parent().unwrap();
        if parent.exists() {
            assert_eq!(
                std::fs::read_dir(parent).unwrap().count(),
                1,
                "{key} left staging files"
            );
        }
    }
}

#[test]
fn installed_data_get_preserves_an_existing_file_that_differs_from_the_registry() {
    let temporary = tempfile::tempdir().unwrap();
    let fixture = InstalledCliFixture::new(temporary.path());
    let previous = b"previously verified bytes";
    let replacement = b"new registered bytes";
    let key = "changed-fixture";
    let relative = format!("data/settlements/{key}.geojson");
    let destination = fixture.data_root.join(&relative);
    std::fs::create_dir_all(destination.parent().unwrap()).unwrap();
    std::fs::write(&destination, previous).unwrap();

    let registered = fixture.prefix.join("share/popcircles/data/registry.toml");
    let mut contents = std::fs::read_to_string(&registered).unwrap();
    write!(
        contents,
        "\n[datasets.{key}]\nkind = \"settlement-vector\"\npath = \"{relative}\"\nbytes = {}\nsha256 = \"{}\"\nfetch_url = \"http://127.0.0.1:1/unused\"\nlicence = \"Fixture licence\"\nattribution = \"Fixture credit\"\n",
        replacement.len(),
        hex::encode(Sha256::digest(replacement))
    )
    .unwrap();
    std::fs::write(registered, contents).unwrap();

    let output = Command::new(&fixture.executable)
        .current_dir(&fixture.unrelated)
        .env("XDG_DATA_HOME", &fixture.xdg_data_home)
        .args(["data", "get", "--dataset", key])
        .output()
        .unwrap();

    assert!(!output.status.success(), "{output:?}");
    assert_eq!(std::fs::read(destination).unwrap(), previous);
}

fn write_relocation_inputs(data_root: &std::path::Path) {
    let settlements = data_root.join("data/settlements/populated-places-1to10m.geojson");
    std::fs::create_dir_all(settlements.parent().unwrap()).unwrap();
    std::fs::write(
        settlements,
        r#"{"type":"FeatureCollection","features":[{"type":"Feature","geometry":{"type":"Point","coordinates":[0,0]},"properties":{"NAME":"Fixture town","ADM0NAME":"Fixture"}}]}"#,
    )
    .unwrap();
    std::fs::write(data_root.join("fixture population.tif"), synthetic_tiff()).unwrap();
    std::fs::write(
        data_root.join("fixture boundary.geojson"),
        r#"{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"CNTR_ID":"XX","NAME_ENGL":"Fixture"},"geometry":{"type":"Polygon","coordinates":[[[-30,-30],[30,-30],[30,30],[-30,30],[-30,-30]]]}}]}"#,
    )
    .unwrap();
}

fn write_relocation_config(data_root: &std::path::Path) -> PathBuf {
    let config = data_root.join("fixture config.toml");
    std::fs::write(
        &config,
        format!(
            r#"[defaults]
country_combination = "relocation-fixture"

[combinations.relocation-fixture]
population_source = "file:{}"
boundary_source = "file:{}"
default_resolution = 1

[combinations.relocation-fixture.population_metadata]
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38

[combinations.relocation-fixture.boundary_metadata]
source_id_field = "CNTR_ID"

[combinations.relocation-fixture.resolutions.1]
local = "{}"
"#,
            data_root.join("fixture population.tif").display(),
            data_root.join("fixture boundary.geojson").display(),
            data_root.join("prepared").display(),
        ),
    )
    .unwrap();
    config
}

#[test]
fn table_build_uses_registered_defaults_and_explicit_raster_overrides() {
    let fixture = Fixture::named("tiny");
    register_fixture(&fixture);
    std::fs::write(
        fixture.directory.path().join("data/tiny.tif"),
        synthetic_tiff(),
    )
    .unwrap();
    let registry = fixture.directory.path().join("data/registry.toml");
    let baseline = std::fs::read_to_string(&registry).unwrap();
    let matching = baseline.replace("origin_lon = 0.0", "origin_lon = -180.0");
    std::fs::write(&registry, &matching).unwrap();
    let defaults = build_command(&fixture, "out/default", &[]);
    assert!(defaults.status.success(), "{defaults:?}");
    let report: serde_json::Value = serde_json::from_slice(&defaults.stdout).unwrap();
    assert_eq!(report["result"]["grid"]["origin"]["lon"], -180.0);

    each_bad_registry_value_is_refused_and_corrected_alone(&fixture, &registry, &matching);

    let wrong = matching
        .replace("origin_lon = -180.0", "origin_lon = 0.0")
        .replace("epsg = 4326", "epsg = 3857")
        .replace("nodata = -3.402823e38", "nodata = 0.0");
    std::fs::write(&registry, &wrong).unwrap();
    let built = build_command(
        &fixture,
        "out/overridden",
        &[
            "--origin-lon",
            "-180",
            "--epsg",
            "4326",
            "--nodata",
            "-3.402823e38",
        ],
    );
    assert!(
        built.status.success(),
        "{}",
        String::from_utf8_lossy(&built.stderr)
    );
    let report: serde_json::Value = serde_json::from_slice(&built.stdout).unwrap();
    assert_eq!(
        report["result"]["digest"],
        format!("{:#018x}", fixture.digest)
    );
    std::fs::write(&registry, &matching).unwrap();
    let query = Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .current_dir(fixture.directory.path())
        .args([
            "population-at",
            "--dataset",
            "tiny",
            "--origin-lon",
            "-180",
            "--cache",
            "out/overridden",
            "--log-level",
            "error",
            "--lat",
            "45",
            "--lon",
            "5",
            "--radius-km",
            "1000",
        ])
        .output()
        .unwrap();
    assert!(query.status.success(), "{query:?}");
    let query: serde_json::Value = serde_json::from_slice(&query.stdout).unwrap();
    assert_eq!(query["provenance"]["digest"], report["result"]["digest"]);
    assert_eq!(query["provenance"]["dataset"], "tiny");

    let bad_dataset = build_command(
        &fixture,
        "out/not-registered",
        &["--raster", "data/tiny.tif"],
    );
    assert_eq!(bad_dataset.status.code(), Some(2));
    assert_eq!(bad_dataset.stdout, [] as [u8; 0]);
}
