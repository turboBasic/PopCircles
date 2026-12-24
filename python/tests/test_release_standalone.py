import hashlib
import json
import platform
from pathlib import Path

import pytest

from repo_tools import private_runtime_smoke
from repo_tools.release import standalone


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
        standalone.package(native_target, wheel_directory, evidence, tmp_path / "baseline.tar.gz")

    assert hashlib.sha256(wheel.read_bytes()).hexdigest() != "0" * 64


def test_linux_candidate_smoke_uses_host_expat_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def capture(command: list[str], **_: object) -> None:
        commands.append(command)

    def find_docker(_: str) -> str:
        return "/usr/bin/docker"

    monkeypatch.setattr("repo_tools.private_runtime_smoke.platform.system", lambda: "Linux")
    monkeypatch.setattr("repo_tools.private_runtime_smoke.shutil.which", find_docker)
    monkeypatch.setattr("repo_tools.private_runtime_smoke.subprocess.run", capture)
    executable = tmp_path / "bin/popcircles"
    executable.parent.mkdir()
    executable.touch()

    private_runtime_smoke.run_frozen(
        [str(executable), "--version"],
        profile=tmp_path / "deny network.sb",
        root=tmp_path,
        environment={},
    )

    smoke_command = commands[1]
    assert "--network=none" in smoke_command
    assert (
        "/usr/lib/x86_64-linux-gnu/libexpat.so.1:/usr/lib/x86_64-linux-gnu/libexpat.so.1:ro"
        in smoke_command
    )
