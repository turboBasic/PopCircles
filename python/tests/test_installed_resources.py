import hashlib
import shutil
from pathlib import Path

from population_circles.infrastructure.geodata.dataset_registry import REPO_ROOT, load

_PACKAGED_DATASETS = {"coastline-1to110m"}
_SUPPORT_FILES = ("registry.toml", "config.toml", "presentation.toml")


def test_installed_support_tree_contains_only_relocatable_resources(tmp_path: Path) -> None:
    resources = REPO_ROOT / "data"
    support_root = tmp_path / "share" / "popcircles"
    data_root = support_root / "data"
    registry = load()
    packaged = {
        key: dataset for key, dataset in registry.datasets.items() if dataset.fetch_url is None
    }

    assert set(packaged) == _PACKAGED_DATASETS
    assert packaged["coastline-1to110m"].licence == "public domain"

    source_paths = [*(resources / name for name in _SUPPORT_FILES)]
    source_paths.extend(REPO_ROOT / packaged[key].path for key in packaged)
    assert len(source_paths) == len(set(source_paths))
    for source in source_paths:
        destination = data_root / source.relative_to(resources)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)

    staged_paths = {path.relative_to(data_root) for path in data_root.rglob("*") if path.is_file()}
    expected_paths = {
        *(Path(name) for name in _SUPPORT_FILES),
        *(Path(packaged[key].path).relative_to("data") for key in packaged),
    }
    assert staged_paths == expected_paths
    for dataset in packaged.values():
        staged = data_root / Path(dataset.path).relative_to("data")
        content = staged.read_bytes()
        assert len(content) == dataset.bytes
        assert hashlib.sha256(content).hexdigest() == dataset.sha256
    assert not any(
        (data_root / Path(dataset.path).relative_to("data")).exists()
        for dataset in registry.datasets.values()
        if dataset.fetch_url is not None
    )
