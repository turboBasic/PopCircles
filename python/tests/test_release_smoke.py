import re
from pathlib import Path

import pytest

import repo_tools.release.smoke as rs
import repo_tools.release.trust as rt

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
ROOT = WORKFLOWS.parent.parent


def workflow(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_homebrew_smoke_calls_the_native_candidate_workflow() -> None:
    text = workflow("homebrew-smoke.yml")
    assert set(jobs_of(text)) == {"build"}
    assert "uses: ./.github/workflows/build-binaries.yml" in text
    assert "standalone_candidate: true" in text
    assert "tap_ref:" not in text
    assert "workflow_dispatch:" not in text
    assert "      - Cargo.toml\n" in text
    assert "      - python/src/pyproject.toml\n" in text


def subjects(found: list[str]) -> list[str]:
    return [finding.split(":")[0] for finding in found]


def test_the_expected_artifacts_are_the_build_matrix() -> None:
    triples = re.findall(r"^\s*triple:\s*(\S+)$", workflow("build-binaries.yml"), re.MULTILINE)
    assert set(rs.ARTIFACTS) == {
        f"popcircles-{kind}-{triple}"
        for triple in triples
        for kind in ("wheel", "standalone-candidate")
    }


def test_complete_archives_use_the_documented_native_build_floors() -> None:
    text = workflow("build-binaries.yml")
    jobs = jobs_of(text)
    assert set(jobs) == {"build"}
    build = jobs["build"]
    assert "runner: macos-15\n            triple: aarch64-apple-darwin" in build
    assert "runner: ubuntu-24.04\n            triple: x86_64-unknown-linux-gnu" in build
    assert "name: Release target (${{ matrix.triple }})" in build
    assert "needs:" not in build
    assert "actions/download-artifact" not in build
    ordered = [
        "mise run build",
        "name: Build the CPython 3.14 platform wheel",
        "name: Build the standalone archive candidate from the verified wheel",
        "name: Smoke-test the exact wheel and standalone candidate",
        "name: Rehash the installed-smoke artifacts before handoff",
        "name: popcircles-wheel-${{ matrix.triple }}",
        "name: popcircles-standalone-candidate-${{ matrix.triple }}",
    ]
    assert build.count("mise run build") == 1
    positions = [build.index(step) for step in ordered]
    assert positions == sorted(positions)
    assert "popcircles-$TRIPLE" not in build
    assert "private_runtime_packaging" not in build
    assert "repo_tools.release.artifacts" not in build
    assert "package:python" not in build
    assert "build/private-runtime" not in build
    wheel_worker_steps = [
        "name: Build the release worker at the platform floor",
        "name: Build the CPython 3.14 platform wheel",
        "--archive-worker build/target/release/popcircles",
        '--wheel-evidence "build/wheel-evidence/$TRIPLE.json"',
    ]
    positions = [build.index(step) for step in wheel_worker_steps]
    assert positions == sorted(positions)
    assert re.findall(r"^\s*if: (.+)$", text, re.MULTILINE) == [
        "inputs.standalone_candidate",
        "inputs.standalone_candidate",
        "inputs.standalone_candidate",
        "inputs.standalone_candidate",
    ]
    candidate_smoke = build.split("name: Smoke-test the exact wheel and standalone candidate", 1)[1]
    assert "mise run --skip-deps smoke:python-runtime" in candidate_smoke
    assert "POPCIRCLES_SKIP_HOMEBREW_SMOKE" not in candidate_smoke
    assert "wheels=(build/wheels/*.whl)" in candidate_smoke
    assert 'test -f "${wheels[0]}"' in candidate_smoke
    assert '--wheel "${wheels[0]}"' in candidate_smoke
    assert '--wheel-evidence "build/wheel-evidence/$TRIPLE.json"' in candidate_smoke
    assert (
        '--archive "build/standalone/$TRIPLE/popcircles-candidate-$TRIPLE.tar.gz"'
        in candidate_smoke
    )
    assert (
        '--archive-evidence "build/standalone/$TRIPLE/popcircles-candidate-$TRIPLE.json"'
        in candidate_smoke
    )
    assert not re.search(r"continue-on-error:|\|\| true", text)


def test_wheel_build_stages_the_worker_into_cibuildwheels_source_copy() -> None:
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    mise = (ROOT / "mise.toml").read_text(encoding="utf-8")
    task = mise.split('[tasks."package:wheel"]', maxsplit=1)[1]

    assert 'build-frontend = "pip"' in project
    assert 'skip = "*-musllinux_*"' in project
    assert "staged_worker=python/src/population_circles/_native/popcircles" in task
    assert task.index('cp "$worker" "$staged_worker"') < task.index("cibuildwheel")
    assert 'export CIBW_ENVIRONMENT="POPCIRCLES_WORKER_SHA256=$worker_sha256"' in task


def test_macos_wheel_repair_preserves_the_declared_deployment_floor() -> None:
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert 'repair-wheel-command = "MACOSX_DEPLOYMENT_TARGET=15.0 delocate-wheel ' in project


def test_the_smoke_dispatches_the_workflow_this_script_watches() -> None:
    text = workflow(rs.WORKFLOW)
    assert re.search(r"^\s*workflow_dispatch:$", text, re.MULTILINE)
    assert "uses: ./.github/workflows/build-binaries.yml" in text


# A smoke publishes nothing because its workflow declares no job that could,
# and neither wrapper tells its jobs apart by the event. Both are properties of the files, so this
# is where they are checked — at run time there is nothing left to look at.
def test_the_smoke_workflow_can_neither_publish_nor_write() -> None:
    text = workflow(rs.WORKFLOW)
    assert "contents: write" not in text
    assert "gh release" not in text


def test_neither_wrapper_forks_on_the_event() -> None:
    for name in (rs.WORKFLOW, "release.yml"):
        assert "github.event_name" not in workflow(name)


def test_a_skipped_job_is_not_a_finding() -> None:
    skipped = [
        rs.Job("skipped", "Gate", "https://example.invalid/1"),
        rs.Job("success", "build / Build aarch64-apple-darwin", "https://example.invalid/2"),
    ]
    assert rs.findings(skipped, frozenset(rs.ARTIFACTS)) == []


def test_a_failed_leg_and_a_missing_artifact_are_each_named() -> None:
    failed = [rs.Job("failure", "build / Build aarch64-apple-darwin", "https://example.invalid/2")]
    found = rs.findings(failed, frozenset({rs.ARTIFACTS[1]}))
    assert subjects(found) == [
        "build / Build aarch64-apple-darwin",
        *(name for index, name in enumerate(rs.ARTIFACTS) if index != 1),
    ]
    assert "failure" in found[0]


def jobs_of(text: str) -> dict[str, str]:
    return dict(
        re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:|\Z)", text.split("\njobs:\n")[1])
    )


def steps_of(job: str) -> list[str]:
    return re.split(r"(?m)^      - ", job.split("    steps:\n")[1])[1:]


def action_step(job: str, action: str) -> str:
    matches = [
        step
        for step in steps_of(job)
        if step.startswith(f"uses: {action}@") or f"uses: {action}@" in step
    ]
    assert len(matches) == 1
    return matches[0]


def paths_of(step: str) -> set[str]:
    return set(re.findall(r"^            (dist/\S+)$", step, re.MULTILINE))


def test_the_release_chain_gates_publish_behind_attestation() -> None:
    text = workflow("release.yml")
    jobs = jobs_of(text)
    assert set(jobs) == {"authorize", "gate", "build", "attest", "publish"}
    for job, needs in (
        ("gate", "authorize"),
        ("build", "gate"),
        ("attest", "build"),
        ("publish", "attest"),
    ):
        assert re.findall(r"^    needs: (.+)$", jobs[job], re.MULTILINE) == [needs]
    assert not re.search(r"^\s*(?:if|continue-on-error):", text, re.MULTILINE)
    assert "|| true" not in text
    assert "group: release-${{ github.ref }}" in text
    assert "cancel-in-progress: false" in text


def test_only_attest_and_publish_receive_write_identity() -> None:
    text = workflow("release.yml")
    assert re.findall(r"^permissions:\n  (.+)$", text, re.MULTILINE) == ["contents: read"]
    for name, job in jobs_of(text).items():
        writes = re.findall(r"^\s*([\w-]+): write$", job, re.MULTILINE)
        assert set(writes) == {"attest": {"id-token", "attestations"}, "publish": {"contents"}}.get(
            name, set()
        )
        assert "write-all" not in job
        if name == "attest":
            assert "      contents: read\n" in job


def test_the_attest_job_names_each_payload_subject() -> None:
    text = workflow("release.yml")
    attest = jobs_of(text)["attest"]
    step = action_step(attest, "actions/attest")
    assert "actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6 # v4" in step
    assert "id: attest\n" in step
    assert "          subject-path: dist/*\n" in step
    assert "predicate" not in step
    assert "sbom" not in step
    steps = steps_of(attest)
    inventory = next(
        i for i, s in enumerate(steps) if "mise run release:trust -- assets --directory dist" in s
    )
    assert "run: mise run release:trust -- assets --directory dist" in steps[inventory]
    assert all(f"--{name}" not in steps[inventory] for name in ("tag", "commit", "run-id"))
    signing = steps.index(step)
    verification = next(
        i
        for i, s in enumerate(steps)
        if 'cp "${{ steps.attest.outputs.bundle-path }}" dist/provenance.sigstore.json' in s
    )
    upload = action_step(attest, "actions/upload-artifact")
    assert inventory < signing < verification < steps.index(upload)
    assert "name: release-assets\n" in upload
    assert "          path: dist/*\n" in upload
    assert "if-no-files-found: error\n" in upload


def test_attest_downloads_only_the_current_runs_build_artifacts() -> None:
    downloads = [
        step
        for step in steps_of(jobs_of(workflow("release.yml"))["attest"])
        if "uses: actions/download-artifact" in step
    ]
    assert len(downloads) == len(("wheels", "archives"))
    assert "pattern: popcircles-wheel-*" in downloads[0]
    assert "path: incoming/wheels" in downloads[0]
    assert "pattern: popcircles-standalone-candidate-*" in downloads[1]
    assert "path: incoming/candidates" in downloads[1]
    for download in downloads:
        assert not re.search(
            r"^          (?:name|run-id|repository|github-token):", download, re.MULTILINE
        )


def test_publish_downloads_only_the_attested_handoff() -> None:
    publish = jobs_of(workflow("release.yml"))["publish"]
    download = action_step(publish, "actions/download-artifact")
    assert "          name: release-assets\n" in download
    assert "          path: dist\n" in download
    assert not re.search(
        r"^          (?:pattern|merge-multiple|run-id|repository|github-token):",
        download,
        re.MULTILINE,
    )
    steps = steps_of(publish)
    assert steps.index(download) < next(
        i for i, s in enumerate(steps) if "release:trust -- publish" in s
    )


@pytest.mark.parametrize(("job", "command"), [("attest", "assets"), ("publish", "publish")])
def test_both_jobs_prepare_the_event_commit_and_verify_the_same_policy(
    job: str, command: str
) -> None:
    body = jobs_of(workflow("release.yml"))[job]
    checkout = action_step(body, "actions/checkout")
    assert "          ref: ${{ github.sha }}\n" in checkout
    assert "          persist-credentials: false\n" in checkout
    action_step(body, "jdx/mise-action")
    steps = steps_of(body)
    sync = next(i for i, s in enumerate(steps) if "run: uv sync --locked\n" in s)
    verify = next(s for s in steps if f"release:trust -- {command}" in s and "--bundle" in s)
    assert steps.index(checkout) < sync < steps.index(verify)
    assert f"mise run release:trust -- {command} --directory dist" in verify
    assert '--bundle dist/provenance.sigstore.json --tag "$TAG" --commit "$COMMIT"' in verify
    for key, value in (
        ("GH_TOKEN", "github.token"),
        ("GH_REPO", "github.repository"),
        ("TAG", "github.ref_name"),
        ("COMMIT", "github.sha"),
        ("RUN_ID", "github.run_id"),
    ):
        assert f"          {key}: ${{{{ {value} }}}}\n" in verify


def test_no_existing_release_mutation_remains() -> None:
    text = workflow("release.yml")
    assert "--clobber" not in text
    assert "gh release upload" not in text
    assert "gh release view" not in text


def test_the_wrappers_and_shared_build_cannot_delegate_write_permissions() -> None:
    for name in ("build-binaries.yml", "release-smoke.yml"):
        text = workflow(name)
        assert not re.search(r"^\s*[\w-]+: (?:write|write-all)$", text, re.MULTILINE)
        assert "permissions:\n  contents: read\n" in text
        assert "gh release" not in text
        assert "actions/attest" not in text
    for name in ("release.yml", "release-smoke.yml"):
        calls = re.findall(r"^    uses: (.+)$", workflow(name), re.MULTILINE)
        assert calls == ["./.github/workflows/build-binaries.yml"]
    assert not re.search(r"^    uses:", workflow("build-binaries.yml"), re.MULTILINE)


def test_the_attester_is_the_release_workflow_itself() -> None:
    assert (
        rt.signer("turboBasic/PopCircles") == "turboBasic/PopCircles/.github/workflows/release.yml"
    )
    attest = jobs_of(workflow("release.yml"))["attest"]
    assert "uses:" not in attest.split("    steps:\n")[0]


def test_standalone_candidate_is_required_for_release_and_read_only_smoke() -> None:
    build = workflow("build-binaries.yml")
    smoke = workflow("release-smoke.yml")
    release = workflow("release.yml")

    assert "standalone_candidate:" in build
    assert "if: inputs.standalone_candidate" in build
    assert "standalone_candidate: true" in smoke
    assert "standalone_candidate: true" in release
    assert "name: Bind the exact smoke-tested packages to this run" in release
