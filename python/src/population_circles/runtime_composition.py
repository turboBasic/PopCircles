import json
from pathlib import Path

from shapely.geometry.base import BaseGeometry

from population_circles.application.use_cases.render_map import (
    LoadedMapLayers,
    MapBoundaries,
    MapRenderPreferences,
    PreparedMapRender,
    RenderMapCollaborators,
)
from population_circles.documents.result_document import Answer
from population_circles.infrastructure.geodata import map_layers as map_data
from population_circles.infrastructure.geodata.country_boundaries import (
    CountryBoundaries,
    load_map_boundaries,
)
from population_circles.infrastructure.geodata.dataset_registry import load
from population_circles.infrastructure.geodata.paths import REPO_ROOT
from population_circles.presentation.maps import render_map, source_selection
from population_circles.presentation.maps.presentation_config import (
    load as load_presentation_config,
)


def render_map_collaborators(
    support_root: Path | None = None, data_root: Path | None = None
) -> RenderMapCollaborators:
    registry = load() if support_root is None else load(support_root)

    def load_render_boundaries(answer: Answer) -> MapBoundaries:
        if support_root is None:
            boundaries = (
                load_map_boundaries(answer, registry)
                if data_root is None
                else load_map_boundaries(answer, registry, data_root)
            )
        else:
            boundaries = load_map_boundaries(
                answer, registry, data_root or REPO_ROOT, support_root=support_root
            )
        names = boundaries.names if isinstance(boundaries, CountryBoundaries) else {}
        return MapBoundaries(boundaries, names)

    def load_document(path: Path) -> dict[str, object]:
        return json.loads(path.read_text(encoding="utf-8"))

    def load_layers(answer: Answer, country_outline: BaseGeometry | None) -> LoadedMapLayers:
        country_id = answer.country.id if answer.country is not None else None
        sources = (
            source_selection.registered_map_sources(registry, country_id)
            if support_root is None
            else source_selection.registered_map_sources(registry, country_id, support_root)
        )
        layers = (
            map_data.load_map_layers(sources, country_outline=country_outline)
            if data_root is None
            else map_data.load_map_layers(sources, data_root, country_outline=country_outline)
        )
        return LoadedMapLayers(layers, sources.attributions)

    def load_preferences(path: Path) -> MapRenderPreferences:
        presentation = (
            load_presentation_config()
            if support_root is None
            else load_presentation_config(support_root)
        )
        return MapRenderPreferences(
            (presentation.map_text.render_title, presentation.map_text.render_description),
            presentation.map_titles.get(path.stem),
        )

    def load_coastline() -> tuple[BaseGeometry, str]:
        return (
            map_data.registered_coastline(registry)
            if support_root is None
            else map_data.registered_coastline(registry, support_root)
        )

    def render_prepared(prepared: PreparedMapRender) -> None:
        if support_root is None:
            render_map.render_prepared(prepared)
        else:
            render_map.render_prepared(prepared, support_root)

    return RenderMapCollaborators(
        load_document=load_document,
        load_boundaries=load_render_boundaries,
        load_coastline=load_coastline,
        citation=lambda key: map_data.citation(registry, key),
        load_layers=load_layers,
        load_preferences=load_preferences,
        render_prepared=render_prepared,
    )
