use std::env;
use std::path::{Path, PathBuf};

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
        let installed = env::current_exe()
            .ok()
            .and_then(|executable| executable.parent()?.parent().map(Path::to_path_buf))
            .map(|prefix| prefix.join("share/popcircles"))
            .filter(|root| root.join(CONFIG_PATH).is_file() && root.join(REGISTRY_PATH).is_file());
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

    pub(crate) fn registry_path(&self) -> PathBuf {
        self.support_root.join(REGISTRY_PATH)
    }

    pub(crate) fn config_path(&self) -> PathBuf {
        self.support_root.join(CONFIG_PATH)
    }

    pub(crate) fn registered_path(&self, path: &Path, fetched: bool) -> PathBuf {
        if fetched {
            self.data_root.join(path)
        } else {
            self.support_root.join(path)
        }
    }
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
}
