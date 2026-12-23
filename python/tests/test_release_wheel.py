import hashlib
import zipfile
from pathlib import Path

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
