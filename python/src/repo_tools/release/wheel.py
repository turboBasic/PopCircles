import argparse
import base64
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path
from typing import Never, cast

from repo_tools.release.package_smoke import SMOKE_DISTANCE_ARGS, prefix_snapshot, run_frozen

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKER_PATH = "population_circles/_native/popcircles"
SUPPORT_PATHS = (
    "population_circles/data/registry.toml",
    "population_circles/data/config.toml",
    "population_circles/data/presentation.toml",
    "population_circles/data/boundaries/coastline-1to110m.geojson",
)
TARGETS = {
    "aarch64-apple-darwin": ("macosx_15_0_arm64", "arm64"),
    "x86_64-unknown-linux-gnu": ("manylinux_2_28_x86_64", "x86_64"),
}
PYTHON_VERSIONS = ("3.14.11", "3.15.3")
EXECUTABLE_MODE = 0o111


def refuse(message: str) -> Never:
    raise RuntimeError(message)


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def inspect_native(worker: Path, target: str) -> None:
    platform_tag, architecture = TARGETS[target]
    if target == "aarch64-apple-darwin":
        native_architecture = subprocess.run(
            ["lipo", "-archs", str(worker)], check=True, capture_output=True, text=True
        ).stdout.strip()
        if native_architecture != architecture:
            refuse(f"worker architecture is {native_architecture}, expected {architecture}")
        load_commands = subprocess.run(
            ["otool", "-l", str(worker)], check=True, capture_output=True, text=True
        ).stdout
        minimums = re.findall(r"\bminos\s+(\d+\.\d+)", load_commands)
        if not minimums or any(
            tuple(map(int, version.split("."))) > (15, 0) for version in minimums
        ):
            refuse(f"worker has no supported macOS 15 deployment floor: {minimums}")
        linked_libraries = subprocess.run(
            ["otool", "-L", str(worker)], check=True, capture_output=True, text=True
        ).stdout.splitlines()[1:]
        if any(
            not line.strip().startswith(("/System/Library/", "/usr/lib/"))
            for line in linked_libraries
        ):
            refuse("worker links a non-system macOS library")
        return

    native_header = subprocess.run(
        ["readelf", "-h", str(worker)], check=True, capture_output=True, text=True
    ).stdout
    if not re.search(r"Machine:\s+Advanced Micro Devices X86-64", native_header):
        refuse("worker is not an x86-64 ELF executable")
    symbol_versions = subprocess.run(
        ["readelf", "--version-info", str(worker)], check=True, capture_output=True, text=True
    ).stdout
    glibc = [
        tuple(map(int, value.split(".")))
        for value in re.findall(r"GLIBC_(\d+\.\d+)", symbol_versions)
    ]
    if glibc and max(glibc) > (2, 28):
        refuse(f"worker requires glibc newer than 2.28: {max(glibc)}")
    if platform_tag != "manylinux_2_28_x86_64":
        refuse(f"unsupported Linux wheel floor: {platform_tag}")


def unique_member(names: list[str], suffix: str) -> str:
    matches = [name for name in names if name.endswith(suffix)]
    if len(matches) != 1:
        refuse(f"wheel must contain exactly one {suffix}")
    return matches[0]


def verify_record(archive: zipfile.ZipFile, record_path: str) -> None:
    for path, recorded_digest, recorded_size in csv.reader(
        archive.read(record_path).decode().splitlines()
    ):
        if recorded_digest:
            content = archive.read(path)
            expected_digest = "sha256=" + base64.urlsafe_b64encode(
                hashlib.sha256(content).digest()
            ).decode().rstrip("=")
            if expected_digest != recorded_digest or str(len(content)) != recorded_size:
                refuse(f"invalid wheel RECORD entry: {path}")


def inspect_wheel_contents(archive: zipfile.ZipFile, target: str, worker_version: str) -> bytes:
    names = archive.namelist()
    metadata_path = unique_member(names, ".dist-info/METADATA")
    wheel_path = unique_member(names, ".dist-info/WHEEL")
    entry_path = unique_member(names, ".dist-info/entry_points.txt")
    record_path = unique_member(names, ".dist-info/RECORD")
    metadata = BytesParser().parsebytes(archive.read(metadata_path))
    version = metadata.get("Version", "")
    if metadata.get("Name", "").lower().replace("-", "_") != "popcircles":
        refuse("wheel distribution name is not popcircles")
    if set(metadata.get("Requires-Python", "").split(",")) != {">=3.14", "<3.16"}:
        refuse("wheel Python requirement does not match the supported interpreter floor")
    if worker_version != f"popcircles {version}":
        refuse(f"wheel worker version {worker_version} does not match metadata {version}")
    expected_tag = f"Tag: py3-none-{TARGETS[target][0]}"
    wheel_metadata = archive.read(wheel_path).decode()
    if "Root-Is-Purelib: false" not in wheel_metadata or expected_tag not in wheel_metadata:
        refuse(f"wheel tag or native metadata does not match {expected_tag}")
    if any(name.startswith("repo_tools/") for name in names):
        refuse("public wheel contains repo_tools")
    for path in (WORKER_PATH, *SUPPORT_PATHS):
        if names.count(path) != 1:
            refuse(f"wheel is missing or duplicates installed resource: {path}")
    worker_info = archive.getinfo(WORKER_PATH)
    if (worker_info.external_attr >> 16) & EXECUTABLE_MODE != EXECUTABLE_MODE:
        refuse("wheel worker is not executable")
    if (
        "popcircles = population_circles.presentation.installed_cli:main"
        not in archive.read(entry_path).decode()
    ):
        refuse("wheel does not expose the popcircles entry point")
    verify_record(archive, record_path)
    return archive.read(WORKER_PATH)


def inspect_wheel(wheel: Path, worker: Path, target: str) -> dict[str, object]:
    if target not in TARGETS:
        refuse(f"unsupported wheel target: {target}")
    if not worker.is_file() or not worker.stat().st_mode & EXECUTABLE_MODE:
        refuse(f"release worker is missing or not executable: {worker}")
    worker_version = subprocess.run(
        [worker, "--version"], check=True, capture_output=True, text=True
    ).stdout.strip()
    with zipfile.ZipFile(wheel) as archive:
        installed_worker = inspect_wheel_contents(archive, target, worker_version)
    with tempfile.TemporaryDirectory(prefix="popcircles-wheel-worker-") as temporary:
        extracted = Path(temporary) / "popcircles"
        extracted.write_bytes(installed_worker)
        extracted.chmod(0o755)
        final_version = subprocess.run(
            [extracted, "--version"], check=True, capture_output=True, text=True
        ).stdout.strip()
        if final_version != worker_version:
            refuse("final wheel worker version differs from the pre-repair worker")
        inspect_native(extracted, target)
    return {
        "target": target,
        "wheel": wheel.name,
        "wheel_sha256": digest(wheel.read_bytes()),
        "worker_pre_repair_sha256": digest(worker.read_bytes()),
        "worker_final_sha256": digest(installed_worker),
        "worker_version": worker_version,
        "python_tag": "py3",
        "platform_tag": TARGETS[target][0],
    }


def _smoke_install(wheel: Path, target: str, python_version: str) -> dict[str, object]:
    environment = REPO_ROOT / "build" / "wheel-smoke" / target / python_version
    python = environment / "bin" / "python"
    command = ["uv", "venv", "--clear", "--python", python_version, str(environment)]
    subprocess.run(command, cwd=REPO_ROOT, check=True)
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(environment)}
    subprocess.run(
        [
            "uv",
            "sync",
            "--locked",
            "--python",
            python_version,
            "--no-dev",
            "--no-build",
            "--no-install-project",
        ],
        cwd=REPO_ROOT,
        env=env,
        check=True,
    )
    subprocess.run(
        ["uv", "pip", "install", "--python", str(python), "--no-deps", str(wheel)],
        cwd=REPO_ROOT,
        check=True,
    )
    with tempfile.TemporaryDirectory(prefix="popcircles-wheel-cwd-") as temporary:
        unrelated = Path(temporary)
        empty_path = unrelated / "empty-path"
        empty_path.mkdir()
        data = unrelated / "data"
        data.mkdir()
        env = {
            "PATH": str(empty_path),
            "HOME": str(unrelated),
            "XDG_DATA_HOME": str(data),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        executable = environment / "bin" / "popcircles"
        interpreter_root = python.resolve().parent.parent
        read_only_mounts = (environment,)
        if not interpreter_root.is_relative_to(environment):
            read_only_mounts += (interpreter_root,)
        before = prefix_snapshot(environment)

        def public_output(arguments: list[str]) -> str:
            command = [str(executable), *arguments]
            result = run_frozen(
                command,
                profile=unrelated / "deny network.sb",
                root=unrelated,
                environment=env,
                cwd=unrelated,
                capture_output=True,
                read_only_mounts=read_only_mounts,
            )
            if result is None:
                refuse("network-isolated wheel smoke did not capture command output")
            return result.stdout

        version = public_output(["--version"]).strip()
        distance_result: object = json.loads(public_output(list(SMOKE_DISTANCE_ARGS)))
        if prefix_snapshot(environment) != before:
            refuse("installed wheel prefix changed during public command smoke")
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if version != f"popcircles {project['version']}":
        refuse(f"installed wheel returned unexpected --version output: {version}")
    if not isinstance(distance_result, dict):
        refuse("installed wheel returned a non-object distance document")
    distance = cast(dict[str, object], distance_result)
    if distance.get("document") != "distance":
        refuse("installed wheel returned an invalid distance document")
    return distance


def _smoke_install_results(wheel: Path, target: str) -> dict[str, dict[str, object]]:
    results = {version: _smoke_install(wheel, target, version) for version in PYTHON_VERSIONS}
    first = results[PYTHON_VERSIONS[0]]
    if any(result != first for result in results.values()):
        refuse("installed wheel returned different results across supported Python versions")
    return results


def smoke_install(wheel: Path, target: str) -> dict[str, object]:
    return _smoke_install_results(wheel, target)[PYTHON_VERSIONS[0]]


def stage_archive_worker(wheel: Path, destination: Path, expected_digest: str) -> str:
    with zipfile.ZipFile(wheel) as archive:
        worker = archive.read(WORKER_PATH)
    worker_digest = digest(worker)
    if worker_digest != expected_digest:
        refuse("wheel worker changed after wheel inspection")
    if destination.is_file() and digest(destination.read_bytes()) == worker_digest:
        return worker_digest
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(worker)
    destination.chmod(0o755)
    if digest(destination.read_bytes()) != worker_digest:
        refuse("staged archive worker differs from the wheel worker")
    return worker_digest


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify and install-smoke one platform wheel.")
    parser.add_argument("--wheel-dir", type=Path, required=True)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--archive-worker", type=Path, required=True)
    parser.add_argument("--target", choices=tuple(TARGETS), required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    wheels = tuple(args.wheel_dir.glob("*.whl"))
    if len(wheels) != 1:
        refuse(f"expected one wheel in {args.wheel_dir}, found {len(wheels)}")
    source_wheel = wheels[0]
    with tempfile.TemporaryDirectory(prefix="popcircles-verified-wheel-") as temporary:
        wheel_snapshot = Path(temporary) / source_wheel.name
        shutil.copyfile(source_wheel, wheel_snapshot)
        wheel_snapshot.chmod(0o444)
        evidence = inspect_wheel(wheel_snapshot, args.worker, args.target)
        wheel_distances = _smoke_install_results(wheel_snapshot, args.target)
        evidence["wheel_smoke"] = {
            "wheel_sha256": evidence["wheel_sha256"],
            "distance_by_python": wheel_distances,
        }
        evidence["archive_worker_sha256"] = stage_archive_worker(
            wheel_snapshot, args.archive_worker, str(evidence["worker_final_sha256"])
        )
    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    args.evidence.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
