import hashlib
import json
import platform
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import cast

import pytest

from repo_tools.release import wheel
from repo_tools.release.package_smoke import SMOKE_DISTANCE_ARGS


def test_stages_the_exact_final_wheel_worker_for_the_archive(tmp_path: Path) -> None:
    payload = b"final repaired worker"
    wheel_file = tmp_path / "popcircles.whl"
    with zipfile.ZipFile(wheel_file, "w") as archive:
        archive.writestr(wheel.WORKER_PATH, payload)
    destination = tmp_path / "release" / "popcircles"
    destination.parent.mkdir()
    destination.write_bytes(b"stale worker")
    expected = hashlib.sha256(payload).hexdigest()

    actual = wheel.stage_archive_worker(wheel_file, destination, expected)

    assert actual == expected
    assert destination.read_bytes() == payload
    assert destination.stat().st_mode & 0o111


def test_keeps_an_already_matching_archive_worker_in_place(tmp_path: Path) -> None:
    payload = b"final repaired worker"
    wheel_file = tmp_path / "popcircles.whl"
    with zipfile.ZipFile(wheel_file, "w") as archive:
        archive.writestr(wheel.WORKER_PATH, payload)
    destination = tmp_path / "popcircles"
    destination.write_bytes(payload)
    destination.chmod(0o555)
    expected = hashlib.sha256(payload).hexdigest()

    actual = wheel.stage_archive_worker(wheel_file, destination, expected)

    assert actual == expected
    assert destination.read_bytes() == payload
    assert destination.stat().st_mode & 0o222 == 0


@pytest.mark.parametrize(
    ("system", "target", "prefix_change"),
    [
        ("Darwin", "aarch64-apple-darwin", "unchanged"),
        ("Linux", "x86_64-unknown-linux-gnu", "unchanged"),
        ("Darwin", "aarch64-apple-darwin", "mutated"),
    ],
)
def test_wheel_public_commands_use_network_isolated_smoke(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    system: str,
    target: str,
    prefix_change: str,
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.4.2"\n', encoding="utf-8")
    monkeypatch.setattr(wheel, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(platform, "system", lambda: system)
    frozen_calls: list[tuple[list[str], dict[str, object]]] = []
    environments: list[dict[str, str]] = []

    def fake_run_frozen(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        frozen_calls.append((command, kwargs))
        environments.append(cast(dict[str, str], kwargs["environment"]))
        if prefix_change == "mutated" and len(frozen_calls) == 1:
            environment = cast(tuple[Path, ...], kwargs["read_only_mounts"])[0]
            generated = environment / "lib/generated.pyc"
            generated.parent.mkdir()
            generated.write_bytes(b"unexpected bytecode")
        output = "popcircles 0.4.2\n" if command[-1] == "--version" else '{"document":"distance"}'
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(wheel, "run_frozen", fake_run_frozen)

    interpreter = tmp_path / "mise-python" / "bin" / "python"
    wheel_installs: list[Path] = []

    def fake_subprocess_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["uv", "venv"]:
            environment = Path(command[-1])
            (environment / "bin").mkdir(parents=True)
            interpreter.parent.mkdir(parents=True, exist_ok=True)
            interpreter.touch()
            (environment / "bin/python").symlink_to(interpreter)
            (environment / "bin/popcircles").touch()
        elif command[:3] == ["uv", "pip", "install"]:
            wheel_installs.append(Path(command[4]))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    if prefix_change == "mutated":
        with pytest.raises(
            RuntimeError, match="installed wheel prefix changed during public command smoke"
        ):
            wheel.smoke_install(tmp_path / "exact-wheel.whl", target)
    else:
        assert wheel.smoke_install(tmp_path / "exact-wheel.whl", target) == {"document": "distance"}

    expected_calls = [
        ["--version"],
        list(SMOKE_DISTANCE_ARGS),
    ]
    if prefix_change == "unchanged":
        expected_calls *= len(wheel.PYTHON_VERSIONS)
    assert [call[0][1:] for call in frozen_calls] == expected_calls
    assert all(call[1]["capture_output"] is True for call in frozen_calls)
    assert all(call[1]["cwd"] == call[1]["root"] for call in frozen_calls)
    assert all(env["PYTHONDONTWRITEBYTECODE"] == "1" for env in environments)
    versions = wheel.PYTHON_VERSIONS if prefix_change == "unchanged" else wheel.PYTHON_VERSIONS[:1]
    expected_environments = tuple(
        wheel.REPO_ROOT / "build/wheel-smoke" / target / version
        for version in versions
        for _ in range(2)
    )
    mounts = tuple(cast(tuple[Path, ...], call[1]["read_only_mounts"]) for call in frozen_calls)
    assert tuple(mount[0] for mount in mounts) == expected_environments
    assert all(mount[1] == interpreter.parent.parent for mount in mounts)
    assert tuple(path.parents[1].name for path in wheel_installs) == versions


def test_wheel_evidence_binds_each_runtime_result_to_the_exact_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheel_directory = tmp_path / "wheels"
    wheel_directory.mkdir()
    wheel_file = wheel_directory / "popcircles.whl"
    wheel_file.write_bytes(b"exact final wheel")
    worker = tmp_path / "worker"
    worker.write_bytes(b"worker")
    evidence_path = tmp_path / "wheel-evidence.json"
    results: dict[str, dict[str, object]] = {
        version: {"document": "distance", "python": version} for version in wheel.PYTHON_VERSIONS
    }
    inspected: list[tuple[Path, str]] = []
    installed: list[tuple[Path, str]] = []
    staged: list[tuple[Path, str]] = []
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "wheel",
            "--wheel-dir",
            str(wheel_directory),
            "--worker",
            str(worker),
            "--archive-worker",
            str(tmp_path / "archive-worker"),
            "--target",
            "aarch64-apple-darwin",
            "--evidence",
            str(evidence_path),
        ],
    )

    def inspect_wheel(path: Path, _worker: Path, _target: str) -> dict[str, object]:
        inspected.append((path, hashlib.sha256(path.read_bytes()).hexdigest()))
        return {
            "target": "aarch64-apple-darwin",
            "wheel": path.name,
            "wheel_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "worker_final_sha256": "worker-sha256",
        }

    monkeypatch.setattr(wheel, "inspect_wheel", inspect_wheel)

    def smoke_install_results(path: Path, _target: str) -> dict[str, dict[str, object]]:
        installed.append((path, hashlib.sha256(path.read_bytes()).hexdigest()))
        return results

    def stage_archive_worker(path: Path, *_: object) -> str:
        staged.append((path, hashlib.sha256(path.read_bytes()).hexdigest()))
        return "worker-sha256"

    monkeypatch.setattr(wheel, "_smoke_install_results", smoke_install_results)
    monkeypatch.setattr(wheel, "stage_archive_worker", stage_archive_worker)

    assert wheel.main() == 0

    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    wheel_hash = hashlib.sha256(wheel_file.read_bytes()).hexdigest()
    assert evidence["wheel_smoke"] == {
        "wheel_sha256": wheel_hash,
        "distance_by_python": results,
    }
    assert inspected == installed == staged
    assert inspected[0][0] != wheel_file
    assert inspected[0][1] == hashlib.sha256(wheel_file.read_bytes()).hexdigest()
    assert not inspected[0][0].exists()
