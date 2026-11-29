import json
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Annotated, Literal

import typer

from repo_tools import benchmarking as engine

app = typer.Typer(no_args_is_help=True, help="Measure and compare benchmark workloads.")
PositiveInt = Annotated[int, typer.Option(min=1)]
WorkerCount = Annotated[int, typer.Option(min=1, max=engine.MAX_WORKERS)]
SharePercent = Annotated[int, typer.Option(min=1, max=engine.MAX_SHARE_PERCENT)]
WorkloadName = Literal[
    "synthetic",
    "table-build",
    "kernel",
    "circle-evaluation",
    "world-search",
    "country-search",
]


@dataclass(frozen=True)
class WorkloadOptions:
    iterations: int | None = None
    width: int | None = None
    height: int | None = None
    factor: int | None = None
    mode: Literal["discard", "write"] | None = None
    radius_km: float | None = None
    rows: int | None = None
    centres: int | None = None
    cache: Path | None = None
    dataset: str | None = None
    spacing: int | None = None
    workers: int | None = None
    combination: str | None = None
    resolution: int | None = None
    country: str | None = None
    share: int | None = None


def _validate_radius(radius_km: float) -> None:
    if radius_km <= 0:
        message = "must be positive"
        raise typer.BadParameter(message)


def _write_workload(args: engine.WorkloadArgs) -> None:
    if args.workload == "synthetic":
        result = engine.synthetic_record(args.iterations or 10_000, args.samples)
    else:
        result = engine.run(args)
    print(
        engine.write_record(
            args.history_dir,
            result,
            require_clean=args.history_dir.resolve() == engine.DEFAULT_HISTORY_DIR,
        )
    )


@app.command("synthetic")
def synthetic_command(
    iterations: Annotated[int, typer.Option(min=1)] = 10_000,
    history_dir: Path = engine.DEFAULT_HISTORY_DIR,
    samples: Annotated[int, typer.Option(min=1)] = engine.SAMPLE_COUNT,
) -> None:
    _write_workload(engine.WorkloadArgs("synthetic", history_dir, samples, iterations=iterations))


@app.command("table-build")
def table_build_command(
    width: PositiveInt,
    height: PositiveInt,
    factor: PositiveInt,
    mode: Literal["discard", "write"] = "discard",
    history_dir: Path = engine.DEFAULT_HISTORY_DIR,
    samples: PositiveInt = engine.SAMPLE_COUNT,
) -> None:
    _write_workload(
        engine.WorkloadArgs(
            "table-build",
            history_dir,
            samples,
            width=width,
            height=height,
            factor=factor,
            mode=mode,
        )
    )


@app.command("kernel")
def kernel_command(
    width: PositiveInt,
    height: PositiveInt,
    radius_km: Annotated[float, typer.Option()],
    rows: Annotated[int, typer.Option(min=1)] = 128,
    history_dir: Path = engine.DEFAULT_HISTORY_DIR,
    samples: PositiveInt = engine.SAMPLE_COUNT,
) -> None:
    _validate_radius(radius_km)
    _write_workload(
        engine.WorkloadArgs(
            "kernel",
            history_dir,
            samples,
            width=width,
            height=height,
            radius_km=radius_km,
            rows=rows,
        )
    )


@app.command("circle-evaluation")
def circle_evaluation_command(
    radius_km: Annotated[float, typer.Option()],
    centres: PositiveInt,
    cache: Path | None = None,
    history_dir: Path = engine.DEFAULT_HISTORY_DIR,
    samples: PositiveInt = engine.SAMPLE_COUNT,
) -> None:
    _validate_radius(radius_km)
    _write_workload(
        engine.WorkloadArgs(
            "circle-evaluation",
            history_dir,
            samples,
            radius_km=radius_km,
            centres=centres,
            cache=cache,
        )
    )


@app.command("world-search")
def world_search_command(
    dataset: Annotated[str, typer.Option()],
    cache: Annotated[Path, typer.Option()],
    radius_km: Annotated[float, typer.Option()],
    spacing: PositiveInt,
    workers: WorkerCount = 1,
    history_dir: Path = engine.DEFAULT_HISTORY_DIR,
    samples: PositiveInt = engine.SAMPLE_COUNT,
) -> None:
    _validate_radius(radius_km)
    _write_workload(
        engine.WorkloadArgs(
            "world-search",
            history_dir,
            samples,
            radius_km=radius_km,
            cache=cache,
            dataset=dataset,
            spacing=spacing,
            workers=workers,
        )
    )


@app.command("country-search")
def country_search_command(
    combination: Annotated[str, typer.Option()],
    resolution: PositiveInt,
    country: Annotated[str, typer.Option()],
    share: SharePercent,
    spacing: PositiveInt,
    workers: WorkerCount = 1,
    history_dir: Path = engine.DEFAULT_HISTORY_DIR,
    samples: PositiveInt = engine.SAMPLE_COUNT,
) -> None:
    _write_workload(
        engine.WorkloadArgs(
            "country-search",
            history_dir,
            samples,
            combination=combination,
            resolution=resolution,
            country=country,
            share=share,
            spacing=spacing,
            workers=workers,
        )
    )


@app.command("compare")
def compare_command(
    workload_name: Annotated[WorkloadName, typer.Argument()],
    before: Annotated[str, typer.Option()],
    after: Annotated[str, typer.Option()],
    before_workers: WorkerCount,
    after_workers: WorkerCount,
    history_dir: Path = engine.DEFAULT_HISTORY_DIR,
    samples: PositiveInt = engine.SAMPLE_COUNT,
    iterations: Annotated[int | None, typer.Option(min=1)] = None,
    width: Annotated[int | None, typer.Option(min=1)] = None,
    height: Annotated[int | None, typer.Option(min=1)] = None,
    factor: Annotated[int | None, typer.Option(min=1)] = None,
    mode: Literal["discard", "write"] | None = None,
    radius_km: float | None = None,
    rows: Annotated[int | None, typer.Option(min=1)] = None,
    centres: Annotated[int | None, typer.Option(min=1)] = None,
    cache: Path | None = None,
    dataset: str | None = None,
    spacing: Annotated[int | None, typer.Option(min=1)] = None,
    workers: Annotated[int | None, typer.Option(min=1, max=engine.MAX_WORKERS)] = None,
    combination: str | None = None,
    resolution: Annotated[int | None, typer.Option(min=1)] = None,
    country: str | None = None,
    share: Annotated[int | None, typer.Option(min=1, max=engine.MAX_SHARE_PERCENT)] = None,
) -> None:
    workload = _comparison_workload(
        workload_name,
        history_dir,
        samples,
        WorkloadOptions(
            iterations,
            width,
            height,
            factor,
            mode,
            radius_km,
            rows,
            centres,
            cache,
            dataset,
            spacing,
            workers,
            combination,
            resolution,
            country,
            share,
        ),
    )
    result_path = engine.compare(
        engine.ComparisonArgs(before, after, before_workers, after_workers), workload
    )
    print(result_path)
    if json.loads(result_path.read_text(encoding="utf-8")).get("answers_equal") is False:
        typer.echo("country search answer signatures differ", err=True)
        raise typer.Exit(1)


def _comparison_workload(
    name: WorkloadName,
    history_dir: Path,
    samples: int,
    options: WorkloadOptions,
) -> engine.WorkloadArgs:
    accepted = {
        "synthetic": {"iterations"},
        "table-build": {"width", "height", "factor", "mode"},
        "kernel": {"width", "height", "radius_km", "rows"},
        "circle-evaluation": {"radius_km", "centres", "cache"},
        "world-search": {"dataset", "cache", "radius_km", "spacing", "workers"},
        "country-search": {"combination", "resolution", "country", "share", "spacing", "workers"},
    }[name]
    unexpected = [
        field.name
        for field in fields(options)
        if getattr(options, field.name) is not None and field.name not in accepted
    ]
    if unexpected:
        message = f"--{unexpected[0].replace('_', '-')} is not valid for {name}"
        raise typer.BadParameter(message)
    if options.radius_km is not None:
        _validate_radius(options.radius_km)
    if name == "synthetic":
        return engine.WorkloadArgs(
            name, history_dir, samples, iterations=options.iterations or 10_000
        )
    if name == "table-build":
        return engine.WorkloadArgs(
            name,
            history_dir,
            samples,
            width=_required(options.width, "width"),
            height=_required(options.height, "height"),
            factor=_required(options.factor, "factor"),
            mode=options.mode or "discard",
        )
    if name == "kernel":
        return engine.WorkloadArgs(
            name,
            history_dir,
            samples,
            width=_required(options.width, "width"),
            height=_required(options.height, "height"),
            radius_km=_required(options.radius_km, "radius-km"),
            rows=options.rows or 128,
        )
    if name == "circle-evaluation":
        return engine.WorkloadArgs(
            name,
            history_dir,
            samples,
            radius_km=_required(options.radius_km, "radius-km"),
            centres=_required(options.centres, "centres"),
            cache=options.cache,
        )
    if name == "world-search":
        return engine.WorkloadArgs(
            name,
            history_dir,
            samples,
            radius_km=_required(options.radius_km, "radius-km"),
            cache=_required(options.cache, "cache"),
            dataset=_required(options.dataset, "dataset"),
            spacing=_required(options.spacing, "spacing"),
            workers=options.workers or 1,
        )
    return engine.WorkloadArgs(
        name,
        history_dir,
        samples,
        combination=_required(options.combination, "combination"),
        resolution=_required(options.resolution, "resolution"),
        country=_required(options.country, "country"),
        share=_required(options.share, "share"),
        spacing=_required(options.spacing, "spacing"),
        workers=options.workers or 1,
    )


def _required[T](value: T | None, name: str) -> T:
    if value is None:
        message = f"--{name} is required for this workload"
        raise typer.BadParameter(message)
    return value


@app.command("smoke")
def smoke_command() -> None:
    engine.smoke()


@app.command("_capture", hidden=True)
def capture_command(payload: str) -> None:
    engine.capture_request(payload)
