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

    def verify_bundle(_repo: str, _directory: Path, _bundle: Path, _tag: str, _commit: str) -> None:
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
    assert "/releases/download/v1.2.3/popcircles-aarch64-apple-darwin.tar.gz" in first
    assert "/releases/download/v1.2.3/popcircles-x86_64-unknown-linux-gnu.tar.gz" in first
    assert "  preserve_rpath\n" in first
    assert path.stat().st_mode & 0o777 == FORMULA_MODE
    assert hashlib.sha256(b"popcircles-aarch64-apple-darwin.tar.gz").hexdigest() in first
    assert hashlib.sha256(b"popcircles-x86_64-unknown-linux-gnu.tar.gz").hexdigest() in first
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
