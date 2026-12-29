import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from _pytest.monkeypatch import MonkeyPatch
from typer.testing import CliRunner

from population_circles import composition, runtime_composition
from population_circles.application.errors import PopulationApplicationError
from population_circles.application.use_cases import build_gallery, circle_result, render_map
from population_circles.application.use_cases.circle_result import CircleResultRequest
from population_circles.application.use_cases.render_map import RenderMapFileRequest
from population_circles.presentation import cli
from population_circles.presentation.maps import animated_globe

runner = CliRunner()
INVALID_ARGUMENT_EXIT = 2
LATITUDE_STEPS = 12


def test_help_lists_commands() -> None:
    result = runner.invoke(cli.app, ["--help"])

    assert result.exit_code == 0
    assert "circle" in result.stdout
    assert "map" in result.stdout
    assert "globe-animation" in result.stdout
    assert "animated globe as SVG or GIF" in result.stdout
    assert "gallery" in result.stdout


def test_gallery_rejects_identical_paths_with_an_actionable_cli_error(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    def unused_collaborators() -> Mock:
        return Mock()

    monkeypatch.setattr(composition, "gallery_build_collaborators", unused_collaborators)
    path = tmp_path / "gallery"

    result = runner.invoke(
        cli.app,
        ["gallery", "--input", str(path), "--output", str(path)],
    )

    assert result.exit_code == INVALID_ARGUMENT_EXIT
    assert "non-overlapping" in result.output
    assert "directories" in result.output
    assert not path.exists()


def test_gallery_preserves_application_error_reporting_for_workflow_failures(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    error = PopulationApplicationError("country workflow failed")

    def fail_build(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(build_gallery, "build", fail_build)

    result = runner.invoke(
        cli.app,
        ["gallery", "--input", str(tmp_path / "corpus"), "--output", str(tmp_path / "gallery")],
    )

    assert result.exit_code == 1
    assert result.exception is error


def test_circle_requires_dataset() -> None:
    result = runner.invoke(
        cli.app,
        ["circle", "--share", "50", "--cache", "cache", "--output", "map.png"],
    )

    assert result.exit_code == INVALID_ARGUMENT_EXIT


def test_circle_rejects_render_options() -> None:
    result = runner.invoke(
        cli.app,
        [
            "circle",
            "--dataset",
            "world",
            "--share",
            "50",
            "--cache",
            "cache",
            "--output",
            "result.json",
            "--projection",
            "invalid",
        ],
    )

    assert result.exit_code == INVALID_ARGUMENT_EXIT


def test_circle_maps_all_request_options_and_defaults_ledger(monkeypatch: MonkeyPatch) -> None:
    workflow = Mock()
    collaborators = Mock()
    monkeypatch.setattr(circle_result, "search_and_publish_circle_result", workflow)
    monkeypatch.setattr(
        composition, "circle_result_collaborators", Mock(return_value=collaborators)
    )
    document = Path("result.json")

    result = runner.invoke(
        cli.app,
        [
            "circle",
            "--dataset",
            "world",
            "--share",
            "50",
            "--cache",
            "cache",
            "--output",
            str(document),
        ],
    )

    assert result.exit_code == 0
    options = workflow.call_args.args[0]
    assert options == CircleResultRequest(
        "world",
        "50",
        Path("cache"),
        document,
        document.with_suffix(".radii.json"),
    )
    assert workflow.call_args.args[1] is collaborators
    assert "result: result.json" in result.output


def test_circle_maps_nondefault_search_options(monkeypatch: MonkeyPatch) -> None:
    workflow = Mock()
    monkeypatch.setattr(circle_result, "search_and_publish_circle_result", workflow)
    monkeypatch.setattr(composition, "circle_result_collaborators", Mock())

    result = runner.invoke(
        cli.app,
        [
            "circle",
            "--dataset",
            "fixture",
            "--share",
            "75",
            "--cache",
            "table",
            "--output",
            "answer.json",
            "--ledger",
            "search.json",
            "--decimate",
            "10",
            "--spacing",
            "4",
        ],
    )

    assert result.exit_code == 0
    assert workflow.call_args.args[0] == CircleResultRequest(
        "fixture",
        "75",
        Path("table"),
        Path("answer.json"),
        Path("search.json"),
        "10",
        "4",
    )


def test_map_maps_projection_and_coastline_request(monkeypatch: MonkeyPatch) -> None:
    workflow = Mock()
    map_collaborators = Mock()
    monkeypatch.setattr(
        runtime_composition, "render_map_collaborators", Mock(return_value=map_collaborators)
    )
    monkeypatch.setattr(render_map, "render_file", workflow)

    result = runner.invoke(
        cli.app,
        [
            "map",
            "--input",
            "answer.json",
            "--output",
            "map.png",
            "--projection",
            "orthographic",
            "--no-coastlines",
        ],
    )

    assert result.exit_code == 0
    workflow.assert_called_once_with(
        RenderMapFileRequest(
            Path("answer.json"),
            Path("map.png"),
            "orthographic",
            no_coastlines=True,
        ),
        map_collaborators,
    )


def test_map_request_defaults_to_plate_carree_with_coastlines(
    monkeypatch: MonkeyPatch,
) -> None:
    workflow = Mock()
    monkeypatch.setattr(runtime_composition, "render_map_collaborators", Mock())
    monkeypatch.setattr(render_map, "render_file", workflow)

    result = runner.invoke(
        cli.app,
        ["map", "--input", "answer.json", "--output", "map.png"],
    )

    assert result.exit_code == 0
    request = workflow.call_args.args[0]
    assert request == RenderMapFileRequest(
        Path("answer.json"),
        Path("map.png"),
        "plate-carree",
        no_coastlines=False,
    )


def test_globe_animation_accepts_center_and_reports_output(
    monkeypatch: MonkeyPatch,
) -> None:
    workflow = Mock(return_value=Path("globe.svg"))
    monkeypatch.setattr(animated_globe, "render_command", workflow)

    result = runner.invoke(
        cli.app,
        [
            "globe-animation",
            "--centre",
            "20,-10",
            "--output",
            "globe.svg",
            "--output-gif",
            "globe.gif",
            "--svg-sprite",
            "--latitude-steps",
            str(LATITUDE_STEPS),
            "--detalization",
            "2.5",
        ],
    )

    assert result.exit_code == 0
    options = workflow.call_args.args[0]
    assert (options.centre.lat, options.centre.lon) == (20, -10)
    assert options.output == Path("globe.svg")
    assert options.output_gif == Path("globe.gif")
    assert options.svg_sprite is True
    assert options.latitude_steps == LATITUDE_STEPS
    assert options.detalization == pytest.approx(2.5)
    assert "globe.svg" in result.output


def test_globe_animation_maps_default_output_options(
    monkeypatch: MonkeyPatch,
) -> None:
    workflow = Mock(return_value=Path("globe.svg"))
    monkeypatch.setattr(animated_globe, "render_command", workflow)

    result = runner.invoke(
        cli.app,
        ["globe-animation", "--center", "20,-10", "--output", "globe.svg"],
    )

    assert result.exit_code == 0
    options = workflow.call_args.args[0]
    assert options == animated_globe.RenderOptions(
        animated_globe.parse_center("20,-10"),
        Path("globe.svg"),
        output_gif=None,
        svg_sprite=False,
        latitude_steps=None,
        detalization=1,
    )


def test_gallery_maps_paths_into_the_build_request(monkeypatch: MonkeyPatch) -> None:
    gallery = Mock(return_value=([], []))
    monkeypatch.setattr(build_gallery, "build", gallery)

    result = runner.invoke(cli.app, ["gallery", "--input", "corpus", "--output", "gallery"])

    assert result.exit_code == 0
    assert gallery.call_args.args[0].corpus == Path("corpus")
    assert gallery.call_args.args[0].output == Path("gallery")
    assert gallery.call_args.args[0].country_refresh is None


@pytest.mark.parametrize(
    ("option", "expected"),
    [
        ("--refresh-country-sweep", "sweep"),
        ("--refresh-country-coverage", "coverage"),
    ],
)
def test_gallery_maps_country_refresh_modes(
    monkeypatch: MonkeyPatch, option: str, expected: str
) -> None:
    gallery = Mock(return_value=([], []))
    monkeypatch.setattr(build_gallery, "build", gallery)

    result = runner.invoke(
        cli.app,
        ["gallery", "--input", "corpus", "--output", "gallery", option],
    )

    assert result.exit_code == 0
    assert gallery.call_args.args[0].country_refresh == expected


def test_circle_reports_child_diagnostics_without_rendering(monkeypatch: MonkeyPatch) -> None:
    def missing(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if "build" in arguments:
            sys.stderr.write("missing raster; run mise run data:get\n")
        return subprocess.CompletedProcess(arguments, 3, b"")

    monkeypatch.setattr(subprocess, "run", missing)
    result = runner.invoke(
        cli.app,
        [
            "circle",
            "--dataset",
            "population-count-2020-30arcsec",
            "--share",
            "50",
            "--cache",
            "cache",
            "--output",
            "result.json",
        ],
    )
    assert result.exit_code == 1
    assert "missing raster; run mise run data:get" in result.output
    assert "table build: Rust CLI exited 3" in result.output
