import sys
from collections.abc import Mapping
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, cast

from population_circles.application.ports import PopulationRunner
from population_circles.infrastructure import popcircles_cli

if TYPE_CHECKING:
    from shapely.geometry.base import BaseGeometry

    from population_circles.application.use_cases.build_gallery import GalleryBuildCollaborators
    from population_circles.application.use_cases.circle_result import CircleResultCollaborators
    from population_circles.application.use_cases.country_sweep import GalleryFigure, RenderJob
    from population_circles.application.use_cases.render_map import RenderMapCollaborators
    from population_circles.documents.result_document import Answer
    from population_circles.presentation.gallery.rendering import MapRenderContext


def report_progress(message: str) -> None:
    sys.stderr.write(f"{message}\n")


def render_map_collaborators(
    support_root: Path | None = None, data_root: Path | None = None
) -> RenderMapCollaborators:
    runtime_composition = import_module("population_circles.runtime_composition")
    return runtime_composition.render_map_collaborators(support_root, data_root)


def circle_result_collaborators(
    support_root: Path | None = None,
    data_root: Path | None = None,
    run_population_command: PopulationRunner | None = None,
) -> CircleResultCollaborators:
    circle_result = import_module("population_circles.application.use_cases.circle_result")
    file_publishing = import_module("population_circles.infrastructure.file_publishing")
    country_boundaries = import_module(
        "population_circles.infrastructure.geodata.country_boundaries"
    )
    dataset_registry = import_module("population_circles.infrastructure.geodata.dataset_registry")
    paths = import_module("population_circles.infrastructure.geodata.paths")

    registry = (
        dataset_registry.load() if support_root is None else dataset_registry.load(support_root)
    )

    def load_boundaries(answer: Answer) -> dict[str, BaseGeometry]:
        if support_root is None:
            boundaries = (
                country_boundaries.load_map_boundaries(answer, registry)
                if data_root is None
                else country_boundaries.load_map_boundaries(answer, registry, data_root)
            )
        else:
            boundaries = country_boundaries.load_map_boundaries(
                answer, registry, data_root or paths.REPO_ROOT, support_root=support_root
            )
        return cast(dict[str, BaseGeometry], boundaries)

    return circle_result.CircleResultCollaborators(
        run_population_command=(
            run_population_command
            if run_population_command is not None
            else popcircles_cli.invoke_popcircles_cli
        ),
        load_boundaries=load_boundaries,
        publish_file=file_publishing.write_bytes_atomically,
    )


def gallery_build_collaborators(
    run_population_command: PopulationRunner = popcircles_cli.invoke_popcircles_cli,
) -> GalleryBuildCollaborators[MapRenderContext]:
    build_gallery = import_module("population_circles.application.use_cases.build_gallery")
    country_sweep = import_module("population_circles.application.use_cases.country_sweep")
    territory_coverage = import_module(
        "population_circles.application.use_cases.territory_coverage"
    )
    result_document = import_module("population_circles.documents.result_document")
    map_data = import_module("population_circles.infrastructure.geodata.map_layers")
    country_boundaries = import_module(
        "population_circles.infrastructure.geodata.country_boundaries"
    )
    dataset_registry = import_module("population_circles.infrastructure.geodata.dataset_registry")
    gallery_output = import_module("population_circles.presentation.gallery.output")
    gallery_page_data = import_module("population_circles.presentation.gallery.page_data")
    gallery_rendering = import_module("population_circles.presentation.gallery.rendering")
    presentation_config = import_module("population_circles.presentation.maps.presentation_config")

    registry = dataset_registry.load()
    presentation = presentation_config.load()

    def load_country_boundaries_for_answer(
        answer: Answer,
    ) -> Mapping[str, BaseGeometry] | None:
        return cast(
            Mapping[str, BaseGeometry] | None,
            country_boundaries.load_country_boundaries(answer, registry),
        )

    def load_map_boundaries_for_answer(
        answer: Answer,
    ) -> Mapping[str, BaseGeometry] | None:
        return cast(
            Mapping[str, BaseGeometry] | None,
            country_boundaries.load_map_boundaries(answer, registry),
        )

    def enrich_saved_document(document: dict[str, object]) -> dict[str, object]:
        return territory_coverage.enrich_document(
            document,
            load_country_boundaries=load_country_boundaries_for_answer,
            load_map_boundaries=load_map_boundaries_for_answer,
        )

    def enrich_source(_source: Path, payload: dict[str, object]) -> dict[str, object]:
        answer = result_document.circle_of(payload)
        return territory_coverage.enrich_document(payload, load_map_boundaries_for_answer(answer))

    def prepare_render_context(output: Path, requested_cache: Path | None) -> MapRenderContext:
        coastline, coastline_attribution = map_data.registered_coastline(registry)
        cache_directory = requested_cache or output.parent / ".gallery-cache"
        try:
            cache_directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            cache_directory = None
        return gallery_rendering.MapRenderContext(
            registry,
            coastline,
            coastline_attribution,
            output,
            cache_directory,
            gallery_rendering.render_context_digest(),
            (presentation.map_text.render_title, presentation.map_text.render_description),
            map_titles=presentation.map_titles,
        )

    def render_gallery_documents(
        jobs: list[RenderJob],
        context: MapRenderContext,
    ) -> tuple[list[tuple[GalleryFigure, bool]], int, float]:
        results, workers, seconds = gallery_rendering.render_documents(jobs, context)
        return [(drawn, reused) for drawn, reused in results], workers, seconds

    return build_gallery.GalleryBuildCollaborators(
        run_population_command=run_population_command,
        prepare_render_context=prepare_render_context,
        enrich_source=enrich_source,
        country_sweep=country_sweep.CountrySweepCollaborators(
            set(presentation.gallery.excluded_country_ids),
            enrich_saved_document,
            report_progress,
        ),
        build_frontend=gallery_output.build_frontend,
        write_header=gallery_output.write_header_background,
        render_documents=render_gallery_documents,
        page_data=gallery_page_data.page_data,
        report=report_progress,
    )
