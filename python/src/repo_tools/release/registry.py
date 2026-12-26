import argparse
import hashlib
import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Never
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from repo_tools.release import trust

REGISTRIES = {
    "testpypi": "https://test.pypi.org",
    "pypi": "https://pypi.org",
}
HTTP_NOT_FOUND = 404


@dataclass(frozen=True)
class TestPyPIProof:
    directory: Path
    run_id: int


class RegistryError(Exception):
    pass


class RegistryFile(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    filename: str
    digests: dict[str, str]
    url: str


class SmokeEvidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Literal[1]
    testpypi_run_id: int = Field(gt=0)
    release_run_id: int = Field(gt=0)
    commit: str
    version: str
    target: str
    wheel: str
    wheel_sha256: str
    downloaded_sha256: str
    smoke_passed: bool


def refuse(message: str) -> Never:
    raise RegistryError(message)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def registry_files(index: str, version: str) -> dict[str, RegistryFile]:
    try:
        root = REGISTRIES[index]
    except KeyError:
        refuse(f"unsupported package registry: {index}")
    request = Request(  # noqa: S310 — URL root is selected from the fixed HTTPS registry map
        f"{root}/pypi/popcircles/{quote(version, safe='')}/json",
        headers={"Accept": "application/json", "User-Agent": "PopCircles-release/1"},
    )
    try:
        with urlopen(request, timeout=30) as response:  # noqa: S310
            payload = json.load(response)
    except HTTPError as error:
        if error.code == HTTP_NOT_FOUND:
            return {}
        refuse(f"{index} package lookup failed with HTTP {error.code}")
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        refuse(f"{index} package lookup failed: {error}")
    try:
        rows = TypeAdapter(list[RegistryFile]).validate_python(payload["urls"])
    except (KeyError, TypeError, ValidationError) as error:
        refuse(f"{index} package lookup returned invalid file records: {error}")
    if len({item.filename for item in rows}) != len(rows):
        refuse(f"{index} package lookup returned duplicate filenames")
    return {item.filename: item for item in rows}


def _validated_wheels(directory: Path) -> tuple[trust.CandidateManifest, dict[str, Path]]:
    manifest = trust.read_candidate_manifest(directory / trust.MANIFEST)
    files = trust.read_payloads(directory, frozenset({trust.BUNDLE}))
    wheels = {target.wheel: files[target.wheel] for target in manifest.targets}
    return manifest, wheels


def prepare_upload(
    index: str,
    directory: Path,
    upload_directory: Path,
    existing: dict[str, str],
    *,
    testpypi_proof: TestPyPIProof | None = None,
) -> tuple[str, ...]:
    if index not in REGISTRIES:
        refuse(f"unsupported package registry: {index}")
    manifest, wheels = _validated_wheels(directory)
    if index == "pypi":
        if testpypi_proof is None:
            refuse("PyPI promotion requires successful TestPyPI wheel smoke evidence")
        verify_testpypi_evidence(testpypi_proof.directory, manifest, testpypi_proof.run_id)
    expected = {target.wheel: target.wheel_sha256 for target in manifest.targets}
    unexpected = sorted(set(existing) - set(expected))
    if unexpected:
        refuse(f"{index} version has unexpected files: {unexpected}")
    collisions = sorted(name for name, digest in existing.items() if expected[name] != digest)
    if collisions:
        refuse(f"{index} filename collision with different bytes: {collisions}")
    if upload_directory.is_symlink() or (
        upload_directory.exists()
        and (not upload_directory.is_dir() or any(upload_directory.iterdir()))
    ):
        refuse("registry upload directory must be empty")
    upload_directory.mkdir(parents=True, exist_ok=True)
    missing = tuple(sorted(set(expected) - set(existing)))
    for name in missing:
        shutil.copyfile(wheels[name], upload_directory / name)
    return missing


def verify_testpypi_evidence(
    directory: Path, manifest: trust.CandidateManifest, testpypi_run_id: int
) -> tuple[SmokeEvidence, ...]:
    expected_names = {f"{target}.json" for target in trust.TRIPLES}
    if (
        directory.is_symlink()
        or not directory.is_dir()
        or {path.name for path in directory.iterdir()} != expected_names
        or any(path.is_symlink() or not path.is_file() for path in directory.iterdir())
    ):
        refuse("TestPyPI evidence must contain one regular record for each native target")
    rows: list[SmokeEvidence] = []
    for target, path in zip(trust.TRIPLES, sorted(directory.iterdir()), strict=True):
        try:
            evidence = SmokeEvidence.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValidationError) as error:
            refuse(f"invalid TestPyPI evidence for {target}: {error}")
        expected = next(item for item in manifest.targets if item.target == target)
        if (
            path.name != f"{target}.json"
            or evidence.testpypi_run_id != testpypi_run_id
            or evidence.release_run_id != manifest.run_id
            or evidence.commit != manifest.commit
            or evidence.version != manifest.version
            or evidence.target != target
            or evidence.wheel != expected.wheel
            or evidence.wheel_sha256 != expected.wheel_sha256
            or evidence.downloaded_sha256 != expected.wheel_sha256
            or not evidence.smoke_passed
        ):
            refuse(f"TestPyPI smoke evidence does not prove the exact tested wheel for {target}")
        rows.append(evidence)
    return tuple(rows)


def download_and_smoke_testpypi(
    directory: Path,
    target: str,
    evidence_path: Path,
    testpypi_run_id: int,
) -> SmokeEvidence:
    if target not in trust.TRIPLES:
        refuse(f"unsupported release target: {target}")
    manifest, _ = _validated_wheels(directory)
    expected = next(item for item in manifest.targets if item.target == target)
    rows = registry_files("testpypi", manifest.version)
    record = rows.get(expected.wheel)
    if record is None:
        refuse(f"TestPyPI does not contain {expected.wheel}")
    parsed_url = urlsplit(record.url)
    if parsed_url.scheme != "https" or parsed_url.hostname != "test-files.pythonhosted.org":
        refuse("TestPyPI returned a wheel URL outside its HTTPS registry")
    if record.digests.get("sha256") != expected.wheel_sha256:
        refuse(f"TestPyPI wheel digest differs from the release manifest: {expected.wheel}")
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    wheel_path = evidence_path.parent / expected.wheel
    try:
        request = Request(  # noqa: S310 — URL host and scheme were checked above
            record.url, headers={"User-Agent": "PopCircles-release/1"}
        )
        with urlopen(request, timeout=60) as response:  # noqa: S310
            wheel_path.write_bytes(response.read())
    except OSError as error:
        refuse(f"could not download exact TestPyPI wheel {expected.wheel}: {error}")
    downloaded = sha256(wheel_path.read_bytes())
    if downloaded != expected.wheel_sha256:
        refuse(
            f"downloaded TestPyPI wheel digest differs from the release manifest: {expected.wheel}"
        )
    from repo_tools.release.wheel import smoke_install  # noqa: PLC0415

    smoke_install(wheel_path, target)
    evidence = SmokeEvidence(
        schema_version=1,
        testpypi_run_id=testpypi_run_id,
        release_run_id=manifest.run_id,
        commit=manifest.commit,
        version=manifest.version,
        target=target,
        wheel=expected.wheel,
        wheel_sha256=expected.wheel_sha256,
        downloaded_sha256=downloaded,
        smoke_passed=True,
    )
    evidence_path.write_text(evidence.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(f"TestPyPI exact wheel install smoke passed: {target} {downloaded}")
    return evidence


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Select and verify release wheels at package registries."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare-upload")
    prepare.add_argument("--index", choices=tuple(REGISTRIES), required=True)
    prepare.add_argument("--directory", type=Path, required=True)
    prepare.add_argument("--upload-directory", type=Path, required=True)
    prepare.add_argument("--testpypi-evidence-directory", type=Path)
    prepare.add_argument("--testpypi-run-id", type=int)
    smoke = commands.add_parser("testpypi-smoke")
    smoke.add_argument("--directory", type=Path, required=True)
    smoke.add_argument("--target", choices=trust.TRIPLES, required=True)
    smoke.add_argument("--evidence", type=Path, required=True)
    smoke.add_argument("--testpypi-run-id", type=int, required=True)
    verify = commands.add_parser("verify-testpypi")
    verify.add_argument("--directory", type=Path, required=True)
    verify.add_argument("--evidence-directory", type=Path, required=True)
    verify.add_argument("--testpypi-run-id", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare-upload":
            manifest = trust.read_candidate_manifest(args.directory / trust.MANIFEST)
            existing = registry_files(args.index, manifest.version)
            proof = (
                TestPyPIProof(args.testpypi_evidence_directory, args.testpypi_run_id)
                if args.testpypi_evidence_directory is not None and args.testpypi_run_id is not None
                else None
            )
            missing = prepare_upload(
                args.index,
                args.directory,
                args.upload_directory,
                {name: record.digests.get("sha256", "") for name, record in existing.items()},
                testpypi_proof=proof,
            )
            print(json.dumps({"missing": list(missing)}))
        elif args.command == "testpypi-smoke":
            download_and_smoke_testpypi(
                args.directory, args.target, args.evidence, args.testpypi_run_id
            )
        elif args.command == "verify-testpypi":
            manifest = trust.read_candidate_manifest(args.directory / trust.MANIFEST)
            rows = verify_testpypi_evidence(args.evidence_directory, manifest, args.testpypi_run_id)
            print(f"verified TestPyPI smoke for {len(rows)} exact target wheels")
    except (RegistryError, trust.TrustError) as error:
        print(f"registry release refused: {error}", file=sys.stderr)
        return 1
    else:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
