import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import tomllib
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NoReturn, cast

import numpy as np
import rasterio
from rasterio.transform import from_origin

from population_circles.documents.result_document import SCHEMA_VERSION

_ROOT = Path(__file__).resolve().parents[3]
_BUNDLE = _ROOT / "build/private-runtime/popcircles-python"
_BOUNDARY_KEY = "private-runtime-fixture"
_BOUNDARY_PATH = "data/boundaries/private-runtime-fixture.geojson"
_TERRAIN_KEY = "private-runtime-terrain-fixture"
_TERRAIN_PATH = "data/terrain/private-runtime-terrain-fixture.tif"
_POPULATION_KEY = "private-runtime-population-fixture"
_POPULATION_PATH = "data/population/private-runtime-population-fixture.tif"
_COUNTRY_BOUNDARY_KEY = "gisco-countries-2024-1m"
_COUNTRY_BOUNDARY_PATH = f"data/boundaries/{_COUNTRY_BOUNDARY_KEY}.geojson"
_EARTH_RADIUS_KM = 6371.0088
SMOKE_DISTANCE_ARGS = ("distance", "48", "11", "40", "-74")
_FIXTURE = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {"CNTR_ID": "ZZ", "CNTR_NAME": "Fixture"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[-20, -20], [20, -20], [20, 20], [-20, 20], [-20, -20]]],
            },
        }
    ],
}


@dataclass(frozen=True)
class SmokeContext:
    prefix: Path
    root: Path
    support: Path
    data_root: Path
    working_directory: Path
    profile: Path
    environment: dict[str, str]


def _fail(message: str) -> NoReturn:
    raise RuntimeError(message)


def run_frozen(  # noqa: PLR0913 — sandbox inputs are independent
    command: list[str],
    *,
    profile: Path,
    root: Path,
    environment: dict[str, str],
    cwd: Path | None = None,
    capture_output: bool = False,
    read_only_mounts: tuple[Path, ...] = (),
) -> subprocess.CompletedProcess[str] | None:
    working_directory = cwd or root
    if not working_directory.is_relative_to(root):
        _fail("network-isolated smoke working directory must be inside its temporary root")
    if platform.system() == "Darwin":
        sandbox = Path("/usr/bin/sandbox-exec")
        if not sandbox.is_file():
            _fail("macOS network isolation requires /usr/bin/sandbox-exec")
        profile.write_text(
            "(version 1)\n(deny network-outbound)\n(deny network-inbound)\n(allow default)\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [str(sandbox), "-f", str(profile), *command],
            env=environment,
            cwd=working_directory,
            check=True,
            capture_output=capture_output,
            text=capture_output,
        )
        return result if capture_output else None
    if platform.system() == "Linux":
        docker = shutil.which("docker")
        if docker is None:
            _fail("Linux network isolation requires Docker")
        subprocess.run([docker, "pull", "ubuntu:24.04"], cwd=root, check=True)
        container_command = [
            "/smoke/" + Path(argument).relative_to(root).as_posix()
            if Path(argument).is_absolute() and Path(argument).is_relative_to(root)
            else argument
            for argument in command
        ]
        container_working_directory = Path("/smoke") / working_directory.relative_to(root)
        forwarded_environment: list[str] = []
        for name, value in environment.items():
            host_path = Path(value)
            container_value = (
                (Path("/smoke") / host_path.relative_to(root)).as_posix()
                if host_path.is_absolute() and host_path.is_relative_to(root)
                else value
            )
            forwarded_environment.extend(["--env", f"{name}={container_value}"])
        mounted_paths = [
            argument for path in read_only_mounts for argument in ("--volume", f"{path}:{path}:ro")
        ]
        result = subprocess.run(
            [
                docker,
                "run",
                "--rm",
                "--network=none",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--volume",
                f"{root}:/smoke:rw",
                # Match Ubuntu 24.04's host-provided expat package in the slim smoke image.
                "--volume",
                "/usr/lib/x86_64-linux-gnu/libexpat.so.1:/usr/lib/x86_64-linux-gnu/libexpat.so.1:ro",
                *mounted_paths,
                "--workdir",
                container_working_directory.as_posix(),
                *forwarded_environment,
                "ubuntu:24.04",
                *container_command,
            ],
            env=os.environ.copy(),
            cwd=working_directory,
            check=True,
            capture_output=capture_output,
            text=capture_output,
        )
        return result if capture_output else None
    _fail(f"network isolation is not configured for {platform.system()}")


def _stage_support(support_root: Path, boundary_text: str, *, use_existing: bool = False) -> None:
    data = support_root / "data"
    (data / "boundaries").mkdir(parents=True, exist_ok=True)
    if not use_existing:
        for name in ("config.toml", "presentation.toml", "registry.toml"):
            shutil.copyfile(_ROOT / "data" / name, data / name)
        shutil.copyfile(
            _ROOT / "data/boundaries/coastline-1to110m.geojson",
            data / "boundaries/coastline-1to110m.geojson",
        )

    config_path = data / "config.toml"
    config = config_path.read_text(encoding="utf-8")
    config = re.sub(
        r'(?m)^population_dataset\s*=\s*"[^"]+"$',
        f'population_dataset = "{_POPULATION_KEY}"',
        config,
        count=1,
    )
    config = re.sub(
        r'(?m)^country_combination\s*=\s*"[^"]+"$',
        'country_combination = "private-runtime-fixture"',
        config,
        count=1,
    )
    config = re.sub(
        r'(?m)^coastline_dataset\s*=\s*"[^"]+"$',
        'coastline_dataset = "coastline-1to110m"',
        config,
        count=1,
    )
    config += (
        "\n[combinations.private-runtime-fixture]\n"
        f'population_source = "dataset:{_POPULATION_KEY}"\n'
        'boundary_source = "dataset:private-runtime-fixture"\n'
        "default_resolution = 1\n"
        "\n[combinations.private-runtime-fixture.resolutions.1]\n"
        'local = "out/countries/private-runtime-fixture/1"\n'
        'remote = "https://example.invalid/private-runtime-fixture"\n'
    )
    config_path.write_text(config, encoding="utf-8")

    digest = hashlib.sha256(boundary_text.encode()).hexdigest()
    registry_path = data / "registry.toml"
    registry = registry_path.read_text(encoding="utf-8")
    section = re.search(
        rf"(?ms)(^\[datasets\.{re.escape(_COUNTRY_BOUNDARY_KEY)}\]\n)(.*?)(?=^\[|\Z)",
        registry,
    )
    if section is None:
        _fail(f"support registry has no {_COUNTRY_BOUNDARY_KEY} dataset")
    boundary_row = section.group(2)
    for key, value in (
        ("bytes", str(len(boundary_text.encode()))),
        ("sha256", f'"{digest}"'),
        ("feature_count", "1"),
    ):
        boundary_row, count = re.subn(
            rf"(?m)^{key}\s*=.*$",
            f"{key} = {value}",
            boundary_row,
            count=1,
        )
        if count != 1:
            _fail(f"support registry {_COUNTRY_BOUNDARY_KEY} row has no {key}")
    registry = registry[: section.start(2)] + boundary_row + registry[section.end(2) :]
    registry_path.write_text(
        registry
        + f"""

[datasets.{_BOUNDARY_KEY}]
kind = "boundary-vector"
path = "{_BOUNDARY_PATH}"
bytes = {len(boundary_text.encode())}
sha256 = "{digest}"
fetch_url = "https://example.invalid/private-runtime-fixture"
source_url = "https://example.invalid/private-runtime-fixture-source"
licence = "Test fixture"
licence_url = "https://example.invalid/licence"
attribution = "Fixture boundary"
format = "GeoJSON"
crs = "EPSG:4326"
axis_order = "longitude-latitude"
feature_count = 1
revision = "fixture"
source_id_field = "CNTR_ID"
display_name_field = "CNTR_NAME"
identity_policy = "private-runtime smoke fixture"

[datasets.{_TERRAIN_KEY}]
kind = "terrain-raster"
path = "{_TERRAIN_PATH}"
bytes = 16
sha256 = "{"0" * 64}"
fetch_url = "https://example.invalid/private-runtime-terrain-fixture"
source_url = "https://example.invalid/private-runtime-terrain-fixture-source"
licence = "Test fixture"
licence_url = "https://example.invalid/licence"
attribution = "Fixture terrain"
format = "GeoTIFF"
width = 2
height = 2
epsg = 4326
x_origin = -180.0
y_origin = 90.0
x_step = 180.0
y_step = -90.0
nodata = -99999.0

[datasets.{_POPULATION_KEY}]
kind = "population-raster"
path = "{_POPULATION_PATH}"
bytes = 0
sha256 = "{"0" * 64}"
fetch_url = "https://example.invalid/private-runtime-population-fixture"
source_url = "https://example.invalid/private-runtime-population-fixture-source"
licence = "Test fixture"
licence_url = "https://example.invalid/licence"
attribution = "Fixture population"
width = 36
height = 18
origin_lat = 90.0
origin_lon = -180.0
lon_step = 10.0
lat_step = -10.0
epsg = 4326
nodata = -3.402823e38
""",
        encoding="utf-8",
    )

    presentation_path = data / "presentation.toml"
    presentation = presentation_path.read_text(encoding="utf-8")
    presentation = re.sub(
        r'(?m)^terrain_default\s*=\s*"[^"]+"$',
        f'terrain_default = "{_TERRAIN_KEY}"',
        presentation,
        count=1,
    )
    presentation_path.write_text(presentation, encoding="utf-8")


def _stage_user_data(
    data_root: Path, support_root: Path, boundary_text: str, *, population_scale: int = 1
) -> None:
    presentation = tomllib.loads((_ROOT / "data/presentation.toml").read_text(encoding="utf-8"))
    sources = presentation["map_sources"]
    registry = tomllib.loads((_ROOT / "data/registry.toml").read_text(encoding="utf-8"))
    keys = (sources["lakes"], sources["rivers"], sources["roads"], sources["places"])
    for key in keys:
        dataset = registry["datasets"][key]
        path = data_root / dataset["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        if key == sources["places"]:
            places = {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {
                            "NAME": "Fixture Town",
                            "ADM0NAME": "Fixture",
                            "FEATURECLA": "Populated place",
                            "POP_MAX": 100_000,
                        },
                        "geometry": {"type": "Point", "coordinates": [0.0, 0.0]},
                    }
                ],
            }
            path.write_text(json.dumps(places) + "\n", encoding="utf-8")
        else:
            path.write_text('{"type":"FeatureCollection","features":[]}\n', encoding="utf-8")
    boundary = data_root / _BOUNDARY_PATH
    boundary.parent.mkdir(parents=True, exist_ok=True)
    boundary.write_text(boundary_text, encoding="utf-8")
    country_boundary = data_root / _COUNTRY_BOUNDARY_PATH
    country_boundary.parent.mkdir(parents=True, exist_ok=True)
    country_boundary.write_text(boundary_text, encoding="utf-8")
    terrain_path = data_root / _TERRAIN_PATH
    terrain_path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        terrain_path,
        "w",
        driver="GTiff",
        width=2,
        height=2,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(-180.0, 90.0, 180.0, 90.0),
        nodata=-99999.0,
    ) as dataset:
        dataset.write(np.full((2, 2), 100.0, dtype=np.float32), 1)
    population_path = data_root / _POPULATION_PATH
    population_path.parent.mkdir(parents=True, exist_ok=True)
    width = 36 * population_scale
    height = 18 * population_scale
    cell_degrees = 10 / population_scale
    with rasterio.open(
        population_path,
        "w",
        driver="GTiff",
        width=width,
        height=height,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(-180.0, 90.0, cell_degrees, cell_degrees),
        nodata=-3.402823e38,
    ) as dataset:
        population = np.zeros((height, width), dtype=np.float32)
        population[8 * population_scale, 17 * population_scale] = 100_000
        dataset.write(population, 1)
    population_bytes = population_path.read_bytes()
    registry_path = support_root / "data/registry.toml"
    registry = registry_path.read_text(encoding="utf-8")
    registry = registry.replace(
        f'bytes = 0\nsha256 = "{"0" * 64}"\n'
        'fetch_url = "https://example.invalid/private-runtime-population-fixture"',
        f"bytes = {len(population_bytes)}\n"
        f'sha256 = "{hashlib.sha256(population_bytes).hexdigest()}"\n'
        'fetch_url = "https://example.invalid/private-runtime-population-fixture"',
        1,
    )
    registry_path.write_text(registry, encoding="utf-8")
    if population_scale != 1:
        registry = registry_path.read_text(encoding="utf-8")
        row, count = re.subn(r"(?m)^width\s*=\s*36$", f"width = {width}", registry, count=1)
        row, height_count = re.subn(r"(?m)^height\s*=\s*18$", f"height = {height}", row, count=1)
        row, lon_count = re.subn(
            r"(?m)^lon_step\s*=\s*10\.0$", f"lon_step = {cell_degrees}", row, count=1
        )
        row, lat_count = re.subn(
            r"(?m)^lat_step\s*=\s*-10\.0$", f"lat_step = -{cell_degrees}", row, count=1
        )
        if (count, height_count, lon_count, lat_count) != (1, 1, 1, 1):
            _fail("fixture registry population grid metadata could not be updated")
        registry_path.write_text(row, encoding="utf-8")


def _assert_bundle_inventory(bundle: Path) -> None:
    _assert_bundle_payload(bundle)
    files = tuple(path for path in bundle.rglob("*") if path.is_file())
    paths = tuple(path.as_posix().casefold() for path in files)
    if any("repo_tools" in path or "repo-tools" in path for path in paths):
        _fail("private runtime bundle contains maintainer tooling")
    if any("presentation/cli" in path or path.endswith("/visualizer") for path in paths):
        _fail("private runtime bundle contains a public Python command surface")


def _assert_bundle_payload(bundle: Path) -> None:
    files = tuple(path for path in bundle.rglob("*") if path.is_file())
    names = tuple(path.name.casefold() for path in files)
    paths = tuple(path.as_posix().casefold() for path in files)
    required = {
        "gdal": any("libgdal" in name for name in names),
        "proj": any("libproj" in name for name in names),
        "geos": any("libgeos" in name for name in names),
        "matplotlib data": any(path.endswith("mpl-data/matplotlibrc") for path in paths),
    }
    missing = sorted(name for name, included in required.items() if not included)
    if missing:
        _fail(f"private runtime bundle is missing required payloads: {missing}")


def _smoke_installed_rust_map(
    *,
    prefix: Path,
    root: Path,
    fixture_document: Path,
    profile: Path,
    environment: dict[str, str],
) -> None:
    installed_cli = prefix / "bin/popcircles"
    if not installed_cli.is_file():
        built_cli = _ROOT / "build/target/release/popcircles"
        if not built_cli.is_file():
            _fail("release Rust CLI is missing; run `mise run build`")
        installed_cli.parent.mkdir(parents=True)
        shutil.copy2(built_cli, installed_cli)

    rust_input = root / "un-enriched Rust input.json"
    shutil.copyfile(fixture_document, rust_input)
    rust_output = root / "Rust rendered map.png"
    unrelated = root / "unrelated working directory"
    unrelated.mkdir()
    run_frozen(
        [
            str(installed_cli),
            "--log-level",
            "error",
            "map",
            "--input",
            str(rust_input),
            "--output",
            str(rust_output),
            "--no-coastlines",
        ],
        profile=profile,
        root=root,
        environment=environment,
        cwd=unrelated,
    )
    if rust_output.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        _fail("installed Rust CLI map smoke output is not a PNG")


def prefix_snapshot(prefix: Path) -> dict[str, tuple[object, ...]]:
    snapshot: dict[str, tuple[object, ...]] = {}
    for path in (prefix, *prefix.rglob("*")):
        relative = "." if path == prefix else path.relative_to(prefix).as_posix()
        metadata = path.lstat()
        mode = stat.S_IMODE(metadata.st_mode)
        if path.is_symlink():
            snapshot[relative] = ("symlink", mode, path.readlink())
        elif path.is_dir():
            snapshot[relative] = ("directory", mode)
        else:
            snapshot[relative] = (
                "file",
                mode,
                metadata.st_size,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return snapshot


def make_prefix_read_only(prefix: Path) -> None:
    for path in sorted(prefix.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        if not path.is_symlink():
            path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
    prefix.chmod(stat.S_IMODE(prefix.stat().st_mode) & ~0o222)
    if any(
        path.stat().st_mode & 0o222
        for path in (prefix, *prefix.rglob("*"))
        if not path.is_symlink()
    ):
        _fail("candidate fixture prefix still has writable paths")


def _run_archive_cli(
    context: SmokeContext, arguments: list[str], *, stdout_path: Path | None = None
) -> None:
    invocation = 'exec "$POPCIRCLES_CLI" ' + shlex.join(arguments)
    if stdout_path is not None:
        invocation += f" > {shlex.quote(stdout_path.name)}"
    environment = {
        **context.environment,
        "POPCIRCLES_CLI": str(context.prefix / "bin/popcircles"),
    }
    run_frozen(
        ["/bin/sh", "-c", invocation],
        profile=context.profile,
        root=context.root,
        environment=environment,
        cwd=context.working_directory,
    )


def _smoke_saved_result(context: SmokeContext) -> None:
    document = context.working_directory / "saved result.json"
    document.write_text(json.dumps(_saved_fixture_document()), encoding="utf-8")
    rendered = context.working_directory / "saved result map.png"
    stdout = context.working_directory / "saved result map stdout.txt"
    _run_archive_cli(
        context,
        ["map", "--input", document.name, "--output", rendered.name, "--no-coastlines"],
        stdout_path=stdout,
    )
    _assert_png(rendered, "saved-result render")
    if stdout.read_text(encoding="utf-8").strip() != rendered.name:
        _fail("saved-result render did not report its output path")
    print("saved-result rendering produced a valid PNG")


def _smoke_archive_searches(context: SmokeContext) -> None:
    _smoke_saved_result(context)
    combined_stdout = context.working_directory / "combined stdout.json"
    combined_result = context.working_directory / "combined result.json"
    combined_map = context.working_directory / "combined map.png"
    _run_archive_cli(
        context,
        [
            "most-populous",
            "--dataset",
            _POPULATION_KEY,
            "--radius-km",
            "1000",
            "--map",
            "--output",
            combined_result.name,
            "--map-output",
            combined_map.name,
        ],
        stdout_path=combined_stdout,
    )
    result = _read_cli_json(combined_stdout.read_text(encoding="utf-8"), "combined search")
    saved = _read_cli_json(combined_result.read_text(encoding="utf-8"), "saved search")
    if result != saved:
        _fail("combined search stdout and saved result differ")
    coverage = _positive_coverage(result, "world search")
    _assert_png(combined_map, "combined search map")

    copied_map = context.working_directory / "saved search map.png"
    map_stdout = context.working_directory / "saved search map stdout.txt"
    _run_archive_cli(
        context,
        ["map", "--input", combined_result.name, "--output", copied_map.name],
        stdout_path=map_stdout,
    )
    _assert_png(copied_map, "saved-search render")

    country_stdout = context.working_directory / "country search.json"
    _run_archive_cli(
        context,
        [
            "country",
            "smallest",
            "--combination",
            "private-runtime-fixture",
            "--country",
            "ZZ",
            "--share",
            "50",
        ],
        stdout_path=country_stdout,
    )
    country = json.loads(country_stdout.read_text(encoding="utf-8"))
    country_coverage = country["result"]["circle"].get("territory_share")
    if not isinstance(country_coverage, (float, int)) or country_coverage <= 0:
        _fail("country search did not report positive fixture territory coverage")

    try:
        _run_archive_cli(
            context,
            ["distance", "not-a-number", "0", "0", "0"],
            stdout_path=context.working_directory / "expected command error.txt",
        )
    except subprocess.CalledProcessError as error:
        if error.returncode not in (1, 2):
            _fail(f"public command error returned unexpected status {error.returncode}")
    else:
        _fail("public command accepted an invalid distance")
    print(
        "world and country coverage, combined JSON/PNG, saved-result PNG, and expected "
        f"public-command error passed; coverage={coverage}, country={country_coverage}"
    )


def _smoke_public_command_cancellation(context: SmokeContext) -> None:
    driver = context.root / "cancel public command.py"
    driver.write_text(
        "import os, signal, subprocess, time\n"
        "command = [os.environ['POPCIRCLES_CLI'], 'most-populous', '--dataset', "
        f"{_POPULATION_KEY!r}, '--radius-km', '1000']\n"
        "process = subprocess.Popen(command, cwd=os.getcwd(), env=os.environ.copy(), "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "time.sleep(0.2)\n"
        "if process.poll() is not None:\n"
        "    raise SystemExit('public command completed before cancellation')\n"
        "process.send_signal(signal.SIGINT)\n"
        "try:\n"
        "    status = process.wait(timeout=20)\n"
        "except subprocess.TimeoutExpired:\n"
        "    process.kill()\n"
        "    process.wait()\n"
        "    raise SystemExit('public command did not stop after cancellation')\n"
        "if status == 0:\n"
        "    raise SystemExit('public command reported success after cancellation')\n",
        encoding="utf-8",
    )
    environment = {
        **context.environment,
        "POPCIRCLES_CLI": str(context.prefix / "bin/popcircles"),
    }
    run_frozen(
        [
            str(context.prefix / "libexec/python/bin/python3.14"),
            str(driver),
        ],
        profile=context.profile,
        root=context.root,
        environment=environment,
        cwd=context.working_directory,
    )
    print("public command cancellation stopped the worker")


def _read_cli_json(output: str, label: str) -> dict[str, object]:
    try:
        document = json.loads(output)
    except json.JSONDecodeError as error:
        _fail(f"{label} did not print valid JSON: {error}")
    if not isinstance(document, dict):
        _fail(f"{label} did not print a JSON object")
    return cast(dict[str, object], document)


def _assert_distance_parity(
    wheel_result: dict[str, object], archive_result: dict[str, object]
) -> None:
    if wheel_result != archive_result:
        _fail("wheel and candidate archive distance results differ")


def _validate_candidate_evidence(
    archive_path: Path, archive_evidence: Path | None, wheel_evidence: Path | None
) -> tuple[str, dict[str, object]]:
    archive_hash = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    evidence: dict[str, object] = {}
    if archive_evidence is not None:
        evidence = json.loads(archive_evidence.read_text(encoding="utf-8"))
        if evidence.get("archive_sha256") != archive_hash:
            _fail("candidate archive differs from its recorded digest")
    if wheel_evidence is not None:
        wheel = json.loads(wheel_evidence.read_text(encoding="utf-8"))
        if evidence.get("wheel_sha256") != wheel.get("wheel_sha256"):
            _fail("candidate archive references a different verified wheel")
        if evidence.get("worker_sha256") != wheel.get("worker_final_sha256"):
            _fail("candidate archive worker differs from the verified wheel worker")
    return archive_hash, evidence


def _extract_moved_prefix(archive_path: Path, root: Path, name: str) -> Path:
    source = root / f"{name} extraction"
    source.mkdir()
    with tarfile.open(archive_path, "r:gz") as archive:
        archive.extractall(source, filter="data")
    prefix = root / f"{name} moved prefix with spaces \u2603"
    shutil.move(source, prefix)
    return prefix


def _check_pristine_prefix(prefix: Path, root: Path) -> None:
    home, data_home, work, empty_path = (
        root / name
        for name in (
            "pristine home",
            "pristine data",
            "pristine unrelated working directory",
            "empty path",
        )
    )
    for directory in (home, data_home, work, empty_path):
        directory.mkdir()
    make_prefix_read_only(prefix)
    context = SmokeContext(
        prefix,
        root,
        prefix / "libexec/python/lib/python3.14/site-packages/population_circles",
        data_home / "popcircles",
        work,
        root / "deny network.sb",
        {
            "HOME": str(home),
            "PATH": str(empty_path),
            "PYTHONDONTWRITEBYTECODE": "1",
            "XDG_DATA_HOME": str(data_home),
        },
    )
    before = prefix_snapshot(prefix)
    version_file = work / "version.txt"
    _run_archive_cli(context, ["--version"], stdout_path=version_file)
    if version_file.read_text(encoding="utf-8").strip() != "popcircles 0.4.2":
        _fail("pristine candidate archive returned an unexpected version")
    if prefix_snapshot(prefix) != before:
        _fail("pristine candidate prefix changed during the version smoke")


def _fixture_context(prefix: Path, root: Path) -> SmokeContext:
    support = prefix / "libexec/python/lib/python3.14/site-packages/population_circles"
    boundary_text = json.dumps(_FIXTURE, separators=(",", ":")) + "\n"
    fixture_data, work, home, empty_path = (
        root / name
        for name in (
            "fixture writable data",
            "fixture unrelated working directory",
            "fixture writable home",
            "fixture empty path",
        )
    )
    for directory in (fixture_data, work, home, empty_path):
        directory.mkdir()
    data_root = fixture_data / "popcircles"
    _stage_support(support, boundary_text, use_existing=True)
    _stage_user_data(data_root, support, boundary_text, population_scale=20)
    make_prefix_read_only(prefix)
    if data_root.is_relative_to(prefix) or work.is_relative_to(prefix):
        _fail("candidate smoke data or output is inside the installation prefix")
    return SmokeContext(
        prefix,
        root,
        support,
        data_root,
        work,
        root / "deny network.sb",
        {
            "HOME": str(home),
            "PATH": str(empty_path),
            "PYTHONDONTWRITEBYTECODE": "1",
            "XDG_DATA_HOME": str(fixture_data),
        },
    )


def _smoke_read_only_fixture(context: SmokeContext) -> None:
    before = prefix_snapshot(context.prefix)
    _smoke_public_command_cancellation(context)
    _smoke_archive_searches(context)
    if prefix_snapshot(context.prefix) != before:
        _fail("candidate prefix contents or permissions changed during smoke")
    print("candidate prefix stayed read-only and unchanged; data and outputs stayed outside it")


def smoke_candidate_archive(
    archive_path: Path,
    archive_evidence: Path | None = None,
    wheel_evidence: Path | None = None,
    *,
    expected_distance: dict[str, object] | None = None,
) -> None:
    archive_path = archive_path.resolve(strict=True)
    if archive_evidence is not None:
        archive_evidence = archive_evidence.resolve(strict=True)
    if wheel_evidence is not None:
        wheel_evidence = wheel_evidence.resolve(strict=True)
    archive_hash, evidence = _validate_candidate_evidence(
        archive_path, archive_evidence, wheel_evidence
    )
    with tempfile.TemporaryDirectory(prefix="popcircles release smoke ") as temporary:
        root = Path(temporary)
        prefix = _extract_moved_prefix(archive_path, root, "pristine")
        manifest_path = prefix / "share/popcircles/standalone-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if evidence and manifest.get("worker_sha256") != evidence.get("worker_sha256"):
            _fail("candidate manifest differs from candidate evidence")
        if not (
            prefix
            / "libexec/python/lib/python3.14/site-packages/population_circles/data/registry.toml"
        ).is_file():
            _fail("candidate archive is missing the installed package support registry")
        _assert_bundle_payload(prefix / "libexec/python")
        _check_pristine_prefix(prefix, root)
        fixture_prefix = _extract_moved_prefix(archive_path, root, "fixture")
        context = _fixture_context(fixture_prefix, root)
        _smoke_read_only_fixture(context)
        if expected_distance is not None:
            distance_path = context.working_directory / "paired distance result.json"
            _run_archive_cli(context, list(SMOKE_DISTANCE_ARGS), stdout_path=distance_path)
            archive_distance = _read_cli_json(
                distance_path.read_text(encoding="utf-8"), "candidate archive distance command"
            )
            _assert_distance_parity(expected_distance, archive_distance)
            print("wheel and candidate archive distance results match")
        if evidence:
            print(f"candidate archive digest verified: {archive_hash}")
            print(f"candidate wheel digest verified: {evidence['wheel_sha256']}")
            print(f"candidate worker identity verified: {evidence['worker_sha256']}")
        _smoke_homebrew_candidate(archive_path, archive_hash)


def _smoke_release_archive(archive_path: Path) -> None:
    boundary_text = json.dumps(_FIXTURE, separators=(",", ":")) + "\n"
    with tempfile.TemporaryDirectory(prefix="popcircles release smoke ") as temporary:
        root = Path(temporary)
        prefix = root / "relocated complete installation with spaces"
        prefix.mkdir()
        with tarfile.open(archive_path, "r:gz") as archive:
            archive.extractall(prefix, filter="data")
        _assert_bundle_inventory(prefix / "libexec/popcircles-python")
        support = prefix / "share/popcircles"
        data_root = root / "user data home/popcircles"
        unrelated = root / "working directory outside checkout"
        unrelated.mkdir()
        if unrelated.is_relative_to(_ROOT):
            _fail("release smoke working directory must be outside the checkout")
        empty_path = root / "empty path"
        empty_home = root / "empty home"
        empty_path.mkdir()
        empty_home.mkdir()
        context = SmokeContext(
            prefix,
            root,
            support,
            data_root,
            unrelated,
            root / "deny network.sb",
            {
                "HOME": str(empty_home),
                "PATH": str(empty_path),
                "XDG_DATA_HOME": str(data_root.parent),
            },
        )
        _stage_support(support, boundary_text, use_existing=True)
        _stage_user_data(data_root, support, boundary_text)
        _smoke_saved_document(context)
        territory_share, result_path, image_path = _smoke_installed_search(
            prefix / "bin/popcircles", context
        )
        print(f"installed search result: {result_path}")
        print(f"fixture territory coverage: {territory_share}")
        print(f"installed search map: valid PNG at {image_path}")
        print("search ran from outside the checkout with an empty PATH and network denied")


def smoke_release_packages(
    wheel_path: Path,
    wheel_evidence_path: Path,
    archive_path: Path,
    archive_evidence_path: Path,
) -> None:
    from repo_tools.release.wheel import TARGETS, smoke_install  # noqa: PLC0415 — breaks import cycle

    wheel_path = wheel_path.resolve(strict=True)
    wheel_evidence_path = wheel_evidence_path.resolve(strict=True)
    wheel_evidence = json.loads(wheel_evidence_path.read_text(encoding="utf-8"))
    wheel_hash = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    if wheel_evidence.get("wheel_sha256") != wheel_hash:
        _fail("wheel smoke input differs from its verified wheel evidence")
    target = wheel_evidence.get("target")
    if not isinstance(target, str) or target not in TARGETS:
        _fail("wheel smoke evidence has an unsupported native target")
    wheel_distance = smoke_install(wheel_path, target)
    print(f"exact wheel smoke passed: {wheel_hash}")
    smoke_candidate_archive(
        archive_path,
        archive_evidence_path,
        wheel_evidence_path,
        expected_distance=wheel_distance,
    )


def _candidate_homebrew_formula(archive_path: Path, archive_hash: str) -> str:
    return (
        "class PopcirclesCandidate < Formula\n"
        '  desc "Local candidate archive smoke"\n'
        '  homepage "https://github.com/turboBasic/PopCircles"\n'
        '  version "0.4.2"\n'
        f'  url "{archive_path.as_uri()}"\n'
        f'  sha256 "{archive_hash}"\n'
        "  preserve_rpath\n"
        "  def install\n"
        '    prefix.install Dir["*"]\n'
        "  end\n"
        "  test do\n"
        '    assert_match version.to_s, shell_output("#{bin}/popcircles --version")\n'
        '    commands = (prefix/"bin").children.map { |path| path.basename.to_s }.sort\n'
        '    assert_equal ["popcircles"], commands\n'
        "  end\n"
        "end\n"
    )


def _smoke_homebrew_candidate(archive_path: Path, archive_hash: str) -> None:
    if platform.system() != "Darwin":
        return
    brew = shutil.which("brew")
    if brew is None:
        _fail("Homebrew candidate smoke requires brew on macOS")
    homebrew_root = _ROOT / "build"
    with tempfile.TemporaryDirectory(prefix="homebrew-smoke-", dir=homebrew_root) as temporary:
        root = Path(temporary)
        tap_name = f"codex/popcircles-smoke-{os.urandom(8).hex()}"
        tap_root = (
            Path(subprocess.check_output([brew, "--repository"], text=True).strip())
            / "Library/Taps/codex"
            / f"homebrew-popcircles-smoke-{tap_name.rsplit('-', 1)[1]}"
        )
        formula_name = "popcircles-candidate"
        formula_spec = f"{tap_name}/{formula_name}"
        environment = {
            **os.environ,
            "HOMEBREW_DEVELOPER": "1",
            "HOMEBREW_NO_AUTO_UPDATE": "1",
            "HOMEBREW_CACHE": str(root / "cache"),
            "HOMEBREW_TEMP": str(root / "temp"),
        }
        tapped = False
        try:
            subprocess.run([brew, "tap-new", "--no-git", tap_name], env=environment, check=True)
            tapped = True
            formula_path = tap_root / "Formula" / f"{formula_name}.rb"
            formula = _candidate_homebrew_formula(archive_path, archive_hash)
            formula_path.write_text(formula, encoding="utf-8")
            if "  preserve_rpath\n" not in formula_path.read_text(encoding="utf-8"):
                _fail("temporary Homebrew candidate formula does not preserve rpath")
            print(f"Homebrew candidate formula verified: {formula_path} declares preserve_rpath")
            installed = subprocess.run([brew, "install", formula_spec], env=environment, check=True)
            print(f"Homebrew install exit code: {installed.returncode}")
            tested = subprocess.run([brew, "test", formula_spec], env=environment, check=True)
            print(f"Homebrew test exit code: {tested.returncode}")
            print(f"local Homebrew formula passed using candidate SHA-256 {archive_hash}")
        finally:
            if tapped:
                _cleanup_homebrew_candidate(brew, formula_spec, tap_name, tap_root, environment)


def _cleanup_homebrew_candidate(
    brew: str, formula_spec: str, tap_name: str, tap_root: Path, environment: dict[str, str]
) -> None:
    uninstalled = subprocess.run(
        [brew, "uninstall", "--force", formula_spec], env=environment, check=False
    )
    remaining = subprocess.run(
        [brew, "list", "--formula", "--versions", formula_spec],
        env=environment,
        capture_output=True,
        check=False,
    )
    if remaining.returncode == 0:
        _fail("temporary Homebrew candidate formula remained installed before untap")
    print(
        "Homebrew cleanup: uninstall exit code "
        f"{uninstalled.returncode}; formula absence check exit code {remaining.returncode}"
    )
    untapped = subprocess.run([brew, "untap", "--force", tap_name], env=environment, check=True)
    print(f"Homebrew temporary tap removal exit code: {untapped.returncode}")
    if tap_root.exists():
        _fail("temporary Homebrew candidate tap remained after smoke")


def _smoke_installed_prefix(prefix: Path) -> None:
    prefix = prefix.resolve(strict=True)
    cli = prefix / "bin/popcircles"
    runtime = prefix / "libexec/popcircles-python/popcircles-python"
    support = prefix / "share/popcircles"
    if not cli.is_file() or not os.access(cli, os.X_OK):
        _fail("installed Homebrew prefix does not expose executable bin/popcircles")
    if not runtime.is_file() or not os.access(runtime, os.X_OK):
        _fail("installed Homebrew prefix is missing its private Python runtime")
    if not (support / "data/registry.toml").is_file():
        _fail("installed Homebrew prefix is missing registered support resources")
    exposed = sorted(path.name for path in (prefix / "bin").iterdir())
    if exposed != ["popcircles"]:
        _fail(f"Homebrew formula exposed unexpected commands: {exposed}")

    support_files = ("config.toml", "presentation.toml", "registry.toml")
    originals = {name: (support / "data" / name).read_bytes() for name in support_files}
    try:
        with tempfile.TemporaryDirectory(prefix="popcircles Homebrew smoke ") as temporary:
            root = Path(temporary)
            home = root / "empty home"
            data_home = root / "user data"
            data_root = data_home / "popcircles"
            work = root / "unrelated working directory"
            server_root = root / "fixture server"
            for directory in (home, data_home, work, server_root):
                directory.mkdir()
            boundary_text = json.dumps(_FIXTURE, separators=(",", ":")) + "\n"
            _stage_support(support, boundary_text, use_existing=True)
            _stage_user_data(data_root, support, boundary_text)
            environment = {
                "HOME": str(home),
                "PATH": str(root / "empty path"),
                "XDG_DATA_HOME": str(data_home),
            }
            Path(environment["PATH"]).mkdir()
            context = SmokeContext(
                prefix, root, support, data_root, work, root / "deny network.sb", environment
            )
            _download_fixture_population(cli, context, server_root)
            world_coverage, world_outputs = _installed_world_search(cli, context)
            country = _installed_country_search(cli, work, environment)
            _assert_installed_outputs(prefix, data_root, (*world_outputs, country[1]))
            print(
                f"world territory coverage: {world_coverage}; "
                f"country territory coverage: {country[0]}"
            )
            print(f"installed maps: valid PNGs at {world_outputs[1]} and {world_outputs[2]}")
            print(
                "only popcircles is exposed; runtime and support data are under the formula prefix"
            )
    finally:
        for name, contents in originals.items():
            (support / "data" / name).write_bytes(contents)


def _download_fixture_population(
    cli: Path,
    context: SmokeContext,
    server_root: Path,
) -> None:
    population_path = context.data_root / _POPULATION_PATH
    served_population = server_root / "population.tif"
    shutil.move(population_path, served_population)
    handler = partial(SimpleHTTPRequestHandler, directory=str(server_root))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/population.tif"
        _set_fixture_population_url(context.support, url)
        result = subprocess.run(
            [str(cli), "--log-level", "error", "data", "get", "--dataset", _POPULATION_KEY],
            cwd=context.working_directory,
            env=context.environment,
            capture_output=True,
            check=True,
            text=True,
        )
        download_report = json.loads(result.stdout)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
    registry = tomllib.loads((context.support / "data/registry.toml").read_text(encoding="utf-8"))
    metadata = registry["datasets"][_POPULATION_KEY]
    downloaded = population_path.read_bytes()
    digest = hashlib.sha256(downloaded).hexdigest()
    if len(downloaded) != metadata["bytes"] or digest != metadata["sha256"]:
        _fail("locally downloaded fixture population raster failed its registered checks")
    if download_report["status"] != "downloaded":
        _fail("installed data-get command did not report downloading the fixture population raster")
    print(f"installed fixture download: {len(downloaded)} bytes, SHA-256 {digest}")


def _set_fixture_population_url(support: Path, url: str) -> None:
    registry_path = support / "data/registry.toml"
    registry = registry_path.read_text(encoding="utf-8")
    section = re.search(
        rf"(?ms)(^\[datasets\.{re.escape(_POPULATION_KEY)}\]\n)(.*?)(?=^\[|\Z)",
        registry,
    )
    if section is None:
        _fail(f"support registry has no {_POPULATION_KEY} dataset")
    row, count = re.subn(
        r"(?m)^fetch_url\s*=.*$",
        f'fetch_url = "{url}"',
        section.group(2),
        count=1,
    )
    if count != 1:
        _fail(f"support registry {_POPULATION_KEY} row has no fetch_url")
    registry_path.write_text(
        registry[: section.start(2)] + row + registry[section.end(2) :],
        encoding="utf-8",
    )


def _installed_world_search(
    cli: Path, context: SmokeContext
) -> tuple[float, tuple[Path, Path, Path]]:
    work = context.working_directory
    _installed_numeric_query(cli, context)
    output = work / "first-circle.json"
    image = work / "first-circle.png"
    combined = subprocess.run(
        [
            str(cli),
            "--log-level",
            "error",
            "most-populous",
            "--dataset",
            _POPULATION_KEY,
            "--radius-km",
            "1000",
            "--map",
            "--output",
            output.name,
            "--map-output",
            image.name,
        ],
        cwd=work,
        env=context.environment,
        capture_output=True,
        check=True,
        text=True,
    )
    result = _read_pretty_json(combined.stdout, "installed combined search and map")
    if not output.is_file():
        _fail("installed combined search did not save its result at the requested path")
    combined_document = _read_pretty_json(
        output.read_text(encoding="utf-8"), "saved combined result"
    )
    if combined_document != result:
        _fail("installed combined search stdout and saved result differ")
    coverage = _positive_coverage(result, "installed world search")
    if f"Map saved to {image.name}" not in combined.stderr:
        _fail("installed combined search did not report the requested map path on stderr")
    _assert_png(image, "installed combined search map")

    saved_image = _installed_saved_result_map(cli, context, output)
    return coverage, (output, image, saved_image)


def _installed_numeric_query(cli: Path, context: SmokeContext) -> float:
    work = context.working_directory
    environment = context.environment
    cache_header = context.data_root / "out/table.header.json"
    cache_payload = context.data_root / "out/table.payload.bin"
    if cache_header.exists() or cache_payload.exists():
        _fail("installed numeric query fixture unexpectedly started with a search table")

    numeric = subprocess.run(
        [
            str(cli),
            "--log-level",
            "error",
            "most-populous",
            "--dataset",
            _POPULATION_KEY,
            "--radius-km",
            "1000",
        ],
        cwd=work,
        env=environment,
        capture_output=True,
        check=True,
        text=True,
    )
    numeric_document = _read_pretty_json(numeric.stdout, "installed numeric query")
    coverage = _positive_coverage(numeric_document, "installed numeric query")
    if not cache_header.is_file() or cache_header.stat().st_size == 0:
        _fail("installed numeric query did not automatically prepare its local search table")
    if not cache_payload.is_file() or cache_payload.stat().st_size == 0:
        _fail("installed numeric query did not publish its local search table payload")
    return coverage


def _installed_saved_result_map(cli: Path, context: SmokeContext, result: Path) -> Path:
    saved_image = context.working_directory / "first-circle-copy.png"
    rendered = subprocess.run(
        [
            str(cli),
            "--log-level",
            "error",
            "map",
            "--input",
            result.name,
            "--output",
            saved_image.name,
        ],
        cwd=context.working_directory,
        env=context.environment,
        capture_output=True,
        check=True,
        text=True,
    )
    if rendered.stdout.strip() != saved_image.name:
        _fail("installed saved-result map did not report its requested output path")
    _assert_png(saved_image, "installed saved-result map")
    return saved_image


def _positive_coverage(document: dict[str, object], label: str) -> float:
    result = document.get("result")
    result_data = cast(dict[str, object], result) if isinstance(result, dict) else {}
    coverage = result_data.get("territory_share")
    if not isinstance(coverage, (float, int)) or coverage <= 0:
        _fail(f"{label} did not report positive fixture territory coverage")
    return float(coverage)


def _assert_png(path: Path, label: str) -> None:
    if not path.is_file() or path.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        _fail(f"{label} output is not a PNG at the requested path")


def _read_pretty_json(output: str, label: str) -> dict[str, object]:
    try:
        document = json.loads(output)
    except json.JSONDecodeError as error:
        _fail(f"{label} did not print valid JSON: {error}")
    if not isinstance(document, dict) or not output.startswith("{\n  "):
        _fail(f"{label} did not print a pretty-printed JSON document")
    return cast(dict[str, object], document)


def _installed_country_search(
    cli: Path, work: Path, environment: dict[str, str]
) -> tuple[float, Path]:
    output = work / "country result.json"
    with output.open("w", encoding="utf-8") as stream:
        subprocess.run(
            [
                str(cli),
                "--log-level",
                "error",
                "country",
                "smallest",
                "--combination",
                "private-runtime-fixture",
                "--country",
                "ZZ",
                "--share",
                "50",
            ],
            cwd=work,
            env=environment,
            stdout=stream,
            check=True,
        )
    result = json.loads(output.read_text(encoding="utf-8"))
    coverage = result["result"]["circle"].get("territory_share")
    if not isinstance(coverage, (int, float)) or coverage <= 0:
        _fail("installed country search did not report positive fixture territory coverage")
    return float(coverage), output


def _assert_installed_outputs(prefix: Path, data_root: Path, outputs: tuple[Path, ...]) -> None:
    for path in (data_root, *outputs):
        if path.resolve().is_relative_to(prefix):
            _fail(f"Homebrew smoke wrote user data or output inside the formula prefix: {path}")
    images = [path for path in outputs if path.suffix == ".png"]
    for image in images:
        if image.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
            _fail(f"installed map output is not a PNG: {image}")
    if (prefix / "out").exists() or (prefix / "cache").exists():
        _fail("Homebrew smoke wrote caches inside the formula prefix")


def _smoke_saved_document(context: SmokeContext) -> None:
    document = context.root / "saved result.json"
    document.write_text(json.dumps(_saved_fixture_document()), encoding="utf-8")
    saved_map = context.root / "saved result map.png"
    runtime = context.prefix / "libexec/popcircles-python/popcircles-python"
    arguments = [
        str(runtime),
        "--document",
        str(document),
        "--support-root",
        str(context.support),
        "--data-root",
        str(context.data_root),
    ]
    run_frozen(
        [arguments[0], "coverage", *arguments[1:]],
        profile=context.profile,
        root=context.root,
        environment=context.environment,
        cwd=context.working_directory,
    )
    updated = json.loads(document.read_text(encoding="utf-8"))
    coverage = updated["result"].get("territory_share")
    if not isinstance(coverage, (int, float)) or coverage <= 0:
        _fail("saved-document coverage did not report positive fixture territory")
    run_frozen(
        [arguments[0], "render", *arguments[1:], "--output", str(saved_map), "--no-coastlines"],
        profile=context.profile,
        root=context.root,
        environment=context.environment,
        cwd=context.working_directory,
    )
    if saved_map.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        _fail("saved-document render output is not a PNG")
    print(f"saved-document coverage: {coverage}; render: valid PNG at {saved_map}")


def _saved_fixture_document() -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "document": "circle",
        "tool": "popcircles",
        "tool_version": "0.1.0",
        "earth_model": {"model": "sphere", "radius_km": _EARTH_RADIUS_KM},
        "provenance": {"digest": "fixture", "decimation": 1, "dataset": _POPULATION_KEY},
        "result": {
            "requested": {"lat": 0.0, "lon": 0.0},
            "centre": {"lat": 0.0, "lon": 0.0},
            "row": 0,
            "col": 0,
            "radius_km": 800.0,
            "population": 100.0,
            "total_population": 1000.0,
            "share_of_total": 0.1,
        },
    }


def _smoke_installed_search(cli: Path, context: SmokeContext) -> tuple[float, Path, Path]:
    run_frozen(
        [
            str(cli),
            "--log-level",
            "error",
            "most-populous",
            "--dataset",
            _POPULATION_KEY,
            "--radius-km",
            "800",
            "--map",
        ],
        profile=context.profile,
        root=context.root,
        environment=context.environment,
        cwd=context.working_directory,
    )
    stem = "most-populous-800km-600arcmin"
    result_path = context.working_directory / f"{stem}.json"
    image_path = context.working_directory / f"{stem}.png"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    territory_share = result["result"].get("territory_share")
    if not isinstance(territory_share, (float, int)) or territory_share <= 0:
        _fail("installed search did not report positive fixture territory coverage")
    if image_path.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        _fail("installed search map output is not a PNG")
    if not result_path.is_relative_to(context.root) or not image_path.is_relative_to(context.root):
        _fail("installed search wrote outputs outside the isolated fixture root")
    if result_path.is_relative_to(context.prefix) or image_path.is_relative_to(context.prefix):
        _fail("installed search wrote outputs inside the installation prefix")
    if (context.prefix / "out").exists() or (context.prefix / "cache").exists():
        _fail("installed search wrote user data inside the installation prefix")
    return float(territory_share), result_path, image_path


def main() -> None:  # noqa: PLR0915 — CLI dispatch keeps mode validation explicit
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--archive-evidence", type=Path)
    parser.add_argument("--wheel-evidence", type=Path)
    parser.add_argument("--installed-prefix", type=Path)
    args = parser.parse_args()
    if args.installed_prefix is not None:
        _smoke_installed_prefix(args.installed_prefix)
        return
    if args.wheel is not None:
        if args.wheel_evidence is None or args.archive is None or args.archive_evidence is None:
            _fail("wheel plus exact archive smoke requires both evidence files")
        smoke_release_packages(args.wheel, args.wheel_evidence, args.archive, args.archive_evidence)
        return
    if args.archive is not None:
        if args.archive_evidence is None:
            _smoke_release_archive(args.archive)
        else:
            smoke_candidate_archive(args.archive, args.archive_evidence, args.wheel_evidence)
        return
    if not _BUNDLE.is_dir():
        _fail("private runtime bundle is missing; run `mise run package:python`")
    _assert_bundle_inventory(_BUNDLE)
    boundary_text = json.dumps(_FIXTURE, separators=(",", ":")) + "\n"
    with tempfile.TemporaryDirectory(prefix="popcircles runtime smoke ") as temporary:
        root = Path(temporary)
        prefix = root / "relocated private installation with spaces"
        bundle = prefix / "libexec/popcircles-python"
        support = prefix / "share/popcircles"
        data_home = root / "user data home"
        data_root = data_home / "popcircles"
        fixture_document = root / "un-enriched fixture.json"
        document = root / "published result.json"
        output = root / "rendered map.png"
        empty_path = root / "empty path"
        empty_home = root / "empty home"
        sandbox_profile = root / "deny network.sb"
        empty_path.mkdir()
        empty_home.mkdir()
        bundle.parent.mkdir(parents=True)
        shutil.copytree(_BUNDLE, bundle)
        _stage_support(support, boundary_text)
        _stage_user_data(data_root, support, boundary_text)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "document": "circle",
            "tool": "popcircles",
            "tool_version": "0.1.0",
            "earth_model": {"model": "sphere", "radius_km": _EARTH_RADIUS_KM},
            "provenance": {
                "digest": "fixture",
                "decimation": 1,
                "dataset": "population-count-2020-30arcsec",
            },
            "result": {
                "requested": {"lat": 0.0, "lon": 0.0},
                "centre": {"lat": 0.0, "lon": 0.0},
                "row": 0,
                "col": 0,
                "radius_km": 800.0,
                "population": 100.0,
                "total_population": 1000.0,
                "share_of_total": 0.1,
            },
        }
        serialized_payload = json.dumps(payload)
        fixture_document.write_text(serialized_payload, encoding="utf-8")
        shutil.copyfile(fixture_document, document)
        executable = bundle / "popcircles-python"
        environment = {
            "HOME": str(empty_home),
            "PATH": str(empty_path),
            "XDG_DATA_HOME": str(data_home),
        }
        common = [
            str(executable),
            "--document",
            str(document),
            "--support-root",
            str(support),
            "--data-root",
            str(data_root),
        ]
        run_frozen(
            [*common[:1], "coverage", *common[1:]],
            profile=sandbox_profile,
            root=root,
            environment=environment,
        )
        updated = json.loads(document.read_text(encoding="utf-8"))
        territory_share = updated["result"].get("territory_share")
        if not isinstance(territory_share, (float, int)) or territory_share <= 0:
            _fail("coverage smoke did not add a positive territory_share")
        run_frozen(
            [*common[:1], "render", *common[1:], "--output", str(output), "--no-coastlines"],
            profile=sandbox_profile,
            root=root,
            environment=environment,
        )
        if output.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
            _fail("render smoke output is not a PNG")

        _smoke_installed_rust_map(
            prefix=prefix,
            root=root,
            fixture_document=fixture_document,
            profile=sandbox_profile,
            environment=environment,
        )


if __name__ == "__main__":
    main()
