import json
import re
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
from typer.testing import CliRunner

from repo_tools import bench, benchmarking, cli, gallery_operations
from repo_tools.release import trust as release_trust

runner = CliRunner()


def unstyled(output: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", output)


CLI_USAGE_ERROR = 2
COMPARE_ITERATIONS = 19
COMPARE_SAMPLES = 4
GALLERY_FAILURE = "bad gallery asset"


def test_root_help_lists_command_groups() -> None:
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    commands = ("data", "lint", "bench", "gallery", "release", "agent")
    assert all(name in result.stdout for name in commands)


def test_nested_help_lists_trust_commands() -> None:
    result = runner.invoke(cli.app, ["release", "trust", "--help"])
    assert result.exit_code == 0
    assert all(name in result.stdout for name in ("tag", "assets", "publish"))


def test_data_help_lists_get_and_dataset_option() -> None:
    data_help = runner.invoke(cli.app, ["data", "--help"])
    get_help = runner.invoke(cli.app, ["data", "get", "--help"])

    assert data_help.exit_code == 0
    assert "get" in unstyled(data_help.output)
    assert get_help.exit_code == 0
    assert "--dataset" in unstyled(get_help.output)


def test_agent_help_lists_both_commands() -> None:
    result = runner.invoke(cli.app, ["agent", "--help"])
    assert result.exit_code == 0
    assert all(name in result.stdout for name in ("capture-answer", "post-answer"))


def test_trust_assets_help_lists_provenance_options() -> None:
    result = runner.invoke(cli.app, ["release", "trust", "assets", "--help"])
    assert result.exit_code == 0
    options = ("--directory", "--bundle", "--tag", "--commit", "--run-id")
    assert all(option in unstyled(result.output) for option in options)


def test_bench_arguments_reach_existing_validation() -> None:
    result = runner.invoke(cli.app, ["bench", "synthetic", "--iterations", "0"])
    assert result.exit_code == CLI_USAGE_ERROR


def test_compare_parses_workload_options_after_workload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    result_path = tmp_path / "comparison.json"
    result_path.write_text(json.dumps({"answers_equal": True}), encoding="utf-8")
    workloads: list[benchmarking.WorkloadArgs] = []
    comparisons: list[benchmarking.ComparisonArgs] = []

    def compare(args: benchmarking.ComparisonArgs, workload: benchmarking.WorkloadArgs) -> Path:
        comparisons.append(args)
        workloads.append(workload)
        return result_path

    monkeypatch.setattr(benchmarking, "compare", compare)
    result = runner.invoke(
        cli.app,
        [
            "bench",
            "compare",
            "--before",
            "base",
            "--after",
            "head",
            "--before-workers",
            "2",
            "--after-workers",
            "3",
            "synthetic",
            "--iterations",
            str(COMPARE_ITERATIONS),
            "--samples",
            str(COMPARE_SAMPLES),
        ],
    )

    assert result.exit_code == 0
    assert result.stdout.strip() == str(result_path)
    assert len(workloads) == 1
    assert workloads[0].iterations == COMPARE_ITERATIONS
    assert workloads[0].samples == COMPARE_SAMPLES
    assert comparisons == [benchmarking.ComparisonArgs("base", "head", 2, 3)]


def test_compare_rejects_options_for_another_workload() -> None:
    result = runner.invoke(
        cli.app,
        [
            "bench",
            "compare",
            "--before",
            "base",
            "--after",
            "head",
            "--before-workers",
            "1",
            "--after-workers",
            "1",
            "synthetic",
            "--width",
            "10",
        ],
    )

    assert result.exit_code == CLI_USAGE_ERROR
    assert "--width is not valid for synthetic" in unstyled(result.output)


def test_compare_requires_the_selected_workload_options() -> None:
    result = runner.invoke(
        cli.app,
        [
            "bench",
            "compare",
            "--before",
            "base",
            "--after",
            "head",
            "--before-workers",
            "1",
            "--after-workers",
            "1",
            "table-build",
        ],
    )

    assert result.exit_code == CLI_USAGE_ERROR
    assert "--width is required for this workload" in unstyled(result.output)


def test_revision_worker_uses_script_path_and_selected_worktree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "checkout"
    worktree.mkdir()
    record_path = tmp_path / "record.json"
    commit = "a" * 40
    record_path.write_text(
        json.dumps({"commit": commit, "raw_samples_seconds": [1.0]}),
        encoding="utf-8",
    )
    workload = benchmarking.WorkloadArgs("synthetic", history_dir=tmp_path, iterations=7)
    observed: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        observed.append(command)
        assert kwargs["cwd"] == worktree
        env = cast(dict[str, str], kwargs["env"])
        assert env["POPCIRCLES_BENCH_ROOT"] == str(worktree)
        return subprocess.CompletedProcess(command, 0, f"{record_path}\n", "")

    monkeypatch.setattr(subprocess, "run", run)

    measured, path = benchmarking.run_revision(worktree, commit, workload, tmp_path)

    assert path == record_path
    assert measured["commit"] == commit
    worker = Path(bench.__file__).resolve().parent / "worker.py"
    assert observed[0][:2] == [sys.executable, str(worker)]
    assert observed[0][2:4] == ["synthetic", "--iterations"]


def test_internal_measurement_uses_script_path_and_worker_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        observed.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps({"returncode": 0}), "")

    monkeypatch.setattr(subprocess, "run", run)

    result = benchmarking.run_captured(["popcircles", "circle", "--radius-km", "10"], workers=3)

    assert result["returncode"] == 0
    worker = Path(bench.__file__).resolve().parent / "worker.py"
    assert observed[0][:3] == [sys.executable, str(worker), "_capture"]
    request = json.loads(observed[0][3])
    assert request == {"command": ["popcircles", "circle", "--radius-km", "10"], "workers": 3}


def test_internal_capture_request_dispatches_validated_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[list[str], int]] = []

    def capture(command: list[str], workers: int) -> None:
        captured.append((command, workers))

    monkeypatch.setattr(benchmarking, "capture", capture)

    result = runner.invoke(
        cli.app,
        ["bench", "_capture", json.dumps({"command": ["benchmark", "--help"], "workers": 3})],
    )

    assert result.exit_code == 0
    assert captured == [(["benchmark", "--help"], 3)]


def test_gallery_publish_dispatches_refresh_option(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []

    def capture(*, refresh_country_sweep: bool = False) -> None:
        called.append(refresh_country_sweep)

    monkeypatch.setattr(gallery_operations, "publish", capture)
    result = runner.invoke(cli.app, ["gallery", "publish", "--refresh-country-sweep"])

    assert result.exit_code == 0
    assert called == [True]


def test_gallery_subcommand_help_shows_typer_parameters() -> None:
    publish_help = runner.invoke(cli.app, ["gallery", "publish", "--help"])
    stage_help = runner.invoke(cli.app, ["gallery", "stage", "--help"])

    assert publish_help.exit_code == 0
    assert "refresh-country" in publish_help.stdout
    assert stage_help.exit_code == 0
    assert "asset_name" in stage_help.stdout


def test_gallery_stage_maps_operation_failure_to_cli_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(_asset_name: str) -> None:
        raise gallery_operations.PublishGalleryError(GALLERY_FAILURE)

    monkeypatch.setattr(gallery_operations, "stage", fail)

    result = runner.invoke(cli.app, ["gallery", "stage", "gallery.zip"])

    assert result.exit_code == 1
    assert f"repo-tools gallery: {GALLERY_FAILURE}" in result.output


def test_trust_tag_dispatch_forwards_authorization_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[str] = []

    def capture(arguments: list[str] | None = None) -> int:
        received.extend(arguments or [])
        return 0

    monkeypatch.setattr(release_trust, "main", capture)
    result = runner.invoke(
        cli.app,
        ["release", "trust", "tag", "--tag", "v1.2.3", "--commit", "a" * 40],
    )

    assert result.exit_code == 0
    assert received == ["tag", "--tag", "v1.2.3", "--commit", "a" * 40]


def test_trust_manifest_dispatch_forwards_release_inputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    received: list[str] = []

    def capture(arguments: list[str] | None = None) -> int:
        received.extend(arguments or [])
        return 0

    monkeypatch.setattr(release_trust, "main", capture)
    result = runner.invoke(
        cli.app,
        [
            "release",
            "trust",
            "manifest",
            "--directory",
            str(tmp_path / "dist"),
            "--wheels",
            str(tmp_path / "wheels"),
            "--candidates",
            str(tmp_path / "candidates"),
            "--tag",
            "v1.2.3",
            "--commit",
            "a" * 40,
            "--run-id",
            "123",
        ],
    )

    assert result.exit_code == 0
    assert received == [
        "manifest",
        "--directory",
        str(tmp_path / "dist"),
        "--wheels",
        str(tmp_path / "wheels"),
        "--candidates",
        str(tmp_path / "candidates"),
        "--tag",
        "v1.2.3",
        "--commit",
        "a" * 40,
        "--run-id",
        "123",
    ]


def test_trust_assets_dispatch_forwards_run_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    received: list[str] = []

    def capture(arguments: list[str] | None = None) -> int:
        received.extend(arguments or [])
        return 0

    monkeypatch.setattr(release_trust, "main", capture)
    result = runner.invoke(
        cli.app,
        [
            "release",
            "trust",
            "assets",
            "--directory",
            str(tmp_path / "dist"),
            "--tag",
            "v0.4.7",
            "--commit",
            "a" * 40,
            "--run-id",
            "456",
        ],
    )

    assert result.exit_code == 0
    assert received == [
        "assets",
        "--directory",
        str(tmp_path / "dist"),
        "--tag",
        "v0.4.7",
        "--commit",
        "a" * 40,
        "--run-id",
        "456",
    ]


def test_trust_publish_dispatch_forwards_run_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    received: list[str] = []

    def capture(arguments: list[str] | None = None) -> int:
        received.extend(arguments or [])
        return 0

    monkeypatch.setattr(release_trust, "main", capture)
    result = runner.invoke(
        cli.app,
        [
            "release",
            "trust",
            "publish",
            "--directory",
            str(tmp_path / "dist"),
            "--bundle",
            str(tmp_path / release_trust.BUNDLE),
            "--tag",
            "v0.4.7",
            "--commit",
            "a" * 40,
            "--run-id",
            "789",
        ],
    )

    assert result.exit_code == 0
    assert received == [
        "publish",
        "--directory",
        str(tmp_path / "dist"),
        "--bundle",
        str(tmp_path / release_trust.BUNDLE),
        "--tag",
        "v0.4.7",
        "--commit",
        "a" * 40,
        "--run-id",
        "789",
    ]
