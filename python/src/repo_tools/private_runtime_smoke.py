import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import NoReturn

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
_EARTH_RADIUS_KM = 6371.0088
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


def _fail(message: str) -> NoReturn:
    raise RuntimeError(message)


def _run_frozen(
    command: list[str],
    *,
    profile: Path,
    root: Path,
    environment: dict[str, str],
    cwd: Path | None = None,
) -> None:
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
        subprocess.run(
            [str(sandbox), "-f", str(profile), *command],
            env=environment,
            cwd=working_directory,
            check=True,
        )
        return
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
        subprocess.run(
            [
                docker,
                "run",
                "--rm",
                "--network=none",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--volume",
                f"{root}:/smoke:rw",
                "--workdir",
                container_working_directory.as_posix(),
                *forwarded_environment,
                "ubuntu:24.04",
                *container_command,
            ],
            env=os.environ.copy(),
            cwd=working_directory,
            check=True,
        )
        return
    _fail(f"network isolation is not configured for {platform.system()}")


def _stage_support(support_root: Path, boundary_text: str) -> None:
    data = support_root / "data"
    (data / "boundaries").mkdir(parents=True)
    for name in ("config.toml", "presentation.toml", "registry.toml"):
        shutil.copyfile(_ROOT / "data" / name, data / name)
    shutil.copyfile(
        _ROOT / "data/boundaries/coastline-1to110m.geojson",
        data / "boundaries/coastline-1to110m.geojson",
    )

    config_path = data / "config.toml"
    config = config_path.read_text(encoding="utf-8")
    config = re.sub(
        r'(?m)^country_combination\s*=\s*"[^"]+"$',
        'country_combination = "private-runtime-fixture"',
        config,
        count=1,
    )
    config += (
        "\n[combinations.private-runtime-fixture]\n"
        'boundary_source = "dataset:private-runtime-fixture"\n'
    )
    config_path.write_text(config, encoding="utf-8")

    digest = hashlib.sha256(boundary_text.encode()).hexdigest()
    registry_path = data / "registry.toml"
    registry_path.write_text(
        registry_path.read_text(encoding="utf-8")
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
""",
        encoding="utf-8",
    )
    (data / _BOUNDARY_PATH.removeprefix("data/")).write_text(boundary_text, encoding="utf-8")

    presentation_path = data / "presentation.toml"
    presentation = presentation_path.read_text(encoding="utf-8")
    presentation = re.sub(
        r'(?m)^terrain_default\s*=\s*"[^"]+"$',
        f'terrain_default = "{_TERRAIN_KEY}"',
        presentation,
        count=1,
    )
    presentation_path.write_text(presentation, encoding="utf-8")


def _stage_user_data(data_root: Path) -> None:
    presentation = tomllib.loads((_ROOT / "data/presentation.toml").read_text(encoding="utf-8"))
    sources = presentation["map_sources"]
    registry = tomllib.loads((_ROOT / "data/registry.toml").read_text(encoding="utf-8"))
    keys = (sources["lakes"], sources["rivers"], sources["roads"], sources["places"])
    for key in keys:
        dataset = registry["datasets"][key]
        path = data_root / dataset["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"type":"FeatureCollection","features":[]}\n', encoding="utf-8")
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


def _assert_bundle_inventory(bundle: Path) -> None:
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
    if any("repo_tools" in path or "repo-tools" in path for path in paths):
        _fail("private runtime bundle contains maintainer tooling")
    if any("presentation/cli" in path or path.endswith("/visualizer") for path in paths):
        _fail("private runtime bundle contains a public Python command surface")


def _smoke_installed_rust_map(
    *,
    prefix: Path,
    root: Path,
    fixture_document: Path,
    profile: Path,
    environment: dict[str, str],
) -> None:
    built_cli = _ROOT / "build/target/release/popcircles"
    if not built_cli.is_file():
        _fail("release Rust CLI is missing; run `mise run build`")
    installed_cli = prefix / "bin/popcircles"
    installed_cli.parent.mkdir(parents=True)
    shutil.copy2(built_cli, installed_cli)

    rust_input = root / "un-enriched Rust input.json"
    shutil.copyfile(fixture_document, rust_input)
    rust_output = root / "Rust rendered map.png"
    unrelated = root / "unrelated working directory"
    unrelated.mkdir()
    _run_frozen(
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


def main() -> None:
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
        _stage_user_data(data_root)
        boundary = data_root / _BOUNDARY_PATH
        boundary.parent.mkdir(parents=True, exist_ok=True)
        boundary.write_text(boundary_text, encoding="utf-8")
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
        _run_frozen(
            [*common[:1], "coverage", *common[1:]],
            profile=sandbox_profile,
            root=root,
            environment=environment,
        )
        updated = json.loads(document.read_text(encoding="utf-8"))
        territory_share = updated["result"].get("territory_share")
        if not isinstance(territory_share, (float, int)) or territory_share <= 0:
            _fail("coverage smoke did not add a positive territory_share")
        _run_frozen(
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
