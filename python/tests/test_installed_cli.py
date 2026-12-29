# pyright: reportPrivateUsage=false
# ruff: noqa: PLR2004, SLF001
# cspell:ignore MPLCONFIGDIR capfd

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from shapely.geometry.base import BaseGeometry

from population_circles import composition, runtime_composition
from population_circles.application.ports import PopulationCommandResult, PopulationRunner
from population_circles.application.use_cases.circle_result import CircleResultCollaborators
from population_circles.application.use_cases.render_map import (
    RenderMapCollaborators,
    RenderMapFileRequest,
)
from population_circles.documents.result_document import Answer
from population_circles.infrastructure import popcircles_cli
from population_circles.infrastructure.geodata.dataset_registry import REPO_ROOT, load
from population_circles.infrastructure.installed_runtime import InstalledRuntime
from population_circles.presentation import installed_cli
from population_circles_test_support import document


def write_worker(path: Path, source: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture(scope="module")
def installed_package(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    site = tmp_path_factory.mktemp("installed-site")
    package = site / "population_circles"
    shutil.copytree(REPO_ROOT / "python" / "src" / "population_circles", package)
    support_data = package / "data"
    support_data.mkdir()
    for filename in ("registry.toml", "config.toml", "presentation.toml"):
        shutil.copyfile(REPO_ROOT / "data" / filename, support_data / filename)
    registry = load()
    for dataset in registry.datasets.values():
        if dataset.fetch_url is None:
            source = REPO_ROOT / dataset.path
            destination = support_data / Path(dataset.path).relative_to("data")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
    worker = REPO_ROOT / "build" / "target" / "debug" / "popcircles"
    if not worker.is_file():
        subprocess.run(
            ["mise", "run", "build"],  # noqa: S607 — fixed local build task
            cwd=REPO_ROOT,
            check=True,
        )
        worker = REPO_ROOT / "build" / "target" / "release" / "popcircles"
    native = package / "_native"
    native.mkdir()
    shutil.copyfile(worker, native / "popcircles")
    (native / "popcircles").chmod(0o755)
    return site, package


def invoke_installed(
    site: Path, cwd: Path, *arguments: str, data_home: Path
) -> subprocess.CompletedProcess[bytes]:
    environment = {
        **os.environ,
        "HOME": str(data_home.parent),
        "XDG_DATA_HOME": str(data_home),
        "PATH": "",
        "PYTHONPATH": str(site),
        "MPLCONFIGDIR": str(data_home / "matplotlib"),
    }
    return subprocess.run(  # noqa: S603 — controlled test arguments and fixed interpreter
        [
            sys.executable,
            "-m",
            "population_circles.presentation.installed_cli",
            *arguments,
        ],
        cwd=cwd,
        env=environment,
        capture_output=True,
        check=False,
    )


def test_numeric_and_grid_commands_use_the_relocated_worker_from_unrelated_cwd(
    installed_package: tuple[Path, Path], tmp_path: Path
) -> None:
    site, package = installed_package
    caller = tmp_path / "outside checkout with spaces"
    caller.mkdir()
    data_home = tmp_path / "user data"

    distance = invoke_installed(
        site, caller, "distance", "48", "11", "40", "-74", data_home=data_home
    )
    assert distance.returncode == 0
    assert distance.stderr == b""
    assert json.loads(distance.stdout)["document"] == "distance"

    grid = invoke_installed(
        site,
        caller,
        "grid",
        "describe",
        "--dataset",
        "population-count-2020-30arcsec",
        data_home=data_home,
    )
    assert grid.returncode == 0
    assert json.loads(grid.stdout)["result"]["width"] == 43200
    assert package.joinpath("_native/popcircles").is_file()
    assert not (caller / "build" / "target" / "release" / "popcircles").exists()


def test_help_and_version_forward_to_the_installed_rust_cli(
    installed_package: tuple[Path, Path], tmp_path: Path
) -> None:
    site, _ = installed_package
    caller = tmp_path / "outside checkout"
    caller.mkdir()
    data_home = tmp_path / "user data"

    version = invoke_installed(site, caller, "--version", data_home=data_home)
    assert version.returncode == 0
    assert version.stdout.startswith(b"popcircles ")
    assert version.stderr == b""

    table_help = invoke_installed(site, caller, "table", "--help", data_home=data_home)
    assert table_help.returncode == 0
    assert b"Usage: popcircles table" in table_help.stdout
    assert b"query" in table_help.stdout

    query_help = invoke_installed(site, caller, "table", "query", "--help", data_home=data_home)
    assert query_help.returncode == 0
    assert b"Usage: popcircles table query" in query_help.stdout


def test_country_configuration_uses_package_resources_and_data_fetch_errors_keep_status(
    installed_package: tuple[Path, Path], tmp_path: Path
) -> None:
    site, package = installed_package
    caller = tmp_path / "elsewhere"
    caller.mkdir()
    data_home = tmp_path / "xdg"
    combinations = invoke_installed(site, caller, "country", "combinations", data_home=data_home)
    assert combinations.returncode == 0
    assert b'document":"country-combinations' in combinations.stdout

    country_list = invoke_installed(site, caller, "country", "list", data_home=data_home)
    assert country_list.returncode == 3
    assert str(data_home / "popcircles").encode() in country_list.stderr
    assert package.joinpath("data/registry.toml").is_file()


def test_invalid_rust_input_keeps_status_and_does_not_write_answer_json(
    installed_package: tuple[Path, Path], tmp_path: Path
) -> None:
    site, _ = installed_package
    caller = tmp_path / "caller"
    caller.mkdir()
    result = invoke_installed(
        site,
        caller,
        "distance",
        "not-a-latitude",
        "0",
        "1",
        "1",
        data_home=tmp_path / "xdg",
    )
    assert result.returncode == 2
    assert result.stdout == b""
    assert b"invalid value" in result.stderr


def test_combined_search_refuses_existing_outputs_before_starting_worker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    existing = tmp_path / "answer.json"
    existing.write_text("keep", encoding="utf-8")
    runtime = InstalledRuntime(tmp_path / "missing worker", tmp_path, tmp_path / "data")
    status = installed_cli.run(
        [
            "smallest-for-share",
            "--share",
            "50",
            "--map",
            "--output",
            str(existing),
        ],
        runtime,
    )
    assert status == 2
    assert existing.read_text(encoding="utf-8") == "keep"
    assert "refusing to overwrite" in capsys.readouterr().err


def test_combined_search_names_match_the_rust_query_resolution_rules() -> None:
    world = document()
    world["provenance"]["grid"] = {"lon_step": 10.0, "lat_step": -10.0}
    assert (
        installed_cli._output_stem(json.dumps(world).encode(), "most-populous-1000km")
        == "most-populous-1000km-600arcmin"
    )

    country = document("country-smallest")
    country["result"] = {
        "country": {"id": "XX"},
        "selection": {"resolution": 2},
    }
    assert (
        installed_cli._output_stem(json.dumps(country).encode(), "smallest-for-share-50")
        == "country-XX-smallest-for-share-50-r2"
    )


def test_combined_search_stages_json_and_map_in_the_caller_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = document()
    payload["provenance"]["grid"] = {"lon_step": 1 / 60, "lat_step": -1 / 60}
    response = json.dumps(payload).encode()
    runtime = InstalledRuntime(tmp_path / "worker", tmp_path, tmp_path / "data")

    def worker(
        stage: str,
        arguments: list[str],
        *,
        accepted_exit_codes: tuple[int, ...] = (0,),
    ) -> PopulationCommandResult:
        _ = stage, arguments, accepted_exit_codes
        return subprocess.CompletedProcess([], 0, stdout=response, stderr=b"")

    def circle_collaborators(
        _support: Path | None = None,
        _data: Path | None = None,
        run_population_command: PopulationRunner | None = None,
    ) -> CircleResultCollaborators:
        def boundaries(_answer: Answer) -> Mapping[str, BaseGeometry]:
            return {}

        return CircleResultCollaborators(
            run_population_command=run_population_command or worker,
            load_boundaries=boundaries,
            publish_file=lambda _path, _content: None,
        )

    def render(request: RenderMapFileRequest, _collaborators: RenderMapCollaborators) -> None:
        request.output_path.write_bytes(b"png")

    def runner_for(
        _runtime: InstalledRuntime, _config: Path | None, _log_level: str
    ) -> PopulationRunner:
        return worker

    def map_collaborators(_support: Path, _data: Path) -> RenderMapCollaborators:
        return cast(RenderMapCollaborators, Mock())

    def unchanged(
        result: dict[str, object], _boundaries: Mapping[str, BaseGeometry]
    ) -> dict[str, object]:
        return result

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(installed_cli, "_runner", runner_for)
    monkeypatch.setattr(composition, "circle_result_collaborators", circle_collaborators)
    monkeypatch.setattr(
        "population_circles.application.use_cases.territory_coverage.enrich_document", unchanged
    )
    monkeypatch.setattr(runtime_composition, "render_map_collaborators", map_collaborators)
    monkeypatch.setattr("population_circles.application.use_cases.render_map.render_file", render)

    status = installed_cli.run(
        [
            "smallest-for-share",
            "--share",
            "50",
            "--map",
            "--output",
            "answer.json",
            "--map-output",
            "answer.png",
        ],
        runtime,
    )
    captured = capsys.readouterr()
    assert status == 0, captured.err
    assert json.loads(captured.out) == payload
    assert "Map saved to answer.png" in captured.err
    assert json.loads((tmp_path / "answer.json").read_bytes()) == payload
    assert (tmp_path / "answer.png").read_bytes() == b"png"


def test_saved_result_map_uses_the_existing_render_use_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "saved.json"
    source.write_text("{}", encoding="utf-8")
    runtime = InstalledRuntime(tmp_path / "worker", tmp_path, tmp_path / "data")

    def collaborators(_support_root: Path, _data_root: Path) -> RenderMapCollaborators:
        return cast(RenderMapCollaborators, Mock())

    rendered: list[RenderMapFileRequest] = []

    def render(request: RenderMapFileRequest, _collaborators: RenderMapCollaborators) -> None:
        rendered.append(request)
        request.output_path.write_bytes(b"png")

    monkeypatch.setattr(runtime_composition, "render_map_collaborators", collaborators)
    monkeypatch.setattr("population_circles.application.use_cases.render_map.render_file", render)

    status = installed_cli.run(
        ["map", "--input", str(source), "--output", str(tmp_path / "map.png"), "--no-coastlines"],
        runtime,
    )
    output = capsys.readouterr().out
    assert status == 0
    assert output == f"{tmp_path / 'map.png'}\n"
    assert len(rendered) == 1
    assert (tmp_path / "map.png").read_bytes() == b"png"


def test_missing_malformed_incomplete_and_failed_workers_keep_cli_errors(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    runtime = InstalledRuntime(tmp_path / "missing", tmp_path, tmp_path / "data")
    assert installed_cli.run(["distance", "0", "0", "1", "1"], runtime) == 1
    assert "worker is missing" in capfd.readouterr().err

    for source, expected in (
        ("print('not json')", "invalid JSON"),
        ('print(\'{\\"document\\": \\"distance\\"}\')', "incomplete result document"),
    ):
        worker = write_worker(tmp_path / "worker", source)
        runtime = InstalledRuntime(worker, tmp_path, tmp_path / "data")
        assert installed_cli.run(["distance", "0", "0", "1", "1"], runtime) == 1
        assert expected in capfd.readouterr().err

    worker = write_worker(
        tmp_path / "worker", "import sys\nprint('worker diagnostic', file=sys.stderr)\nsys.exit(9)"
    )
    runtime = InstalledRuntime(worker, tmp_path, tmp_path / "data")
    assert installed_cli.run(["distance", "0", "0", "1", "1"], runtime) == 1
    assert "worker diagnostic" in capfd.readouterr().err


def test_finite_worker_deadline_kills_process_and_searches_have_no_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = write_worker(tmp_path / "worker", "import time\ntime.sleep(30)")
    runtime = InstalledRuntime(worker, tmp_path, tmp_path / "data")
    monkeypatch.setattr(popcircles_cli, "WORKER_PROTOCOL_TIMEOUT_SECONDS", 0.05)

    assert installed_cli.run(["distance", "0", "0", "1", "1"], runtime) == 1
    assert "deadline" in capsys.readouterr().err
    monkeypatch.setattr(popcircles_cli, "BOUNDED_OPERATION_TIMEOUT_SECONDS", 0.05)
    assert installed_cli.run(["table", "query", "--input", "table.json"], runtime) == 1
    assert "deadline" in capsys.readouterr().err
    assert installed_cli._worker_timeout(["most-populous", "--radius-km", "1000"]) is None
    assert installed_cli._worker_timeout(["table", "query", "--input", "table.json"]) == 0.05


def test_interrupt_reaps_worker_tree_and_keeps_ledger_available(
    tmp_path: Path,
) -> None:
    worker = tmp_path / "worker"
    descendant_pid = tmp_path / "descendant.pid"
    ledger = tmp_path / "radii.json"
    ledger.write_text('{"radii": []}\n', encoding="utf-8")
    write_worker(
        worker,
        "import json, os, subprocess, sys, time\n"
        "request = json.loads(sys.stdin.readline())\n"
        "if os.environ.get('WORKER_MODE') == 'reuse':\n"
        "    assert '--ledger' in request['args']\n"
        "    ledger_path = request['args'][request['args'].index('--ledger') + 1]\n"
        "    assert json.load(open(ledger_path)) == {'radii': []}\n"
        "    print(json.dumps({'document': 'distance', 'schema_version': 2, 'result': {}}))\n"
        "else:\n"
        f"    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"    open({str(descendant_pid)!r}, 'w').write(str(child.pid))\n"
        "    time.sleep(60)\n",
    )
    source_path = str(REPO_ROOT / "python" / "src")
    answer_json = tmp_path / "answer.json"
    answer_png = tmp_path / "answer.png"
    wrapper = (
        "from pathlib import Path\n"
        "from population_circles.infrastructure.installed_runtime import InstalledRuntime\n"
        "from population_circles.presentation.installed_cli import run\n"
        f"run(['smallest-for-share', '--share', '50', '--ledger', {str(ledger)!r}, "
        f"'--map', '--output', {str(answer_json)!r}, '--map-output', "
        f"{str(answer_png)!r}], InstalledRuntime(Path({str(worker)!r}), "
        f"Path({str(tmp_path)!r}), Path({str(tmp_path / 'data')!r})))\n"
    )
    environment = {**os.environ, "PYTHONPATH": source_path, "WORKER_MODE": "block"}
    command = subprocess.Popen(  # noqa: S603 — controlled test fixture and interpreter
        [sys.executable, "-c", wrapper],
        cwd=tmp_path,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 10
    while not descendant_pid.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert descendant_pid.exists(), "worker did not start its controlled descendant"
    child_pid = int(descendant_pid.read_text(encoding="utf-8"))
    command.send_signal(signal.SIGINT)
    command.communicate(timeout=10)

    for _ in range(100):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        pytest.fail("worker descendant survived Ctrl-C")
    assert ledger.read_text(encoding="utf-8") == '{"radii": []}\n'
    assert not answer_json.exists()
    assert not answer_png.exists()

    environment["WORKER_MODE"] = "reuse"
    resume_wrapper = wrapper.replace(
        f", '--map', '--output', {str(answer_json)!r}, '--map-output', {str(answer_png)!r}",
        "",
    )
    resumed = subprocess.run(  # noqa: S603 — controlled test fixture and interpreter
        [sys.executable, "-c", resume_wrapper],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
    )
    assert resumed.returncode == 0
    assert resumed.stdout, resumed.stderr.decode()
    assert json.loads(resumed.stdout) == {
        "document": "distance",
        "schema_version": 2,
        "result": {},
    }
