import os
import sys
from dataclasses import dataclass
from pathlib import Path

from population_circles.infrastructure.geodata.paths import REPO_ROOT


@dataclass(frozen=True)
class InstalledRuntime:
    worker: Path
    support_root: Path
    data_root: Path


def discover() -> InstalledRuntime:
    package_root = Path(__file__).resolve().parents[1]
    if (package_root / "data" / "registry.toml").is_file():
        support_root = package_root
        worker = package_root / "_native" / "popcircles"
    else:
        support_root = REPO_ROOT
        worker = REPO_ROOT / "build" / "target" / "release" / "popcircles"
        if not worker.is_file():
            worker = REPO_ROOT / "build" / "target" / "debug" / "popcircles"
    data_root = _user_data_root()
    return InstalledRuntime(worker, support_root, data_root)


def _user_data_root() -> Path:
    xdg_root = os.environ.get("XDG_DATA_HOME")
    if xdg_root:
        return Path(xdg_root) / "popcircles"
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "popcircles"
    return home / ".local" / "share" / "popcircles"
