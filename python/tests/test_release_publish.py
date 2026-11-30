import json
import subprocess
from pathlib import Path

import pytest

import repo_tools.release.publish as rp
import repo_tools.release.trust as rt

COMMIT = "a" * 40
VERSION = "0.4.0"


@pytest.fixture
def preflight_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[tuple[str, ...]], Path]:
    notes = tmp_path / "notes.md"
    notes.write_text("Compatibility notes\n", encoding="utf-8")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent.sock"))
    monkeypatch.setattr(Path, "is_socket", lambda _: True)
    monkeypatch.setattr(rp.shutil, "which", lambda _: "/usr/bin/fake")
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        stdout = {
            ("cargo", "metadata", "--format-version", "1", "--no-deps"): json.dumps(
                {"packages": [{"name": "popcircles-cli", "version": VERSION}]}
            ),
            ("git", "rev-parse", "--abbrev-ref", "HEAD"): "main",
            ("git", "status", "--porcelain", "--untracked-files=all"): "",
            ("git", "rev-parse", "HEAD"): COMMIT,
            ("git", "rev-parse", "origin/main"): COMMIT,
            ("git", "ls-remote", "origin", "refs/tags/v0.4.0"): "",
        }.get(arguments, "")
        returncode = 1 if arguments[:3] == ("git", "show-ref", "--verify") else 0
        return subprocess.CompletedProcess(arguments, returncode, stdout, "")

    monkeypatch.setattr(rp, "run", run)
    monkeypatch.setattr(rt, "require_absent", lambda *_: None)
    return calls, notes


def test_valid_preflight_only_performs_read_only_lookups(
    preflight_state: tuple[list[tuple[str, ...]], Path], capsys: pytest.CaptureFixture[str]
) -> None:
    calls, notes = preflight_state
    assert (
        rp.main(
            [
                "--tag",
                "v0.4.0",
                "--notes-file",
                str(notes),
                "--verified-email",
                "maintainer@example.test",
                "--key-item",
                "PopCircles Release SSH Key",
            ]
        )
        == 0
    )
    assert "release preflight passed for v0.4.0" in capsys.readouterr().out
    assert not any(command[:2] in (("git", "tag"), ("git", "push")) for command in calls)
    assert not any(command[:2] == ("gh", "release") for command in calls)


@pytest.mark.parametrize("tag", ["0.4.0", "v00.4.0", "v0.4", "v0.4.0-rc.1"])
def test_invalid_tag_is_refused_before_external_calls(
    preflight_state: tuple[list[tuple[str, ...]], Path], tag: str
) -> None:
    calls, notes = preflight_state
    with pytest.raises(rp.ReleasePublishError, match="tag must"):
        rp.preflight(tag, notes, "maintainer@example.test", "SSH key")
    assert calls == []


def test_missing_tag_argument_is_required() -> None:
    with pytest.raises(SystemExit):
        rp.main([])


def test_version_mismatch_is_refused_before_git_or_release_lookup(
    preflight_state: tuple[list[tuple[str, ...]], Path],
) -> None:
    calls, notes = preflight_state
    with pytest.raises(rp.ReleasePublishError, match="does not match workspace version"):
        rp.preflight("v0.5.0", notes, "maintainer@example.test", "SSH key")
    assert calls == [("cargo", "metadata", "--format-version", "1", "--no-deps")]


@pytest.mark.parametrize(
    ("email", "item", "socket"),
    [
        ("", "SSH key", "present"),
        ("maintainer@example.test", "", "present"),
        ("maintainer@example.test", "SSH key", "missing"),
    ],
)
def test_missing_email_item_or_socket_is_refused_before_commands(
    preflight_state: tuple[list[tuple[str, ...]], Path],
    monkeypatch: pytest.MonkeyPatch,
    email: str,
    item: str,
    socket: str,
) -> None:
    calls, notes = preflight_state
    if socket == "missing":
        monkeypatch.delenv("SSH_AUTH_SOCK")
    with pytest.raises(rp.ReleasePublishError):
        rp.preflight("v0.4.0", notes, email, item)
    assert calls == []


def test_unreadable_or_empty_notes_are_refused(
    preflight_state: tuple[list[tuple[str, ...]], Path], tmp_path: Path
) -> None:
    calls, _ = preflight_state
    for notes in (Path("/missing/notes.md"), tmp_path / "empty.md"):
        if notes.name == "empty.md":
            notes.write_text("\n", encoding="utf-8")
        with pytest.raises(rp.ReleasePublishError, match="release notes file"):
            rp.preflight("v0.4.0", notes, "maintainer@example.test", "SSH key")
        assert calls == []


@pytest.mark.parametrize("existing", ["local", "remote"])
def test_existing_local_or_remote_tag_is_refused(
    preflight_state: tuple[list[tuple[str, ...]], Path],
    monkeypatch: pytest.MonkeyPatch,
    existing: str,
) -> None:
    calls, notes = preflight_state
    original = rp.run

    def existing_tag(*arguments: str) -> subprocess.CompletedProcess[str]:
        if existing == "local" and arguments[:3] == ("git", "show-ref", "--verify"):
            calls.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if existing == "remote" and arguments[:2] == ("git", "ls-remote"):
            calls.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, COMMIT, "")
        return original(*arguments)

    monkeypatch.setattr(rp, "run", existing_tag)
    error = "local tag" if existing == "local" else "origin tag"
    with pytest.raises(rp.ReleasePublishError, match=error):
        rp.preflight("v0.4.0", notes, "maintainer@example.test", "SSH key")


def test_existing_release_is_refused_without_tag_mutation(
    preflight_state: tuple[list[tuple[str, ...]], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls, notes = preflight_state

    def existing_release(*_: object) -> None:
        message = "release v0.4.0 already exists, including drafts"
        raise rt.TrustError(message)

    monkeypatch.setattr(rt, "require_absent", existing_release)
    with pytest.raises(rp.ReleasePublishError, match="already exists"):
        rp.preflight("v0.4.0", notes, "maintainer@example.test", "SSH key")
    assert not any(command[:2] == ("git", "tag") for command in calls)
