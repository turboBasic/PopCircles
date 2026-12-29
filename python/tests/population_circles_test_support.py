import copy
import json
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from shapely.geometry import LineString, box
from shapely.geometry.base import BaseGeometry

import population_circles.infrastructure.geodata.map_layers as map_layers_module
from population_circles import runtime_composition
from population_circles.application.errors import PopulationApplicationError
from population_circles.application.ports import PopulationCommandResult, PopulationRunner
from population_circles.documents.result_document import Answer
from population_circles.infrastructure.geodata.data_config import coastline_dataset_key
from population_circles.infrastructure.geodata.dataset_registry import (
    REPO_ROOT,
    MapContextVector,
    Registry,
    SettlementVector,
    TerrainRaster,
    load,
)
from population_circles.infrastructure.geodata.map_layers import (
    MapLayers,
    MapSources,
)
from population_circles.presentation.maps.frame import Frame

CORPUS = REPO_ROOT / "results"
PROSE = REPO_ROOT / "data" / "README.md"
REGISTRY = load()
DATASET = "population-count-2020-30arcsec"
CENTRE_LAT = 25.125
CENTRE_LON = 79.708
RADIUS_KM = 1000.0
WORLD_POPULATION = 1_254_363_867.93
WORLD_SHARE = 0.1616868627727305
WORLD_RADIUS_KM = 1000.0
WORLD_TERRITORY_SHARE = 0.375
COUNTRY_TERRITORY_SHARE = 0.625
EXPECTED_COUNTRY_CLI_CALLS = 2
AVAILABLE_CPUS = 6
EXPECTED_WORKERS = min(2, AVAILABLE_CPUS - 1)
SMALL_MAP_COUNT = 2
SEARCHED_SHARE = 0.25031387319522913
TWO_ATTRIBUTED = """
[datasets.first-raster]
kind = "population-raster"
path = "data/population/first-raster.tif"
bytes = 1
sha256 = "0"
source_url = "https://example.invalid/first"
licence = "CC BY 4.0"
licence_url = "https://example.invalid/licence"
attribution = "the credit the first dataset requires"
width = 4
height = 2
origin_lat = 90.0
origin_lon = -180.0
lat_step = -90.0
lon_step = 90.0
epsg = 4326
nodata = -1.0

[datasets.second-raster]
kind = "population-raster"
path = "data/population/second-raster.tif"
bytes = 1
sha256 = "0"
source_url = "https://example.invalid/second"
licence = "CC BY 4.0"
licence_url = "https://example.invalid/licence"
attribution = "the credit the second dataset requires"
width = 4
height = 2
origin_lat = 90.0
origin_lon = -180.0
lat_step = -90.0
lon_step = 90.0
epsg = 4326
nodata = -1.0
"""


def document(kind: str = "most-populous") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "document": kind,
        "tool": "popcircles",
        "tool_version": "0.1.0",
        "earth_model": {"model": "sphere", "radius_km": 6371.0088},
        "provenance": {"digest": "0xf17aa802a6890f0c", "decimation": 10, "dataset": DATASET},
        "result": {
            "centre": {"lat": CENTRE_LAT, "lon": CENTRE_LON},
            "row": 508,
            "col": 3116,
            "radius_km": RADIUS_KM,
            "population": WORLD_POPULATION,
            "total_population": 7757982599.323671,
            "share_of_total": WORLD_SHARE,
        },
    }


def country_result_document(digest: str = "a" * 64) -> dict[str, Any]:
    result = document()
    result["document"] = "country-smallest"
    result["result"] = {
        "country": {
            "id": "DE",
            "name": "Germany",
            "boundary_dataset": "gisco-countries-2024-1m",
            "boundary_revision": "Countries 2024 snapshot",
            "boundary_digest": digest,
        },
        "population_dataset": DATASET,
        "decimation": 10,
        "ledger": {"path": "out/country.json", "radii": 4},
        "circle": {
            "centre": {"lat": 51.0, "lon": 10.0},
            "radius_km": 200.0,
            "population": 40.0,
            "share_achieved": 0.5,
        },
    }
    result.pop("provenance")
    return result


def envelope(kind: str, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "document": kind,
        "tool": "popcircles",
        "tool_version": "0.1.0",
        "earth_model": {"model": "sphere", "radius_km": 6371.0088},
        "provenance": {
            "digest": "0xf17aa802a6890f0c",
            "decimation": 10,
            "dataset": DATASET,
        },
        "result": result,
    }


def searched() -> dict[str, Any]:
    return {
        "ledger": {"path": "out/radii.json", "radii": 24},
        "circle": {
            "radius_km": 2639,
            "centre": {"lat": -85.0, "lon": 105.0},
            "population": 52635.0,
            "share_achieved": SEARCHED_SHARE,
            "covers_whole_grid": False,
        },
    }


def fixture_map_sources(country_id: str | None) -> MapSources:
    terrain_key = "swisstopo-dhm25-200m" if country_id == "CH" else "etopo-2022-60s"
    terrain = REGISTRY.datasets[terrain_key]
    lakes = REGISTRY.datasets["natural-earth-10m-lakes-v5.0.0"]
    rivers = REGISTRY.datasets["natural-earth-10m-rivers-lake-centerlines-v5.0.0"]
    roads = REGISTRY.datasets["natural-earth-10m-roads-v5.0.0"]
    places = REGISTRY.datasets["populated-places-1to10m"]
    assert isinstance(terrain, TerrainRaster)
    assert isinstance(lakes, MapContextVector)
    assert isinstance(rivers, MapContextVector)
    assert isinstance(roads, MapContextVector)
    assert isinstance(places, SettlementVector)
    return MapSources(terrain, lakes, rivers, roads, places)


def fixture_registered_map_sources(_registry: Registry, country_id: str | None) -> MapSources:
    return fixture_map_sources(country_id)


def fixture_map_layers(
    sources: MapSources,
    root: Path = REPO_ROOT,
    country_outline: BaseGeometry | None = None,
) -> MapLayers:
    _ = country_outline
    return MapLayers(
        sources,
        lakes=(box(79, 24, 80, 25),),
        rivers=(LineString([(79, 24), (80, 25)]),),
        roads=(LineString([(79, 25), (80, 24)]),),
        places=(),
        root=root,
    )


def transparent_terrain(
    _dataset: TerrainRaster | Sequence[TerrainRaster],
    view: Frame,
    *,
    root: Path = REPO_ROOT,
    include_below_sea_level: bool = False,
) -> tuple[np.ndarray, tuple[float, float, float, float]]:
    assert root == REPO_ROOT
    _ = include_below_sea_level
    return np.zeros((2, 2, 4), dtype=np.uint8), view.horizon.bounds


def normalised(text: str) -> str:
    return " ".join(re.sub(r"[>*<]", " ", text).split())


def written(directory: Path, name: str, payload: dict[str, Any]) -> None:
    (directory / name).write_text(json.dumps(payload), encoding="utf-8")


def gallery_document(
    kind: str, dataset: str = DATASET, territory_share: float | None = None
) -> dict[str, Any]:
    payload = document(kind)
    payload["provenance"]["dataset"] = dataset
    payload["result"]["circles"] = []
    if territory_share is not None:
        payload["result"]["territory_share"] = territory_share
    return payload


def country_selection() -> dict[str, Any]:
    return {
        "combination_id": "fixture",
        "resolution": 10,
        "population_source": {
            "name": DATASET,
            "sha256": None,
            "attribution": "Population fixture credit",
        },
        "boundary_source": {
            "name": "gisco-countries-2024-1m",
            "sha256": None,
            "attribution": "Boundary fixture credit",
        },
    }


def country_sweep(
    swept_countries: list[dict[str, Any]],
    selection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "document": "country-sweep",
        "tool": "popcircles",
        "tool_version": "0.3.0",
        "earth_model": {"model": "sphere", "radius_km": 6371.0088},
        "result": {
            "selection": selection or country_selection(),
            "shares": {"from_percent": 50, "to_percent": 50, "step_percent": 1},
            "countries": swept_countries,
            "countries_without_population_cells": [],
        },
    }


def swept_country(
    identifier: str, name: str, settlement: dict[str, Any] | None = None
) -> dict[str, Any]:
    country: dict[str, Any] = {
        "country": {
            "id": identifier,
            "name": name,
            "boundary_dataset": "gisco-countries-2024-1m",
            "boundary_revision": "Countries 2024 snapshot downloaded 2026-10-22",
            "boundary_digest": "a" * 64,
        },
        "ledger": {"path": f"out/countries/{identifier}.json", "radii": 1},
        "records": [
            {
                "share": 0.5,
                "circle": {
                    "radius_km": 100,
                    "centre": {"lat": 25.0, "lon": 79.0},
                    "row": 10,
                    "col": 20,
                    "population": 50,
                    "target": {"share": 0.5, "persons": 50, "total": 100},
                    "share_achieved": 0.5,
                    "short_below": {"radius_km": 99, "population": 45},
                    "covers_whole_grid": False,
                    "predicate_slack_persons": 0,
                    "tolerance_persons": 0,
                    "stats": {
                        "radii_evaluated": 1,
                        "radii_reused": 0,
                        "searched": {
                            "levels": 1,
                            "blocks_examined": 1,
                            "blocks_pruned": 0,
                            "circles_evaluated": 1,
                            "kernels_built": 1,
                        },
                    },
                },
            }
        ],
    }
    if settlement is not None:
        country["records"][0]["circle"]["nearest_settlement"] = settlement
    return country


def configured_country(identifier: str, name: str) -> dict[str, str]:
    return {"id": identifier, "name": name}


def country_cli(
    countries: list[dict[str, str]],
    swept_countries: list[dict[str, Any]],
    countries_without_population_cells: list[dict[str, str]] | None = None,
) -> tuple[PopulationRunner, list[list[str]]]:
    selection = country_selection()
    listing = {
        "schema_version": 1,
        "document": "country-list",
        "tool": "popcircles",
        "tool_version": "0.3.0",
        "earth_model": {"model": "sphere", "radius_km": 6371.0088},
        "result": {"selection": selection, "countries": countries},
    }
    sweep = country_sweep(swept_countries, selection)
    sweep["result"]["countries_without_population_cells"] = countries_without_population_cells or []
    outputs = [json.dumps(listing).encode(), json.dumps(sweep).encode()]
    covered = copy.deepcopy(sweep)
    for country in covered["result"]["countries"]:
        for record in country["records"]:
            record["circle"]["territory_share"] = COUNTRY_TERRITORY_SHARE
    calls: list[list[str]] = []

    def invoke(
        stage: str,
        arguments: list[str],
        *,
        accepted_exit_codes: tuple[int, ...] = (0,),
    ) -> PopulationCommandResult:
        calls.append(arguments)
        output = (
            json.dumps(covered).encode()
            if arguments[1:2] == ["coverage"]
            else outputs[min(len(calls) - 1, 1)]
        )
        result = subprocess.CompletedProcess(arguments, 0, stdout=output, stderr=b"")
        if result.returncode not in accepted_exit_codes:
            message = f"{stage}: Rust CLI exited {result.returncode}; see child diagnostic above"
            raise PopulationApplicationError(message)
        return result

    return invoke, calls


def fixture_boundaries(answer: Answer, _registry: Registry) -> dict[str, BaseGeometry] | None:
    if answer.country is None:
        return {"AA": box(-10, -10, 10, 10)}
    outline = box(
        answer.circle.centre.lon - 5,
        answer.circle.centre.lat - 5,
        answer.circle.centre.lon + 5,
        answer.circle.centre.lat + 5,
    )
    return {answer.country.id: outline}


def use_coastline_fixture(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(map_layers_module, "REPO_ROOT", root)
    monkeypatch.setattr(runtime_composition, "load", lambda: REGISTRY)
    path = root / REGISTRY.datasets[coastline_dataset_key()].path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[-20, 0], [20, 0]],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path
