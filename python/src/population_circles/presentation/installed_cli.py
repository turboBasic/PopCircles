# ruff: noqa: C901, EM101, EM102, PLR0911, PLR2004, T201, TRY003, TRY004, TRY301

import argparse
import json
import os
import sys
import tempfile
from decimal import Decimal, InvalidOperation
from importlib import import_module
from pathlib import Path
from typing import cast

from population_circles.application.errors import PopulationApplicationError
from population_circles.application.ports import PopulationCommandResult, PopulationRunner
from population_circles.documents.result_document import circle_of
from population_circles.infrastructure import popcircles_cli
from population_circles.infrastructure.installed_runtime import InstalledRuntime, discover

_COMMANDS = {
    "distance",
    "grid describe",
    "country list",
    "country combinations",
    "country prepare",
    "country fetch",
    "country smallest",
    "country sweep",
    "data get",
    "table build",
    "table query",
    "map",
    "population-at",
    "most-populous",
    "smallest-for-share",
    "sweep",
}
_LOG_LEVELS = ("error", "warn", "info", "debug")
_ENRICHED_DOCUMENTS = {"most-populous", "smallest", "country-smallest"}
_UNCAPPED_SEARCHES = {
    ("country", "smallest"),
    ("country", "sweep"),
}


class _OutputCollisionError(PopulationApplicationError):
    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="popcircles",
        description="Find population circles and prepare or inspect PopCircles data.",
        epilog="Commands: " + ", ".join(sorted(_COMMANDS)),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--config", type=Path, help="configuration file layered over installed defaults"
    )
    parser.add_argument("--log-level", choices=_LOG_LEVELS, default="info")
    parser.add_argument("command", nargs="?")
    return parser


def _command_path(
    command: str | None, rest: list[str], parser: argparse.ArgumentParser
) -> tuple[list[str], list[str]]:
    if command is None:
        parser.error("a command is required")
    parts = [command]
    if command in {"grid", "country", "data", "table"}:
        if not rest or f"{command} {rest[0]}" not in _COMMANDS:
            parser.error(f"{command} requires a documented subcommand")
        parts.append(rest.pop(0))
    if " ".join(parts) not in _COMMANDS:
        parser.error(f"unknown command: {' '.join(parts)}")
    return parts, rest


def _runner(runtime: InstalledRuntime, config: Path | None, log_level: str) -> PopulationRunner:
    def run(
        stage: str,
        arguments: list[str],
        *,
        accepted_exit_codes: tuple[int, ...] = (0,),
    ) -> PopulationCommandResult:
        return popcircles_cli.invoke_installed_worker(
            stage,
            arguments,
            worker=runtime.worker,
            support_root=runtime.support_root,
            data_root=runtime.data_root,
            config=config,
            log_level=log_level,
            accepted_exit_codes=accepted_exit_codes,
            timeout=_worker_timeout(arguments),
        )

    return run


def _worker_timeout(arguments: list[str]) -> float | None:
    command = tuple(arguments[:2])
    unbounded = arguments[:1] in (["most-populous"], ["smallest-for-share"], ["sweep"])
    if unbounded or command in _UNCAPPED_SEARCHES:
        return None
    if arguments[:1] == ["distance"] or command == ("grid", "describe"):
        # Numeric and grid protocol requests finish from in-memory input or one local metadata read.
        return popcircles_cli.WORKER_PROTOCOL_TIMEOUT_SECONDS
    # Dataset preparation and table commands may need large local files or network fetches.
    return popcircles_cli.BOUNDED_OPERATION_TIMEOUT_SECONDS


def _enrich(result: bytes, runtime: InstalledRuntime, runner: PopulationRunner) -> bytes:
    try:
        document = json.loads(result)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PopulationApplicationError(f"Rust worker returned invalid JSON: {error}") from error
    if not isinstance(document, dict) or not document:
        raise PopulationApplicationError("Rust worker returned an unexpected result shape")
    document = cast(dict[str, object], document)
    if "document" in document and not all(key in document for key in ("schema_version", "result")):
        raise PopulationApplicationError("Rust worker returned an incomplete result document")
    if document.get("document") not in _ENRICHED_DOCUMENTS:
        return result
    composition = import_module("population_circles.composition")
    territory_coverage = import_module(
        "population_circles.application.use_cases.territory_coverage"
    )

    collaborators = composition.circle_result_collaborators(
        runtime.support_root,
        runtime.data_root,
        runner,
    )
    try:
        territory_coverage.enrich_document(
            document, collaborators.load_boundaries(circle_of(document))
        )
    except (OSError, ValueError) as error:
        raise PopulationApplicationError(f"circle enrichment failed: {error}") from error
    return (json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def _pop_flag(arguments: list[str], name: str) -> tuple[bool, list[str]]:
    return name in arguments, [argument for argument in arguments if argument != name]


def _pop_option(arguments: list[str], name: str) -> tuple[str | None, list[str]]:
    value: str | None = None
    rest: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == name:
            if index + 1 == len(arguments):
                raise ValueError(f"{name} requires a value")
            value = arguments[index + 1]
            index += 2
        elif argument.startswith(f"{name}="):
            value = argument.partition("=")[2]
            index += 1
        else:
            rest.append(argument)
            index += 1
    return value, rest


def _combined_stem(command: list[str], arguments: list[str]) -> str:
    option = "--radius-km" if command == ["most-populous"] else "--share"
    value, _ = _pop_option(arguments, option)
    if value is None:
        raise ValueError(f"{option} is required")
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{option} must be a number") from error
    normalized = format(number.normalize(), "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    label = "most-populous" if command == ["most-populous"] else "smallest-for-share"
    return f"{label}-{normalized}"


def _combined_options(arguments: list[str]) -> tuple[Path | None, Path | None, list[str]]:
    _, rest = _pop_flag(arguments, "--map")
    json_override, rest = _pop_option(rest, "--output")
    map_override, rest = _pop_option(rest, "--map-output")
    return (
        Path(json_override) if json_override is not None else None,
        Path(map_override) if map_override is not None else None,
        rest,
    )


def _output_stem(document: bytes, query_stem: str) -> str:
    raw = json.loads(document)
    if not isinstance(raw, dict):
        raise ValueError("result document has no object result")
    payload = cast(dict[str, object], raw)
    result_value = payload.get("result")
    if not isinstance(result_value, dict):
        raise ValueError("result document has no object result")
    result = cast(dict[str, object], result_value)
    country = result.get("country")
    if isinstance(country, dict):
        identifier = cast(dict[str, object], country).get("id")
        selection = result.get("selection")
        resolution = (
            cast(dict[str, object], selection).get("resolution")
            if isinstance(selection, dict)
            else None
        )
        if not isinstance(identifier, str) or not isinstance(resolution, int):
            raise ValueError("country result does not declare its resolved country and resolution")
        encoded = "".join(
            chr(byte)
            if byte < 128 and (chr(byte).isalnum() or chr(byte) in "-_.")
            else f"%{byte:02X}"
            for byte in identifier.encode()
        )
        return f"country-{encoded}-{query_stem}-r{resolution}"
    provenance = payload.get("provenance")
    grid = cast(dict[str, object], provenance).get("grid") if isinstance(provenance, dict) else None
    if not isinstance(grid, dict):
        raise ValueError("result does not declare its effective grid")
    grid = cast(dict[str, object], grid)
    longitude = grid.get("lon_step")
    latitude = grid.get("lat_step")
    if not isinstance(longitude, int | float) or not isinstance(latitude, int | float):
        raise ValueError("result does not declare its effective grid")

    def arcminutes(step: float) -> str:
        value = str(abs(float(step)) * 60.0)
        return value.removesuffix(".0")

    longitude_label = arcminutes(longitude)
    latitude_label = arcminutes(latitude)
    resolution = (
        f"{longitude_label}arcmin"
        if longitude_label == latitude_label
        else f"{longitude_label}x{latitude_label}arcmin"
    )
    return f"{query_stem}-{resolution}"


def _refuse_destinations(json_path: Path, map_path: Path) -> None:
    if json_path.resolve() == map_path.resolve():
        raise _OutputCollisionError("JSON and map outputs must be different paths")
    if os.path.lexists(json_path) or os.path.lexists(map_path):
        collision = json_path if os.path.lexists(json_path) else map_path
        raise _OutputCollisionError(f"refusing to overwrite existing output: {collision}")


def _save_combined(
    document: bytes,
    json_path: Path,
    map_path: Path,
    runtime: InstalledRuntime,
) -> None:
    runtime_composition = import_module("population_circles.runtime_composition")
    render_map = import_module("population_circles.application.use_cases.render_map")
    frame = import_module("population_circles.presentation.maps.frame")

    _refuse_destinations(json_path, map_path)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    map_path.parent.mkdir(parents=True, exist_ok=True)
    extension = map_path.suffix.lstrip(".") or "png"
    with (
        tempfile.TemporaryDirectory(prefix=".popcircles-result-", dir=json_path.parent) as json_dir,
        tempfile.TemporaryDirectory(prefix=".popcircles-map-", dir=map_path.parent) as map_dir,
    ):
        staged_json = Path(json_dir) / "result.json"
        staged_map = Path(map_dir) / f"map.{extension}"
        staged_json.write_bytes(document)
        staged_document = Path(map_dir) / "result.json"
        staged_document.write_bytes(document)
        render_map.render_file(
            render_map.RenderMapFileRequest(
                staged_document, staged_map, frame.PLATE_CARREE, coverage_enriched=True
            ),
            runtime_composition.render_map_collaborators(runtime.support_root, runtime.data_root),
        )
        os.link(staged_json, json_path)
        try:
            os.link(staged_map, map_path)
        except FileExistsError as error:
            json_path.unlink(missing_ok=True)
            raise _OutputCollisionError(
                f"refusing to overwrite existing output: {map_path}"
            ) from error
        except OSError:
            json_path.unlink(missing_ok=True)
            raise


def _run_map(arguments: list[str], runtime: InstalledRuntime) -> int:
    runtime_composition = import_module("population_circles.runtime_composition")
    render_map = import_module("population_circles.application.use_cases.render_map")
    frame = import_module("population_circles.presentation.maps.frame")

    parser = argparse.ArgumentParser(prog="popcircles map", allow_abbrev=False)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--projection", choices=frame.PROJECTIONS, default=frame.PLATE_CARREE)
    parser.add_argument("--no-coastlines", action="store_true")
    options = parser.parse_args(arguments)
    output = options.output or options.input.with_suffix(".png")
    if os.path.lexists(output):
        print(f"map output already exists: {output}; it was left unchanged", file=sys.stderr)
        return 2
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        extension = output.suffix.lstrip(".") or "png"
        with tempfile.TemporaryDirectory(prefix=".popcircles-map-", dir=output.parent) as temp:
            staged = Path(temp) / f"map.{extension}"
            render_map.render_file(
                render_map.RenderMapFileRequest(
                    options.input, staged, options.projection, options.no_coastlines
                ),
                runtime_composition.render_map_collaborators(
                    runtime.support_root, runtime.data_root
                ),
            )
            if not staged.is_file():
                raise PopulationApplicationError(f"map renderer did not create {staged}")
            try:
                os.link(staged, output)
            except FileExistsError:
                print(
                    f"map output already exists: {output}; it was left unchanged",
                    file=sys.stderr,
                )
                return 2
    except (OSError, ValueError, PopulationApplicationError) as error:
        print(f"map: {error}", file=sys.stderr)
        return 1
    print(output)
    return 0


def run(arguments: list[str] | None = None, runtime: InstalledRuntime | None = None) -> int:
    arguments = list(sys.argv[1:] if arguments is None else arguments)
    runtime = runtime or discover()
    if any(argument in {"-h", "--help", "-V", "--version"} for argument in arguments):
        try:
            return popcircles_cli.invoke_installed_help_or_version(arguments, worker=runtime.worker)
        except PopulationApplicationError as error:
            print(f"popcircles: {error}", file=sys.stderr)
            return 1
    parser = _parser()
    options, rest = parser.parse_known_args(arguments)
    command, operation_args = _command_path(options.command, rest, parser)
    if command == ["map"]:
        return _run_map(operation_args, runtime)
    combined = "--map" in operation_args and command in (
        ["most-populous"],
        ["smallest-for-share"],
        ["country", "smallest"],
    )
    json_override: Path | None = None
    map_override: Path | None = None
    original_args = operation_args
    if combined:
        try:
            json_override, map_override, operation_args = _combined_options(operation_args)
            if json_override is not None and map_override is not None:
                _refuse_destinations(json_override, map_override)
            elif any(
                path is not None and os.path.lexists(path) for path in (json_override, map_override)
            ):
                path = next(
                    path
                    for path in (json_override, map_override)
                    if path is not None and os.path.lexists(path)
                )
                raise _OutputCollisionError(f"refusing to overwrite existing output: {path}")
        except (OSError, ValueError, PopulationApplicationError) as error:
            print(f"popcircles: {error}", file=sys.stderr)
            return 2
    runner = _runner(runtime, options.config, options.log_level)
    try:
        result = runner("command", [*command, *operation_args], accepted_exit_codes=(0, 1, 2, 3))
        if result.returncode:
            return result.returncode
        document = _enrich(result.stdout, runtime, runner)
        if combined:
            stem = _output_stem(document, _combined_stem(command, original_args))
            json_path = json_override or Path(f"{stem}.json")
            map_path = map_override or Path(f"{stem}.png")
            _save_combined(document, json_path, map_path, runtime)
            print(f"Map saved to {map_path}", file=sys.stderr)
        sys.stdout.buffer.write(document)
        return 0
    except _OutputCollisionError as error:
        print(f"popcircles: {error}", file=sys.stderr)
        return 2
    except (PopulationApplicationError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f"popcircles: {error}", file=sys.stderr)
        return 1
    else:
        return 0


def main() -> None:
    raise SystemExit(run())


if __name__ == "__main__":
    main()
