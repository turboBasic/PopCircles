# pyright: reportPrivateUsage=false

import hashlib
import json
import platform
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
from typing import Never

import pytest

from population_circles.infrastructure.geodata.data_config import country_boundary_dataset_key
from population_circles.infrastructure.geodata.dataset_registry import load as load_registry
from repo_tools.release import homebrew, package_smoke, standalone


def test_pbs_pins_both_documented_native_targets() -> None:
    assert standalone.PBS == {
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


def test_candidate_requires_the_exact_wheel_that_passed_verification(tmp_path: Path) -> None:
    native_target = {
        ("Darwin", "arm64"): "aarch64-apple-darwin",
        ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    }[(platform.system(), platform.machine())]
    wheel_directory = tmp_path / "wheels"
    wheel_directory.mkdir()
    wheel = wheel_directory / "popcircles.whl"
    wheel.write_bytes(b"final wheel bytes")
    evidence = tmp_path / "wheel-evidence.json"
    evidence.write_text(json.dumps({"wheel_sha256": "0" * 64}), encoding="utf-8")

    with pytest.raises(
        standalone.StandaloneError, match="differs from the verified wheel evidence"
    ):
        standalone.package(native_target, wheel_directory, evidence)

    assert hashlib.sha256(wheel.read_bytes()).hexdigest() != "0" * 64


def test_linux_candidate_smoke_uses_host_expat_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def capture(command: list[str], **_: object) -> None:
        commands.append(command)

    def find_docker(_: str) -> str:
        return "/usr/bin/docker"

    monkeypatch.setattr("repo_tools.release.package_smoke.platform.system", lambda: "Linux")
    monkeypatch.setattr("repo_tools.release.package_smoke.shutil.which", find_docker)
    monkeypatch.setattr("repo_tools.release.package_smoke.subprocess.run", capture)
    executable = tmp_path / "bin/popcircles"
    executable.parent.mkdir()
    executable.touch()

    package_smoke.run_frozen(
        [str(executable), "--version"],
        profile=tmp_path / "deny network.sb",
        root=tmp_path,
        environment={},
        read_only_mounts=(executable.parent,),
    )

    smoke_command = commands[1]
    assert "--network=none" in smoke_command
    assert f"{executable.parent}:{executable.parent}:ro" in smoke_command
    assert (
        "/usr/lib/x86_64-linux-gnu/libexpat.so.1:/usr/lib/x86_64-linux-gnu/libexpat.so.1:ro"
        in smoke_command
    )


def test_candidate_prefix_snapshot_tracks_bytes_modes_and_inventory(tmp_path: Path) -> None:
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    resource = prefix / "resource"
    resource.write_bytes(b"first")
    before = package_smoke.prefix_snapshot(prefix)

    resource.write_bytes(b"second")
    after_content_change = package_smoke.prefix_snapshot(prefix)
    assert before != after_content_change

    package_smoke.make_prefix_read_only(prefix)
    read_only = package_smoke.prefix_snapshot(prefix)
    assert read_only != after_content_change
    assert not resource.stat().st_mode & 0o222


@pytest.mark.parametrize("formula_state", ["installed", "absent"])
def test_homebrew_cleanup_uninstalls_and_checks_before_untap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, formula_state: str
) -> None:
    installed = formula_state == "installed"
    tap_root = tmp_path / "temporary tap"
    tap_root.mkdir()
    formula_installed = installed
    operations: list[str] = []

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        nonlocal formula_installed
        operation = command[1]
        operations.append(operation)
        if operation == "uninstall":
            formula_installed = False
            return subprocess.CompletedProcess(command, 0 if installed else 1)
        if operation == "list":
            return subprocess.CompletedProcess(command, 0 if formula_installed else 1)
        if operation == "untap":
            assert not formula_installed
            tap_root.rmdir()
            return subprocess.CompletedProcess(command, 0)
        pytest.fail(f"unexpected Homebrew operation: {command}")

    monkeypatch.setattr(subprocess, "run", run)
    package_smoke._cleanup_homebrew_candidate(  # noqa: SLF001 — exercise required cleanup ordering
        "/opt/homebrew/bin/brew",
        "codex/popcircles-smoke-test/popcircles-candidate",
        "codex/popcircles-smoke-test",
        tap_root,
        {},
    )

    assert operations == ["uninstall", "list", "untap"]
    assert not tap_root.exists()


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_homebrew_candidate_smoke_requires_brew_only_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    def no_brew(_name: str) -> str | None:
        return None

    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(shutil, "which", no_brew)

    if system == "Darwin":
        with pytest.raises(RuntimeError, match="Homebrew candidate smoke requires brew on macOS"):
            package_smoke._smoke_homebrew_candidate(  # noqa: SLF001 — test required native gate
                tmp_path / "candidate.tar.gz", "a" * 64
            )
    else:
        package_smoke._smoke_homebrew_candidate(  # noqa: SLF001 — Linux has no Homebrew gate
            tmp_path / "candidate.tar.gz", "a" * 64
        )


def test_smoke_release_packages_reuses_exact_wheel_evidence_for_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = tmp_path / "popcircles.whl"
    wheel.write_bytes(b"exact final wheel")
    wheel_evidence = tmp_path / "wheel-evidence.json"
    wheel_evidence.write_text(
        json.dumps(
            {
                "target": "aarch64-apple-darwin",
                "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "wheel_smoke": {
                    "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                    "distance_by_python": {
                        version: {"document": "distance", "result": {"km": 6505.9}}
                        for version in ("3.14.11", "3.15.3")
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    archive = tmp_path / "candidate.tar.gz"
    archive.write_bytes(b"exact candidate archive")
    archive_evidence = tmp_path / "candidate.json"
    archive_evidence.write_text("{}", encoding="utf-8")
    calls: list[tuple[str, object]] = []

    wheel_distance: dict[str, object] = {"document": "distance", "result": {"km": 6505.9}}

    def reject_wheel_install(*_: object, **__: object) -> Never:
        pytest.fail("paired archive smoke must reuse the exact wheel evidence")

    def smoke_archive(
        path: Path,
        evidence: Path,
        verified_wheel: Path,
        *,
        expected_distance: dict[str, object],
    ) -> None:
        calls.append(("archive", (path, evidence, verified_wheel, expected_distance)))

    monkeypatch.setattr("repo_tools.release.wheel._smoke_install", reject_wheel_install)
    monkeypatch.setattr(package_smoke, "smoke_candidate_archive", smoke_archive)

    package_smoke.smoke_release_packages(wheel, wheel_evidence, archive, archive_evidence)

    assert calls == [
        ("archive", (archive, archive_evidence, wheel_evidence.resolve(), wheel_distance)),
    ]


def test_paired_smoke_rejects_different_wheel_and_archive_distance_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel_result: dict[str, object] = {"document": "distance", "result": {"km": 6505.9}}
    archive_result = {"document": "distance", "result": {"km": 6505.8}}

    wheel = tmp_path / "popcircles.whl"
    wheel.write_bytes(b"exact final wheel")
    wheel_hash = hashlib.sha256(wheel.read_bytes()).hexdigest()
    wheel_evidence = tmp_path / "wheel-evidence.json"
    wheel_evidence.write_text(
        json.dumps(
            {
                "target": "aarch64-apple-darwin",
                "wheel_sha256": wheel_hash,
                "worker_final_sha256": "worker-sha256",
                "wheel_smoke": {
                    "wheel_sha256": wheel_hash,
                    "distance_by_python": dict.fromkeys(("3.14.11", "3.15.3"), wheel_result),
                },
            }
        ),
        encoding="utf-8",
    )
    archive = tmp_path / "candidate.tar.gz"
    archive.write_bytes(b"candidate archive")
    archive_evidence = tmp_path / "candidate.json"
    archive_evidence.write_text(
        json.dumps(
            {
                "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "wheel_sha256": wheel_hash,
                "worker_sha256": "worker-sha256",
            }
        ),
        encoding="utf-8",
    )

    def extract_prefix(_archive: Path, root: Path, name: str) -> Path:
        prefix = root / name
        prefix.mkdir()
        (prefix / "share/popcircles").mkdir(parents=True)
        (prefix / "share/popcircles/standalone-manifest.json").write_text(
            json.dumps({"worker_sha256": "worker-sha256"}), encoding="utf-8"
        )
        (prefix / "libexec/python/lib/python3.14/site-packages/population_circles/data").mkdir(
            parents=True
        )
        (
            prefix
            / "libexec/python/lib/python3.14/site-packages/population_circles/data/registry.toml"
        ).touch()
        return prefix

    class Context(package_smoke.SmokeContext):
        pass

    context = Context(
        prefix=tmp_path,
        root=tmp_path,
        support=tmp_path,
        data_root=tmp_path,
        working_directory=tmp_path,
        profile=tmp_path / "profile",
        environment={},
    )

    def run_archive(
        _context: package_smoke.SmokeContext,
        _arguments: list[str],
        *,
        stdout_path: Path,
    ) -> None:
        stdout_path.write_text(json.dumps(archive_result), encoding="utf-8")

    def no_op(*_args: object) -> None:
        pass

    def fixture_context(*_args: object) -> Context:
        return context

    def reject_wheel_install(*_: object, **__: object) -> Never:
        pytest.fail("paired archive smoke must reuse the exact wheel evidence")

    monkeypatch.setattr("repo_tools.release.wheel._smoke_install", reject_wheel_install)
    monkeypatch.setattr(package_smoke, "_extract_moved_prefix", extract_prefix)
    monkeypatch.setattr(package_smoke, "_assert_wheel_payload", no_op)
    monkeypatch.setattr(package_smoke, "_check_pristine_prefix", no_op)
    monkeypatch.setattr(package_smoke, "_fixture_context", fixture_context)
    monkeypatch.setattr(package_smoke, "_smoke_read_only_fixture", no_op)
    monkeypatch.setattr(package_smoke, "_run_archive_cli", run_archive)
    monkeypatch.setattr(package_smoke, "_smoke_homebrew_candidate", no_op)

    with pytest.raises(RuntimeError, match="wheel and candidate archive distance results differ"):
        package_smoke.smoke_release_packages(wheel, wheel_evidence, archive, archive_evidence)


def test_smoke_release_packages_rejects_wheel_evidence_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = tmp_path / "popcircles.whl"
    wheel.write_bytes(b"wheel bytes")
    wheel_evidence = tmp_path / "wheel-evidence.json"
    wheel_evidence.write_text(
        json.dumps({"target": "aarch64-apple-darwin", "wheel_sha256": "0" * 64}),
        encoding="utf-8",
    )

    def reject_smoke_install(*_: object, **__: object) -> Never:
        pytest.fail("mismatched wheel must not run")

    monkeypatch.setattr("repo_tools.release.wheel._smoke_install", reject_smoke_install)

    with pytest.raises(RuntimeError, match="differs from its verified wheel evidence"):
        package_smoke.smoke_release_packages(
            wheel, wheel_evidence, tmp_path / "candidate.tar.gz", tmp_path / "candidate.json"
        )


def test_smoke_release_packages_rejects_distance_evidence_for_another_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = tmp_path / "popcircles.whl"
    wheel.write_bytes(b"exact final wheel")
    wheel_hash = hashlib.sha256(wheel.read_bytes()).hexdigest()
    wheel_evidence = tmp_path / "wheel-evidence.json"
    wheel_evidence.write_text(
        json.dumps(
            {
                "target": "aarch64-apple-darwin",
                "wheel_sha256": wheel_hash,
                "wheel_smoke": {
                    "wheel_sha256": "0" * 64,
                    "distance_by_python": {
                        version: {"document": "distance"} for version in ("3.14.11", "3.15.3")
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    def reject_smoke_install(*_: object, **__: object) -> Never:
        pytest.fail("mismatched wheel distance evidence must be rejected before smoke")

    monkeypatch.setattr("repo_tools.release.wheel._smoke_install", reject_smoke_install)

    with pytest.raises(
        RuntimeError, match="wheel distance evidence differs from its verified wheel"
    ):
        package_smoke.smoke_release_packages(
            wheel, wheel_evidence, tmp_path / "candidate.tar.gz", tmp_path / "candidate.json"
        )


def test_smoke_release_packages_rejects_mismatched_runtime_distance_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel = tmp_path / "popcircles.whl"
    wheel.write_bytes(b"exact final wheel")
    wheel_hash = hashlib.sha256(wheel.read_bytes()).hexdigest()
    wheel_evidence = tmp_path / "wheel-evidence.json"
    wheel_evidence.write_text(
        json.dumps(
            {
                "target": "aarch64-apple-darwin",
                "wheel_sha256": wheel_hash,
                "wheel_smoke": {
                    "wheel_sha256": wheel_hash,
                    "distance_by_python": {
                        "3.14.11": {"document": "distance", "result": {"km": 6505.9}},
                        "3.15.3": {"document": "distance", "result": {"km": 6505.8}},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    def reject_wheel_install(*_: object, **__: object) -> Never:
        pytest.fail("runtime evidence must be rejected before archive smoke")

    monkeypatch.setattr("repo_tools.release.wheel._smoke_install", reject_wheel_install)

    with pytest.raises(
        RuntimeError,
        match="verified wheel returned different results across supported Python versions",
    ):
        package_smoke.smoke_release_packages(
            wheel, wheel_evidence, tmp_path / "candidate.tar.gz", tmp_path / "candidate.json"
        )


def test_macos_dylib_ids_use_rpath_and_keep_loader_relative_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_packages = tmp_path / "libexec/python/lib/python3.14/site-packages"
    dylib = site_packages / "rasterio/.dylibs/libgif.7.2.0.dylib"
    dylib.parent.mkdir(parents=True)
    pbs_dylib = site_packages.parents[2] / "lib/libitcl4.3.9.dylib"
    pbs_dylib.parent.mkdir(parents=True, exist_ok=True)
    dylib.touch()
    pbs_dylib.touch()
    original = "/DLC/rasterio/.dylibs/libgif.7.2.0.dylib"
    original_pbs = pbs_dylib.name
    replacements = {
        str(dylib): "@rpath/libgif.7.2.0.dylib",
        str(pbs_dylib): "@rpath/libitcl4.3.9.dylib",
    }
    dependency = "@loader_path/libgif.7.2.0.dylib"
    current_ids = {str(dylib): original, str(pbs_dylib): original_pbs}
    commands: list[list[str]] = []

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:2] == ["otool", "-D"]:
            path = command[2]
            return subprocess.CompletedProcess(command, 0, f"{path}:\n{current_ids[path]}\n", "")
        if command[0] == "install_name_tool":
            current_ids[command[3]] = command[2]
        if command[0] == "otool" and command[1] == "-L":
            return subprocess.CompletedProcess(
                command,
                0,
                f"{command[2]}:\n\t{current_ids[command[2]]}\n\t{dependency}\n",
                "",
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    standalone._relocate_macos_dylib_ids(  # noqa: SLF001 — test the Mach-O rewrite
        site_packages
    )

    assert current_ids == replacements
    assert [command for command in commands if command[0] == "install_name_tool"] == [
        ["install_name_tool", "-id", replacements[str(pbs_dylib)], str(pbs_dylib)],
        ["install_name_tool", "-id", replacements[str(dylib)], str(dylib)],
    ]
    assert all(
        command[:4] == ["codesign", "--force", "--sign", "-"]
        for command in commands
        if command[0] == "codesign"
    )
    assert not any(command[:2] == ["install_name_tool", "-change"] for command in commands)


def test_candidate_homebrew_formula_preserves_rpath_like_release_formula(tmp_path: Path) -> None:
    candidate_formula = package_smoke._candidate_homebrew_formula(  # noqa: SLF001
        tmp_path / "candidate.tar.gz", "a" * 64
    )
    release_formula = homebrew.formula("0.4.2", "a" * 64, "b" * 64)

    assert "  preserve_rpath\n" in candidate_formula
    assert "  preserve_rpath\n" in release_formula


def test_archive_cli_requires_candidate_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "archive.tar.gz"
    evidence = tmp_path / "candidate.json"
    calls: list[tuple[Path, Path | None, Path | None]] = []

    def candidate_smoke(
        path: Path, archive_evidence: Path | None = None, wheel_evidence: Path | None = None
    ) -> None:
        calls.append((path, archive_evidence, wheel_evidence))

    monkeypatch.setattr("sys.argv", ["package-smoke", "--archive", str(archive)])
    monkeypatch.setattr(package_smoke, "smoke_candidate_archive", candidate_smoke)
    with pytest.raises(RuntimeError, match="supply exact wheel and archive evidence"):
        package_smoke.main()

    monkeypatch.setattr(
        "sys.argv",
        ["package-smoke", "--archive", str(archive), "--archive-evidence", str(evidence)],
    )
    package_smoke.main()

    assert calls == [(archive, evidence, None)]


def test_package_smoke_module_entry_point_dispatches_cli() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "repo_tools.release.package_smoke", "--help"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "--wheel-evidence" in result.stdout


def test_package_smoke_root_resolves_checkout_root() -> None:
    assert Path(__file__).resolve().parents[2] == package_smoke._ROOT  # noqa: SLF001


def test_staged_package_smoke_fixture_registry_matches_path_and_config(tmp_path: Path) -> None:
    support_root = tmp_path / "support"
    package_smoke._stage_support(  # noqa: SLF001 — validate generated smoke fixture config
        support_root,
        json.dumps(package_smoke._FIXTURE),  # noqa: SLF001 — use release fixture
    )

    registry = load_registry(support_root)
    assert all(
        PurePosixPath(dataset.path).stem == key for key, dataset in registry.datasets.items()
    )
    config = tomllib.loads((support_root / "data/config.toml").read_text(encoding="utf-8"))
    defaults = config["defaults"]
    combination = config["combinations"][defaults["country_combination"]]
    assert combination["boundary_source"] == f"dataset:{country_boundary_dataset_key(support_root)}"
    assert combination["population_source"] == f"dataset:{defaults['population_dataset']}"
    assert defaults["population_dataset"] in registry.datasets
