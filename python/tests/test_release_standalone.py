import hashlib
import json
import platform
from pathlib import Path

import pytest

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
