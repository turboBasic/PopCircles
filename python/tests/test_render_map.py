# pyright: reportPrivateUsage=false
# These tests intentionally exercise private implementation details.

import hashlib
import json
import shutil
import socket
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn, cast

import numpy as np
import pytest
from matplotlib import pyplot as plt
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.colors import to_rgb
from PIL import Image
from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Point, box
from shapely.geometry.base import BaseGeometry
from typer.testing import CliRunner

import population_circles.application.use_cases.render_map as render_map_use_case
import population_circles.application.use_cases.territory_coverage as territory_coverage_use_case
import population_circles.infrastructure.geodata.data_config as data_config_module
import population_circles.infrastructure.geodata.map_layers as map_layers_module
import population_circles.presentation.maps.labels as map_labels_module
import population_circles.presentation.maps.metadata as map_metadata_module
import population_circles.presentation.maps.presentation_config as presentation_config_module
import population_circles.presentation.maps.render_map as render_map_module
import population_circles.presentation.maps.source_selection as source_selection_module
from population_circles import runtime_composition
from population_circles.application.use_cases.render_map import (
    MapBoundaries,
    PreparedMapRender,
    RenderMapFileRequest,
    other_countries,
    other_country_labels,
)
from population_circles.documents.result_document import Answer, circle_of
from population_circles.domain.circle_geometry import Cap, cap
from population_circles.domain.geography import GeographicCoordinate, SphericalCircle
from population_circles.infrastructure.geodata.country_boundaries import (
    BoundaryIdentityError,
    CountryBoundaries,
    load_country_boundaries,
    load_map_boundaries as read_map_boundaries,
)
from population_circles.infrastructure.geodata.dataset_registry import (
    REPO_ROOT,
    Registry,
    TerrainRaster,
    _parse as parse,
)
from population_circles.infrastructure.geodata.map_layers import (
    MapLayers,
    MapSources,
    citation,
    load_map_layers as read_map_layers,
    registered_coastline,
)
from population_circles.presentation import cli
from population_circles.presentation.maps.frame import (
    ORTHOGRAPHIC,
    PLATE_CARREE,
    CountryFrameSettings,
    Frame,
    country_frame as build_country_frame,
    frame as world_frame,
    project,
)
from population_circles.presentation.maps.presentation_config import (
    _PRESENTATION_CONFIG as PRESENTATION_CONFIG,
    CountryMap,
    load as load_presentation_config,
)
from population_circles.presentation.maps.render_map import (
    render,
    title_of,
)
from population_circles.presentation.maps.source_selection import (
    registered_map_sources as select_registered_map_sources,
)
from population_circles_test_support import (
    CENTRE_LAT,
    CENTRE_LON,
    DATASET,
    REGISTRY,
    TWO_ATTRIBUTED,
    WORLD_POPULATION,
    country_result_document,
    document,
    fixture_map_layers,
    fixture_map_sources,
    fixture_registered_map_sources,
    normalised,
    transparent_terrain,
    use_coastline_fixture,
)

cli_runner = CliRunner()
TERRITORY_SHARE = 0.375
EXPECTED_OFFSCREEN_CHILE_COMPONENTS = 10
EXPECTED_MAP_IMAGES = 2


def render_file(
    input_path: Path,
    output_path: Path,
    projection: str = PLATE_CARREE,
    *,
    no_coastlines: bool = False,
    coverage_enriched: bool = False,
) -> None:
    render_map_use_case.render_file(
        RenderMapFileRequest(
            input_path,
            output_path,
            projection,
            no_coastlines,
            coverage_enriched,
        ),
        runtime_composition.render_map_collaborators(),
    )


CountryPresentationCase = tuple[
    str,
    tuple[float, float],
    BaseGeometry,
    str,
    tuple[float, float] | None,
]

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_LOCAL_EXTENT_METRES = 5_000_000
NO_NETWORK = "a figure is drawn from the committed basemap and reaches no network"
COASTLINE_CREDIT = "© EuroGeographics for the administrative boundaries"
FOOTER_BOTTOM = 0.04
VISIBLE_FOOTER = (
    "© Andrii Melnyk, 2026, https://github.com/turboBasic/PopCircles · "
    "© EuroGeographics for the administrative boundaries"
)
# Handed to `render` in place of a citation, so the footer assertion is about what the caller passed
# rather than about a value the test could also have read.
MARKER = "attribution handed to render by its caller"
BOUNDARY_CREDIT = (
    "© EuroGeographics for the administrative boundaries; acknowledge EuroGeographics and UN-FAO."
)


def empty_boundaries(
    _answer: Answer, _registry: Registry, _root: Path = Path()
) -> dict[str, BaseGeometry]:
    return {}


def png_info(path: Path) -> Mapping[str | tuple[int, int], Any]:
    with Image.open(path) as image:
        return image.info


def load_outline(answer: Answer, registry: Registry, root: Path = REPO_ROOT) -> BaseGeometry | None:
    boundaries = load_country_boundaries(answer, registry, root)
    if boundaries is None or answer.country is None:
        return None
    return boundaries[answer.country.id]


@pytest.fixture(autouse=True)
def use_empty_boundary_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_composition, "load_map_boundaries", empty_boundaries)
    monkeypatch.setattr(
        source_selection_module,
        "registered_map_sources",
        fixture_registered_map_sources,
    )
    monkeypatch.setattr(map_layers_module, "load_map_layers", fixture_map_layers)
    monkeypatch.setattr(render_map_module, "prepare_terrain", transparent_terrain)


def territory_document() -> dict[str, Any]:
    payload = document()
    payload["result"]["territory_share"] = TERRITORY_SHARE
    return payload


def country_document(count: int = 1) -> dict[str, Any]:
    result = document()
    result["result"]["country_breakdown"] = {
        "entries": [
            {
                "id": f"C{index:02}",
                "name": "$ literal \\ alpha " + "a very long country name " * 3 + str(index),
                "population_inside": 10,
                "country_total_population": 100,
                "fraction_of_country_population": 0.1,
                "fraction_of_circle_population": 0.01,
            }
            for index in range(count)
        ],
        "reconciliation": {"unassigned_population": 20, "bound_persons": 0.01},
        "provenance": {
            "boundary_dataset": "gisco-countries-2024-1m",
            "boundary_revision": "Countries 2024 snapshot",
            "boundary_digest": "a" * 64,
            "attribution": "© EuroGeographics for the administrative boundaries; "
            "acknowledge EuroGeographics and UN-FAO.",
            "effective_grid": {
                "width": 36,
                "height": 18,
                "origin": {"lat": 90, "lon": -180},
                "lon_step": 10,
                "lat_step": -10,
                "middle_row_cell_area_km2": 1,
                "spans_full_turn": True,
            },
            "decimation": 1,
            "accounting_route": "sequential cropped prefixes",
            "membership_rule_version": 1,
            "ownership_rule_version": 1,
            "aggregation_order_version": 1,
        },
    }
    return result


def country_boundary_registry(
    revision: str = "Countries 2024 snapshot",
    digest: str = "a" * 64,
    size: int = 1,
) -> Registry:
    return parse(
        f"""[datasets.gisco-countries-2024-1m]
kind = "boundary-vector"
path = "data/boundaries/gisco-countries-2024-1m.geojson"
bytes = {size}
sha256 = "{digest}"
source_url = "https://example.invalid/source"
licence = "fixture"
licence_url = "https://example.invalid/licence"
attribution = "{BOUNDARY_CREDIT}"
format = "GeoJSON"
crs = "EPSG:4326"
axis_order = "longitude-latitude"
feature_count = 2
revision = "{revision}"
source_id_field = "CNTR_ID"
display_name_field = "CNTR_NAME"
identity_policy = "ADR 0015"
""",
    )


def boundary_feature(identifier: str, name: str, west: float) -> dict[str, Any]:
    return {
        "type": "Feature",
        "properties": {
            "CNTR_ID": identifier,
            "CNTR_NAME": name,
            "NAME_ENGL": name,
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[west, 0], [west + 1, 0], [west + 1, 1], [west, 1], [west, 0]]],
        },
    }


def country_fixture(
    tmp_path: Path,
    features: list[dict[str, Any]],
    centre: tuple[float, float] = (51.0, 10.0),
) -> tuple[Answer, Registry, Path]:
    content = json.dumps({"type": "FeatureCollection", "features": features})
    registry_digest = hashlib.sha256(content.encode()).hexdigest()
    registry = country_boundary_registry(digest=registry_digest, size=len(content.encode()))
    path = registry.datasets["gisco-countries-2024-1m"].file(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    document = country_result_document(registry_digest)
    document["result"]["circle"]["centre"] = {"lat": centre[0], "lon": centre[1]}
    return circle_of(document), registry, path


def polygon_feature(identifier: str, coordinates: list[list[list[float]]]) -> dict[str, Any]:
    return {
        "type": "Feature",
        "properties": {
            "CNTR_ID": identifier,
            "CNTR_NAME": identifier,
            "NAME_ENGL": identifier,
        },
        "geometry": {"type": "Polygon", "coordinates": coordinates},
    }


def test_an_unknown_projection_is_refused_before_a_figure_is_created() -> None:
    before = plt.get_fignums()
    with pytest.raises(ValueError, match="unsupported projection 'unknown'"):
        render(circle_of(document()), "unknown", coastline=None)
    assert plt.get_fignums() == before


def test_country_outline_uses_the_registered_id_when_names_are_duplicated(
    tmp_path: Path,
) -> None:
    features = [
        boundary_feature("DE", "Same name", 0),
        boundary_feature("FR", "Same name", 10),
    ]
    answer, registry, _ = country_fixture(tmp_path, features)
    outline = load_outline(answer, registry, tmp_path)
    assert outline is not None
    assert outline.bounds == (0, 0, 1, 1)

    for bad_features, message in (
        ([boundary_feature("FR", "Same name", 10)], "no feature with CNTR_ID='DE'"),
        (
            [boundary_feature("DE", "Germany", 0), boundary_feature("DE", "Germany", 10)],
            "duplicate CNTR_ID 'DE'",
        ),
    ):
        answer, registry, _ = country_fixture(tmp_path, bad_features)
        with pytest.raises(ValueError, match=message):
            load_outline(answer, registry, tmp_path)


def test_country_outline_rejects_bytes_that_do_not_match_the_registered_digest(
    tmp_path: Path,
) -> None:
    features = [boundary_feature("DE", "Germany", 0)]
    answer, registry, path = country_fixture(tmp_path, features)
    original = path.read_text()
    path.write_text(original.replace("[0, 0]", "[2, 0]", 1))

    with pytest.raises(BoundaryIdentityError, match="does not match the registry"):
        load_outline(answer, registry, tmp_path)


def test_a_country_result_is_not_rendered_without_its_outline() -> None:
    before = plt.get_fignums()
    with pytest.raises(ValueError, match="requires its registered boundary outline"):
        render(circle_of(country_result_document()), PLATE_CARREE, coastline=None)
    assert plt.get_fignums() == before


@pytest.mark.parametrize(
    "case",
    [
        ("US", (44.0, -96.0), box(-110, 30, -80, 50), ORTHOGRAPHIC, (44.0, -96.0)),
        ("CL", (-40.0, -72.0), box(-75, -45, -70, -35), PLATE_CARREE, None),
        ("DE", (51.0, 10.0), box(8, 49, 12, 53), ORTHOGRAPHIC, None),
    ],
    ids=["configured-US", "configured-CL", "default-country"],
)
def test_country_render_uses_presentation_settings_by_canonical_id(
    case: CountryPresentationCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    country_id, centre, outline, expected_projection, expected_centre = case
    payload = country_result_document()
    payload["result"]["country"]["id"] = country_id
    payload["result"]["circle"]["centre"] = {"lat": centre[0], "lon": centre[1]}
    answer = circle_of(payload)
    current_country_frame = build_country_frame
    observed: list[tuple[CountryFrameSettings, BaseGeometry]] = []

    def capture_country_frame(
        built: Cap,
        selected: BaseGeometry,
        settings: CountryFrameSettings | None = None,
    ) -> Frame:
        frame_settings = settings or CountryFrameSettings()
        observed.append((frame_settings, selected))
        return current_country_frame(built, selected, frame_settings)

    monkeypatch.setattr(render_map_module, "country_frame", capture_country_frame)
    figure = render(answer, PLATE_CARREE, coastline=None, country_outline=outline)
    try:
        frame_settings, selected_outline = observed[0]
        assert frame_settings.projection == expected_projection
        observed_centre = frame_settings.projection_parameters
        assert (
            (observed_centre.get("lat_0"), observed_centre.get("lon_0"))
            if observed_centre is not None and "lat_0" in observed_centre
            else None
        ) == expected_centre
        assert selected_outline.equals(outline)
        if country_id == "US":
            assert frame_settings.projection_parameters == {"lon_0": -96.0, "lat_0": 44.0}
            assert frame_settings.extent == (
                -5397723.3,
                -2111802.2,
                2419813.8,
                3835144.3,
            )
    finally:
        plt.close(figure)


def test_country_render_rejects_an_invalid_presentation_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "presentation.toml"
    settings = PRESENTATION_CONFIG.read_text(encoding="utf-8")
    config_path.write_text(
        settings.replace(
            '[country_maps.US]\nprojection = "orthographic"',
            '[country_maps.US]\nprojection = "mercator"',
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(presentation_config_module, "_PRESENTATION_CONFIG", config_path)
    payload = country_result_document()
    payload["result"]["country"]["id"] = "US"
    payload["result"]["circle"]["centre"] = {"lat": 44.0, "lon": -96.0}

    with pytest.raises(ValueError, match=r"presentation\.toml:.*country_maps\.US"):
        render(
            circle_of(payload),
            PLATE_CARREE,
            coastline=None,
            country_outline=box(-110, 30, -80, 50),
        )


def test_chile_extent_hides_remote_components_without_filtering_outline() -> None:
    result = (
        Path(__file__).resolve().parents[2]
        / "results"
        / ("country-gpw-2020-gisco-2024-2-CL-half.json")
    )
    document = json.loads(result.read_text(encoding="utf-8"))
    original_document = json.dumps(document, sort_keys=True)
    answer = circle_of(document)
    outline = MultiPolygon(
        [box(-175 + 2 * index, -30, -174.5 + 2 * index, -29.5) for index in range(10)]
        + [box(-75.7, -56.5, -66.5, -17.6)],
    )
    original = outline.wkb
    original_circle = answer.circle.model_dump_json()
    settings = load_presentation_config().country_maps["CL"]
    assert isinstance(settings, CountryMap)
    assert isinstance(outline, MultiPolygon)
    assert settings.extent is not None
    assert settings.extent.units == "degrees"
    frame_settings = CountryFrameSettings(
        projection=settings.projection,
        projection_parameters=settings.projection_parameters,
        extent=(
            settings.extent.x_min,
            settings.extent.y_min,
            settings.extent.x_max,
            settings.extent.y_max,
        ),
    )
    assert sum(component.bounds[2] < settings.extent.x_min for component in outline.geoms) == (
        EXPECTED_OFFSCREEN_CHILE_COMPONENTS
    )
    view = build_country_frame(
        cap(
            GeographicCoordinate(lat=answer.circle.centre.lat, lon=answer.circle.centre.lon),
            answer.circle.radius_km,
            answer.circle.earth_radius_km,
        ),
        outline,
        frame_settings,
    )
    assert view.horizon.bounds == pytest.approx(
        (-75.724713888, -56.528847748, -66.418757789, -17.498400217)
    )
    assert outline.wkb == original

    figure = render(answer, ORTHOGRAPHIC, coastline=None, country_outline=outline)
    plt.close(figure)
    assert json.dumps(document, sort_keys=True) == original_document
    assert answer.circle.model_dump_json() == original_circle
    assert outline.wkb == original


@pytest.mark.parametrize("projection", [PLATE_CARREE, ORTHOGRAPHIC])
def test_world_render_uses_its_frame_without_country_presentation(
    projection: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    current_frame = world_frame
    observed: list[str] = []

    def capture_frame(selected_projection: str, built: Cap) -> Frame:
        observed.append(selected_projection)
        return current_frame(selected_projection, built)

    def refuse_country_display(*_args: object) -> None:
        message = "world rendering consulted country presentation settings"
        raise AssertionError(message)

    monkeypatch.setattr(render_map_module, "frame", capture_frame)
    monkeypatch.setattr(render_map_module, "load_presentation_config", refuse_country_display)
    monkeypatch.setattr(render_map_module, "country_frame", refuse_country_display)
    figure = render(circle_of(document()), projection, coastline=None)
    try:
        assert observed == [projection]
    finally:
        plt.close(figure)


@pytest.mark.parametrize(("radius_km", "expected_patches"), [(0.0, 2), (200.0, 3)])
def test_country_figure_renders_zero_radius_as_only_its_centre_marker(
    radius_km: float,
    expected_patches: int,
    tmp_path: Path,
) -> None:
    answer, registry, _ = country_fixture(
        tmp_path,
        [boundary_feature("DE", "Germany", 9)],
    )
    answer = answer.model_copy(
        update={"circle": answer.circle.model_copy(update={"radius_km": radius_km})},
    )
    assert answer.country is not None
    country = load_outline(answer, registry, tmp_path)
    assert country is not None
    figure = render(
        answer,
        ORTHOGRAPHIC,
        coastline=None,
        country_outline=country,
    )
    try:
        axes = figure.axes[0]
        assert len(axes.patches) == expected_patches
        assert len(axes.lines) == 1
        assert axes.lines[0].get_marker() == "+"
    finally:
        plt.close(figure)


@pytest.mark.parametrize(
    ("name", "centre", "coordinates"),
    [
        (
            "antimeridian",
            (10.0, 179.0),
            [[[170, 8], [-170, 8], [-170, 12], [170, 12], [170, 8]]],
        ),
        (
            "polar",
            (82.0, 20.0),
            [[[10, 78], [30, 78], [30, 86], [10, 86], [10, 78]]],
        ),
    ],
    ids=["antimeridian", "polar"],
)
def test_country_figure_draws_the_outline_and_circle_without_clipping(
    name: str,
    centre: tuple[float, float],
    coordinates: list[list[list[float]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError(NO_NETWORK)

    for socket_name in ("socket", "create_connection", "socketpair"):
        monkeypatch.setattr(socket, socket_name, refuse)

    answer, registry, _ = country_fixture(
        tmp_path,
        [polygon_feature("DE", coordinates)],
        centre,
    )
    assert answer.country is not None
    country = load_outline(answer, registry, tmp_path)
    assert country is not None
    circle = answer.circle
    view = build_country_frame(
        cap(
            GeographicCoordinate(lat=circle.centre.lat, lon=circle.centre.lon),
            circle.radius_km,
            circle.earth_radius_km,
        ),
        country,
    )
    figure = render(
        answer,
        ORTHOGRAPHIC,
        coastline=None,
        country_outline=country,
    )
    try:
        output = tmp_path / f"country-{name}.png"
        figure.savefig(output, dpi=120)  # pyright: ignore[reportUnknownMemberType] — matplotlib kwargs
        axes = figure.axes[0]
        west, south, east, north = view.horizon.bounds
        assert output.read_bytes().startswith(PNG_MAGIC)
        assert axes.get_xlim() == pytest.approx((west, east))
        assert axes.get_ylim() == pytest.approx((south, north))
        assert view.country_outline is not None
        assert east - west < MAX_LOCAL_EXTENT_METRES
        assert north - south < MAX_LOCAL_EXTENT_METRES
        assert view.horizon.covers(view.country_outline)
        assert view.horizon.covers(view.circle)
    finally:
        plt.close(figure)


def test_country_figure_shows_only_the_approved_visible_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_coastline_fixture(tmp_path, monkeypatch)
    answer, registry, _ = country_fixture(
        tmp_path,
        [boundary_feature("DE", "Germany", 9)],
    )
    assert answer.country is not None
    answer = answer.model_copy(
        update={
            "country": answer.country.model_copy(
                update={"name": "A country with an exceptionally long published name"},
            ),
        },
    )
    assert answer.country is not None
    boundary = load_outline(answer, registry, tmp_path)
    assert boundary is not None
    population_credit = citation(REGISTRY, DATASET)
    boundary_credit = citation(REGISTRY, answer.country.boundary_dataset)
    coastline, _ = registered_coastline(REGISTRY)
    figure = render(
        answer,
        ORTHOGRAPHIC,
        coastline=coastline,
        country_outline=boundary,
    )
    try:
        canvas = FigureCanvasAgg(figure)
        canvas.draw()
        footer = figure.texts[-1].get_window_extent(canvas.get_renderer())
        axes = figure.axes[0].get_window_extent()
        rendered_text = normalised("\n".join(artist.get_text() for artist in figure.texts))
        assert "A country with an exceptionally long published name:" in rendered_text
        assert rendered_text.count(normalised(VISIBLE_FOOTER)) == 1
        assert "Population credit:" not in rendered_text
        assert normalised(population_credit) not in rendered_text
        assert normalised(boundary_credit) not in rendered_text
        assert citation(REGISTRY, "coastline-1to110m") == ""
        assert figure.texts[-1].get_position() == (0.5, FOOTER_BOTTOM)
        assert footer.x0 >= 0
        assert footer.x1 <= figure.bbox.x1
        assert (footer.x0 + footer.x1) / 2 == pytest.approx(figure.bbox.width / 2, abs=1)
        assert footer.y0 >= 0
        assert footer.y1 <= axes.y0
    finally:
        plt.close(figure)


def test_country_outline_rejects_a_registry_source_mismatch(tmp_path: Path) -> None:
    answer = circle_of(country_result_document())
    for registry in (
        country_boundary_registry(revision="a different snapshot"),
        country_boundary_registry(digest="b" * 64),
    ):
        with pytest.raises(BoundaryIdentityError, match="does not match the registry"):
            load_outline(answer, registry, tmp_path)


def test_country_outline_names_the_fetch_task_when_its_file_is_missing(tmp_path: Path) -> None:
    answer = circle_of(country_result_document())
    with pytest.raises(
        FileNotFoundError,
        match=r"popcircles data get --dataset gisco-countries-2024-1m.*mise run data:get",
    ):
        load_outline(answer, country_boundary_registry(), tmp_path)


@pytest.mark.parametrize(
    ("loader_name", "filename", "dataset"),
    [
        ("_geojson_text", "ne-lakes.geojson", "ne-lakes"),
        (
            "_selected_places",
            "populated-places-1to10m.geojson",
            "populated-places-1to10m",
        ),
    ],
)
def test_missing_map_sources_name_fetch_commands_without_network(
    loader_name: str,
    filename: str,
    dataset: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connections: list[object] = []

    def count_connections(_sock: socket.socket, address: object) -> None:
        connections.append(address)
        message = "a missing map source must not trigger a network request"
        raise AssertionError(message)

    monkeypatch.setattr(socket.socket, "connect", count_connections)
    loader = cast(Callable[[Path], object], getattr(map_layers_module, loader_name))
    with pytest.raises(
        ValueError, match=rf"popcircles data get --dataset {dataset}.*mise run data:get"
    ):
        loader(tmp_path / filename)
    assert connections == []


def test_an_unknown_terminal_projection_exits_two() -> None:
    result = cli_runner.invoke(
        cli.app,
        [
            "map",
            "--input",
            "unused.json",
            "--output",
            "unused.png",
            "--projection",
            "unknown",
        ],
    )
    assert result.exit_code == 2  # noqa: PLR2004 — CLI validation error exit code


def test_country_title_is_one_line_and_uses_approved_rounding() -> None:
    payload = country_result_document()
    payload["result"]["country"]["id"] = "AD"
    payload["result"]["country"]["name"] = "Andorra"
    payload["result"]["circle"].update(
        {
            "radius_km": 6,
            "centre": {"lat": 42.5083, "lon": 1.5583},
            "population": 33892,
            "share_achieved": 0.5258,
            "nearest_settlement": {
                "name": "Andorra la Vella",
                "country": "Andorra",
                "distance_km": 5,
                "short_form": False,
            },
        }
    )
    title = title_of(circle_of(payload))

    assert title == (
        "Andorra: 6 km circle holding 53% of the population "
        "(33,892 people); Center: 42.5083, 1.5583"
    )
    assert "\n" not in title


def test_map_layers_render_in_order_below_circle_and_centre(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = circle_of(country_result_document())
    selected_country = box(5, 47, 15, 55)
    base_sources = fixture_map_sources("DE")
    sources = MapSources(
        base_sources.terrain,
        base_sources.lakes,
        base_sources.rivers,
        base_sources.roads,
        base_sources.places,
        terrain_overlays=(base_sources.terrain,),
    )
    prepared: list[TerrainRaster | Sequence[TerrainRaster]] = []
    below_sea_level: list[bool] = []

    def capture_terrain(
        dataset: TerrainRaster | Sequence[TerrainRaster],
        view: Frame,
        *,
        root: Path = REPO_ROOT,
        include_below_sea_level: bool = False,
    ) -> tuple[np.ndarray, tuple[float, float, float, float]]:
        prepared.append(dataset)
        below_sea_level.append(include_below_sea_level)
        return transparent_terrain(
            dataset,
            view,
            root=root,
            include_below_sea_level=include_below_sea_level,
        )

    monkeypatch.setattr(render_map_module, "prepare_terrain", capture_terrain)
    layers = MapLayers(
        sources,
        lakes=(box(9, 50, 10, 51),),
        rivers=(LineString([(8, 50), (9, 51)]),),
        roads=(LineString([(10, 50), (11, 51)]),),
        places=((Point(10, 51), "Example", 150_000, False),),
        root=REPO_ROOT,
    )

    figure = render(
        answer,
        PLATE_CARREE,
        coastline=None,
        country_outline=selected_country,
        map_layers=layers,
    )
    try:
        axes = figure.axes[0]
        assert len(axes.images) == EXPECTED_MAP_IMAGES
        circle_layer = next(
            patch.get_zorder()
            for patch in axes.patches
            if patch.get_facecolor()[:3] == to_rgb("crimson")
        )
        assert axes.images[1].get_zorder() < min(patch.get_zorder() for patch in axes.patches)
        assert axes.images[1].get_clip_path() is not None
        assert prepared == [sources.terrain_overlays]
        assert below_sea_level == [True]
        assert any(patch.get_zorder() < circle_layer for patch in axes.patches)
        assert any(collection.get_zorder() < circle_layer for collection in axes.collections)
        assert any(
            collection.get_zorder() == map_labels_module.PLACE_LAYER
            for collection in axes.collections
        )
        assert any(text.get_text() == "Example" for text in axes.texts)
        assert any(line.get_zorder() > circle_layer for line in axes.lines)
        assert layers.root == REPO_ROOT
    finally:
        plt.close(figure)


def test_world_map_skips_empty_projected_context_lines() -> None:
    sources = fixture_map_sources(None)
    layers = MapLayers(
        sources, lakes=(), rivers=(LineString(),), roads=(), places=(), root=REPO_ROOT
    )

    figure = render(
        circle_of(document()),
        PLATE_CARREE,
        coastline=None,
        map_layers=layers,
    )
    plt.close(figure)


def test_project_returns_neutral_geometry_when_clipping_removes_everything() -> None:
    view = build_country_frame(
        cap(GeographicCoordinate(lat=51, lon=10), 200, 6371),
        box(8, 49, 12, 53),
        CountryFrameSettings(projection=ORTHOGRAPHIC),
    )

    projected = project(view, LineString([(-120, 0), (-119, 1)]))

    assert isinstance(projected, GeometryCollection)
    assert projected.is_empty


def test_render_file_uses_registered_coastline_and_credits_world_figures_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_coastline_fixture(tmp_path, monkeypatch)

    def fixture_boundaries(_answer: Answer, _registry: Registry) -> dict[str, BaseGeometry]:
        return {"fixture": box(70, 15, 90, 35)}

    def fixture_territory_share(
        _circle: SphericalCircle, _territories: Iterable[BaseGeometry]
    ) -> float:
        return 0.375

    monkeypatch.setattr(
        runtime_composition,
        "load_map_boundaries",
        fixture_boundaries,
    )
    monkeypatch.setattr(
        territory_coverage_use_case,
        "territory_share",
        fixture_territory_share,
    )
    source = tmp_path / "map.json"
    source_document = territory_document()
    source.write_text(json.dumps(source_document), encoding="utf-8")
    output = tmp_path / "map.png"
    render_file(source, output)

    metadata = png_info(output)
    assert "Title" in metadata
    assert "Copyright" in metadata
    assert normalised(citation(REGISTRY, DATASET)) in normalised(str(metadata["Copyright"]))
    assert "Coastline data:" in str(metadata["Copyright"])
    assert str(metadata["Copyright"]).count(COASTLINE_CREDIT) == 1
    assert "© Andrii Melnyk, 2026" in str(metadata["Copyright"])
    answer = circle_of(source_document)
    assert metadata["Title"] == title_of(answer)
    assert metadata["Title"].endswith("Circle covers 38% of Earth\u2019s land area")
    assert metadata["Description"] == (
        f"Answered from population dataset {DATASET} at decimation k=10"
    )
    xmp = str(metadata["XML:com.adobe.xmp"])
    assert 'pc:population="1254363867.93"' in xmp
    assert 'pc:territoryShare="0.375"' in xmp
    sidecar = json.loads((tmp_path / "map.json").read_text(encoding="utf-8"))
    assert sidecar["result"] == source_document["result"]
    assert sidecar["render_metadata"]["Title"] == metadata["Title"]
    assert sidecar["render_metadata"]["Description"] == metadata["Description"]
    assert sidecar["render_metadata"]["Copyright"] == metadata["Copyright"]
    assert sidecar["render_metadata"]["XML:com.adobe.xmp"]["population"] == WORLD_POPULATION
    assert sidecar["render_metadata"]["XML:com.adobe.xmp"]["territoryShare"] == TERRITORY_SHARE


def test_shared_map_selection_handles_world_country_and_missing_inputs() -> None:
    geometries = {"DE": box(5, 47, 15, 55), "FR": box(-5, 42, 8, 51)}
    named = MapBoundaries(geometries, {"DE": "Germany", "FR": "France"})
    unnamed = MapBoundaries(geometries, {})
    country = circle_of(country_result_document())
    world = circle_of(document())

    assert other_countries(named, country) == (geometries["FR"],)
    assert other_country_labels(named, country) == ((geometries["FR"], "France"),)
    assert other_countries(named, world) == tuple(geometries.values())
    assert other_country_labels(named, world) == ()
    assert other_countries(unnamed, country) == (geometries["FR"],)
    assert other_country_labels(unnamed, country) == ()
    assert other_countries(MapBoundaries({}, {}), country) == ()
    assert other_country_labels(MapBoundaries({}, {}), country) == ()


@pytest.mark.parametrize(
    ("boundaries", "expected_labels"),
    [
        (
            CountryBoundaries(
                {"DE": box(5, 47, 15, 55), "FR": box(-5, 42, 8, 51)},
                {"DE": "Germany", "FR": "France"},
            ),
            ((box(-5, 42, 8, 51), "France"),),
        ),
        (
            {"DE": box(5, 47, 15, 55), "FR": box(-5, 42, 8, 51)},
            (),
        ),
    ],
    ids=("named-boundaries", "plain-mapping"),
)
def test_render_file_selects_other_country_labels_only_when_names_are_available(
    boundaries: Mapping[str, BaseGeometry],
    expected_labels: tuple[tuple[BaseGeometry, str], ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def load_boundaries(_answer: Answer, _registry: Registry) -> Mapping[str, BaseGeometry]:
        return boundaries

    def territory_share(_circle: SphericalCircle, _items: Iterable[BaseGeometry]) -> float:
        return 0.5

    monkeypatch.setattr(
        runtime_composition,
        "load_map_boundaries",
        load_boundaries,
    )
    monkeypatch.setattr(
        territory_coverage_use_case,
        "territory_share",
        territory_share,
    )
    prepared: list[object] = []

    def capture_prepared(value: PreparedMapRender) -> None:
        prepared.append(value)

    monkeypatch.setattr(render_map_module, "render_prepared", capture_prepared)
    source = tmp_path / "country.json"
    source.write_text(json.dumps(country_result_document()), encoding="utf-8")

    render_file(source, tmp_path / "country.png", no_coastlines=True, coverage_enriched=True)

    assert len(prepared) == 1
    rendered = cast(PreparedMapRender, prepared[0])
    assert rendered.other_countries == (boundaries["FR"],)
    assert rendered.country_labels == expected_labels


def test_the_footer_artist_shows_the_approved_visible_credit() -> None:
    figure = render(circle_of(document()), PLATE_CARREE, coastline=None)
    drawn_text = " ".join(normalised(artist.get_text()) for artist in figure.texts)
    assert normalised(VISIBLE_FOOTER) in drawn_text
    assert "See full attribution in image metadata" in drawn_text
    assert MARKER not in drawn_text


def test_world_country_boundaries_use_the_world_highlight_fill() -> None:
    figure = render(
        circle_of(document()),
        PLATE_CARREE,
        coastline=None,
        other_countries=[box(-20, -10, -10, 0), box(10, 0, 20, 10)],
    )
    try:
        country_patches = [
            patch
            for patch in figure.axes[0].patches
            if patch.get_facecolor()[:3] == to_rgb("#65CBC1")
        ]
        assert len(country_patches) == 1
        assert country_patches[0].get_linewidth() == pytest.approx(0.6)
    finally:
        plt.close(figure)


@pytest.mark.parametrize("projection", [PLATE_CARREE, ORTHOGRAPHIC])
def test_country_breakdown_maps_keep_the_approved_footer_inside_the_figure(
    projection: str,
    tmp_path: Path,
) -> None:
    answer = circle_of(country_document(18))
    figure = render(answer, projection, coastline=None)
    try:
        output = tmp_path / f"countries-{projection}.png"
        figure.savefig(output, dpi=120)  # pyright: ignore[reportUnknownMemberType] — matplotlib kwargs
        canvas = FigureCanvasAgg(figure)
        canvas.draw()
        footer = figure.texts[-1].get_window_extent(canvas.get_renderer())
        axes = figure.axes[0].get_window_extent()
        rendered_text = "\n".join(artist.get_text() for artist in figure.texts)
        assert footer.x0 >= 0
        assert footer.x1 <= figure.bbox.x1
        assert footer.y0 >= 0
        assert footer.y1 <= axes.y0
        assert VISIBLE_FOOTER in rendered_text
        assert "Boundary credit: © EuroGeographics" not in rendered_text
        assert output.read_bytes().startswith(PNG_MAGIC)
    finally:
        plt.close(figure)


def test_the_raster_title_uses_the_rounded_radius_share_population_and_centre() -> None:
    answer = circle_of(document())
    figure = render(answer, ORTHOGRAPHIC, coastline=None)
    drawn_text = " ".join(normalised(artist.get_text()) for artist in figure.texts)
    assert "1,000 km circle" in drawn_text
    assert "16% of the population" in drawn_text
    assert "1,254,363,868 people" in drawn_text
    assert f"{CENTRE_LAT:.4f}, {CENTRE_LON:.4f}" in drawn_text
    assert "Center:" in drawn_text
    assert f"Answered from population dataset {DATASET} at decimation k=10" in drawn_text


def test_map_image_dimensions_preserve_output_area(tmp_path: Path) -> None:
    world = render(circle_of(document()), PLATE_CARREE, coastline=None)
    country = render(
        circle_of(country_result_document()),
        PLATE_CARREE,
        coastline=None,
        country_outline=box(8, 49, 12, 53),
    )
    try:
        world_path = tmp_path / "world.png"
        country_path = tmp_path / "country.png"
        world.savefig(world_path, dpi=200)  # pyright: ignore[reportUnknownMemberType]
        country.savefig(country_path, dpi=200)  # pyright: ignore[reportUnknownMemberType]
        with Image.open(world_path) as image:
            assert image.size == (2200, 1200)
        with Image.open(country_path) as image:
            assert image.width * image.height == pytest.approx(2_640_000, rel=0.05)
    finally:
        plt.close(world)
        plt.close(country)


def test_measured_and_nested_documents_use_the_one_line_title() -> None:
    assert title_of(circle_of(document())) == (
        "1,000 km circle holding 16% of the population "
        "(1,254,363,868 people); Center: 25.1250, 79.7080"
    )

    nested = document()
    nested["document"] = "smallest"
    nested["result"] = {
        "ledger": {"path": "out/radii.json", "radii": 24},
        "circle": {
            "radius_km": 2639,
            "centre": {"lat": -85.0, "lon": 105.0},
            "population": 52635.0,
            "share_achieved": 0.25031387319522913,
            "covers_whole_grid": False,
        },
    }
    assert title_of(circle_of(nested)) == (
        "2,639 km circle holding 25% of the population (52,635 people); Center: -85.0000, 105.0000"
    )


def test_map_title_label_replaces_the_generic_subject_and_keeps_technical_details() -> None:
    answer = circle_of(document())
    assert title_of(answer, "Most populous 1000km circle") == (
        "Most populous 1000km circle holding 16% of the population "
        "(1,254,363,868 people); Center: 25.1250, 79.7080"
    )


def test_country_title_names_the_country_and_population_dataset() -> None:
    payload = country_result_document()
    payload["result"]["circle"]["territory_share"] = TERRITORY_SHARE
    answer = circle_of(payload)
    assert title_of(answer) == (
        "Germany: 200 km circle holding 50% of the population "
        "(40 people); Center: 51.0000, 10.0000; Circle covers 38% of Germany"
    )


def test_title_formats_territory_percentage_to_two_significant_digits() -> None:
    payload = document()
    payload["result"]["territory_share"] = 0.01234
    assert title_of(circle_of(payload)).endswith("Circle covers 1.2% of Earth\u2019s land area")

    payload["result"]["territory_share"] = 0.00001234
    assert title_of(circle_of(payload)).endswith("Circle covers 0.0012% of Earth\u2019s land area")


def test_country_renderer_uses_attribution_carried_by_the_selected_combination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = country_result_document()
    payload["result"]["selection"] = {
        "combination_id": "local-preview",
        "resolution": 2,
        "population_source": {
            "name": DATASET,
            "sha256": "b" * 64,
            "attribution": "Selected population credit",
        },
        "boundary_source": {
            "name": "gisco-countries-2024-1m",
            "sha256": "a" * 64,
            "attribution": "Selected boundary credit",
        },
    }
    source = tmp_path / "country.json"
    source.write_text(json.dumps(payload), encoding="utf-8")
    output = tmp_path / "country.png"

    def selected_outline(_answer: Answer, _registry: Registry) -> dict[str, BaseGeometry]:
        return {"DE": box(5, 47, 15, 55)}

    monkeypatch.setattr(runtime_composition, "load_map_boundaries", selected_outline)

    def refuse_coastline(_registry: Registry) -> tuple[BaseGeometry, str]:
        message = "no-coastlines loaded coastline"
        raise AssertionError(message)

    monkeypatch.setattr(map_layers_module, "registered_coastline", refuse_coastline)
    render_file(source, output, no_coastlines=True)
    assert output.read_bytes().startswith(PNG_MAGIC)
    metadata = png_info(output)
    assert "Title" in metadata
    assert "Description" in metadata
    assert "Copyright" in metadata
    assert "Selected population credit" in str(metadata["Copyright"])
    assert "Selected boundary credit" in str(metadata["Copyright"])


def test_local_country_boundary_without_a_registry_row_has_no_outline() -> None:
    payload = country_result_document()
    payload["result"]["country"]["boundary_dataset"] = "file:data/boundaries/local.geojson"
    payload["result"]["country"]["boundary_revision"] = None
    payload["result"]["selection"] = {
        "combination_id": "local-preview",
        "resolution": 2,
        "population_source": {"name": DATASET},
        "boundary_source": {"name": "file:data/boundaries/local.geojson"},
    }
    assert load_outline(circle_of(payload), REGISTRY) is None


@pytest.mark.parametrize("projection", [PLATE_CARREE, ORTHOGRAPHIC])
def test_a_complete_figure_is_written_where_it_is_told(
    projection: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The figure a test writes goes to tmp_path: no rendered map enters the repository, which is the
    # first project invariant and the reason there is no baseline image to compare against.
    source = tmp_path / "circle.json"
    source.write_text(json.dumps(document()), encoding="utf-8")
    output = tmp_path / "figures" / "map.png"
    use_coastline_fixture(tmp_path, monkeypatch)

    argv = ["--input", str(source), "--output", str(output), "--projection", projection]
    result = cli_runner.invoke(cli.app, ["map", *argv])
    assert result.exit_code == 0, result.output
    assert output.read_bytes().startswith(PNG_MAGIC)


@pytest.mark.parametrize("projection", [PLATE_CARREE, ORTHOGRAPHIC])
def test_a_complete_figure_with_a_long_settlement_needs_no_network(
    projection: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The claim the committed basemap exists to make, proved by denial rather than by reading the
    # imports: sockets are taken away for the duration, so a figure that still needs a download
    # fails here instead of passing on whichever machine happened to have one.
    def refuse(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError(NO_NETWORK)

    for name in ("socket", "create_connection", "socketpair"):
        monkeypatch.setattr(socket, name, refuse)

    source = tmp_path / "circle.json"
    payload = country_document()
    payload["result"]["nearest_settlement"] = {
        "name": "An exceptionally long settlement name that should wrap rather than clip",
        "country": "A country with a long descriptive name",
        "distance_km": 125,
        "short_form": False,
    }
    source.write_text(json.dumps(payload), encoding="utf-8")
    output = tmp_path / f"map-{projection}.png"
    use_coastline_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime_composition, "load_map_boundaries", empty_boundaries)
    monkeypatch.chdir(tmp_path)

    result = cli_runner.invoke(
        cli.app,
        [
            "map",
            "--input",
            str(source),
            "--output",
            str(output),
            "--projection",
            projection,
        ],
    )
    assert result.exit_code == 0, result.output
    assert output.read_bytes().startswith(PNG_MAGIC)


def test_main_credits_the_dataset_its_document_names_and_not_a_constant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The one wire nothing else covers: `main` passing the document's own key to `citation`. Every
    # other case here hands `citation` a literal, so a constant put back in `main` would pass them
    # all. The fixture registry carries neither committed row, so a `main` reaching for one of those
    # cannot resolve it at all.
    monkeypatch.setattr(
        "population_circles.runtime_composition.load", lambda: parse(TWO_ATTRIBUTED)
    )
    drawn: list[str] = []

    original_copyright = map_metadata_module.copyright_of

    def capture_copyright(
        answer: Answer,
        attribution: str,
        coastline_attribution: str | None,
        boundary_attribution: str | None,
        map_attributions: tuple[tuple[str, str], ...] = (),
    ) -> str:
        drawn.append(attribution)
        return original_copyright(
            answer,
            attribution,
            coastline_attribution,
            boundary_attribution,
            map_attributions,
        )

    monkeypatch.setattr(
        "population_circles.presentation.maps.metadata.copyright_of", capture_copyright
    )

    named = document()
    named["provenance"]["dataset"] = "second-raster"
    source = tmp_path / "circle.json"
    source.write_text(json.dumps(named), encoding="utf-8")

    assert (
        cli_runner.invoke(
            cli.app,
            [
                "map",
                "--input",
                str(source),
                "--output",
                str(tmp_path / "map.png"),
                "--no-coastlines",
            ],
        ).exit_code
        == 0
    )
    assert drawn == ["the credit the second dataset requires"]


def _write_installed_map_fixture(tmp_path: Path) -> tuple[Path, Path]:
    support_root = tmp_path / "support resources"
    data_root = tmp_path / "user data"
    support_data = support_root / "data"
    user_data = data_root / "data"
    support_data.mkdir(parents=True)
    support_text = (
        '[defaults]\ncoastline_dataset = "coastline-fixture"\n'
        'country_combination = "fixture"\n'
        "[combinations.fixture]\n"
        'boundary_source = "dataset:boundary-fixture"\n'
    )
    (support_data / "config.toml").write_text(support_text, encoding="utf-8")
    (support_data / "presentation.toml").write_text(
        "[map_text]\nrender_title = true\nrender_description = true\n"
        "[gallery]\nexcluded_country_ids = []\n"
        '[map_sources]\nterrain_default = "terrain-fixture"\n'
        'lakes = "lakes-fixture"\nrivers = "rivers-fixture"\n'
        'roads = "roads-fixture"\nplaces = "places-fixture"\n'
        '[country_maps]\ndefault_projection = "orthographic"\n',
        encoding="utf-8",
    )
    digest = "0" * 64
    boundary_text = json.dumps(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"CNTR_ID": "AA", "CNTR_NAME": "Fixture"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[70, 15], [90, 15], [90, 35], [70, 35], [70, 15]]],
                    },
                }
            ],
        }
    )
    boundary_digest = hashlib.sha256(boundary_text.encode()).hexdigest()
    (support_data / "registry.toml").write_text(
        f"""[datasets.coastline-fixture]
kind = "boundary-vector"
path = "data/boundaries/coastline-fixture.geojson"
bytes = 1
sha256 = "{digest}"
source_url = "https://example.invalid/coastline"
licence = "Test"
licence_url = "https://example.invalid/licence"
attribution = ""

[datasets.boundary-fixture]
kind = "boundary-vector"
path = "data/boundaries/boundary-fixture.geojson"
bytes = {len(boundary_text.encode())}
sha256 = "{boundary_digest}"
fetch_url = "https://example.invalid/boundaries"
source_url = "https://example.invalid/boundaries-source"
licence = "Test"
licence_url = "https://example.invalid/licence"
attribution = "Fixture boundary credit"
format = "GeoJSON"
crs = "EPSG:4326"
axis_order = "longitude-latitude"
feature_count = 1
revision = "fixture"
source_id_field = "CNTR_ID"
display_name_field = "CNTR_NAME"
identity_policy = "fixture"

[datasets.terrain-fixture]
kind = "terrain-raster"
path = "data/terrain/terrain-fixture.tif"
bytes = 7
sha256 = "{digest}"
fetch_url = "https://example.invalid/terrain"
source_url = "https://example.invalid/terrain-source"
licence = "Test"
licence_url = "https://example.invalid/licence"
attribution = "Fixture map credit"
format = "GeoTIFF"
width = 2
height = 2
epsg = 4326
x_origin = -180.0
y_origin = 90.0
x_step = 180.0
y_step = -90.0

[datasets.lakes-fixture]
kind = "map-context-vector"
path = "data/context/lakes-fixture.geojson"
bytes = 0
sha256 = "{digest}"
fetch_url = "https://example.invalid/lakes"
source_url = "https://example.invalid/lakes-source"
licence = "Test"
licence_url = "https://example.invalid/licence"
attribution = ""
format = "GeoJSON"
crs = "OGC:CRS84"
feature_count = 1
revision = "fixture"

[datasets.rivers-fixture]
kind = "map-context-vector"
path = "data/context/rivers-fixture.geojson"
bytes = 0
sha256 = "{digest}"
fetch_url = "https://example.invalid/rivers"
source_url = "https://example.invalid/rivers-source"
licence = "Test"
licence_url = "https://example.invalid/licence"
attribution = ""
format = "GeoJSON"
crs = "OGC:CRS84"
feature_count = 1
revision = "fixture"

[datasets.roads-fixture]
kind = "map-context-vector"
path = "data/context/roads-fixture.geojson"
bytes = 0
sha256 = "{digest}"
fetch_url = "https://example.invalid/roads"
source_url = "https://example.invalid/roads-source"
licence = "Test"
licence_url = "https://example.invalid/licence"
attribution = ""
format = "GeoJSON"
crs = "OGC:CRS84"
feature_count = 1
revision = "fixture"

[datasets.places-fixture]
kind = "settlement-vector"
path = "data/settlements/places-fixture.geojson"
bytes = 0
sha256 = "{digest}"
fetch_url = "https://example.invalid/places"
source_url = "https://example.invalid/places-source"
licence = "Test"
licence_url = "https://example.invalid/licence"
attribution = ""
""",
        encoding="utf-8",
    )
    (support_data / "boundaries").mkdir()
    (support_data / "boundaries/coastline-fixture.geojson").write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[-180, 0], [180, 0]],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    boundary_path = user_data / "boundaries/boundary-fixture.geojson"
    boundary_path.parent.mkdir(parents=True, exist_ok=True)
    boundary_path.write_text(boundary_text, encoding="utf-8")
    fixtures = {
        "context/lakes-fixture.geojson": {
            "type": "Polygon",
            "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]],
        },
        "context/rivers-fixture.geojson": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
        "context/roads-fixture.geojson": {"type": "LineString", "coordinates": [[1, 0], [1, 1]]},
        "settlements/places-fixture.geojson": {"type": "Point", "coordinates": [0, 0]},
    }
    for relative_path, geometry in fixtures.items():
        path = user_data / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        properties = (
            {"sov_a3": "FRA", "min_zoom": 4}
            if relative_path.endswith("roads-fixture.geojson")
            else {"FEATURECLA": "Admin-0 capital", "NAME": "Fixture", "POP_MAX": 100_000}
            if relative_path.endswith("places-fixture.geojson")
            else {}
        )
        path.write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {"type": "Feature", "properties": properties, "geometry": geometry}
                    ],
                }
            ),
            encoding="utf-8",
        )
    terrain_path = user_data / "terrain/terrain-fixture.tif"
    terrain_path.parent.mkdir(parents=True)
    terrain_path.write_bytes(b"terrain")

    return support_root, data_root


def test_installed_renderer_reads_support_and_fetched_map_sources_from_separate_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    support_root, data_root = _write_installed_map_fixture(tmp_path)
    forbidden_root = tmp_path / "checkout data must not be read"
    monkeypatch.setattr(data_config_module, "_CONFIG_PATH", forbidden_root / "config.toml")
    monkeypatch.setattr(
        presentation_config_module, "_PRESENTATION_CONFIG", forbidden_root / "presentation.toml"
    )
    monkeypatch.setattr(map_layers_module, "REPO_ROOT", forbidden_root)
    monkeypatch.setattr(map_layers_module, "load_map_layers", read_map_layers)
    boundary_roots: list[tuple[Path, Path | None]] = []

    def load_fixture_boundaries(
        answer: Answer,
        registry: Registry,
        root: Path = REPO_ROOT,
        *,
        support_root: Path | None = None,
    ) -> dict[str, BaseGeometry]:
        boundary_roots.append((root, support_root))
        boundaries = read_map_boundaries(answer, registry, root, support_root=support_root)
        assert set(boundaries) == {"AA"}
        return boundaries

    monkeypatch.setattr(runtime_composition, "load_map_boundaries", load_fixture_boundaries)
    monkeypatch.setattr(
        source_selection_module, "registered_map_sources", select_registered_map_sources
    )
    monkeypatch.setattr(
        "population_circles.infrastructure.geodata.dataset_registry._REGISTRY",
        forbidden_root / "registry.toml",
    )
    terrain_roots: list[Path] = []

    def fixture_terrain(
        dataset: TerrainRaster,
        view: Frame,
        *,
        root: Path,
        include_below_sea_level: bool = False,
    ) -> tuple[np.ndarray, tuple[float, float, float, float]]:
        assert dataset.file(root).read_bytes() == b"terrain"
        assert not include_below_sea_level
        terrain_roots.append(root)
        return np.zeros((2, 2, 4), dtype=np.uint8), view.horizon.bounds

    monkeypatch.setattr(render_map_module, "prepare_terrain", fixture_terrain)
    source = tmp_path / "circle result.json"
    payload = document()
    payload["provenance"]["dataset"] = "terrain-fixture"
    source.write_text(json.dumps(payload), encoding="utf-8")
    output = tmp_path / "rendered map.png"

    render_map_use_case.render_file(
        RenderMapFileRequest(source, output, PLATE_CARREE),
        runtime_composition.render_map_collaborators(support_root, data_root),
    )

    assert output.read_bytes().startswith(PNG_MAGIC)
    result = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
    assert "Fixture map credit" in result["render_metadata"]["Copyright"]
    assert terrain_roots == [data_root]
    assert boundary_roots == [(data_root, support_root)]

    relocated_support_root = tmp_path / "relocated support resources"
    shutil.move(support_root, relocated_support_root)
    relocated_output = tmp_path / "rendered after relocation.png"
    render_map_use_case.render_file(
        RenderMapFileRequest(source, relocated_output, PLATE_CARREE),
        runtime_composition.render_map_collaborators(relocated_support_root, data_root),
    )

    assert relocated_output.read_bytes().startswith(PNG_MAGIC)
    relocated_result = json.loads(relocated_output.with_suffix(".json").read_text(encoding="utf-8"))
    assert "Fixture map credit" in relocated_result["render_metadata"]["Copyright"]
    assert terrain_roots == [data_root, data_root]
    assert boundary_roots == [
        (data_root, support_root),
        (data_root, relocated_support_root),
    ]
