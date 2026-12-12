from collections.abc import Sequence
from pathlib import Path

import numpy as np
from matplotlib.colors import LightSource, LinearSegmentedColormap, Normalize
from numpy.typing import NDArray

from population_circles.infrastructure.geodata.dataset_registry import REPO_ROOT, TerrainRaster
from population_circles.infrastructure.geodata.terrain import TerrainFrame, load_terrain
from population_circles.presentation.maps.frame import Frame

_HILLSHADE_AZIMUTH = 315
_HILLSHADE_ALTITUDE = 45
_HILLSHADE_ALPHA = 0.34
_NEGATIVE_ELEVATION_STOP: tuple[float, tuple[int, int, int]] = (-100, (41, 115, 44))

_ELEVATION_STOPS: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (100, (103, 166, 75)),
    (200, (116, 173, 78)),
    (300, (133, 180, 81)),
    (400, (153, 187, 83)),
    (500, (177, 191, 94)),
    (600, (202, 186, 106)),
    (800, (233, 207, 129)),
    (1000, (230, 184, 108)),
    (1500, (214, 150, 92)),
    (2200, (185, 109, 77)),
    (3000, (162, 116, 100)),
    (4000, (173, 164, 161)),
    (5000, (198, 196, 196)),
    (6500, (232, 232, 232)),
    (8848, (255, 255, 255)),
)


def _palette() -> tuple[LinearSegmentedColormap, Normalize]:
    minimum, maximum = _NEGATIVE_ELEVATION_STOP[0], _ELEVATION_STOPS[-1][0]
    scale = Normalize(vmin=minimum, vmax=maximum, clip=True)
    stops = (_NEGATIVE_ELEVATION_STOP, *_ELEVATION_STOPS)
    colours = LinearSegmentedColormap.from_list(
        "popcircles-terrain",
        [(scale(elevation), tuple(channel / 255 for channel in rgb)) for elevation, rgb in stops],
        N=256,
    )
    return colours, scale


def _paint(
    elevation: NDArray[np.float32],
    valid: NDArray[np.bool_],
    bounds: tuple[float, float, float, float],
) -> NDArray[np.uint8]:
    rgba = np.zeros((*elevation.shape, 4), dtype=np.uint8)
    colours, scale = _palette()
    rgba[valid] = np.rint(colours(scale(elevation[valid])) * 255).astype(np.uint8)

    xmin, ymin, xmax, ymax = bounds
    shade = LightSource(azdeg=_HILLSHADE_AZIMUTH, altdeg=_HILLSHADE_ALTITUDE).hillshade(
        np.where(valid, elevation, 0.0),
        vert_exag=1.0,
        dx=(xmax - xmin) / elevation.shape[1],
        dy=(ymax - ymin) / elevation.shape[0],
        fraction=1.0,
    )
    # Scale brightness, not hue: flat ground keeps its palette colour, slopes lighten or darken.
    flat = np.sin(np.radians(_HILLSHADE_ALTITUDE))
    brightness = (1 - _HILLSHADE_ALPHA) + _HILLSHADE_ALPHA * shade[valid] / flat
    rgba[valid, :3] = np.clip(
        np.rint(rgba[valid, :3].astype(np.float32) * brightness[:, None]), 0, 255
    ).astype(np.uint8)
    return rgba


def prepare_terrain(
    dataset: TerrainRaster | Sequence[TerrainRaster],
    frame: Frame,
    *,
    root: Path = REPO_ROOT,
    include_below_sea_level: bool = False,
) -> tuple[NDArray[np.uint8], tuple[float, float, float, float]]:
    loaded = load_terrain(
        dataset,
        TerrainFrame(frame.horizon.bounds, frame.crs.to_string(), frame.geographic_footprint),
        root=root,
        include_below_sea_level=include_below_sea_level,
    )
    return _paint(loaded.elevation, loaded.valid, loaded.padded_bounds)[1:-1, 1:-1], loaded.bounds
