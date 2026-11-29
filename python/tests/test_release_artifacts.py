import hashlib
import io
import tarfile
from pathlib import Path

import pytest

import repo_tools.release.artifacts as ra


def write_checksum(path: Path) -> None:
    path.with_name(f"{path.name}.sha256").write_text(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  build/artifacts/{path.name}\n",
        encoding="utf-8",
    )


def inputs(tmp_path: Path, triple: str) -> tuple[Path, Path]:
    directory = tmp_path / "inputs"
    directory.mkdir()
    binary = directory / f"popcircles-{triple}"
    binary.write_bytes(b"rust executable")
    binary.chmod(0o755)
    write_checksum(binary)

    runtime_root = tmp_path / "runtime" / "popcircles-python"
    internal = runtime_root / "_internal"
    internal.mkdir(parents=True)
    launcher = runtime_root / "popcircles-python"
    launcher.write_bytes(b"private runtime")
    launcher.chmod(0o755)
    (internal / "library.dylib").write_bytes(b"native library")
    (internal / "library-link.dylib").symlink_to("library.dylib")

    runtime = directory / f"popcircles-python-{triple}.tar.gz"
    with tarfile.open(runtime, "w:gz") as archive:
        archive.add(runtime_root, arcname=runtime_root.name)
    write_checksum(runtime)
    return directory, tmp_path / "support"


def support(root: Path) -> None:
    for relative in ra.SUPPORT_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative, encoding="utf-8")


@pytest.mark.parametrize("triple", ra.TRIPLES)
def test_assembles_reproducible_archive_with_exact_install_layout(
    tmp_path: Path, triple: str
) -> None:
    directory, support_root = inputs(tmp_path, triple)
    support(support_root)
    first = ra.assemble(directory, support_root, tmp_path / "first", triple)
    second = ra.assemble(directory, support_root, tmp_path / "second", triple)

    with tarfile.open(first, "r:gz") as archive:
        members = {member.name: member for member in archive.getmembers()}
        assert set(members) == {
            "bin",
            "bin/popcircles",
            "libexec",
            "libexec/popcircles-python",
            "libexec/popcircles-python/popcircles-python",
            "libexec/popcircles-python/_internal",
            "libexec/popcircles-python/_internal/library.dylib",
            "libexec/popcircles-python/_internal/library-link.dylib",
            "share",
            "share/popcircles",
            "share/popcircles/data",
            "share/popcircles/data/config.toml",
            "share/popcircles/data/presentation.toml",
            "share/popcircles/data/registry.toml",
            "share/popcircles/data/boundaries",
            "share/popcircles/data/boundaries/coastline-1to110m.geojson",
        }
        assert members["bin/popcircles"].mode & 0o111
        assert members["libexec/popcircles-python/popcircles-python"].mode & 0o111
        assert members["libexec/popcircles-python/_internal/library-link.dylib"].issym()
        executable = archive.extractfile("bin/popcircles")
        assert executable is not None
        assert executable.read() == b"rust executable"
    assert first.name == f"popcircles-{triple}.tar.gz"
    assert first.read_bytes() == second.read_bytes()
    assert first.with_name(f"{first.name}.sha256").read_text(encoding="utf-8").split()[0] == (
        hashlib.sha256(first.read_bytes()).hexdigest()
    )


def test_rejects_runtime_checksum_mismatch(tmp_path: Path) -> None:
    directory, support_root = inputs(tmp_path, ra.TRIPLES[0])
    support(support_root)
    checksum = directory / f"popcircles-python-{ra.TRIPLES[0]}.tar.gz.sha256"
    checksum.write_text(f"{'0' * 64}  {checksum.name.removesuffix('.sha256')}\n", encoding="utf-8")

    with pytest.raises(ra.ArtifactError, match="checksum mismatch"):
        ra.assemble(directory, support_root, tmp_path / "out", ra.TRIPLES[0])


def test_rejects_missing_extra_and_symlinked_inputs(tmp_path: Path) -> None:
    directory, support_root = inputs(tmp_path, ra.TRIPLES[0])
    support(support_root)
    missing = directory / f"popcircles-{ra.TRIPLES[0]}.sha256"
    checksum_text = missing.read_text(encoding="utf-8")
    missing.unlink()
    with pytest.raises(ra.ArtifactError, match="missing="):
        ra.assemble(directory, support_root, tmp_path / "missing", ra.TRIPLES[0])
    missing.write_text(checksum_text, encoding="utf-8")

    (directory / "unexpected").write_text("extra", encoding="utf-8")
    with pytest.raises(ra.ArtifactError, match="input inventory mismatch"):
        ra.assemble(directory, support_root, tmp_path / "extra", ra.TRIPLES[0])

    (directory / "unexpected").unlink()
    binary = directory / f"popcircles-{ra.TRIPLES[0]}"
    target = tmp_path / "real-binary"
    binary.rename(target)
    binary.symlink_to(target)
    with pytest.raises(ra.ArtifactError, match="must be a regular file"):
        ra.assemble(directory, support_root, tmp_path / "symlink", ra.TRIPLES[0])


def test_rejects_empty_required_input(tmp_path: Path) -> None:
    directory, support_root = inputs(tmp_path, ra.TRIPLES[0])
    support(support_root)
    (directory / f"popcircles-{ra.TRIPLES[0]}").write_bytes(b"")

    with pytest.raises(ra.ArtifactError, match="is empty"):
        ra.assemble(directory, support_root, tmp_path / "out", ra.TRIPLES[0])


def test_rejects_runtime_path_traversal(tmp_path: Path) -> None:
    directory, support_root = inputs(tmp_path, ra.TRIPLES[0])
    support(support_root)
    runtime = directory / f"popcircles-python-{ra.TRIPLES[0]}.tar.gz"
    with tarfile.open(runtime, "w:gz") as archive:
        info = tarfile.TarInfo("../escape")
        info.size = 1
        archive.addfile(info, fileobj=io.BytesIO(b"x"))
    write_checksum(runtime)

    with pytest.raises(ra.ArtifactError, match="unsafe or duplicate"):
        ra.assemble(directory, support_root, tmp_path / "out", ra.TRIPLES[0])
