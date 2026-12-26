use std::fs;
use std::io::Write as _;

use crate::checkout_runtime;
use crate::failure::{EXIT_FAILURE, Failure};
use crate::paths::RuntimePaths;

/// Ask the checkout-only Python source adapter to enrich one published result document.
pub(crate) fn enrich_document(document: &str, roots: &RuntimePaths) -> Result<String, Failure> {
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
    let output = checkout_runtime::command(roots, "coverage")?
        .arg("--document")
        .arg(&document_path)
        .arg("--support-root")
        .arg(&roots.support_root)
        .arg("--data-root")
        .arg(&roots.data_root)
        .output()
        .map_err(|error| Failure {
            code: EXIT_FAILURE,
            message: format!("could not run checkout Python coverage adapter: {error}"),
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
            message: format!("checkout Python coverage adapter failed: {detail}"),
        });
    }
    std::io::stderr()
        .write_all(&output.stderr)
        .map_err(|error| Failure::new(EXIT_FAILURE, &error))?;
    fs::read_to_string(&document_path).map_err(|error| Failure {
        code: EXIT_FAILURE,
        message: format!("checkout Python coverage adapter did not return its document: {error}"),
    })
}

#[cfg(test)]
#[allow(clippy::expect_used)]
mod tests {
    use std::os::unix::fs::PermissionsExt as _;
    use std::path::Path;

    use super::*;

    fn roots(prefix: &Path) -> RuntimePaths {
        RuntimePaths {
            support_root: prefix.to_path_buf(),
            data_root: prefix.join("user data/popcircles"),
            installed: false,
        }
    }

    fn executable(path: &Path, contents: &str) {
        fs::create_dir_all(path.parent().expect("runtime has parent")).expect("runtime dir");
        fs::write(path, contents).expect("write runtime");
        let mut permissions = fs::metadata(path).expect("runtime metadata").permissions();
        permissions.set_mode(0o755);
        fs::set_permissions(path, permissions).expect("runtime permissions");
    }

    fn stage_source(roots: &RuntimePaths) {
        let source = roots
            .support_root
            .join("python/src/repo_tools/checkout_runtime.py");
        fs::create_dir_all(source.parent().expect("adapter has parent")).expect("adapter dir");
        fs::write(source, "").expect("stage adapter source");
    }

    #[test]
    fn checkout_adapter_receives_a_temporary_document_and_both_roots() {
        let temporary = tempfile::tempdir().expect("temporary directory");
        let roots = roots(temporary.path());
        let runtime = roots.support_root.join(".venv/bin/python");
        let arguments = temporary.path().join("arguments.txt");
        let marker = arguments.display().to_string();
        executable(
            &runtime,
            &format!(
                "#!/bin/sh\nif [ \"$1\" != \"-m\" ] || [ \"$2\" != \"repo_tools.checkout_runtime\" ]; then exit 10; fi\nshift 2\noperation=$1\nshift\nprintf '%s\\n' \"$operation\" \"$@\" > '{marker}'\nwhile [ \"$#\" -gt 0 ]; do\n  if [ \"$1\" = \"--document\" ]; then document=$2; fi\n  shift\ndone\nprintf '{{\"result\":{{\"territory_share\":0.5}}}}\\n' > \"$document\"\n"
            ),
        );
        stage_source(&roots);

        let enriched = enrich_document("{\"result\":{}}", &roots).expect("adapter succeeds");
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&enriched).expect("valid document")["result"]
                ["territory_share"],
            0.5
        );
        let received = fs::read_to_string(arguments).expect("adapter arguments");
        let received = received.lines().collect::<Vec<_>>();
        assert_eq!(received[0], "coverage");
        assert_eq!(received[1], "--document");
        assert!(
            Path::new(received[2])
                .extension()
                .is_some_and(|ext| ext == "json")
        );
        assert_eq!(received[3], "--support-root");
        assert_eq!(received[4], roots.support_root.display().to_string());
        assert_eq!(received[5], "--data-root");
        assert_eq!(received[6], roots.data_root.display().to_string());
    }

    #[test]
    fn installed_rust_presentation_cannot_launch_a_checkout_adapter() {
        let temporary = tempfile::tempdir().expect("temporary directory");
        let mut roots = roots(temporary.path());
        roots.installed = true;
        let failure = enrich_document("{}", &roots).expect_err("installed adapter is refused");
        assert!(failure.message.contains("checkout-only"));
    }

    #[test]
    fn failed_checkout_adapter_preserves_its_diagnostic() {
        let temporary = tempfile::tempdir().expect("temporary directory");
        let roots = roots(temporary.path());
        executable(
            &roots.support_root.join(".venv/bin/python"),
            "#!/bin/sh\necho coverage exploded >&2\nexit 7\n",
        );
        stage_source(&roots);
        let failure = enrich_document("{}", &roots).expect_err("adapter fails");
        assert!(failure.message.contains("coverage exploded"));
    }
}
