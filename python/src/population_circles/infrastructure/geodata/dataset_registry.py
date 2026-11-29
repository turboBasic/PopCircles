import functools
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from population_circles.infrastructure.geodata.paths import REPO_ROOT

__all__ = ["REPO_ROOT"]

_REGISTRY = REPO_ROOT / "data" / "registry.toml"
_SHA256_HEX_LENGTH = 64

# `extra="forbid"` where `result_document.py` uses `extra="ignore"`, and the difference is which
# side of a boundary the producer sits on. That file consumes a format Rust writes and grows
# additively, so an unknown field must not become a refusal. This file and this reader land in one
# commit, so an unknown key is a typo — and a field added for Rust turns pytest red until the model
# gains it, which is what keeps two readers of one file agreeing.
_CONFIG = ConfigDict(frozen=True, extra="forbid")


class _Dataset(BaseModel):
    model_config = _CONFIG

    path: str
    bytes: int
    sha256: str
    source_url: str
    licence: str
    licence_url: str
    # Empty where nothing is owed, never absent, so a consumer reads one field for every dataset.
    attribution: str
    # Absent for a dataset carried in the repository rather than fetched.
    fetch_url: str | None = None

    # Takes the root rather than closing over `REPO_ROOT`: `path` is repository-relative, and a
    # registry parsed from text that came from somewhere else must not resolve into this checkout.
    def file(self, root: Path) -> Path:
        return root / self.path


class PopulationRaster(_Dataset):
    kind: Literal["population-raster"]

    width: int
    height: int
    origin_lat: float
    origin_lon: float
    lat_step: float
    lon_step: float
    epsg: int
    nodata: float
    derived_from_dataset: str | None = None
    derived_from_sha256: str | None = None

    @model_validator(mode="after")
    def _derived_source_is_complete(self) -> Self:
        if (self.derived_from_dataset is None) != (self.derived_from_sha256 is None):
            message = "derived population source must name both its dataset and SHA-256"
            raise ValueError(message)
        if self.derived_from_sha256 is not None and (
            len(self.derived_from_sha256) != _SHA256_HEX_LENGTH
            or any(char not in "0123456789abcdef" for char in self.derived_from_sha256)
        ):
            message = (
                "derived population source SHA-256 must be 64 lowercase hexadecimal characters"
            )
            raise ValueError(message)
        return self


class TerrainRaster(_Dataset):
    kind: Literal["terrain-raster"]

    # `archive_member` is used for publisher archives such as swisstopo's one-file ASCII grid.
    format: Literal["GeoTIFF", "ESRI ASCII Grid"]
    archive_member: str | None = None
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    epsg: int = Field(gt=0)
    x_origin: float
    y_origin: float
    x_step: float = Field(allow_inf_nan=False)
    y_step: float = Field(allow_inf_nan=False)
    nodata: float | None = Field(default=None, allow_inf_nan=False)

    @model_validator(mode="after")
    def _archive_format_has_member(self) -> Self:
        if self.x_step == 0 or self.y_step == 0:
            message = "terrain raster grid steps must be nonzero"
            raise ValueError(message)
        if (self.format == "ESRI ASCII Grid") != (self.archive_member is not None):
            message = "an archived terrain raster must name its archive member"
            raise ValueError(message)
        return self


class BoundaryVector(_Dataset):
    kind: Literal["boundary-vector"]

    # Optional for existing basemap vectors; country inputs carry the complete description together.
    format: Literal["GeoJSON"] | None = None
    crs: Literal["EPSG:4326"] | None = None
    axis_order: Literal["longitude-latitude"] | None = None
    feature_count: int | None = Field(default=None, gt=0)
    revision: str | None = None
    source_id_field: str | None = None
    display_name_field: str | None = Field(default=None, min_length=1)
    identity_policy: str | None = None

    @model_validator(mode="after")
    def _country_metadata_is_complete(self) -> Self:
        metadata = (
            self.format,
            self.crs,
            self.axis_order,
            self.feature_count,
            self.source_id_field,
            self.display_name_field,
            self.identity_policy,
        )
        if any(value is not None for value in metadata) and any(
            value is None for value in metadata
        ):
            message = "country boundary metadata must be complete"
            raise ValueError(message)
        return self


class SettlementVector(_Dataset):
    kind: Literal["settlement-vector"]


class MapContextVector(_Dataset):
    kind: Literal["map-context-vector"]

    format: Literal["GeoJSON"]
    crs: Literal["OGC:CRS84"]
    feature_count: int = Field(gt=0)
    revision: str = Field(min_length=1)


# Discriminated on `kind` so a raster without a grid does not construct, rather than every reader
# re-checking that the eight grid fields are present.
_DatasetType = Annotated[
    PopulationRaster | TerrainRaster | BoundaryVector | SettlementVector | MapContextVector,
    Field(discriminator="kind"),
]


class Registry(BaseModel):
    model_config = _CONFIG

    datasets: Mapping[str, _DatasetType]

    @model_validator(mode="after")
    def _key_is_the_filename_stem(self) -> Self:
        for key, dataset in self.datasets.items():
            stem = PurePosixPath(dataset.path).stem
            if stem != key:
                message = f"dataset {key!r} has path {dataset.path!r}, whose stem is {stem!r}"
                raise ValueError(message)
            if isinstance(dataset, PopulationRaster) and dataset.derived_from_dataset is not None:
                source = self.datasets.get(dataset.derived_from_dataset)
                if not isinstance(source, PopulationRaster) or (
                    source.sha256 != dataset.derived_from_sha256
                    or source.derived_from_dataset is not None
                ):
                    message = f"dataset {key!r} does not match its registered source identity"
                    raise ValueError(message)
        return self


def _parse(text: str) -> Registry:
    return Registry.model_validate(tomllib.loads(text))


@functools.cache
def _load(registry_path: Path) -> Registry:
    return _parse(registry_path.read_text(encoding="utf-8"))


def load(support_root: Path | None = None) -> Registry:
    registry_path = _REGISTRY if support_root is None else support_root / "data" / "registry.toml"
    return _load(registry_path.resolve())
