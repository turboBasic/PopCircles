import hashlib
import os
import platform
import subprocess
import sys
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class WheelBuildError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)


class WheelBuildHook(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict[str, object]) -> None:
        if self.target_name != "wheel" or version == "editable":
            return
        if platform.python_version() != "3.14.11":
            message = f"wheel build requires CPython 3.14.11, found {sys.version}"
            raise WheelBuildError(message)
        target = {
            ("Darwin", "arm64"): ("macosx_15_0_arm64", "darwin-arm64"),
            ("Linux", "x86_64"): ("linux_x86_64", "linux-x86_64"),
        }.get((platform.system(), platform.machine()))
        if target is None:
            message = f"unsupported wheel host: {platform.system()}/{platform.machine()}"
            raise WheelBuildError(message)
        root = Path(self.root)
        worker = root / "python/src/population_circles/_native/popcircles"
        if not worker.is_file() or not worker.stat().st_mode & 0o111:
            message = f"release worker is missing or not executable: {worker}"
            raise WheelBuildError(message)
        expected_digest = os.environ.get("POPCIRCLES_WORKER_SHA256")
        actual_digest = hashlib.sha256(worker.read_bytes()).hexdigest()
        if expected_digest is None or actual_digest != expected_digest:
            message = "staged release worker does not match the packaging input digest"
            raise WheelBuildError(message)
        result = subprocess.run([worker, "--version"], check=True, capture_output=True, text=True)
        if result.stdout.strip() != f"popcircles {self.metadata.version}":
            message = (
                f"worker version does not match package {self.metadata.version}: "
                f"{result.stdout.strip()}"
            )
            raise WheelBuildError(message)

        resources = (
            "registry.toml",
            "config.toml",
            "presentation.toml",
            "boundaries/coastline-1to110m.geojson",
        )
        force_include = {str(worker): "population_circles/_native/popcircles"}
        for resource in resources:
            source = root / "data" / resource
            if not source.is_file():
                message = f"installed support resource is missing: {source}"
                raise WheelBuildError(message)
            force_include[str(source)] = f"population_circles/data/{resource}"

        build_data["force_include"] = force_include
        build_data["pure_python"] = False
        build_data["tag"] = f"py3-none-{target[0]}"
