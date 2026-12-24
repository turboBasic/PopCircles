import argparse
import hashlib
import json
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Never

from repo_tools.private_runtime_smoke import run_frozen
from repo_tools.release.wheel import inspect_wheel_contents

REPO_ROOT = Path(__file__).resolve().parents[4]
PYTHON_VERSION = "3.14.11"
PBS = {
    "aarch64-apple-darwin": (
        (
            "https://github.com/astral-sh/python-build-standalone/releases/download/20261211/"
            "cpython-3.14.11%2B20261211-aarch64-apple-darwin-install_only.tar.gz"
        ),
        "a1dc7f402ad6c4939b080bf2d63ba9cd2b1a47d33d21402cec1f97c58a5d89f6",
    ),
    "x86_64-unknown-linux-gnu": (
        (
            "https://github.com/astral-sh/python-build-standalone/releases/download/20261211/"
            "cpython-3.14.11%2B20261211-x86_64-unknown-linux-gnu-install_only.tar.gz"
        ),
        "f6950575f0de7fd0ef59a93842fbaa104d1261b72c5264e03ca36bd5ffb08b09",
    ),
}
SUPPORT_FILES = (
    "config.toml",
    "presentation.toml",
    "registry.toml",
    "boundaries/coastline-1to110m.geojson",
)


class StandaloneError(Exception):
    pass


def refuse(message: str) -> Never:
    raise StandaloneError(message)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def _download(url: str, expected: str, destination: Path) -> None:
    # Callers use only the pinned PBS HTTPS URLs above.
    with urllib.request.urlopen(url, timeout=60) as response, destination.open("wb") as target:  # noqa: S310
        shutil.copyfileobj(response, target)
    if digest(destination) != expected:
        refuse("Python Build Standalone digest mismatch")


def _python(runtime: Path) -> Path:
    executable = runtime / "python/bin/python3.14"
    if not executable.is_file():
        refuse("bundled Python 3.14 executable is missing")
    return executable


def _copy_support(destination: Path) -> None:
    root = destination / "share/popcircles/data"
    for relative in SUPPORT_FILES:
        source = REPO_ROOT / "data" / relative
        if not source.is_file() or source.is_symlink():
            refuse(f"required support resource is missing or symlinked: {relative}")
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _launcher(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        'case "$0" in /*) script=$0 ;; *) script=$(command -v -- "$0") ;; esac\n'
        'prefix=$(CDPATH= cd -- "${script%/*}/.." && pwd -P) || exit\n'
        'exec "$prefix/libexec/python/bin/python3.14" '
        '-m population_circles.presentation.installed_cli "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _relocate_macos_dylib_ids(site_packages: Path) -> None:
    python_root = site_packages.parents[2]
    for dylib in sorted(python_root.rglob("*.dylib")):
        load_commands = subprocess.run(
            ["otool", "-D", str(dylib)], check=True, capture_output=True, text=True
        ).stdout.splitlines()
        if not load_commands[1:]:
            refuse(f"macOS wheel dylib has no install name: {dylib}")
        install_name = load_commands[1].strip()
        if install_name.startswith("@rpath/"):
            continue
        if install_name.startswith("/DLC/"):
            packaged_path = (site_packages / install_name.removeprefix("/DLC/")).resolve()
            if packaged_path != dylib.resolve():
                refuse(f"macOS wheel dylib install name does not match its package path: {dylib}")
        replacement = f"@rpath/{dylib.name}"
        subprocess.run(["install_name_tool", "-id", replacement, str(dylib)], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", str(dylib)], check=True)
        verified = subprocess.run(
            ["otool", "-D", str(dylib)], check=True, capture_output=True, text=True
        ).stdout.splitlines()
        if not verified[1:] or verified[1].strip() != replacement:
            refuse(f"macOS wheel dylib install name repair did not stick: {dylib}")

    for macho in (*python_root.rglob("*.dylib"), *python_root.rglob("*.so")):
        load_commands = subprocess.run(
            ["otool", "-L", str(macho)], check=True, capture_output=True, text=True
        ).stdout
        if "/DLC/" in load_commands:
            refuse(f"macOS wheel contains an absolute /DLC library reference: {macho}")


# One ordered build pipeline keeps wheel, worker, runtime and archive evidence in one scope.
def package(  # noqa: C901, PLR0912, PLR0915
    triple: str, wheel_directory: Path, evidence_path: Path, baseline_archive: Path
) -> tuple[Path, Path]:
    native = {
        ("Darwin", "arm64"): "aarch64-apple-darwin",
        ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    }.get((platform.system(), platform.machine()))
    if triple not in PBS or native != triple:
        refuse(f"unsupported or non-native target: {triple}")
    wheels = list(wheel_directory.glob("*.whl"))
    if len(wheels) != 1:
        refuse(f"expected one final wheel, found {len(wheels)}")
    wheel = wheels[0]
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    if digest(wheel) != evidence.get("wheel_sha256"):
        refuse("wheel digest differs from the verified wheel evidence")
    with zipfile.ZipFile(wheel) as archive:
        worker = inspect_wheel_contents(archive, triple, str(evidence["worker_version"]))
    if hashlib.sha256(worker).hexdigest() != evidence.get("worker_final_sha256"):
        refuse("final wheel worker differs from the verified worker digest")

    build = REPO_ROOT / "build" / "standalone" / triple
    build.mkdir(parents=True, exist_ok=True)
    pbs_url, pbs_digest = PBS[triple]
    pbs_archive = build / "python-build-standalone.tar.gz"
    _download(pbs_url, pbs_digest, pbs_archive)
    staging = build / "prefix"
    if staging.exists():
        shutil.rmtree(staging)
    (staging / "libexec").mkdir(parents=True)
    with tarfile.open(pbs_archive, "r:gz") as source:
        source.extractall(staging / "libexec", filter="data")
    python = _python(staging / "libexec")
    version = subprocess.run(
        [python, "--version"], check=True, capture_output=True, text=True
    ).stdout.strip()
    if version != f"Python {PYTHON_VERSION}":
        refuse(f"bundled Python version mismatch: {version}")

    requirements = build / "requirements.txt"
    subprocess.run(
        [
            "uv",
            "export",
            "--locked",
            "--no-dev",
            "--no-emit-project",
            "--format",
            "requirements-txt",
            "--output-file",
            requirements,
        ],
        cwd=REPO_ROOT,
        check=True,
    )
    wheelhouse = build / "wheelhouse"
    if wheelhouse.exists():
        shutil.rmtree(wheelhouse)
    wheelhouse.mkdir()
    subprocess.run(
        [
            python,
            "-m",
            "pip",
            "download",
            "--require-hashes",
            "--only-binary=:all:",
            "--dest",
            wheelhouse,
            "-r",
            requirements,
        ],
        check=True,
    )
    subprocess.run(
        [python, "-m", "pip", "install", "--no-index", "--no-deps", wheel],
        check=True,
    )
    subprocess.run(
        [
            python,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--find-links",
            wheelhouse,
            "--require-hashes",
            "-r",
            requirements,
        ],
        check=True,
    )
    if platform.system() == "Darwin":
        _relocate_macos_dylib_ids(staging / "libexec/python/lib/python3.14/site-packages")
    installed_workers = list((staging / "libexec").rglob("population_circles/_native/popcircles"))
    if (
        len(installed_workers) != 1
        or digest(installed_workers[0]) != evidence["worker_final_sha256"]
    ):
        refuse("installed standalone worker differs from the verified wheel worker")

    _launcher(staging / "bin/popcircles")
    _copy_support(staging)
    licenses = staging / "share/popcircles/licenses"
    licenses.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "LICENSE", licenses / "PopCircles.txt")
    pbs_license = next((staging / "libexec").rglob("LICENSE.txt"), None)
    if pbs_license is None:
        refuse("Python Build Standalone license is missing")
    shutil.copyfile(pbs_license, licenses / "Python-Build-Standalone.txt")
    for metadata in python.parent.parent.rglob("*.dist-info"):
        license_directory = metadata / "licenses"
        if license_directory.is_dir():
            target = licenses / "python-packages" / metadata.name
            shutil.copytree(license_directory, target, dirs_exist_ok=True)

    manifest = {
        "target": triple,
        "python_version": PYTHON_VERSION,
        "pbs_sha256": pbs_digest,
        "wheel": wheel.name,
        "wheel_sha256": evidence["wheel_sha256"],
        "worker_sha256": evidence["worker_final_sha256"],
    }
    (staging / "share/popcircles/standalone-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    archive_path = build / f"popcircles-candidate-{triple}.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        for path in sorted(staging.rglob("*")):
            archive.add(path, arcname=path.relative_to(staging).as_posix(), recursive=False)
    with tempfile.TemporaryDirectory(prefix="popcircles candidate \u2603 ") as temporary:
        extracted = Path(temporary)
        with tarfile.open(archive_path, "r:gz") as source:
            source.extractall(extracted, filter="data")
        executable = extracted / "bin/popcircles"
        env = {
            "PATH": str(extracted / "empty-path"),
            "HOME": str(extracted / "home"),
            "XDG_DATA_HOME": str(extracted / "data"),
        }
        (extracted / "empty-path").mkdir()
        (extracted / "home").mkdir()
        started = time.perf_counter()
        version = subprocess.run(
            [executable, "--version"],
            cwd=extracted,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        if version != evidence["worker_version"]:
            refuse("candidate launcher returned an unexpected version from an unrelated cwd")
        run_frozen(
            [str(executable), "distance", "48", "11", "40", "-74"],
            profile=extracted / "deny network.sb",
            root=extracted,
            environment=env,
            cwd=extracted,
        )
    with tarfile.open(archive_path, "r:gz") as source:
        members = source.getmembers()
        names = {member.name for member in members}
        required = {
            "bin/popcircles",
            "libexec/python/bin/python3.14",
            "share/popcircles/standalone-manifest.json",
            *(f"share/popcircles/data/{relative}" for relative in SUPPORT_FILES),
            "share/popcircles/licenses/PopCircles.txt",
            "share/popcircles/licenses/Python-Build-Standalone.txt",
        }
        if not required <= names:
            refuse("candidate archive inventory is missing the launcher or bundled interpreter")
        packaged_workers = [
            member
            for member in members
            if member.isfile() and member.name.endswith("population_circles/_native/popcircles")
        ]
        if len(packaged_workers) != 1:
            refuse("candidate archive does not contain one installed wheel worker")
        packaged_worker = source.extractfile(packaged_workers[0])
        packaged_worker_digest = (
            hashlib.sha256(packaged_worker.read()).hexdigest() if packaged_worker else None
        )
        if packaged_worker_digest != evidence["worker_final_sha256"]:
            refuse("candidate archive worker differs from the verified wheel worker")
        if not any(member.name == "bin/popcircles" and member.mode & 0o111 for member in members):
            refuse("candidate archive launcher is not executable")
        expanded_bytes = sum(member.size for member in members if member.isfile())
    baseline_bytes = baseline_archive.stat().st_size
    with tarfile.open(baseline_archive, "r:gz") as source:
        baseline_expanded_bytes = sum(
            member.size for member in source.getmembers() if member.isfile()
        )
    with tempfile.TemporaryDirectory(prefix="popcircles-baseline-smoke-") as temporary:
        extracted = Path(temporary)
        with tarfile.open(baseline_archive, "r:gz") as source:
            source.extractall(extracted, filter="data")
        runtime = extracted / "bin/popcircles"
        started = time.perf_counter()
        subprocess.run(
            [runtime, "--version"],
            cwd=extracted,
            env={"PATH": ""},
            check=True,
            capture_output=True,
        )
        baseline_cold_start_ms = round((time.perf_counter() - started) * 1000, 2)
    archive_evidence = build / f"popcircles-candidate-{triple}.json"
    archive_evidence.write_text(
        json.dumps(
            {
                **manifest,
                "archive_sha256": digest(archive_path),
                "archive_bytes": archive_path.stat().st_size,
                "expanded_bytes": expanded_bytes,
                "cold_start_ms": elapsed_ms,
                "baseline_archive_bytes": baseline_bytes,
                "baseline_expanded_bytes": baseline_expanded_bytes,
                "baseline_cold_start_ms": baseline_cold_start_ms,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return archive_path, archive_evidence


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the standalone archive candidate")
    parser.add_argument("--triple", required=True, choices=tuple(PBS))
    parser.add_argument("--wheel-directory", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--baseline-archive", required=True, type=Path)
    args = parser.parse_args(arguments)
    try:
        archive, evidence = package(
            args.triple, args.wheel_directory, args.evidence, args.baseline_archive
        )
    except (
        OSError,
        StandaloneError,
        subprocess.CalledProcessError,
        tarfile.TarError,
        zipfile.BadZipFile,
        KeyError,
        ValueError,
    ) as error:
        print(f"standalone candidate failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"archive": str(archive), "evidence": str(evidence)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
