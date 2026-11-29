use std::fs;
use std::io::Write as _;
use std::path::Path;
use std::process::Command;

use crate::failure::{EXIT_FAILURE, Failure};
use crate::paths::RuntimePaths;

/// Ask the private Python runtime to enrich one published result document.
#[cfg_attr(
    not(test),
    expect(
        dead_code,
        reason = "task 2.2 wires this helper to circle-query commands"
    )
)]
pub(crate) fn enrich_document(
    document: &str,
    runtime: &Path,
    roots: &RuntimePaths,
) -> Result<String, Failure> {
    let mut temporary = tempfile::Builder::new()
        .prefix("popcircles-coverage-")
        .suffix(".json")
        .tempfile()
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    temporary
        .write_all(document.as_bytes())
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    temporary
        .flush()
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    let document_path = temporary.into_temp_path();

    let output = Command::new(runtime)
        .arg("coverage")
        .arg("--document")
        .arg(&document_path)
        .arg("--support-root")
        .arg(&roots.support_root)
        .arg("--data-root")
        .arg(&roots.data_root)
        .output()
        .map_err(|error| Failure {
            code: EXIT_FAILURE,
            message: format!(
                "could not run private Python coverage runtime at {}: {error}; install it with `mise run package:python`",
                runtime.display()
            ),
        })?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_owned();
        let detail = if stderr.is_empty() {
            format!("exit status {}", output.status)
        } else {
            stderr
        };
        return Err(Failure {
            code: EXIT_FAILURE,
            message: format!("private Python coverage runtime failed: {detail}"),
        });
    }
    std::io::stderr()
        .write_all(&output.stderr)
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;

    fs::read_to_string(&document_path).map_err(|error| Failure {
        code: EXIT_FAILURE,
        message: format!("private Python coverage runtime did not return its document: {error}"),
    })
}

#[cfg(test)]
#[allow(clippy::expect_used)]
mod tests {
    use std::os::unix::fs::PermissionsExt as _;

    use super::*;

    fn roots(prefix: &Path) -> RuntimePaths {
        RuntimePaths {
            support_root: prefix.join("share/popcircles"),
            data_root: prefix.join("user data/popcircles"),
            installed: true,
        }
    }

    fn executable(path: &Path, contents: &str) {
        fs::create_dir_all(path.parent().expect("runtime has parent")).expect("runtime dir");
        fs::write(path, contents).expect("write runtime");
        let mut permissions = fs::metadata(path).expect("runtime metadata").permissions();
        permissions.set_mode(0o755);
        fs::set_permissions(path, permissions).expect("runtime permissions");
    }

    #[test]
    fn installed_runtime_receives_a_closed_temporary_document_and_both_roots() {
        let temporary = tempfile::tempdir().expect("temporary directory");
        let prefix = temporary.path().join("installed prefix with spaces");
        let roots = roots(&prefix);
        let runtime = roots.private_runtime();
        let arguments = temporary.path().join("arguments.txt");
        let marker = arguments.display().to_string();
        executable(
            &runtime,
            &format!(
                "#!/bin/sh\nprintf '%s\\n' \"$@\" > '{marker}'\nwhile [ \"$#\" -gt 0 ]; do\n  if [ \"$1\" = \"--document\" ]; then document=$2; fi\n  shift\ndone\nprintf '{{\"result\":{{\"territory_share\":0.5}}}}\\n' > \"$document\"\n"
            ),
        );

        let enriched = enrich_document("{\"result\":{}}", &runtime, &roots)
            .expect("coverage runtime succeeds");
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&enriched).expect("valid document")["result"]
                ["territory_share"],
            0.5
        );
        let received = fs::read_to_string(arguments).expect("runtime arguments");
        let received = received.lines().collect::<Vec<_>>();
        assert_eq!(received[0], "coverage");
        assert_eq!(received[1], "--document");
        assert!(
            Path::new(received[2])
                .extension()
                .is_some_and(|extension| extension.eq_ignore_ascii_case("json"))
        );
        assert_eq!(received[3], "--support-root");
        assert_eq!(received[4], roots.support_root.display().to_string());
        assert_eq!(received[5], "--data-root");
        assert_eq!(received[6], roots.data_root.display().to_string());
    }

    #[test]
    fn missing_private_runtime_is_a_failure() {
        let temporary = tempfile::tempdir().expect("temporary directory");
        let roots = roots(&temporary.path().join("prefix with spaces"));
        let failure = enrich_document("{}", &roots.private_runtime(), &roots)
            .expect_err("missing executable fails");
        assert!(failure.message.contains("private Python coverage runtime"));
    }

    #[test]
    fn failed_private_runtime_preserves_its_diagnostic() {
        let temporary = tempfile::tempdir().expect("temporary directory");
        let roots = roots(&temporary.path().join("prefix with spaces"));
        let runtime = roots.private_runtime();
        executable(&runtime, "#!/bin/sh\necho coverage exploded >&2\nexit 7\n");
        let failure = enrich_document("{}", &runtime, &roots).expect_err("runtime fails");
        assert!(failure.message.contains("coverage exploded"));
    }
}
