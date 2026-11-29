# pyright: reportPrivateUsage=false

from collections.abc import Iterator
from pathlib import Path

import pytest

from population_circles.infrastructure.geodata import data_config
from population_circles.infrastructure.geodata.data_config import (
    coastline_dataset_key,
    country_boundary_dataset_key,
)


def test_dataset_selectors_read_configured_dataset_keys() -> None:
    assert coastline_dataset_key() == "CNTR_BN_01M_2024_4326_COASTL"
    assert country_boundary_dataset_key() == "gisco-countries-2024-1m"


@pytest.fixture(autouse=True)
def isolated_config_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    config_content = data_config._CONFIG_PATH.read_text(  # noqa: SLF001
        encoding="utf-8"
    )
    config_path = tmp_path / "config.toml"
    config_path.write_text(config_content, encoding="utf-8")
    monkeypatch.setattr(data_config, "_CONFIG_PATH", config_path)
    data_config._load_config.cache_clear()  # noqa: SLF001
    data_config._coastline_dataset_key.cache_clear()  # noqa: SLF001
    data_config._country_boundary_dataset_key.cache_clear()  # noqa: SLF001
    yield
    data_config._load_config.cache_clear()  # noqa: SLF001
    data_config._coastline_dataset_key.cache_clear()  # noqa: SLF001
    data_config._country_boundary_dataset_key.cache_clear()  # noqa: SLF001


@pytest.mark.parametrize(
    ("content", "error"),
    [
        ("", "must define a default country combination"),
        ('[defaults]\ncoastline_dataset = ""\n', "must define a default country combination"),
        (
            (
                '[defaults]\ncoastline_dataset = "coast"\n'
                'country_combination = "missing"\n'
                "[combinations]\n"
            ),
            "country_combination is not configured",
        ),
        (
            (
                '[defaults]\ncountry_combination = "country"\n'
                '[combinations]\ncountry = "malformed"\n'
            ),
            "combination 'country' is malformed",
        ),
        (
            (
                '[defaults]\ncountry_combination = "country"\n'
                '[combinations.country]\nboundary_source = "file:boundaries.geojson"\n'
            ),
            "must use a registered boundary dataset",
        ),
    ],
)
def test_country_boundary_selector_rejects_invalid_configuration(
    tmp_path: Path, content: str, error: str
) -> None:
    (tmp_path / "config.toml").write_text(content, encoding="utf-8")

    with pytest.raises((TypeError, ValueError), match=error):
        country_boundary_dataset_key()


def test_config_selectors_keep_the_process_lifetime_value(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[defaults]\ncoastline_dataset = "first"\n', encoding="utf-8")

    assert coastline_dataset_key() == "first"
    config.write_text('[defaults]\ncoastline_dataset = "second"\n', encoding="utf-8")
    assert coastline_dataset_key() == "first"


def test_config_selectors_cache_each_support_root_independently(tmp_path: Path) -> None:
    roots = (tmp_path / "first resources", tmp_path / "second resources")
    expected = (("coastline-first", "boundary-first"), ("coastline-second", "boundary-second"))
    for root, (coastline, boundary) in zip(roots, expected, strict=True):
        config = root / "data" / "config.toml"
        config.parent.mkdir(parents=True)
        config.write_text(
            f'[defaults]\ncoastline_dataset = "{coastline}"\n'
            'country_combination = "default"\n'
            "[combinations.default]\n"
            f'boundary_source = "dataset:{boundary}"\n',
            encoding="utf-8",
        )

    assert [coastline_dataset_key(root) for root in roots] == [pair[0] for pair in expected]
    assert [country_boundary_dataset_key(root) for root in roots] == [pair[1] for pair in expected]


@pytest.mark.parametrize(
    "content",
    ["", '[defaults]\ncoastline_dataset = ""\n'],
)
def test_coastline_selector_rejects_missing_dataset(tmp_path: Path, content: str) -> None:
    (tmp_path / "config.toml").write_text(content, encoding="utf-8")

    with pytest.raises((TypeError, ValueError), match=r"defaults\.coastline_dataset"):
        coastline_dataset_key()
