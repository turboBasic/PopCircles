import hashlib
import platform
import subprocess
import zipfile
from pathlib import Path

import pytest

from repo_tools.private_runtime_smoke import SMOKE_DISTANCE_ARGS
from repo_tools.release import wheel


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
    ("system", "target"),
    [("Darwin", "aarch64-apple-darwin"), ("Linux", "x86_64-unknown-linux-gnu")],
)
def test_wheel_public_commands_use_network_isolated_smoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str, target: str
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.4.2"\n', encoding="utf-8")
    monkeypatch.setattr(wheel, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(platform, "system", lambda: system)
    frozen_calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run_frozen(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        frozen_calls.append((command, kwargs))
        output = "popcircles 0.4.2\n" if command[-1] == "--version" else '{"document":"distance"}'
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(wheel, "run_frozen", fake_run_frozen)

    interpreter = tmp_path / "mise-python" / "bin" / "python3.14"

    def fake_subprocess_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["uv", "venv"]:
            environment = Path(command[-1])
            (environment / "bin").mkdir(parents=True)
            interpreter.parent.mkdir(parents=True)
            interpreter.touch()
            (environment / "bin/python").symlink_to(interpreter)
            (environment / "bin/popcircles").touch()
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    wheel.smoke_install(tmp_path / "exact-wheel.whl", target)

    assert [call[0][1:] for call in frozen_calls] == [
        ["--version"],
        list(SMOKE_DISTANCE_ARGS),
    ]
    assert all(call[1]["capture_output"] is True for call in frozen_calls)
    assert all(call[1]["cwd"] == call[1]["root"] for call in frozen_calls)
    environment = wheel.REPO_ROOT / "build/wheel-smoke" / target
    assert all(
        call[1]["read_only_mounts"] == (environment, interpreter.parent.parent)
        for call in frozen_calls
    )
