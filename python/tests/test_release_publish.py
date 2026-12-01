import base64
import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Never

import pytest

import repo_tools.release.publish as rp
import repo_tools.release.trust as rt

COMMIT = "a" * 40
VERSION = "0.4.0"
KEY_DATA = base64.b64encode(b"fixture").decode()
RUN_ID = 501
RUN_URL = f"https://github.com/{rp.REPOSITORY}/actions/runs/{RUN_ID}"


def fake_socket(_: Path) -> bool:
    return True


def ignore_release(*_args: str) -> None:
    return None


def ignore_tag(*_args: str) -> None:
    return None


def fail_unexpected(arguments: tuple[str, ...]) -> Never:
    raise AssertionError(arguments)


def required_workflow_jobs() -> list[dict[str, str]]:
    jobs = [
        {"name": name, "status": "completed", "conclusion": "success", "url": RUN_URL}
        for name in ("authorize", "gate", "attest", "publish")
    ]
    for triple, runner in (
        ("aarch64-apple-darwin", "macos-15"),
        ("x86_64-unknown-linux-gnu", "ubuntu-24.04"),
    ):
        jobs.extend(
            {
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "url": RUN_URL,
            }
            for name in (
                f"build / Private Python runtime ({triple})",
                f"build / build ({runner}, {triple})",
                f"build / assemble ({runner}, {triple})",
            )
        )
    return jobs


def workflow_run_payload(
    *, status: str, conclusion: str | None, jobs: list[dict[str, str]]
) -> dict[str, object]:
    return {
        "databaseId": RUN_ID,
        "headBranch": "v0.4.0",
        "headSha": COMMIT,
        "status": status,
        "conclusion": conclusion,
        "jobs": jobs,
        "url": RUN_URL,
    }


def listed_run_payload(*, tag: str = "v0.4.0", sha: str = COMMIT) -> dict[str, object]:
    return {
        "databaseId": RUN_ID,
        "headBranch": tag,
        "headSha": sha,
        "status": "queued",
        "conclusion": None,
        "url": RUN_URL,
    }


@pytest.fixture
def preflight_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[tuple[str, ...]], Path]:
    notes = tmp_path / "notes.md"
    notes.write_text("Compatibility notes\n", encoding="utf-8")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent.sock"))
    monkeypatch.setattr(Path, "is_socket", fake_socket)

    def fake_which(_: str) -> str:
        return "/usr/bin/fake"

    monkeypatch.setattr(shutil, "which", fake_which)
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        responses: dict[tuple[str, ...], str] = {
            ("cargo", "metadata", "--format-version", "1", "--no-deps"): json.dumps(
                {"packages": [{"name": "popcircles-cli", "version": VERSION}]}
            ),
            ("git", "rev-parse", "--abbrev-ref", "HEAD"): "main",
            ("git", "status", "--porcelain", "--untracked-files=all"): "",
            ("git", "rev-parse", "HEAD"): COMMIT,
            ("git", "rev-parse", "origin/main"): COMMIT,
            ("git", "ls-remote", "origin", "refs/heads/main"): f"{COMMIT}\trefs/heads/main",
            ("git", "ls-remote", "origin", "refs/tags/v0.4.0"): "",
        }
        stdout = responses.get(arguments, "")
        returncode = 1 if arguments[:3] == ("git", "show-ref", "--verify") else 0
        return subprocess.CompletedProcess(arguments, returncode, stdout, "")

    monkeypatch.setattr(rp, "run", run)
    monkeypatch.setattr(rt, "require_absent", ignore_release)
    return calls, notes


def test_valid_preflight_only_performs_read_only_lookups(
    preflight_state: tuple[list[tuple[str, ...]], Path],
) -> None:
    calls, notes = preflight_state
    request = rp.preflight("v0.4.0", notes, "maintainer@example.test", "PopCircles Release SSH Key")
    assert request.commit == COMMIT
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


def test_stale_origin_main_tracking_ref_is_refused(
    preflight_state: tuple[list[tuple[str, ...]], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls, notes = preflight_state
    original = rp.run

    def stale_remote(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments == ("git", "ls-remote", "origin", "refs/heads/main"):
            calls.append(arguments)
            return subprocess.CompletedProcess(arguments, 0, f"{'b' * 40}\trefs/heads/main", "")
        return original(*arguments)

    monkeypatch.setattr(rp, "run", stale_remote)
    with pytest.raises(rp.ReleasePublishError, match="current origin/main"):
        rp.preflight("v0.4.0", notes, "maintainer@example.test", "SSH key")
    assert not any(command[:2] == ("git", "show-ref") for command in calls)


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
        if existing == "remote" and arguments == (
            "git",
            "ls-remote",
            "origin",
            "refs/tags/v0.4.0",
        ):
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


def signed_request(tmp_path: Path) -> rp.Request:
    notes = tmp_path / "notes.md"
    notes.write_text("Compatibility notes\n", encoding="utf-8")
    return rp.Request("v0.4.0", COMMIT, notes, "maintainer@example.test", "Release key", tmp_path)


def test_smoke_precedes_signed_tag_and_only_that_tag_is_pushed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    public = f"ssh-ed25519 {KEY_DATA} test"
    private = "-----BEGIN OPENSSH PRIVATE KEY-----"
    events: list[str] = []
    calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []
    monkeypatch.setattr(Path, "is_socket", fake_socket)
    monkeypatch.setattr(rp, "require_clean_main", lambda: events.append("source") or COMMIT)

    def no_tag(_tag: str) -> None:
        events.append("tag absence")

    def no_release(_repo: str, _tag: str) -> None:
        events.append("release absence")

    monkeypatch.setattr(rp, "require_no_tag", no_tag)
    monkeypatch.setattr(rt, "require_absent", no_release)

    def wait_for_run(tag: str, commit: str) -> rp.WorkflowRun:
        assert tag == "v0.4.0"
        assert commit == COMMIT
        events.append("workflow verified")
        return rp.WorkflowRun.model_validate(
            workflow_run_payload(
                status="completed", conclusion="success", jobs=required_workflow_jobs()
            )
        )

    monkeypatch.setattr(rp, "wait_for_release_run", wait_for_run)
    signed_key = " ".join(public.split(" ", 2)[:2])
    signing_command = (
        "git",
        "-c",
        "gpg.format=ssh",
        "-c",
        f"user.signingkey=key::{signed_key}",
        "-c",
        "user.email=maintainer@example.test",
        "tag",
        "-s",
        "-m",
        "Release v0.4.0",
        "v0.4.0",
        COMMIT,
    )
    responses: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {
        ("mise", "run", "release:smoke"): subprocess.CompletedProcess(
            ["mise"], 0, "smoke complete", ""
        ),
        (
            "op",
            "item",
            "get",
            "Release key",
            "--fields",
            "label=public key",
        ): subprocess.CompletedProcess(["op"], 0, public, ""),
        signing_command: subprocess.CompletedProcess(["git"], 0, "", ""),
        ("git", "cat-file", "-t", "refs/tags/v0.4.0"): subprocess.CompletedProcess(
            ["git"], 0, "tag", ""
        ),
        ("git", "rev-parse", "refs/tags/v0.4.0^{}"): subprocess.CompletedProcess(
            ["git"], 0, COMMIT, ""
        ),
        ("git", "push", "origin", "refs/tags/v0.4.0"): subprocess.CompletedProcess(
            ["git"], 0, "", "remote: warning: bypass allowed"
        ),
    }

    def run(*arguments: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        calls.append((arguments, env))
        if arguments[:2] == ("ssh-keygen", "-l"):
            assert Path(arguments[-1]).read_text(encoding="utf-8").startswith("ssh-ed25519 ")
            events.append("key validation")
            return subprocess.CompletedProcess(arguments, 0, "fingerprint", "")
        if arguments == signing_command:
            events.append("sign tag")
            assert env is not None
            assert env["SSH_AUTH_SOCK"] == str(tmp_path)
            assert env["GIT_COMMITTER_EMAIL"] == "maintainer@example.test"
            assert private not in repr(arguments)
        labels: dict[tuple[str, ...], str] = {
            ("mise", "run", "release:smoke"): "smoke",
            ("op", "item", "get", "Release key", "--fields", "label=public key"): "op public key",
            signing_command: "sign tag",
            ("git", "push", "origin", "refs/tags/v0.4.0"): "push tag",
        }
        if arguments in labels and arguments != signing_command:
            events.append(labels[arguments])
        result = responses.get(arguments)
        if result is None:
            fail_unexpected(arguments)
        return result

    monkeypatch.setattr(rp, "run", run)
    rp.execute(signed_request(tmp_path))
    assert events.index("smoke") < events.index("source") < events.index("op public key")
    assert events.index("smoke") < events.index("sign tag") < events.index("push tag")
    assert events.index("push tag") < events.index("workflow verified")
    assert [arguments for arguments, _ in calls if arguments[:2] == ("git", "push")] == [
        ("git", "push", "origin", "refs/tags/v0.4.0")
    ]
    output = capsys.readouterr()
    assert private not in output.out + output.err


def test_smoke_failure_prevents_key_lookup_and_tag_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 1, "", "smoke failed")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="smoke failed"):
        rp.execute(
            rp.Request(
                "v0.4.0", COMMIT, Path("notes"), "maintainer@example.test", "key", Path("agent")
            )
        )
    assert calls == [("mise", "run", "release:smoke")]


def test_main_change_after_smoke_prevents_key_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(rp, "require_clean_main", lambda: "b" * 40)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if arguments == ("mise", "run", "release:smoke"):
            return subprocess.CompletedProcess(arguments, 0, "", "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="main moved during release smoke"):
        rp.execute(signed_request(tmp_path))
    assert calls == [("mise", "run", "release:smoke")]


@pytest.mark.parametrize("value", ["", "not an SSH key", "-----BEGIN OPENSSH PRIVATE KEY-----"])
def test_missing_or_invalid_public_key_prevents_tag_creation(
    monkeypatch: pytest.MonkeyPatch, value: str, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(Path, "is_socket", fake_socket)
    monkeypatch.setattr(rp, "require_clean_main", lambda: COMMIT)
    monkeypatch.setattr(rp, "require_no_tag", ignore_tag)
    monkeypatch.setattr(rt, "require_absent", ignore_release)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if arguments == ("mise", "run", "release:smoke"):
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if arguments[:3] == ("op", "item", "get"):
            return subprocess.CompletedProcess(arguments, 0, value, "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="public key"):
        rp.execute(signed_request(tmp_path))
    assert not any("tag" in arguments for arguments in calls)
    assert not any(arguments[:2] == ("git", "push") for arguments in calls)


def test_failed_tag_push_is_reported_without_cleanup_or_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    events: list[str] = []
    public = f"ssh-ed25519 {KEY_DATA}"
    monkeypatch.setattr(Path, "is_socket", fake_socket)
    monkeypatch.setattr(rp, "require_clean_main", lambda: COMMIT)
    monkeypatch.setattr(rp, "require_no_tag", ignore_tag)
    monkeypatch.setattr(rt, "require_absent", ignore_release)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        result = subprocess.CompletedProcess(arguments, 1, "", "unexpected")
        if arguments == ("mise", "run", "release:smoke"):
            result = subprocess.CompletedProcess(arguments, 0, "", "")
        elif arguments[:3] == ("op", "item", "get"):
            result = subprocess.CompletedProcess(arguments, 0, public, "")
        elif arguments[:2] == ("ssh-keygen", "-l"):
            result = subprocess.CompletedProcess(arguments, 0, "fingerprint", "")
        elif arguments[:2] == ("git", "-c") and "tag" in arguments:
            result = subprocess.CompletedProcess(arguments, 0, "", "")
        elif arguments == ("git", "cat-file", "-t", "refs/tags/v0.4.0"):
            result = subprocess.CompletedProcess(arguments, 0, "tag", "")
        elif arguments == ("git", "rev-parse", "refs/tags/v0.4.0^{}"):
            result = subprocess.CompletedProcess(arguments, 0, COMMIT, "")
        elif arguments == ("git", "push", "origin", "refs/tags/v0.4.0"):
            events.append("push")
            result = subprocess.CompletedProcess(arguments, 1, "", "remote: protected tag rejected")
        else:
            fail_unexpected(arguments)
        return result

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match=r"push of v0\.4\.0 was rejected"):
        rp.execute(signed_request(tmp_path))
    assert events == ["push"]
    assert "GitHub tag ruleset bypass warning" not in capsys.readouterr().err


def test_release_run_is_polled_by_id_until_all_required_jobs_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = json.dumps([listed_run_payload()])
    views = [
        workflow_run_payload(status="in_progress", conclusion=None, jobs=[]),
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        ),
    ]
    view_ids: list[str] = []

    def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(time, "sleep", no_sleep)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == ("gh", "run", "list"):
            assert "--workflow" in arguments
            assert "release.yml" in arguments
            assert "--branch" in arguments
            assert "v0.4.0" in arguments
            return subprocess.CompletedProcess(arguments, 0, listed, "")
        if arguments[:3] == ("gh", "run", "view"):
            view_ids.append(arguments[3])
            assert arguments[3] == str(RUN_ID)
            payload = views.pop(0)
            return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    result = rp.wait_for_release_run("v0.4.0", COMMIT)
    assert result.database_id == RUN_ID
    assert result.url == RUN_URL
    assert view_ids == [str(RUN_ID), str(RUN_ID)]


@pytest.mark.parametrize(
    ("tag", "sha", "message"),
    [
        ("v0.4.1", COMMIT, "different tag"),
        ("v0.4.0", "b" * 40, "expected"),
    ],
)
def test_wrong_release_tag_or_source_commit_is_refused(
    monkeypatch: pytest.MonkeyPatch, tag: str, sha: str, message: str
) -> None:
    payload = json.dumps([listed_run_payload(tag=tag, sha=sha)])

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, payload, "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match=message):
        rp.find_release_run("v0.4.0", COMMIT)


def test_ambiguous_release_runs_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = json.dumps([listed_run_payload(), listed_run_payload()])

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, payload, "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="multiple release workflow runs"):
        rp.find_release_run("v0.4.0", COMMIT)


def test_release_run_lookup_errors_fail_without_follow_up_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 1, "", "lookup failed")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="lookup failed"):
        rp.find_release_run("v0.4.0", COMMIT)
    assert len(calls) == 1
    assert not any(arguments[:2] == ("gh", "release") for arguments in calls)
    assert not any(arguments[:3] == ("gh", "run", "download") for arguments in calls)


def test_missing_release_run_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(rp, "RUN_APPEAR_TIMEOUT_S", 0)
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, "[]", "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="appeared within"):
        rp.find_release_run("v0.4.0", COMMIT)
    assert len(calls) == 1


def test_incomplete_release_run_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp, "RUN_COMPLETION_TIMEOUT_S", 0)
    monkeypatch.setattr(time, "monotonic", lambda: 0.0)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == ("gh", "run", "list"):
            return subprocess.CompletedProcess(arguments, 0, json.dumps([listed_run_payload()]), "")
        if arguments[:3] == ("gh", "run", "view"):
            pending = workflow_run_payload(status="queued", conclusion=None, jobs=[])
            return subprocess.CompletedProcess(arguments, 0, json.dumps(pending), "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="did not complete"):
        rp.wait_for_release_run("v0.4.0", COMMIT)


@pytest.mark.parametrize("conclusion", ["failure", "skipped"])
def test_failed_or_skipped_required_job_fails_even_if_run_conclusion_is_success(
    monkeypatch: pytest.MonkeyPatch, conclusion: str
) -> None:
    jobs = required_workflow_jobs()
    target = next(job for job in jobs if job["name"] == "publish")
    target["conclusion"] = conclusion
    payload = workflow_run_payload(status="completed", conclusion="success", jobs=jobs)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == ("gh", "run", "list"):
            return subprocess.CompletedProcess(arguments, 0, json.dumps([listed_run_payload()]), "")
        return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="required job publish concluded"):
        rp.wait_for_release_run("v0.4.0", COMMIT)


def test_completed_run_missing_a_required_stage_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = [job for job in required_workflow_jobs() if job["name"] != "publish"]
    payload = workflow_run_payload(status="completed", conclusion="success", jobs=jobs)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == ("gh", "run", "list"):
            return subprocess.CompletedProcess(arguments, 0, json.dumps([listed_run_payload()]), "")
        return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="publish"):
        rp.wait_for_release_run("v0.4.0", COMMIT)
