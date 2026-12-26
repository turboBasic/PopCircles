#![allow(clippy::unwrap_used, clippy::expect_used)]

use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};

use serde_json::{Value, json};
use tempfile::TempDir;

fn support_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

fn request(args: &[&str], support: &Path, data: &Path) -> Value {
    json!({
        "version": 1,
        "args": args,
        "support_root": support,
        "data_root": data,
        "config": null,
        "log_level": "error"
    })
}

fn run(value: &Value) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .arg("--worker")
        .env_clear()
        .env("PATH", "")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("worker starts without a Python runtime on PATH");
    serde_json::to_writer(child.stdin.as_mut().unwrap(), value).unwrap();
    drop(child.stdin.take());
    child.wait_with_output().unwrap()
}

#[test]
fn numeric_worker_request_returns_one_existing_result_document() {
    let directory = TempDir::new().unwrap();
    let output = run(&request(
        &["distance", "48", "11", "40", "-74"],
        &support_root(),
        directory.path(),
    ));
    assert!(output.status.success(), "{output:?}");
    assert!(
        output.stderr.is_empty(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let document: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(document["document"], "distance");
    assert_eq!(document["schema_version"], 2);
}

#[test]
fn worker_refuses_unsupported_and_malformed_requests() {
    let directory = TempDir::new().unwrap();
    let mut unsupported = request(
        &["distance", "0", "0", "1", "1"],
        &support_root(),
        directory.path(),
    );
    unsupported["version"] = json!(2);
    let output = run(&unsupported);
    assert_eq!(output.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&output.stderr).contains("unsupported worker request version"));
    assert_eq!(output.stdout, Vec::<u8>::new());

    let invalid = run(&request(
        &["distance", "not-a-latitude", "0", "1", "1"],
        &support_root(),
        directory.path(),
    ));
    assert_eq!(invalid.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&invalid.stderr).contains("invalid value"));
    assert_eq!(invalid.stdout, Vec::<u8>::new());

    let mut child = Command::new(env!("CARGO_BIN_EXE_popcircles"))
        .arg("--worker")
        .env_clear()
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.as_mut().unwrap().write_all(b"{broken").unwrap();
    drop(child.stdin.take());
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&output.stderr).contains("worker request is not valid JSON"));
    assert_eq!(output.stdout, Vec::<u8>::new());
}

#[test]
fn worker_reads_registered_world_data_from_the_explicit_support_root() {
    let directory = TempDir::new().unwrap();
    let support = directory.path().join("support");
    std::fs::create_dir_all(support.join("data")).unwrap();
    std::fs::write(support.join("data/registry.toml"), "[datasets]\n").unwrap();
    let output = run(&request(
        &["grid", "describe", "--dataset", "not-registered"],
        &support,
        &directory.path().join("user-data"),
    ));
    assert_eq!(output.status.code(), Some(2));
    let diagnostic = String::from_utf8_lossy(&output.stderr);
    assert!(
        diagnostic.contains("the registered ones are \n"),
        "{diagnostic}"
    );
    assert!(!diagnostic.contains("population-count-2020-30arcsec"));
}

#[test]
fn worker_uses_the_explicit_user_data_root_for_country_inputs() {
    let directory = TempDir::new().unwrap();
    let data_root = directory.path().join("user-data");
    let output = run(&request(&["country", "list"], &support_root(), &data_root));
    assert_eq!(output.status.code(), Some(3));
    assert!(String::from_utf8_lossy(&output.stderr).contains(&data_root.display().to_string()));
}
