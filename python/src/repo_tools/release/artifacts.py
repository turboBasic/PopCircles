import argparse
import gzip
import hashlib
import json
import posixpath
import sys
import tarfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Never

TRIPLES = ("aarch64-apple-darwin", "x86_64-unknown-linux-gnu")
SUPPORT_FILES = (
    "config.toml",
    "presentation.toml",
    "registry.toml",
    "boundaries/coastline-1to110m.geojson",
)
SHA256_HEX_LENGTH = 64


class ArtifactError(Exception):
    pass


def refuse(message: str) -> Never:
    raise ArtifactError(message)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def _inputs(directory: Path, triple: str) -> dict[str, Path]:
    if triple not in TRIPLES:
        refuse(f"unsupported target triple: {triple}")
    if directory.is_symlink() or not directory.is_dir():
        refuse("input directory must be a real directory")
    binary = f"popcircles-{triple}"
    runtime = f"popcircles-python-{triple}.tar.gz"
    expected = {binary, f"{binary}.sha256", runtime, f"{runtime}.sha256"}
    files = {path.name: path for path in directory.iterdir()}
    missing = sorted(expected - files.keys())
    extra = sorted(files.keys() - expected)
    if missing or extra:
        refuse(f"input inventory mismatch: missing={missing or 'none'} extra={extra or 'none'}")
    for name, path in files.items():
        if path.is_symlink() or not path.is_file():
            refuse(f"input {name} must be a regular file")
        if path.stat().st_size == 0:
            refuse(f"input {name} is empty")
    return files


def _verify_checksum(payload: Path, checksum: Path) -> None:
    fields = checksum.read_text(encoding="utf-8").split()
    try:
        expected, filename = fields
    except ValueError:
        refuse(f"malformed checksum for {payload.name}")
    if Path(filename.lstrip("*")).name != payload.name:
        refuse(f"malformed checksum for {payload.name}")
    if expected != digest(payload):
        refuse(f"checksum mismatch for {payload.name}")


def wheel_worker_digest(evidence: Path) -> str:
    try:
        metadata = json.loads(evidence.read_text(encoding="utf-8"))
        wheel_digest = metadata["worker_final_sha256"]
        archive_digest = metadata["archive_worker_sha256"]
    except OSError, ValueError, KeyError, TypeError:
        refuse("wheel evidence has no final and archive worker digests")
    if any(
        not isinstance(value, str) or len(value) != SHA256_HEX_LENGTH
        for value in (wheel_digest, archive_digest)
    ) or any(
        character not in "0123456789abcdef"
        for value in (wheel_digest, archive_digest)
        for character in value
    ):
        refuse("wheel evidence has an invalid worker digest")
    if wheel_digest != archive_digest:
        refuse("wheel evidence worker and archive worker digests differ")
    return archive_digest


def _validate_runtime(archive: tarfile.TarFile) -> list[tarfile.TarInfo]:
    members = archive.getmembers()
    names: set[str] = set()
    launcher = "popcircles-python/popcircles-python"
    for member in members:
        path = PurePosixPath(member.name)
        if (
            path.is_absolute()
            or not path.parts
            or ".." in path.parts
            or path.parts[0] != "popcircles-python"
            or member.name in names
        ):
            refuse(f"unsafe or duplicate runtime path: {member.name}")
        names.add(member.name)
        if not (member.isdir() or member.isfile() or member.issym()):
            refuse(f"unsupported runtime entry: {member.name}")
        if member.issym():
            target = member.linkname
            resolved = posixpath.normpath(posixpath.join(path.parent.as_posix(), target))
            if (
                target.startswith("/")
                or "\\" in target
                or not resolved.startswith("popcircles-python/")
            ):
                refuse(f"runtime symlink escapes its directory: {member.name}")
    executable = next((member for member in members if member.name == launcher), None)
    if executable is None or not executable.isfile() or not executable.mode & 0o111:
        refuse("runtime archive has no executable popcircles-python launcher")
    return members


def _copy_support(support_root: Path, destination: Path) -> None:
    if support_root.is_symlink() or not support_root.is_dir():
        refuse("support root must be a real directory")
    for relative in SUPPORT_FILES:
        path = support_root
        for part in PurePosixPath(relative).parts:
            path /= part
            if path.is_symlink():
                refuse(f"support resource is symlinked: {relative}")
        if not path.is_file() or path.stat().st_size == 0:
            refuse(f"support resource is missing, empty, or not regular: {relative}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())


def _add_file(tar: tarfile.TarFile, path: Path, name: str) -> None:
    info = tar.gettarinfo(str(path), arcname=name)
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.mtime = 0
    if info.isfile():
        with path.open("rb") as source:
            tar.addfile(info, source)
    else:
        tar.addfile(info)


def _write_archive(prefix: Path, output: Path) -> None:
    with (
        output.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for path in sorted(prefix.rglob("*")):
            _add_file(archive, path, path.relative_to(prefix).as_posix())


def assemble(
    directory: Path,
    support_root: Path,
    output_directory: Path,
    triple: str,
    wheel_worker_sha256: str,
) -> Path:
    files = _inputs(directory, triple)
    binary = files[f"popcircles-{triple}"]
    runtime_name = f"popcircles-python-{triple}.tar.gz"
    runtime = files[runtime_name]
    _verify_checksum(binary, files[f"{binary.name}.sha256"])
    _verify_checksum(runtime, files[f"{runtime_name}.sha256"])
    if digest(binary) != wheel_worker_sha256:
        refuse("archive worker differs from the verified wheel worker")

    output_directory.mkdir(parents=True, exist_ok=True)
    name = f"popcircles-{triple}.tar.gz"
    output = output_directory / name
    checksum = output_directory / f"{name}.sha256"
    if output.exists() or checksum.exists() or output.is_symlink() or checksum.is_symlink():
        refuse(f"refusing to overwrite an existing release artifact: {name}")

    with TemporaryDirectory(prefix="popcircles-release-artifact-") as temporary:
        prefix = Path(temporary)
        (prefix / "bin").mkdir()
        (prefix / "libexec").mkdir()
        (prefix / "share/popcircles/data").mkdir(parents=True)
        (prefix / "bin/popcircles").write_bytes(binary.read_bytes())
        (prefix / "bin/popcircles").chmod(0o755)
        runtime_root = prefix / "libexec"
        with tarfile.open(runtime, "r:gz") as source:
            _validate_runtime(source)
            source.extractall(runtime_root, filter="data")
        _copy_support(support_root, prefix / "share/popcircles/data")
        _write_archive(prefix, output)

    checksum.write_text(f"{digest(output)}  {name}\n", encoding="utf-8")
    return output


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Assemble a complete PopCircles release archive")
    parser.add_argument("--triple", required=True, choices=TRIPLES)
    parser.add_argument("--input-directory", required=True, type=Path)
    parser.add_argument("--wheel-evidence", required=True, type=Path)
    parser.add_argument("--support-root", required=True, type=Path)
    parser.add_argument("--output-directory", required=True, type=Path)
    args = parser.parse_args(arguments)
    try:
        output = assemble(
            args.input_directory,
            args.support_root,
            args.output_directory,
            args.triple,
            wheel_worker_digest(args.wheel_evidence),
        )
    except (ArtifactError, OSError, tarfile.TarError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
