use std::env;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use crate::registry::{CONFIG_PATH, REGISTRY_PATH};

#[derive(Debug, Clone)]
pub(crate) struct RuntimePaths {
    /// Parent of the installed `data` directory, or the checkout root for maintainer runs.
    pub(crate) support_root: PathBuf,
    pub(crate) data_root: PathBuf,
    pub(crate) installed: bool,
}

impl RuntimePaths {
    pub(crate) fn discover() -> Self {
        if let Some(paths) = WORKER_ROOTS.get() {
            return paths.clone();
        }
        let installed = env::current_exe()
            .ok()
            .as_deref()
            .and_then(installed_support_root);
        let checkout_root = env::current_dir()
            .ok()
            .filter(|root| root.join("data").is_dir())
            .unwrap_or_else(|| Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."));
        let is_installed = installed.is_some();
        let support_root = installed.unwrap_or_else(|| checkout_root.clone());
        let data_root = if is_installed {
            user_data_root()
        } else {
            checkout_root
        };
        Self {
            support_root,
            data_root,
            installed: is_installed,
        }
    }

    pub(crate) fn install_worker_roots(paths: Self) -> Result<(), Self> {
        WORKER_ROOTS.set(paths)
    }

    pub(crate) fn registry_path(&self) -> PathBuf {
        self.support_root.join(REGISTRY_PATH)
    }

    pub(crate) fn config_path(&self) -> PathBuf {
        self.support_root.join(CONFIG_PATH)
    }

    /// The frozen Python support executable, beside the installed support tree.
    pub(crate) fn private_runtime(&self) -> PathBuf {
        if self.installed {
            return self
                .support_root
                .parent()
                .and_then(Path::parent)
                .unwrap_or(&self.support_root)
                .join("libexec/popcircles-python/popcircles-python");
        }
        self.support_root
            .join("build/private-runtime/popcircles-python/popcircles-python")
    }

    pub(crate) fn registered_path(&self, path: &Path, fetched: bool) -> PathBuf {
        if fetched {
            self.data_root.join(path)
        } else {
            self.support_root.join(path)
        }
    }
}

// A worker is one process per request, so its explicit roots can be installed once and then reused by
// existing registry and configuration readers that discover paths internally.
static WORKER_ROOTS: OnceLock<RuntimePaths> = OnceLock::new();

fn installed_support_root(executable: &Path) -> Option<PathBuf> {
    let bin = executable.parent()?;
    if bin.file_name()? != "bin" {
        return None;
    }
    Some(bin.parent()?.join("share/popcircles"))
}

fn user_data_root() -> PathBuf {
    if let Some(root) = env::var_os("XDG_DATA_HOME").filter(|value| !value.is_empty()) {
        return PathBuf::from(root).join("popcircles");
    }
    if cfg!(target_os = "macos")
        && let Some(home) = env::var_os("HOME")
    {
        return PathBuf::from(home).join("Library/Application Support/popcircles");
    }
    env::var_os("HOME")
        .map_or_else(|| PathBuf::from("."), PathBuf::from)
        .join(".local/share/popcircles")
}

#[cfg(test)]
#[allow(clippy::expect_used)]
mod tests {
    use super::*;

    #[test]
    fn registered_paths_split_packaged_and_fetched_resources() {
        let paths = RuntimePaths {
            support_root: PathBuf::from("/opt/pop circles/share/popcircles"),
            data_root: PathBuf::from("/home/me/my data/popcircles"),
            installed: true,
        };
        assert_eq!(
            paths.registered_path(Path::new("data/boundaries/coastline.geojson"), false),
            PathBuf::from("/opt/pop circles/share/popcircles/data/boundaries/coastline.geojson")
        );
        assert_eq!(
            paths.registered_path(Path::new("data/population/world.tif"), true),
            PathBuf::from("/home/me/my data/popcircles/data/population/world.tif")
        );
    }

    #[test]
    fn installed_layout_is_selected_even_when_support_files_are_missing() {
        let executable = Path::new("/opt/pop circles/bin/popcircles");
        assert_eq!(
            installed_support_root(executable),
            Some(PathBuf::from("/opt/pop circles/share/popcircles"))
        );
    }

    #[test]
    fn private_runtime_is_resolved_from_the_installed_prefix() {
        let paths = RuntimePaths {
            support_root: PathBuf::from("/opt/pop circles/share/popcircles"),
            data_root: PathBuf::from("/home/me/my data/popcircles"),
            installed: true,
        };
        assert_eq!(
            paths.private_runtime(),
            PathBuf::from("/opt/pop circles/libexec/popcircles-python/popcircles-python")
        );
    }
}
