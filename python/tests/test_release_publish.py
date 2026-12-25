import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Never

import pytest

import repo_tools.release.homebrew as hb
import repo_tools.release.publish as rp
import repo_tools.release.trust as rt
from repo_tools.release import smoke

COMMIT = "a" * 40
VERSION = "0.4.0"
KEY_DATA = base64.b64encode(b"fixture").decode()
RUN_ID = 501
RUN_URL = f"https://github.com/{rp.REPOSITORY}/actions/runs/{RUN_ID}"
NEWER_RUN_ID = 502
LATEST_RUN_ID = 2101


def fake_socket(_: Path) -> bool:
    return True


def ignore_release(*_args: str) -> None:
    return None


def stage_returns(commit: str) -> Callable[[str], str]:
    def clean_main(_stage: str) -> str:
        return commit

    return clean_main


def ignore_tag(*_args: str) -> None:
    return None


def fail_unexpected(arguments: tuple[str, ...]) -> Never:
    raise AssertionError(arguments)


def release_target_name() -> str:
    path = Path(__file__).resolve().parents[2] / ".github/workflows/build-binaries.yml"
    text = path.read_text(encoding="utf-8")
    pattern = r"^    name: (Release target \(\$\{\{ matrix\.triple \}\}\))$"
    match = re.search(pattern, text, re.MULTILINE)
    assert match is not None
    return match.group(1).replace("${{ matrix.triple }}", "{triple}")


def required_workflow_jobs() -> list[dict[str, str]]:
    jobs = [
        {"name": name, "status": "completed", "conclusion": "success", "url": RUN_URL}
        for name in ("authorize", "gate", "attest", "publish")
    ]
    jobs.extend(
        {
            "name": f"build / {release_target_name().format(triple=triple)}",
            "status": "completed",
            "conclusion": "success",
            "url": RUN_URL,
        }
        for triple in rt.TRIPLES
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


def recorded_smoke_payload(run_id: int, **overrides: str | None) -> dict[str, object]:
    values: dict[str, str | None] = {
        "status": "completed",
        "conclusion": "success",
        "sha": COMMIT,
        "branch": "main",
        "event": "workflow_dispatch",
        "path": ".github/workflows/release-smoke.yml",
        "repository": rp.REPOSITORY,
        "created": "2026-12-10T12:00:00Z",
    }
    values.update(overrides)
    return {
        "id": run_id,
        "head_branch": values["branch"],
        "head_sha": values["sha"],
        "status": values["status"],
        "conclusion": values["conclusion"],
        "html_url": f"https://github.com/{rp.REPOSITORY}/actions/runs/{run_id}",
        "event": values["event"],
        "path": values["path"],
        "created_at": values["created"],
        "repository": {
            "id": 123,
            "name": "PopCircles",
            "full_name": values["repository"],
            "private": False,
            "owner": {"login": "turboBasic", "id": 456},
        },
    }


def recorded_smoke_jobs(
    *,
    skipped: str | None = None,
    failed: str | None = None,
    missing: str | None = None,
    duplicate: str | None = None,
) -> list[dict[str, str]]:
    jobs: list[dict[str, str]] = []
    for triple in rt.TRIPLES:
        name = f"build / {release_target_name().format(triple=triple)}"
        if triple == missing:
            continue
        conclusion = (
            "skipped" if triple == skipped else "failure" if triple == failed else "success"
        )
        jobs.append(
            {
                "name": name,
                "status": "completed",
                "conclusion": conclusion,
                "url": RUN_URL,
                "html_url": RUN_URL,
            }
        )
        if triple == duplicate:
            jobs.append(
                {
                    "name": name,
                    "status": "completed",
                    "conclusion": "success",
                    "url": RUN_URL,
                    "html_url": RUN_URL,
                }
            )
    return jobs


def recorded_smoke_artifacts(*names: str) -> str:
    return json.dumps(
        {"artifacts": [{"name": name, "expired": False, "size_in_bytes": 1} for name in names]}
    )


def test_recorded_smoke_chooses_newest_qualifying_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older, newest = (
        recorded_smoke_payload(501),
        recorded_smoke_payload(502, created="2026-12-11T12:00:00Z"),
    )
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        endpoint = arguments[-1]
        calls.append(arguments)
        if "/workflows/" in endpoint:
            assert endpoint.startswith(f"repos/{rp.REPOSITORY}/")
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"workflow_runs": [older, newest]}), ""
            )
        if "/jobs?per_page=100&page=" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"jobs": recorded_smoke_jobs()}), ""
            )
        assert endpoint == f"repos/{rp.REPOSITORY}/actions/runs/502/artifacts?per_page=100&page=1"
        return subprocess.CompletedProcess(
            arguments, 0, recorded_smoke_artifacts(*smoke.ARTIFACTS), ""
        )

    monkeypatch.setattr(rp, "run", run)
    result = rp.recorded_smoke_run(COMMIT)
    assert result.database_id == NEWER_RUN_ID
    assert all(any(arg.startswith(f"repos/{rp.REPOSITORY}/") for arg in call) for call in calls)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repository", "someone/else"),
        ("path", ".github/workflows/other.yml"),
        ("event", "push"),
        ("branch", "topic"),
        ("sha", "b" * 40),
        ("status", "in_progress"),
        ("conclusion", "failure"),
    ],
)
def test_recorded_smoke_skips_wrong_identity_or_unsuccessful_run(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    repository = "someone/else" if field == "repository" else rp.REPOSITORY
    path = (
        ".github/workflows/other.yml" if field == "path" else ".github/workflows/release-smoke.yml"
    )
    event = "push" if field == "event" else "workflow_dispatch"
    branch = "topic" if field == "branch" else "main"
    sha = "b" * 40 if field == "sha" else COMMIT
    status = value if field == "status" else "completed"
    conclusion = value if field == "conclusion" else "success"
    payload = recorded_smoke_payload(
        501,
        repository=repository,
        path=path,
        event=event,
        branch=branch,
        sha=sha,
        status=status,
        conclusion=None if status != "completed" else conclusion,
    )

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            arguments, 0, json.dumps({"workflow_runs": [payload]}), ""
        )

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(
        rp.ReleasePublishError,
        match=r"no successful recorded smoke.*mise run release:smoke --ref main",
    ):
        rp.recorded_smoke_run(COMMIT)


@pytest.mark.parametrize("job_change", ["missing", "duplicate", "skipped", "failed"])
def test_recorded_smoke_requires_each_target_to_succeed_once(
    monkeypatch: pytest.MonkeyPatch, job_change: str
) -> None:
    candidate = recorded_smoke_payload(501)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        endpoint = arguments[-1]
        if "/workflows/" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"workflow_runs": [candidate]}), ""
            )
        if "/jobs?per_page=100&page=" in endpoint:
            return subprocess.CompletedProcess(
                arguments,
                0,
                json.dumps({"jobs": recorded_smoke_jobs(**{job_change: rt.TRIPLES[0]})}),
                "",
            )
        return subprocess.CompletedProcess(
            arguments, 0, recorded_smoke_artifacts(*smoke.ARTIFACTS), ""
        )

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="no successful recorded smoke"):
        rp.recorded_smoke_run(COMMIT)


def test_recorded_smoke_searches_later_pages_and_breaks_ties_by_run_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    older_page = [recorded_smoke_payload(i, conclusion="failure") for i in range(1000, 1100)]
    tied = recorded_smoke_payload(2100)
    highest = recorded_smoke_payload(2101)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        endpoint = arguments[-1]
        if "/workflows/" in endpoint:
            page = int(endpoint.split("&page=")[1])
            runs = older_page if page == 1 else [tied, highest]
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"workflow_runs": runs}), ""
            )
        if "/jobs?per_page=100&page=" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"jobs": recorded_smoke_jobs()}), ""
            )
        assert endpoint.endswith("/runs/2101/artifacts?per_page=100&page=1")
        return subprocess.CompletedProcess(
            arguments, 0, recorded_smoke_artifacts(*smoke.ARTIFACTS), ""
        )

    monkeypatch.setattr(rp, "run", run)
    assert rp.recorded_smoke_run(COMMIT).database_id == LATEST_RUN_ID


def test_recorded_smoke_rejects_duplicate_target_hidden_on_later_jobs_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = recorded_smoke_payload(501)
    first_page = recorded_smoke_jobs()
    first_page.extend(
        {
            "name": f"unrelated job {index}",
            "status": "completed",
            "conclusion": "success",
            "url": RUN_URL,
            "html_url": RUN_URL,
        }
        for index in range(rp.SMOKE_PAGE_SIZE - len(first_page))
    )
    job_pages: list[int] = []
    artifacts_read = False

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal artifacts_read
        endpoint = arguments[-1]
        if "/workflows/" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"workflow_runs": [candidate]}), ""
            )
        if "/jobs?per_page=" in endpoint:
            page = int(endpoint.split("&page=")[1])
            job_pages.append(page)
            jobs = first_page if page == 1 else [recorded_smoke_jobs()[0]]
            return subprocess.CompletedProcess(arguments, 0, json.dumps({"jobs": jobs}), "")
        artifacts_read = True
        return subprocess.CompletedProcess(
            arguments, 0, recorded_smoke_artifacts(*smoke.ARTIFACTS), ""
        )

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="no successful recorded smoke"):
        rp.recorded_smoke_run(COMMIT)
    assert job_pages == [1, 2]
    assert not artifacts_read


def test_recorded_smoke_finds_artifacts_on_a_later_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate = recorded_smoke_payload(501)
    artifact_pages: list[int] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        endpoint = arguments[-1]
        if "/workflows/" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"workflow_runs": [candidate]}), ""
            )
        if "/jobs?per_page=" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"jobs": recorded_smoke_jobs()}), ""
            )
        page = int(endpoint.split("&page=")[1])
        artifact_pages.append(page)
        names = [f"other-artifact-{i}" for i in range(rp.SMOKE_PAGE_SIZE)]
        if page != 1:
            names = list(smoke.ARTIFACTS)
        return subprocess.CompletedProcess(arguments, 0, recorded_smoke_artifacts(*names), "")

    monkeypatch.setattr(rp, "run", run)
    assert rp.recorded_smoke_run(COMMIT).database_id == RUN_ID
    assert artifact_pages == [1, 2]


def test_recorded_smoke_requires_both_artifacts_on_the_same_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads = [recorded_smoke_payload(501), recorded_smoke_payload(502)]
    artifact_responses = [
        recorded_smoke_artifacts(smoke.ARTIFACTS[0]),
        recorded_smoke_artifacts(smoke.ARTIFACTS[1]),
    ]
    seen_artifact_ids: list[int] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        endpoint = arguments[-1]
        if "/workflows/" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"workflow_runs": payloads}), ""
            )
        if "/jobs?per_page=100&page=" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"jobs": recorded_smoke_jobs()}), ""
            )
        run_id = int(endpoint.split("/runs/")[1].split("/")[0])
        seen_artifact_ids.append(run_id)
        return subprocess.CompletedProcess(arguments, 0, artifact_responses.pop(), "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="no successful recorded smoke"):
        rp.recorded_smoke_run(COMMIT)
    assert seen_artifact_ids == [502, 501]


@pytest.mark.parametrize("missing", [0, 1])
def test_recorded_smoke_requires_each_artifact(
    monkeypatch: pytest.MonkeyPatch, missing: int
) -> None:
    payload = recorded_smoke_payload(501)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        endpoint = arguments[-1]
        if "/workflows/" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"workflow_runs": [payload]}), ""
            )
        if "/jobs?per_page=100&page=" in endpoint:
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"jobs": recorded_smoke_jobs()}), ""
            )
        return subprocess.CompletedProcess(
            arguments,
            0,
            recorded_smoke_artifacts(
                *[name for i, name in enumerate(smoke.ARTIFACTS) if i != missing]
            ),
            "",
        )

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="no successful recorded smoke"):
        rp.recorded_smoke_run(COMMIT)


@pytest.mark.parametrize("failed", ["list", "jobs", "artifacts", "malformed"])
def test_recorded_smoke_refuses_failed_or_malformed_reads(
    monkeypatch: pytest.MonkeyPatch, failed: str
) -> None:
    candidate = recorded_smoke_payload(501)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        endpoint = arguments[-1]
        if "/workflows/" in endpoint:
            if failed == "malformed":
                return subprocess.CompletedProcess(arguments, 0, "{bad", "")
            if failed == "list":
                return subprocess.CompletedProcess(arguments, 1, "", "offline")
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"workflow_runs": [candidate]}), ""
            )
        if "/jobs?per_page=100&page=" in endpoint:
            if failed == "jobs":
                return subprocess.CompletedProcess(arguments, 1, "", "offline")
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps({"jobs": recorded_smoke_jobs()}), ""
            )
        return subprocess.CompletedProcess(
            arguments,
            1 if failed == "artifacts" else 0,
            "" if failed == "artifacts" else recorded_smoke_artifacts(*smoke.ARTIFACTS),
            "offline" if failed == "artifacts" else "",
        )

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError):
        rp.recorded_smoke_run(COMMIT)


def test_recorded_smoke_empty_results_and_invalid_metadata_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, json.dumps({"workflow_runs": []}), "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="no successful recorded smoke"):
        rp.recorded_smoke_run(COMMIT)
    with pytest.raises(rp.ReleasePublishError, match="full commit SHA"):
        rp.recorded_smoke_run("bad")


def draft_release_payload(
    *, tag: str = "v0.4.0", is_draft: bool = True, assets: list[str] | None = None
) -> dict[str, object]:
    expected = rp.expected_release_assets(tag)
    return {
        "databaseId": 901,
        "tagName": tag,
        "isDraft": is_draft,
        "url": f"https://github.com/{rp.REPOSITORY}/releases/tag/{tag}",
        "assets": [{"name": name} for name in assets or sorted(expected)],
    }


def verified_draft_release() -> rp.DraftRelease:
    release = rp.DraftRelease.model_validate(draft_release_payload())
    return release.model_copy(
        update={
            "assets": [
                asset.model_copy(update={"verified_digest": f"sha256:{'a' * 64}"})
                for asset in release.assets
            ]
        }
    )


def remote_asset_digests_payload() -> str:
    return json.dumps(
        [
            [
                {"name": name, "digest": f"sha256:{'a' * 64}"}
                for name in sorted(rp.expected_release_assets("v0.4.0"))
            ]
        ]
    )


def write_release_assets(directory: Path, *, bad_checksum: bool = False) -> None:
    for name in rt.payload_names():
        if name.endswith(".sha256"):
            continue
        content = f"fixture {name}\n".encode()
        (directory / name).write_bytes(content)
        checksum_name = f"{name}.sha256"
        checksum = "0" * 64 if bad_checksum else hashlib.sha256(content).hexdigest()
        (directory / checksum_name).write_text(f"{checksum}  {name}\n", encoding="utf-8")
    wheels = directory.parent / f"{directory.name}-wheel-input"
    candidates = directory.parent / f"{directory.name}-candidate-input"
    worker = "d" * 64
    for target in rt.TRIPLES:
        wheel_dir = wheels / f"popcircles-wheel-{target}"
        candidate_dir = candidates / f"popcircles-standalone-candidate-{target}"
        (wheel_dir / "wheels").mkdir(parents=True, exist_ok=True)
        (wheel_dir / "wheel-evidence").mkdir(parents=True, exist_ok=True)
        candidate_dir.mkdir(parents=True, exist_ok=True)
        wheel = wheel_dir / "wheels" / rt.wheel_name("0.4.0", target)
        wheel.write_bytes(f"wheel-{target}".encode())
        archive = candidate_dir / rt.candidate_name(target)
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
                    "worker_version": "popcircles 0.4.0",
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
    rt.create_candidate_manifest(
        rt.CandidateInputs(
            directory,
            wheels,
            candidates,
            rt.ReleaseIdentity("v0.4.0", COMMIT, RUN_ID),
        )
    )
    (directory / rt.BUNDLE).write_text("{}\n", encoding="utf-8")


def test_homebrew_formula_uses_the_manifested_candidate_archive(tmp_path: Path) -> None:
    write_release_assets(tmp_path)
    manifest = rt.read_candidate_manifest(tmp_path / rt.MANIFEST)
    mac_digest = hb.checksum(tmp_path, rt.TRIPLES[0])
    linux_digest = hb.checksum(tmp_path, rt.TRIPLES[1])
    assert mac_digest == manifest.targets[0].archive_sha256
    assert linux_digest == manifest.targets[1].archive_sha256
    formula = hb.formula("0.4.0", mac_digest, linux_digest)
    assert "popcircles-candidate-aarch64-apple-darwin.tar.gz" in formula
    assert "popcircles-candidate-x86_64-unknown-linux-gnu.tar.gz" in formula
    assert "preserve_rpath" in formula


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
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "popcircles"\nversion = "{VERSION}"\n', encoding="utf-8"
    )
    monkeypatch.setattr(rp, "REPO_ROOT", tmp_path)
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


def stamped_phases(output: str) -> list[str]:
    return [
        line.split(" ", 1)[1] for line in output.splitlines() if re.match(r"\d\d:\d\d:\d\d ", line)
    ]


def test_preflight_stamps_each_external_phase_in_order(
    preflight_state: tuple[list[tuple[str, ...]], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    _calls, notes = preflight_state
    rp.preflight("v0.4.0", notes, "maintainer@example.test", "PopCircles Release SSH Key")
    assert stamped_phases(capsys.readouterr().out) == [
        "preflight workspace metadata",
        "preflight origin/main lookup",
        "preflight local and origin tag lookup",
        "preflight GitHub release lookup",
    ]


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


def test_release_version_gate_rejects_rust_python_and_tag_mismatch() -> None:
    with pytest.raises(rp.ReleasePublishError, match=r"Cargo version 0.4.0 does not match Python"):
        rp.validate_release_versions("0.4.0", "0.4.3", "0.4.4")
    with pytest.raises(
        rp.ReleasePublishError, match=r"tag v0.4.4 does not match workspace version"
    ):
        rp.validate_release_versions("0.4.0", "0.4.0", "0.4.4")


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


def fail_smoke(message: str) -> Never:
    raise rp.ReleasePublishError(message)


def signed_tag_command(public: str) -> tuple[str, ...]:
    signed_key = " ".join(public.split(" ", 2)[:2])
    return (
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


def record_release_checks(events: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def clean_main(_stage: str) -> str:
        events.append("source")
        return COMMIT

    def no_tag(_tag: str, _stage: str) -> None:
        events.append("tag absence")

    def no_release(_repo: str, _tag: str) -> None:
        events.append("release absence")

    monkeypatch.setattr(rp, "require_clean_main", clean_main)
    monkeypatch.setattr(rp, "require_no_tag", no_tag)
    monkeypatch.setattr(rt, "require_absent", no_release)


def successful_release_run(_tag: str, _commit: str) -> rp.WorkflowRun:
    return rp.WorkflowRun.model_validate(
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        )
    )


def test_recorded_smoke_precedes_source_check_and_signed_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    public = f"ssh-ed25519 {KEY_DATA} test"
    private = "-----BEGIN OPENSSH PRIVATE KEY-----"
    events: list[str] = []
    calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []
    monkeypatch.setattr(Path, "is_socket", fake_socket)

    record_release_checks(events, monkeypatch)

    def smoke_run(commit: str) -> rp.RecordedSmokeRun:
        assert commit == COMMIT
        events.append("smoke verified")
        return rp.RecordedSmokeRun.model_validate(recorded_smoke_payload(501))

    monkeypatch.setattr(rp, "recorded_smoke_run", smoke_run)

    monkeypatch.setattr(rp, "wait_for_release_run", successful_release_run)
    signing_command = signed_tag_command(public)
    responses: dict[tuple[str, ...], subprocess.CompletedProcess[str]] = {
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
    assert events.index("smoke verified") < events.index("source") < events.index("op public key")
    assert events.index("smoke verified") < events.index("sign tag") < events.index("push tag")
    assert not any(arguments[:2] == ("mise", "run") for arguments, _ in calls)
    assert [arguments for arguments, _ in calls if arguments[:2] == ("git", "push")] == [
        ("git", "push", "origin", "refs/tags/v0.4.0")
    ]
    output = capsys.readouterr()
    assert stamped_phases(output.out) == [
        "recorded release smoke lookup",
        "source re-check GitHub release lookup",
        "public-key read",
        "tag signing",
        "tag push",
        "waiting for release workflow",
    ]
    assert f"verified recorded release smoke {RUN_URL}" in output.out
    assert private not in output.out + output.err


def test_no_recorded_smoke_prevents_key_lookup_signing_and_push(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []

    def no_recorded_smoke(_commit: str) -> rp.RecordedSmokeRun:
        return fail_smoke("no successful recorded smoke")

    monkeypatch.setattr(
        rp,
        "recorded_smoke_run",
        no_recorded_smoke,
    )

    def unexpected_run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", unexpected_run)
    with pytest.raises(rp.ReleasePublishError, match="no successful recorded smoke"):
        rp.execute(signed_request(tmp_path))
    assert not any(arguments[:3] == ("op", "item", "get") for arguments in calls)
    assert not any(arguments[:2] == ("git", "push") for arguments in calls)
    assert not any("tag" in arguments for arguments in calls)


def test_main_change_after_recorded_smoke_prevents_key_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(rp, "require_clean_main", stage_returns("b" * 40))

    def recorded_smoke(_commit: str) -> rp.RecordedSmokeRun:
        return rp.RecordedSmokeRun.model_validate(recorded_smoke_payload(501))

    monkeypatch.setattr(
        rp,
        "recorded_smoke_run",
        recorded_smoke,
    )

    def unexpected_run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", unexpected_run)
    with pytest.raises(rp.ReleasePublishError, match="main moved during release smoke"):
        rp.execute(signed_request(tmp_path))
    assert not calls


@pytest.mark.parametrize("value", ["", "not an SSH key", "-----BEGIN OPENSSH PRIVATE KEY-----"])
def test_missing_or_invalid_public_key_prevents_tag_creation(
    monkeypatch: pytest.MonkeyPatch, value: str, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(Path, "is_socket", fake_socket)
    monkeypatch.setattr(rp, "require_clean_main", stage_returns(COMMIT))
    monkeypatch.setattr(rp, "require_no_tag", ignore_tag)
    monkeypatch.setattr(rt, "require_absent", ignore_release)

    def recorded_smoke(_commit: str) -> rp.RecordedSmokeRun:
        return rp.RecordedSmokeRun.model_validate(recorded_smoke_payload(501))

    monkeypatch.setattr(
        rp,
        "recorded_smoke_run",
        recorded_smoke,
    )

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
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
    monkeypatch.setattr(rp, "require_clean_main", stage_returns(COMMIT))
    monkeypatch.setattr(rp, "require_no_tag", ignore_tag)
    monkeypatch.setattr(rt, "require_absent", ignore_release)

    def recorded_smoke(_commit: str) -> rp.RecordedSmokeRun:
        return rp.RecordedSmokeRun.model_validate(recorded_smoke_payload(501))

    monkeypatch.setattr(
        rp,
        "recorded_smoke_run",
        recorded_smoke,
    )

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        result = subprocess.CompletedProcess(arguments, 1, "", "unexpected")
        if arguments[:3] == ("op", "item", "get"):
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


def test_running_required_job_with_empty_conclusion_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = json.dumps([listed_run_payload()])
    running = [
        {**job, "status": "in_progress", "conclusion": ""} if job["name"] == "gate" else job
        for job in required_workflow_jobs()
    ]
    views = [
        workflow_run_payload(status="in_progress", conclusion="", jobs=running),
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        ),
    ]

    def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(time, "sleep", no_sleep)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == ("gh", "run", "list"):
            return subprocess.CompletedProcess(arguments, 0, listed, "")
        if arguments[:3] == ("gh", "run", "view"):
            return subprocess.CompletedProcess(arguments, 0, json.dumps(views.pop(0)), "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    assert rp.wait_for_release_run("v0.4.0", COMMIT).database_id == RUN_ID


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


@pytest.mark.parametrize(
    ("missing", "named"),
    [
        ("publish", "publish"),
        ("build / Release target (aarch64-apple-darwin)", "aarch64-apple-darwin release target"),
    ],
)
def test_completed_run_missing_a_required_stage_is_refused(
    monkeypatch: pytest.MonkeyPatch, missing: str, named: str
) -> None:
    jobs = [job for job in required_workflow_jobs() if job["name"] != missing]
    payload = workflow_run_payload(status="completed", conclusion="success", jobs=jobs)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == ("gh", "run", "list"):
            return subprocess.CompletedProcess(arguments, 0, json.dumps([listed_run_payload()]), "")
        return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match=named):
        rp.wait_for_release_run("v0.4.0", COMMIT)


def test_draft_release_assets_are_downloaded_and_pass_the_existing_trust_validator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "fresh"
    directory.mkdir()
    calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []
    bundle_checks: list[tuple[str, Path, Path, str, str]] = []

    def verify_bundle(
        repo: str, asset_dir: Path, bundle: Path, identity: rt.ReleaseIdentity
    ) -> None:
        bundle_checks.append((repo, asset_dir, bundle, identity.tag, identity.commit))

    monkeypatch.setattr(rt, "verify_bundle", verify_bundle)

    def run(*arguments: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        calls.append((arguments, env))
        if arguments[:3] == ("gh", "release", "view"):
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps(draft_release_payload()), ""
            )
        if arguments[:3] == ("gh", "release", "download"):
            write_release_assets(Path(arguments[-1]))
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if arguments[:3] == ("mise", "run", "release:trust"):
            assert env is not None
            assert env["GH_REPO"] == rp.REPOSITORY
            trust_args = arguments[4:]
            assert trust_args == (
                "assets",
                "--directory",
                str(directory),
                "--bundle",
                str(directory / rt.BUNDLE),
                "--tag",
                "v0.4.0",
                "--commit",
                COMMIT,
                "--run-id",
                str(RUN_ID),
            )
            rt.verify_assets(
                env["GH_REPO"],
                directory,
                directory / rt.BUNDLE,
                rt.ReleaseIdentity("v0.4.0", COMMIT, RUN_ID),
            )
            return subprocess.CompletedProcess(arguments, 0, "assets verified", "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    release = rp.verify_draft_assets("v0.4.0", COMMIT, directory, RUN_ID)
    assert release.is_draft
    assert release.tag_name == "v0.4.0"
    assert all(
        asset.verified_digest and asset.verified_digest.startswith("sha256:")
        for asset in release.assets
    )
    assert {path.name for path in directory.iterdir()} == rp.expected_release_assets("v0.4.0")
    assert len(bundle_checks) == 1
    assert bundle_checks[0] == (
        rp.REPOSITORY,
        directory,
        directory / rt.BUNDLE,
        "v0.4.0",
        COMMIT,
    )
    assert [arguments[:3] for arguments, _ in calls] == [
        ("gh", "release", "view"),
        ("gh", "release", "download"),
        ("mise", "run", "release:trust"),
    ]
    assert not any(arguments[:3] == ("gh", "release", "edit") for arguments, _ in calls)


@pytest.mark.parametrize(
    ("assets", "message"),
    [
        (sorted(rp.expected_release_assets("v0.4.0") - {"provenance.sigstore.json"}), "missing"),
        (sorted((*rp.expected_release_assets("v0.4.0"), "unexpected.zip")), "extra"),
    ],
)
def test_remote_asset_inventory_mismatch_stops_before_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    assets: list[str],
    message: str,
) -> None:
    directory = tmp_path / "fresh"
    directory.mkdir()
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(
            arguments, 0, json.dumps(draft_release_payload(assets=assets)), ""
        )

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match=message):
        rp.verify_draft_assets("v0.4.0", COMMIT, directory)
    assert [arguments[:3] for arguments in calls] == [("gh", "release", "view")]
    assert not any(arguments[:3] == ("gh", "release", "edit") for arguments in calls)


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (draft_release_payload(is_draft=False), "already published"),
        (draft_release_payload(tag="v0.4.1"), "expected v0.4.0"),
    ],
)
def test_published_or_wrong_tag_release_is_refused_before_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    payload: dict[str, object],
    error: str,
) -> None:
    directory = tmp_path / "fresh"
    directory.mkdir()
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match=error):
        rp.verify_draft_assets("v0.4.0", COMMIT, directory)
    assert [arguments[:3] for arguments in calls] == [("gh", "release", "view")]


def test_missing_draft_release_is_refused_without_download_or_promotion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "fresh"
    directory.mkdir()
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 1, "", "release not found")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="release not found"):
        rp.verify_draft_assets("v0.4.0", COMMIT, directory)
    assert len(calls) == 1
    assert not any(arguments[:3] == ("gh", "release", "download") for arguments in calls)
    assert not any(arguments[:3] == ("gh", "release", "edit") for arguments in calls)


@pytest.mark.parametrize("inventory_case", ["missing", "extra"])
def test_downloaded_asset_inventory_mismatch_stops_before_trust_or_promotion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, inventory_case: str
) -> None:
    directory = tmp_path / "fresh"
    directory.mkdir()
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if arguments[:3] == ("gh", "release", "view"):
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps(draft_release_payload()), ""
            )
        if arguments[:3] == ("gh", "release", "download"):
            write_release_assets(Path(arguments[-1]))
            if inventory_case == "extra":
                (Path(arguments[-1]) / "unexpected.zip").write_bytes(b"extra")
            else:
                (Path(arguments[-1]) / rt.BUNDLE).unlink()
            return subprocess.CompletedProcess(arguments, 0, "", "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="inventory mismatch"):
        rp.verify_draft_assets("v0.4.0", COMMIT, directory)
    assert [arguments[:3] for arguments in calls] == [
        ("gh", "release", "view"),
        ("gh", "release", "download"),
    ]
    assert not any(arguments[:3] == ("mise", "run", "release:trust") for arguments in calls)
    assert not any(arguments[:3] == ("gh", "release", "edit") for arguments in calls)


@pytest.mark.parametrize("failure", ["checksum", "bundle", "commit"])
def test_trust_validator_rejects_bad_checksum_bundle_or_source_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    directory = tmp_path / "fresh"
    directory.mkdir()
    calls: list[tuple[str, ...]] = []

    def verify_bundle(_repo: str, _dir: Path, _bundle: Path, identity: rt.ReleaseIdentity) -> None:
        if failure == "bundle":
            message = "attestation bundle did not verify"
            raise rt.TrustError(message)
        if failure == "commit" and identity.commit != COMMIT:
            message = "attestation source commit mismatch"
            raise rt.TrustError(message)

    monkeypatch.setattr(rt, "verify_bundle", verify_bundle)
    commit = "b" * 40 if failure == "commit" else COMMIT

    def run(*arguments: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if arguments[:3] == ("gh", "release", "view"):
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps(draft_release_payload()), ""
            )
        if arguments[:3] == ("gh", "release", "download"):
            write_release_assets(Path(arguments[-1]), bad_checksum=failure == "checksum")
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if arguments[:3] == ("mise", "run", "release:trust"):
            assert env is not None
            try:
                rt.verify_assets(
                    env["GH_REPO"],
                    directory,
                    directory / rt.BUNDLE,
                    rt.ReleaseIdentity("v0.4.0", commit),
                )
            except rt.TrustError as error:
                return subprocess.CompletedProcess(arguments, 1, "", str(error))
            return subprocess.CompletedProcess(arguments, 0, "", "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    expected_error = {
        "checksum": "checksum mismatch",
        "bundle": "attestation bundle did not verify",
        "commit": "source commit mismatch",
    }[failure]
    with pytest.raises(rp.ReleasePublishError, match=expected_error):
        rp.verify_draft_assets("v0.4.0", commit, directory)
    assert [arguments[:3] for arguments in calls] == [
        ("gh", "release", "view"),
        ("gh", "release", "download"),
        ("mise", "run", "release:trust"),
    ]
    assert not any(arguments[:3] == ("gh", "release", "edit") for arguments in calls)


def test_release_asset_temporary_directory_is_cleaned_when_verification_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    request = signed_request(tmp_path)
    workflow = rp.WorkflowRun.model_validate(
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        )
    )
    allocated: list[Path] = []

    def fake_preflight(_tag: str, _notes: Path, _email: str, _key_item: str) -> rp.Request:
        return request

    def fake_execute(_request: rp.Request) -> rp.WorkflowRun:
        return workflow

    monkeypatch.setattr(rp, "preflight", fake_preflight)
    monkeypatch.setattr(rp, "execute", fake_execute)

    def fail_verification(
        _tag: str, _commit: str, directory: Path, _run_id: int | None = None
    ) -> rp.DraftRelease:
        allocated.append(directory)
        message = "fixture failure"
        raise rp.ReleasePublishError(message)

    monkeypatch.setattr(rp, "verify_draft_assets", fail_verification)
    assert (
        rp.main(
            [
                "--tag",
                request.tag,
                "--notes-file",
                str(request.notes_file),
                "--verified-email",
                request.verified_email,
                "--key-item",
                request.key_item,
            ]
        )
        == 1
    )
    capsys.readouterr()
    assert len(allocated) == 1
    assert not allocated[0].exists()


def test_promotion_displays_verified_summary_before_confirmation_and_edits_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("The verified release notes.\n", encoding="utf-8")
    request = rp.Request("v0.4.0", COMMIT, notes, "maintainer@example.test", "key", tmp_path)
    workflow = rp.WorkflowRun.model_validate(
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        )
    )
    release = verified_draft_release()
    events: list[str] = []
    commands: list[tuple[str, ...]] = []

    class InteractiveInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", InteractiveInput())

    def confirm(prompt: str) -> str:
        output = capsys.readouterr().out
        assert output.index("Release tag: v0.4.0") < output.index("Verified assets:")
        assert "provenance.sigstore.json" in output
        assert output.index("Verified assets:") < output.index("Release notes:")
        assert "The verified release notes." in output
        assert prompt == "Publish this verified release? [y/N] "
        events.append("confirmed")
        return "yes"

    monkeypatch.setattr("builtins.input", confirm)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(arguments)
        if arguments[:3] == ("gh", "release", "view"):
            events.append("re-read draft")
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps(draft_release_payload()), ""
            )
        if arguments[:2] == ("gh", "api"):
            events.append("re-read asset digests")
            return subprocess.CompletedProcess(arguments, 0, remote_asset_digests_payload(), "")
        if arguments[:3] == ("gh", "release", "edit"):
            events.append("promote")
            return subprocess.CompletedProcess(arguments, 0, "", "")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    assert rp.promote_verified_draft(request, workflow, release)
    assert events == ["confirmed", "re-read draft", "re-read asset digests", "promote"]
    assert [arguments for arguments in commands if arguments[:3] == ("gh", "release", "edit")] == [
        (
            "gh",
            "release",
            "edit",
            "v0.4.0",
            "--repo",
            rp.REPOSITORY,
            "--draft=false",
            "--notes-file",
            str(notes),
        )
    ]


def test_cancelled_and_noninteractive_publication_do_not_edit_the_draft(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("Release notes\n", encoding="utf-8")
    request = rp.Request("v0.4.0", COMMIT, notes, "maintainer@example.test", "key", tmp_path)
    workflow = rp.WorkflowRun.model_validate(
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        )
    )
    release = verified_draft_release()
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, "", "")

    def decline(_prompt: str) -> str:
        return "no"

    monkeypatch.setattr(rp, "run", run)

    class InteractiveInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", InteractiveInput())
    monkeypatch.setattr("builtins.input", decline)
    assert not rp.promote_verified_draft(request, workflow, release)
    assert calls == []
    assert "publication cancelled" in capsys.readouterr().out

    monkeypatch.setattr(sys, "stdin", io.StringIO())

    def input_must_not_run(_prompt: str) -> str:
        pytest.fail("input was requested without a TTY")

    monkeypatch.setattr("builtins.input", input_must_not_run)
    with pytest.raises(rp.ReleasePublishError, match="interactive terminal required"):
        rp.promote_verified_draft(request, workflow, release)
    assert calls == []
    assert "Release notes:" in capsys.readouterr().out
    assert not any(arguments[:3] == ("gh", "release", "edit") for arguments in calls)


@pytest.mark.parametrize("change", ["draft-id", "published", "asset-inventory", "asset-digest"])
def test_changed_draft_state_after_confirmation_prevents_promotion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str
) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("Release notes\n", encoding="utf-8")
    request = rp.Request("v0.4.0", COMMIT, notes, "maintainer@example.test", "key", tmp_path)
    workflow = rp.WorkflowRun.model_validate(
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        )
    )
    release = verified_draft_release()
    payload = draft_release_payload(
        is_draft=change != "published",
        assets=(
            sorted(rp.expected_release_assets("v0.4.0") - {"provenance.sigstore.json"})
            if change == "asset-inventory"
            else None
        ),
    )
    if change == "draft-id":
        payload["databaseId"] = 902
    calls: list[tuple[str, ...]] = []

    class InteractiveInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", InteractiveInput())

    def confirm(_prompt: str) -> str:
        return "y"

    monkeypatch.setattr("builtins.input", confirm)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if arguments[:2] == ("gh", "api"):
            assets = json.loads(remote_asset_digests_payload())
            if change == "asset-digest":
                for asset in assets[0]:
                    asset["digest"] = f"sha256:{'b' * 64}"
            return subprocess.CompletedProcess(arguments, 0, json.dumps(assets), "")
        return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")

    monkeypatch.setattr(rp, "run", run)
    expected_error = {
        "draft-id": "changed while awaiting confirmation",
        "published": "already published",
        "asset-inventory": "inventory mismatch",
        "asset-digest": "contents changed",
    }[change]
    with pytest.raises(rp.ReleasePublishError, match=expected_error):
        rp.promote_verified_draft(request, workflow, release)
    expected_calls = [("gh", "release", "view")]
    if change == "asset-digest":
        expected_calls.append(("gh", "api", "repos/turboBasic/PopCircles/releases/901/assets"))
    assert [arguments[:3] for arguments in calls] == expected_calls
    assert not any(arguments[:3] == ("gh", "release", "edit") for arguments in calls)


def test_notes_changed_while_awaiting_confirmation_prevents_promotion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("Release notes\n", encoding="utf-8")
    request = rp.Request("v0.4.0", COMMIT, notes, "maintainer@example.test", "key", tmp_path)
    workflow = rp.WorkflowRun.model_validate(
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        )
    )
    release = verified_draft_release()
    calls: list[tuple[str, ...]] = []

    class InteractiveInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", InteractiveInput())

    def confirm(_prompt: str) -> str:
        notes.write_text("Different notes\n", encoding="utf-8")
        return "yes"

    monkeypatch.setattr("builtins.input", confirm)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if arguments[:2] == ("gh", "api"):
            return subprocess.CompletedProcess(arguments, 0, remote_asset_digests_payload(), "")
        return subprocess.CompletedProcess(arguments, 0, json.dumps(draft_release_payload()), "")

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="notes changed"):
        rp.promote_verified_draft(request, workflow, release)
    assert [arguments[:3] for arguments in calls] == [
        ("gh", "release", "view"),
        ("gh", "api", "repos/turboBasic/PopCircles/releases/901/assets"),
    ]


def test_ambiguous_release_edit_failure_is_reported_without_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("Release notes\n", encoding="utf-8")
    request = rp.Request("v0.4.0", COMMIT, notes, "maintainer@example.test", "key", tmp_path)
    workflow = rp.WorkflowRun.model_validate(
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        )
    )
    release = verified_draft_release()
    commands: list[tuple[str, ...]] = []

    class InteractiveInput(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", InteractiveInput())

    def confirm(_prompt: str) -> str:
        return "yes"

    monkeypatch.setattr("builtins.input", confirm)

    def run(*arguments: str, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(arguments)
        if arguments[:3] == ("gh", "release", "view"):
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps(draft_release_payload()), ""
            )
        if arguments[:2] == ("gh", "api"):
            return subprocess.CompletedProcess(arguments, 0, remote_asset_digests_payload(), "")
        if arguments[:3] == ("gh", "release", "edit"):
            return subprocess.CompletedProcess(arguments, 1, "", "connection lost")
        fail_unexpected(arguments)

    monkeypatch.setattr(rp, "run", run)
    with pytest.raises(rp.ReleasePublishError, match="inspect GitHub before retrying"):
        rp.promote_verified_draft(request, workflow, release)
    assert (
        len([arguments for arguments in commands if arguments[:3] == ("gh", "release", "edit")])
        == 1
    )


def test_main_keeps_verified_assets_until_promotion_then_cleans_temporary_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    request = signed_request(tmp_path)
    workflow = rp.WorkflowRun.model_validate(
        workflow_run_payload(
            status="completed", conclusion="success", jobs=required_workflow_jobs()
        )
    )
    release = rp.DraftRelease.model_validate(draft_release_payload())
    allocated: list[Path] = []

    def preflight(_tag: str, _notes: Path, _email: str, _key_item: str) -> rp.Request:
        return request

    def execute(_request: rp.Request) -> rp.WorkflowRun:
        return workflow

    monkeypatch.setattr(rp, "preflight", preflight)
    monkeypatch.setattr(rp, "execute", execute)

    def verify(
        _tag: str, _commit: str, directory: Path, _run_id: int | None = None
    ) -> rp.DraftRelease:
        allocated.append(directory)
        (directory / "fixture").write_bytes(b"verified")
        return release

    def promote(_request: rp.Request, _workflow: rp.WorkflowRun, _release: rp.DraftRelease) -> bool:
        assert allocated[0].is_dir()
        assert (allocated[0] / "fixture").read_bytes() == b"verified"
        return True

    monkeypatch.setattr(rp, "verify_draft_assets", verify)
    monkeypatch.setattr(rp, "promote_verified_draft", promote)
    assert (
        rp.main(
            [
                "--tag",
                request.tag,
                "--notes-file",
                str(request.notes_file),
                "--verified-email",
                request.verified_email,
                "--key-item",
                request.key_item,
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert len(allocated) == 1
    assert not allocated[0].exists()
