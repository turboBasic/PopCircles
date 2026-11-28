# pyright: reportPrivateUsage=false
# These tests intentionally exercise private implementation details.

import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from shapely.geometry import box
from shapely.geometry.base import BaseGeometry

import population_circles.infrastructure.geodata.map_layers as map_layers_module
import population_circles.presentation.gallery.rendering as rendering_module
import population_circles.presentation.maps.source_selection as source_selection_module
from population_circles.application.use_cases.country_sweep import RenderJob
from population_circles.infrastructure.geodata.dataset_registry import load as load_registry
from population_circles.presentation.gallery.rendering import (
    _RENDER_INPUTS as RENDER_INPUTS,
    _render_worker_count as render_worker_count,
)
from population_circles_test_support import (
    AVAILABLE_CPUS,
    CORPUS,
    EXPECTED_WORKERS,
    SMALL_MAP_COUNT,
    fixture_registered_map_sources,
    gallery_document as document,
)

RENDER_WORKER_COUNT = render_worker_count


def test_render_documents_rejects_invalid_context_before_rendering() -> None:
    with pytest.raises(TypeError, match="Gallery render context must be MapRenderContext"):
        rendering_module.render_documents([], object())


def test_render_cache_inputs_exclude_tool_task_configuration() -> None:
    package = CORPUS.parent / "python" / "src" / "population_circles"
    python_sources = [path for path in RENDER_INPUTS if path.suffix == ".py"]
    assert all(path.is_file() for path in python_sources)
    assert all(path.is_relative_to(package) for path in python_sources)
    assert CORPUS.parent / "mise.toml" not in RENDER_INPUTS
    assert CORPUS.parent / "pyproject.toml" not in RENDER_INPUTS
    assert CORPUS.parent / "uv.lock" not in RENDER_INPUTS
    assert CORPUS.parent / "data" / "presentation.toml" in RENDER_INPUTS
    assert CORPUS.parent / "data" / "registry.toml" in RENDER_INPUTS
    assert package / "presentation" / "gallery" / "rendering.py" in (RENDER_INPUTS)
    assert package / "infrastructure" / "geodata" / "data_config.py" in (RENDER_INPUTS)
    assert package / "presentation" / "maps" / "source_selection.py" in (RENDER_INPUTS)
    assert package / "infrastructure" / "geodata" / "dataset_registry.py" in (RENDER_INPUTS)
    assert package / "documents" / "result_document.py" in RENDER_INPUTS
    assert package / "application" / "use_cases" / "render_map.py" in (RENDER_INPUTS)
    assert package / "domain" / "circle_geometry.py" in RENDER_INPUTS
    assert package / "domain" / "geography.py" in RENDER_INPUTS
    assert package / "domain" / "territory_coverage.py" in RENDER_INPUTS
    assert package / "infrastructure" / "geodata" / "terrain.py" in (RENDER_INPUTS)
    assert package / "infrastructure" / "geodata" / "country_boundaries.py" in (RENDER_INPUTS)
    assert package / "application" / "use_cases" / "territory_coverage.py" in (RENDER_INPUTS)
    package_sources = CORPUS.parent / "python" / "src" / "population_circles"
    assert package_sources / "presentation/maps/labels.py" in RENDER_INPUTS
    for unrelated in (
        "application/use_cases/build_gallery.py",
        "application/use_cases/country_sweep.py",
        "application/use_cases/circle_result.py",
        "infrastructure/popcircles_cli.py",
        "presentation/gallery/page_data.py",
        "animated_globe.py",
    ):
        assert CORPUS.parent / "python" / "src" / "population_circles" / unrelated not in (
            RENDER_INPUTS
        )
    assert package_sources / "presentation/maps/terrain.py" in RENDER_INPUTS


def test_render_without_cache_skips_hashing_but_surfaces_source_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = rendering_module.MapRenderContext(
        load_registry(), box(-20, -10, 20, 10), "fixture", tmp_path, None, "fixture"
    )
    load_sources = Mock(side_effect=PermissionError("source read denied"))

    def no_boundaries(*_args: object) -> dict[str, BaseGeometry]:
        return {}

    monkeypatch.setattr(rendering_module, "load_map_boundaries", no_boundaries)
    monkeypatch.setattr(
        source_selection_module,
        "registered_map_sources",
        fixture_registered_map_sources,
    )
    monkeypatch.setattr(map_layers_module, "load_map_layers", load_sources)
    with pytest.raises(PermissionError, match="source read denied"):
        rendering_module.render_documents(
            [RenderJob(tmp_path / "world.json", document("most-populous"), 1, 1)], context
        )

    load_sources.assert_called_once()


def test_render_worker_count_is_capped_at_two(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "process_cpu_count", lambda: AVAILABLE_CPUS)

    assert RENDER_WORKER_COUNT(20) == EXPECTED_WORKERS
    assert RENDER_WORKER_COUNT(SMALL_MAP_COUNT) == SMALL_MAP_COUNT
    assert RENDER_WORKER_COUNT(1) == 1
