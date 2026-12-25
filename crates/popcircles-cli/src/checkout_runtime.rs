use std::path::Path;
use std::process::Command;

use crate::failure::{EXIT_FAILURE, Failure};
use crate::paths::RuntimePaths;

pub(crate) fn command(roots: &RuntimePaths, operation: &str) -> Result<Command, Failure> {
    if roots.installed {
        return Err(Failure {
            code: EXIT_FAILURE,
            message:
                "Rust presentation commands are checkout-only; use the installed Python command"
                    .to_owned(),
        });
    }
    let checkout_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let fixture_python = roots.support_root.join(".venv/bin/python");
    let python = if fixture_python.is_file() {
        fixture_python
    } else {
        checkout_root.join(".venv/bin/python")
    };
    if !python.is_file()
        || !checkout_root
            .join("python/src/repo_tools/checkout_runtime.py")
            .is_file()
    {
        return Err(Failure {
            code: EXIT_FAILURE,
            message: "checkout presentation requires `mise run setup` and repo_tools source"
                .to_owned(),
        });
    }
    let mut command = Command::new(python);
    command
        .args(["-m", "repo_tools.checkout_runtime", operation])
        .current_dir(checkout_root);
    Ok(command)
}
