import argparse
import json
from pathlib import Path

from population_circles.application.use_cases.render_map import RenderMapFileRequest, render_file
from population_circles.application.use_cases.territory_coverage import enrich_document
from population_circles.documents.result_document import circle_of
from population_circles.infrastructure.file_publishing import write_bytes_atomically
from population_circles.infrastructure.geodata.country_boundaries import load_map_boundaries
from population_circles.infrastructure.geodata.dataset_registry import load
from population_circles.presentation.maps.frame import PLATE_CARREE, PROJECTIONS
from population_circles.runtime_composition import render_map_collaborators


def _enrich_file(document_path: Path, support_root: Path, data_root: Path) -> None:
    document = json.loads(document_path.read_text(encoding="utf-8"))
    answer = circle_of(document)
    registry = load(support_root)
    boundaries = load_map_boundaries(answer, registry, data_root, support_root=support_root)
    enrich_document(document, boundaries)
    content = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()
    write_bytes_atomically(document_path, content)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="popcircles-checkout-runtime")
    parser.add_argument("operation", choices=("coverage", "render"))
    parser.add_argument("--document", required=True, type=Path)
    parser.add_argument("--support-root", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--projection", choices=PROJECTIONS, default=PLATE_CARREE)
    parser.add_argument("--no-coastlines", action="store_true")
    return parser


def main() -> None:
    parser = _parser()
    arguments = parser.parse_args()
    if arguments.operation == "coverage":
        _enrich_file(arguments.document, arguments.support_root, arguments.data_root)
        return
    if arguments.output is None:
        parser.error("render requires --output")
    request = RenderMapFileRequest(
        input_path=arguments.document,
        output_path=arguments.output,
        projection=arguments.projection,
        no_coastlines=arguments.no_coastlines,
        coverage_enriched=True,
    )
    render_file(
        request,
        render_map_collaborators(arguments.support_root, arguments.data_root),
    )


if __name__ == "__main__":
    main()
