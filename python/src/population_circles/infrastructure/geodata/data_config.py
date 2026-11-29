import functools
import tomllib
from pathlib import Path
from typing import cast

from population_circles.infrastructure.geodata.paths import REPO_ROOT

_CONFIG_PATH = REPO_ROOT / "data" / "config.toml"


@functools.cache
def _load_config(config_path: Path) -> dict[str, object]:
    return cast(dict[str, object], tomllib.loads(config_path.read_text(encoding="utf-8")))


def _config_path(support_root: Path | None) -> Path:
    return (
        _CONFIG_PATH if support_root is None else (support_root / "data" / "config.toml").resolve()
    )


@functools.cache
def _coastline_dataset_key(config_path: Path) -> str:
    defaults = _load_config(config_path).get("defaults")
    if not isinstance(defaults, dict):
        message = "data/config.toml must set defaults.coastline_dataset"
        raise TypeError(message)
    key = cast(dict[str, object], defaults).get("coastline_dataset")
    if not isinstance(key, str) or not key:
        message = "data/config.toml must set defaults.coastline_dataset"
        raise ValueError(message)
    return key


def coastline_dataset_key(support_root: Path | None = None) -> str:
    return _coastline_dataset_key(_config_path(support_root))


@functools.cache
def _country_boundary_dataset_key(config_path: Path) -> str:
    config = _load_config(config_path)
    defaults = config.get("defaults")
    combinations = config.get("combinations")
    if not isinstance(defaults, dict) or not isinstance(combinations, dict):
        message = "data/config.toml must define a default country combination"
        raise TypeError(message)
    combinations = cast(dict[str, object], combinations)
    name = cast(dict[str, object], defaults).get("country_combination")
    if not isinstance(name, str) or name not in combinations:
        message = "data/config.toml defaults.country_combination is not configured"
        raise ValueError(message)
    combination = combinations[name]
    if not isinstance(combination, dict):
        message = f"data/config.toml combination {name!r} is malformed"
        raise TypeError(message)
    source = cast(dict[str, object], combination).get("boundary_source")
    prefix = "dataset:"
    if not isinstance(source, str) or not source.startswith(prefix):
        message = f"data/config.toml combination {name!r} must use a registered boundary dataset"
        raise ValueError(message)
    return source.removeprefix(prefix)


def country_boundary_dataset_key(support_root: Path | None = None) -> str:
    return _country_boundary_dataset_key(_config_path(support_root))
