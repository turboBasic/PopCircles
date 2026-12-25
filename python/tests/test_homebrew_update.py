import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

import repo_tools.release.homebrew as hb
from repo_tools.release import trust

TAG = "v1.2.3"
COMMIT = "a" * 40
TAG_OBJECT = "b" * 40
EXPECTED_FORMULA_GENERATIONS = 2
FORMULA_MODE = 0o644


def release_assets(directory: Path, *, corrupt: str | None = None) -> None:
    for name in trust.payload_names():
        if name.endswith(".sha256"):
            continue
        payload = directory / name
        payload.write_bytes(name.encode())
        digest = "0" * 64 if name == corrupt else hashlib.sha256(payload.read_bytes()).hexdigest()
        (directory / f"{name}.sha256").write_text(f"{digest}  {name}\n", encoding="utf-8")
    wheels = directory.parent / "wheel-input"
    candidates = directory.parent / "candidate-input"
    worker = "d" * 64
    for target in trust.TRIPLES:
        wheel_dir = wheels / f"popcircles-wheel-{target}"
        candidate_dir = candidates / f"popcircles-standalone-candidate-{target}"
        (wheel_dir / "wheels").mkdir(parents=True, exist_ok=True)
        (wheel_dir / "wheel-evidence").mkdir(parents=True, exist_ok=True)
        candidate_dir.mkdir(parents=True, exist_ok=True)
        wheel = wheel_dir / "wheels" / trust.wheel_name("1.2.3", target)
        wheel.write_bytes(f"wheel-{target}".encode())
        archive = candidate_dir / trust.candidate_name(target)
        archive.write_bytes(f"candidate-{target}".encode())
        wheel_sha = hashlib.sha256(wheel.read_bytes()).hexdigest()
        archive_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        (wheel_dir / "wheel-evidence" / f"{target}.json").write_text(
            json.dumps(
                {
                    "target": target,
                    "wheel_sha256": wheel_sha,
                    "worker_final_sha256": worker,
                    "archive_worker_sha256": worker,
                    "worker_version": "popcircles 1.2.3",
                }
            ),
            encoding="utf-8",
        )
        (candidate_dir / f"popcircles-candidate-{target}.json").write_text(
            json.dumps(
                {
                    "target": target,
                    "wheel_sha256": wheel_sha,
                    "worker_sha256": worker,
                    "archive_sha256": archive_sha,
                }
            ),
            encoding="utf-8",
        )
    trust.create_candidate_manifest(
        trust.CandidateInputs(
            directory, wheels, candidates, trust.ReleaseIdentity(TAG, COMMIT, 900)
        )
    )
    (directory / trust.BUNDLE).write_text("{}\n", encoding="utf-8")


def tap_directory(tmp_path: Path) -> Path:
    tap = tmp_path / "homebrew-popcircles"
    (tap / ".git").mkdir(parents=True)
    (tap / "Formula").mkdir()
    return tap


def install_fake_release(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    draft: bool = False,
    missing: bool = False,
    corrupt: str | None = None,
) -> list[tuple[str, ...]]:
    assets = tmp_path / "assets"
    assets.mkdir()
    release_assets(assets, corrupt=corrupt)
    commands: list[tuple[str, ...]] = []

    def run(*arguments: str) -> str:
        commands.append(arguments)
        if arguments[:3] == ("gh", "release", "view"):
            if missing:
                message = "gh failed: release not found"
                raise hb.HomebrewUpdateError(message)
            return json.dumps({"tagName": TAG, "isDraft": draft})
        if arguments[:2] == ("git", "ls-remote"):
            return f"{TAG_OBJECT}\trefs/tags/{TAG}\n{COMMIT}\trefs/tags/{TAG}^{{}}\n"
        if arguments[:3] == ("gh", "release", "download"):
            destination = Path(arguments[arguments.index("--dir") + 1])
            for source in assets.iterdir():
                shutil.copyfile(source, destination / source.name)
            return ""
        message = f"unexpected command: {arguments}"
        raise AssertionError(message)

    monkeypatch.setattr(hb, "run", run)

    def authorize_tag(
        _repo: str, _tag: str, _commit: str, *, require_absent_release: bool = True
    ) -> None:
        assert not require_absent_release

    def verify_bundle(
        _repo: str, _directory: Path, _bundle: Path, _identity: trust.ReleaseIdentity
    ) -> None:
        return None

    monkeypatch.setattr(trust, "authorize_tag", authorize_tag)
    monkeypatch.setattr(trust, "verify_bundle", verify_bundle)
    return commands


def test_published_release_stages_reproducible_formula(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = install_fake_release(monkeypatch, tmp_path)
    tap = tap_directory(tmp_path)
    path = hb.stage_formula(TAG, tap)
    first = path.read_text(encoding="utf-8")
    hb.stage_formula(TAG, tap)

    assert path == tap / "Formula/popcircles.rb"
    assert path.read_text(encoding="utf-8") == first
    assert "/releases/download/v1.2.3/" in first
    assert "popcircles-candidate-aarch64-apple-darwin.tar.gz" in first
    assert "popcircles-candidate-x86_64-unknown-linux-gnu.tar.gz" in first
    assert "  preserve_rpath\n" in first
    assert path.stat().st_mode & 0o777 == FORMULA_MODE
    assert hashlib.sha256(b"candidate-aarch64-apple-darwin").hexdigest() in first
    assert hashlib.sha256(b"candidate-x86_64-unknown-linux-gnu").hexdigest() in first
    assert "bottle do" not in first
    assert (
        sum(command[:3] == ("gh", "release", "view") for command in commands)
        == EXPECTED_FORMULA_GENERATIONS
    )
    assert any(command[:3] == ("gh", "release", "download") for command in commands)


def test_draft_release_does_not_change_existing_formula(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = install_fake_release(monkeypatch, tmp_path, draft=True)
    tap = tap_directory(tmp_path)
    formula_path = tap / "Formula/popcircles.rb"
    formula_path.write_text("existing formula\n", encoding="utf-8")

    with pytest.raises(hb.HomebrewUpdateError, match="draft"):
        hb.stage_formula(TAG, tap)

    assert formula_path.read_text(encoding="utf-8") == "existing formula\n"
    assert len(commands) == 1


def test_checksum_mismatch_does_not_change_existing_formula(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_release(
        monkeypatch,
        tmp_path,
        corrupt="popcircles-aarch64-apple-darwin.tar.gz",
    )
    tap = tap_directory(tmp_path)
    formula_path = tap / "Formula/popcircles.rb"
    formula_path.write_text("existing formula\n", encoding="utf-8")

    with pytest.raises(trust.TrustError, match="checksum mismatch"):
        hb.stage_formula(TAG, tap)

    assert formula_path.read_text(encoding="utf-8") == "existing formula\n"


def test_provenance_failure_does_not_change_existing_formula(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_release(monkeypatch, tmp_path)
    tap = tap_directory(tmp_path)
    formula_path = tap / "Formula/popcircles.rb"
    formula_path.write_text("existing formula\n", encoding="utf-8")

    def refuse_verification(*_args: object, **_kwargs: object) -> None:
        message = "attestation mismatch"
        raise trust.TrustError(message)

    monkeypatch.setattr(trust, "verify_bundle", refuse_verification)
    with pytest.raises(trust.TrustError, match="attestation mismatch"):
        hb.stage_formula(TAG, tap)

    assert formula_path.read_text(encoding="utf-8") == "existing formula\n"


def test_missing_release_does_not_change_existing_formula(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = install_fake_release(monkeypatch, tmp_path, missing=True)
    tap = tap_directory(tmp_path)
    formula_path = tap / "Formula/popcircles.rb"
    formula_path.write_text("existing formula\n", encoding="utf-8")

    with pytest.raises(hb.HomebrewUpdateError, match="release not found"):
        hb.stage_formula(TAG, tap)

    assert formula_path.read_text(encoding="utf-8") == "existing formula\n"
    assert len(commands) == 1


def test_non_semver_release_tag_is_rejected_before_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = install_fake_release(monkeypatch, tmp_path)
    tap = tap_directory(tmp_path)

    with pytest.raises(hb.HomebrewUpdateError, match=re.escape("stable vMAJOR.MINOR.PATCH")):
        hb.stage_formula("v1.2.3-rc.1", tap)

    assert commands == []
