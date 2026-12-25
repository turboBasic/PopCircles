import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Never
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

AUTHORITY = "turboBasic"
SSH_BEGIN = "-----BEGIN SSH SIGNATURE-----\n"
SSH_END = "-----END SSH SIGNATURE-----\n"
TRIPLES = ("aarch64-apple-darwin", "x86_64-unknown-linux-gnu")
BUNDLE = "provenance.sigstore.json"
SIGNER_SUFFIX = "/.github/workflows/release.yml"
MANIFEST = "release-manifest.json"
WHEEL_TAGS = {
    "aarch64-apple-darwin": "macosx_15_0_arm64",
    "x86_64-unknown-linux-gnu": "manylinux_2_28_x86_64",
}


class CandidateTarget(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    target: str
    wheel: str
    wheel_sha256: str
    archive: str
    archive_sha256: str
    worker_sha256: str


class CandidateManifest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: Literal[1]
    run_id: int
    commit: str
    version: str
    targets: list[CandidateTarget]


@dataclass(frozen=True)
class ReleaseIdentity:
    tag: str
    commit: str
    run_id: int | None = None


@dataclass(frozen=True)
class CandidateInputs:
    directory: Path
    wheels: Path
    candidates: Path
    identity: ReleaseIdentity


def legacy_payload_names() -> tuple[str, ...]:
    return tuple(
        name
        for triple in TRIPLES
        for name in (
            f"popcircles-{triple}",
            f"popcircles-{triple}.sha256",
            f"popcircles-{triple}.tar.gz",
            f"popcircles-{triple}.tar.gz.sha256",
        )
    )


def wheel_name(version: str, target: str) -> str:
    try:
        platform_tag = WHEEL_TAGS[target]
    except KeyError:
        refuse(f"unsupported release target: {target}")
    return f"popcircles-{version}-py3-none-{platform_tag}.whl"


def candidate_name(target: str) -> str:
    return f"popcircles-candidate-{target}.tar.gz"


def promoted_payload_names(version: str) -> tuple[str, ...]:
    return (
        *(wheel_name(version, target) for target in TRIPLES),
        *(candidate_name(target) for target in TRIPLES),
        MANIFEST,
    )


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_candidate_manifest(path: Path) -> CandidateManifest:
    try:
        manifest = CandidateManifest.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValidationError) as error:
        refuse(f"invalid release candidate manifest: {error}")
    if not re.fullmatch(r"[0-9a-f]{40}", manifest.commit):
        refuse("release candidate manifest has an invalid commit")
    if manifest.run_id <= 0 or len(manifest.targets) != len(TRIPLES):
        refuse("release candidate manifest has an invalid run or target count")
    if [target.target for target in manifest.targets] != list(TRIPLES):
        refuse("release candidate manifest target inventory is invalid")
    for item in manifest.targets:
        if (
            item.wheel != wheel_name(manifest.version, item.target)
            or item.archive != candidate_name(item.target)
            or not re.fullmatch(r"[0-9a-f]{64}", item.wheel_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}", item.archive_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}", item.worker_sha256)
        ):
            refuse(f"release candidate manifest entry is invalid for {item.target}")
    return manifest


def verify_candidate_target(
    wheel: Path,
    wheel_evidence_path: Path,
    archive: Path,
    archive_evidence_path: Path,
    target: str,
) -> CandidateTarget:
    try:
        wheel_evidence = TypeAdapter(dict[str, object]).validate_json(
            wheel_evidence_path.read_text(encoding="utf-8")
        )
        archive_evidence = TypeAdapter(dict[str, object]).validate_json(
            archive_evidence_path.read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, ValidationError) as error:
        refuse(f"candidate evidence is unreadable: {error}")
    wheel_digest = file_sha256(wheel)
    archive_digest = file_sha256(archive)
    worker_digest = wheel_evidence.get("worker_final_sha256")
    if (
        target not in TRIPLES
        or wheel.name
        != wheel_name(
            str(wheel_evidence.get("worker_version", "")).removeprefix("popcircles "), target
        )
        or archive.name != candidate_name(target)
        or wheel_evidence.get("target") != target
        or wheel_evidence.get("wheel_sha256") != wheel_digest
        or archive_evidence.get("target") != target
        or archive_evidence.get("wheel_sha256") != wheel_digest
        or archive_evidence.get("archive_sha256") != archive_digest
        or not isinstance(worker_digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", worker_digest)
        or wheel_evidence.get("archive_worker_sha256") != worker_digest
        or archive_evidence.get("worker_sha256") != worker_digest
    ):
        refuse(f"wheel and candidate archive evidence disagree for {target}")
    return CandidateTarget(
        target=target,
        wheel=wheel.name,
        wheel_sha256=wheel_digest,
        archive=archive.name,
        archive_sha256=archive_digest,
        worker_sha256=worker_digest,
    )


def require_artifact_inventory(directory: Path, expected: set[str]) -> None:
    actual_paths = list(directory.rglob("*"))
    actual = {path.relative_to(directory).as_posix() for path in actual_paths}
    if (
        directory.is_symlink()
        or not directory.is_dir()
        or any(path.is_symlink() or not (path.is_file() or path.is_dir()) for path in actual_paths)
        or actual != expected
    ):
        refuse(f"smoke artifact inventory mismatch in {directory.name}")


def create_candidate_manifest(inputs: CandidateInputs) -> CandidateManifest:
    identity = inputs.identity
    match = re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", identity.tag)
    if (
        match is None
        or not re.fullmatch(r"[0-9a-f]{40}", identity.commit)
        or identity.run_id is None
        or identity.run_id <= 0
    ):
        refuse("manifest requires a stable release tag, full commit SHA and workflow run ID")
    version = match.group(0)[1:]
    targets: list[CandidateTarget] = []
    for target in TRIPLES:
        wheel_dir = inputs.wheels / f"popcircles-wheel-{target}"
        candidate_dir = inputs.candidates / f"popcircles-standalone-candidate-{target}"
        wheel = wheel_dir / "wheels" / wheel_name(version, target)
        wheel_evidence = wheel_dir / "wheel-evidence" / f"{target}.json"
        archive = candidate_dir / candidate_name(target)
        archive_evidence = candidate_dir / f"popcircles-candidate-{target}.json"
        require_artifact_inventory(
            wheel_dir,
            {
                "wheels",
                f"wheels/{wheel.name}",
                "wheel-evidence",
                f"wheel-evidence/{target}.json",
            },
        )
        require_artifact_inventory(
            candidate_dir, {candidate_name(target), f"popcircles-candidate-{target}.json"}
        )
        if not all(
            path.is_file() and not path.is_symlink()
            for path in (wheel, wheel_evidence, archive, archive_evidence)
        ):
            refuse(f"missing tested wheel or candidate archive for {target}")
        targets.append(
            verify_candidate_target(wheel, wheel_evidence, archive, archive_evidence, target)
        )
    manifest = CandidateManifest(
        schema_version=1,
        run_id=identity.run_id,
        commit=identity.commit,
        version=version,
        targets=targets,
    )
    inputs.directory.mkdir(parents=True, exist_ok=True)
    for target in manifest.targets:
        shutil.copyfile(
            inputs.wheels / f"popcircles-wheel-{target.target}" / "wheels" / target.wheel,
            inputs.directory / target.wheel,
        )
        shutil.copyfile(
            inputs.candidates / f"popcircles-standalone-candidate-{target.target}" / target.archive,
            inputs.directory / target.archive,
        )
    (inputs.directory / MANIFEST).write_text(
        manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    return manifest


class TrustError(Exception):
    pass


class GitObject(BaseModel):
    model_config = ConfigDict(strict=True)
    type: str
    sha: str


class TagRef(BaseModel):
    model_config = ConfigDict(strict=True)
    ref: str
    object: GitObject


class Verification(BaseModel):
    model_config = ConfigDict(strict=True)
    verified: bool
    reason: str
    signature: str
    payload: str


class TagObject(BaseModel):
    model_config = ConfigDict(strict=True)
    sha: str
    tag: str
    object: GitObject
    verification: Verification


class SigningKey(BaseModel):
    model_config = ConfigDict(strict=True)
    key: str


def refuse(message: str) -> Never:
    raise TrustError(message)


def run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — argv only, with validated refs and repository
        args, cwd=cwd, capture_output=True, text=True, check=False
    )


def checked(*args: str, cwd: Path | None = None) -> str:
    result = run(*args, cwd=cwd)
    if result.returncode:
        refuse(f"{args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def api(endpoint: str, *options: str) -> str:
    return checked("gh", "api", endpoint, *options)


def require_absent(repo: str, tag: str) -> None:
    owner, name = repo.split("/")
    query = (
        "query($owner: String!, $name: String!, $tag: String!) {"
        "repository(owner: $owner, name: $name) {"
        "name: nameWithOwner release(tagName: $tag) { id } } }"
    )
    mapping = TypeAdapter(dict[str, object])
    result = mapping.validate_json(
        api(
            "graphql",
            "-f",
            f"query={query}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-f",
            f"tag={tag}",
        )
    )
    if result.get("errors", []) != []:
        refuse("release lookup returned GraphQL errors")
    data = mapping.validate_python(result.get("data"), strict=True)
    repository = mapping.validate_python(data.get("repository"), strict=True)
    if repository.get("name") != repo or "release" not in repository:
        refuse("release lookup did not establish the requested repository's release state")
    if repository["release"] is not None:
        refuse(
            f"release {tag} already exists, including drafts; explicit maintainer cleanup required"
        )


def allowed_signers(directory: Path) -> Path:
    pages = TypeAdapter(list[list[SigningKey]]).validate_json(
        api(f"users/{AUTHORITY}/ssh_signing_keys?per_page=100", "--paginate", "--slurp")
    )
    keys = [key.key for page in pages for key in page]
    if not keys:
        refuse(f"{AUTHORITY} has no SSH signing keys")
    signers = directory / "allowed-signers"
    lines: list[str] = []
    for key in keys:
        if not re.fullmatch(r"[\w@.+-]+ [A-Za-z0-9+/]+={0,3}(?: [^\r\n]*)?", key):
            refuse("malformed SSH signing key")
        public = " ".join(key.split(" ", 2)[:2])
        key_file = directory / "public-key"
        key_file.write_text(f"{public}\n", encoding="utf-8")
        checked("ssh-keygen", "-l", "-f", str(key_file))
        lines.append(f'{AUTHORITY} namespaces="git" {public}\n')
    signers.write_text("".join(lines), encoding="utf-8")
    return signers


def authorize_tag(repo: str, tag: str, commit: str, *, require_absent_release: bool = True) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        refuse("GH_REPO must name owner/repository")
    if not tag.startswith("v") or run("git", "check-ref-format", f"refs/tags/{tag}").returncode:
        refuse("release tag must be a valid v* tag")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        refuse("commit must be a full commit SHA")
    ref_name = f"refs/tags/{tag}"
    ref = TagRef.model_validate_json(api(f"repos/{repo}/git/ref/tags/{quote(tag, safe='')}"))
    if ref.ref != ref_name or ref.object.type != "tag":
        refuse("remote ref must name the requested annotated tag")
    oid = ref.object.sha
    if not re.fullmatch(r"[0-9a-f]{40}", oid):
        refuse("remote tag object has an invalid SHA")
    obj = TagObject.model_validate_json(api(f"repos/{repo}/git/tags/{oid}"))
    if obj.sha != oid or obj.tag != tag or obj.object != GitObject(type="commit", sha=commit):
        refuse("tag must directly name the expected commit with the expected signed name")
    verification = obj.verification
    if (
        not verification.verified
        or verification.reason != "valid"
        or not verification.payload
        or not verification.signature.startswith(SSH_BEGIN)
        or not verification.signature.endswith(SSH_END)
    ):
        refuse("GitHub must verify a valid SSH signature with a nonempty payload")
    with TemporaryDirectory(prefix="release-trust-") as temporary:
        directory = Path(temporary)
        signers = allowed_signers(directory)
        git_dir = directory / "repository"
        checked("git", "init", "--bare", str(git_dir))
        checked("git", "fetch", "--no-tags", f"https://github.com/{repo}.git", oid, cwd=git_dir)
        raw = checked("git", "cat-file", "tag", oid, cwd=git_dir)
        payload, separator, signature = raw.partition(SSH_BEGIN)
        if (
            not separator
            or payload != verification.payload
            or SSH_BEGIN + signature != verification.signature
            or payload.split("\n\n", 1)[0].splitlines()[:3]
            != [f"object {commit}", "type commit", f"tag {tag}"]
        ):
            refuse("fetched tag does not match GitHub's signed payload and signature")
        checked(
            "git",
            "-c",
            "gpg.format=ssh",
            "-c",
            f"gpg.ssh.allowedSignersFile={signers}",
            "-c",
            "gpg.ssh.revocationFile=",
            "-c",
            "gpg.ssh.program=ssh-keygen",
            "verify-tag",
            oid,
            cwd=git_dir,
        )
    if require_absent_release:
        require_absent(repo, tag)


def manifest_files(
    directory: Path,
    manifest: CandidateManifest,
    allow: frozenset[str],
    identity: ReleaseIdentity | None,
) -> dict[str, Path]:
    files = {path.name: path for path in directory.iterdir()}
    require_manifest_identity(manifest, identity)
    expected = {*promoted_payload_names(manifest.version), *allow}
    missing = [name for name in expected if name not in files]
    extra = sorted(set(files) - expected)
    if missing or extra:
        refuse(f"payload inventory mismatch: missing={missing or 'none'} extra={extra or 'none'}")
    for name, path in files.items():
        if path.is_symlink() or not path.is_file():
            refuse(f"payload {name} must be a regular file")
        if path.stat().st_size == 0:
            refuse(f"payload {name} is empty")
    for item in manifest.targets:
        if (
            file_sha256(files[item.wheel]) != item.wheel_sha256
            or file_sha256(files[item.archive]) != item.archive_sha256
        ):
            refuse(f"tested artifact digest mismatch for {item.target}")
    return {name: files[name] for name in promoted_payload_names(manifest.version)}


def require_manifest_identity(
    manifest: CandidateManifest, identity: ReleaseIdentity | None
) -> None:
    if identity is None:
        return
    if identity.tag != f"v{manifest.version}":
        refuse("release candidate manifest version does not match the tag")
    if identity.commit != manifest.commit:
        refuse("release candidate manifest source commit mismatch")
    if identity.run_id is not None and identity.run_id != manifest.run_id:
        refuse("release candidate manifest run does not match the build run")


def read_payloads(
    directory: Path,
    allow: frozenset[str] = frozenset(),
    *,
    identity: ReleaseIdentity | None = None,
) -> dict[str, Path]:
    manifest_path = directory / MANIFEST
    if not manifest_path.is_file():
        refuse(f"payload inventory is missing {MANIFEST}")
    return manifest_files(directory, read_candidate_manifest(manifest_path), allow, identity)


def require_checksums(files: dict[str, Path]) -> None:
    if MANIFEST in files:
        manifest = read_candidate_manifest(files[MANIFEST])
        for item in manifest.targets:
            for name, expected in (
                (item.wheel, item.wheel_sha256),
                (item.archive, item.archive_sha256),
            ):
                if file_sha256(files[name]) != expected:
                    refuse(f"tested artifact digest mismatch for {item.target}: {name}")
        return
    for triple in TRIPLES:
        for suffix in ("", ".tar.gz"):
            payload_name = f"popcircles-{triple}{suffix}"
            checksum_path = files[f"{payload_name}.sha256"]
            digest = hashlib.sha256(files[payload_name].read_bytes()).hexdigest()
            line = checksum_path.read_text(encoding="utf-8").strip()
            if line != digest and line.split(" ", 1)[0].split("\t", 1)[0] != digest:
                refuse(f"checksum mismatch for {payload_name}")


def signer(repo: str) -> str:
    return f"{repo}{SIGNER_SUFFIX}"


def verify_bundle(repo: str, directory: Path, bundle: Path, identity: ReleaseIdentity) -> None:
    manifest = read_candidate_manifest(directory / MANIFEST)
    read_payloads(directory, allow=frozenset({BUNDLE}), identity=identity)
    for name in promoted_payload_names(manifest.version):
        checked(
            "gh",
            "attestation",
            "verify",
            str(directory / name),
            "--repo",
            repo,
            "--signer-workflow",
            signer(repo),
            "--source-ref",
            f"refs/tags/{identity.tag}",
            "--source-digest",
            identity.commit,
            "--bundle",
            str(bundle),
        )


def verify_legacy_assets(
    repo: str, directory: Path, bundle: Path, identity: ReleaseIdentity
) -> None:
    authorize_tag(repo, identity.tag, identity.commit, require_absent_release=False)
    if bundle.name != BUNDLE or bundle.resolve() != (directory / BUNDLE).resolve():
        refuse(f"bundle must be {BUNDLE} in the payload directory")
    files = {path.name: path for path in directory.iterdir()}
    if set(files) != {*legacy_payload_names(), BUNDLE}:
        refuse("legacy release payload inventory mismatch")
    if any(
        path.is_symlink() or not path.is_file() or path.stat().st_size == 0
        for path in files.values()
    ):
        refuse("legacy release payloads must be nonempty regular files")
    require_checksums({name: path for name, path in files.items() if name != BUNDLE})
    for name in legacy_payload_names():
        checked(
            "gh",
            "attestation",
            "verify",
            str(files[name]),
            "--repo",
            repo,
            "--signer-workflow",
            signer(repo),
            "--source-ref",
            f"refs/tags/{identity.tag}",
            "--source-digest",
            identity.commit,
            "--bundle",
            str(bundle),
        )


def verify_assets(repo: str, directory: Path, bundle: Path, identity: ReleaseIdentity) -> None:
    if not bundle.is_file():
        refuse(f"missing bundle {bundle.name}")
    if bundle.name != BUNDLE or bundle.resolve() != (directory / BUNDLE).resolve():
        refuse(f"bundle must be {BUNDLE} in the payload directory")
    files = read_payloads(
        directory,
        allow=frozenset({BUNDLE}),
        identity=identity,
    )
    require_checksums(files)
    verify_bundle(repo, directory, bundle, identity)


def publish(repo: str, directory: Path, bundle: Path, identity: ReleaseIdentity) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        refuse("GH_REPO must name owner/repository")
    if bundle.name != BUNDLE:
        refuse(f"the bundle must be named {BUNDLE}")
    authorize_tag(repo, identity.tag, identity.commit)
    verify_assets(repo, directory, bundle, identity)
    require_absent(repo, identity.tag)
    files = read_payloads(directory, allow=frozenset({BUNDLE}), identity=identity)
    checked(
        "gh",
        "release",
        "create",
        identity.tag,
        "--repo",
        repo,
        "--title",
        identity.tag,
        "--notes",
        "",
        "--draft",
        "--verify-tag",
        *[str(files[name]) for name in files],
        str(bundle),
    )


def main(argv: list[str] | None = None) -> int:  # noqa: C901, PLR0915
    parser = argparse.ArgumentParser(description="Authorize release source and publication")
    commands = parser.add_subparsers(dest="command", required=True)
    tag_parser = commands.add_parser(
        "tag", help="Verify tag authority and refuse an existing release"
    )
    tag_parser.add_argument("--tag", required=True)
    tag_parser.add_argument("--commit", required=True)
    assets_parser = commands.add_parser(
        "assets", help="Validate payloads, with optional provenance"
    )
    assets_parser.add_argument("--directory", required=True)
    assets_parser.add_argument("--bundle")
    assets_parser.add_argument("--tag")
    assets_parser.add_argument("--commit")
    assets_parser.add_argument("--run-id", type=int)
    legacy_parser = commands.add_parser(
        "legacy-assets", help="verify the historical Rust binary and archive inventory"
    )
    legacy_parser.add_argument("--directory", required=True)
    legacy_parser.add_argument("--bundle", required=True)
    legacy_parser.add_argument("--tag", required=True)
    legacy_parser.add_argument("--commit", required=True)
    publish_parser = commands.add_parser(
        "publish", help="Authorize, verify and create a draft release"
    )
    publish_parser.add_argument("--directory", required=True)
    publish_parser.add_argument("--bundle", required=True)
    publish_parser.add_argument("--tag", required=True)
    publish_parser.add_argument("--commit", required=True)
    publish_parser.add_argument("--run-id", type=int)
    manifest_parser = commands.add_parser(
        "manifest", help="bind the exact paired smoke artifacts to the release run"
    )
    manifest_parser.add_argument("--directory", required=True)
    manifest_parser.add_argument("--wheels", required=True)
    manifest_parser.add_argument("--candidates", required=True)
    manifest_parser.add_argument("--tag", required=True)
    manifest_parser.add_argument("--commit", required=True)
    manifest_parser.add_argument("--run-id", required=True, type=int)
    verify_parser = commands.add_parser(
        "verify-candidate", help="rehash the exact wheel and archive after installed smoke"
    )
    verify_parser.add_argument("--target", required=True)
    verify_parser.add_argument("--wheel", required=True)
    verify_parser.add_argument("--wheel-evidence", required=True)
    verify_parser.add_argument("--archive", required=True)
    verify_parser.add_argument("--archive-evidence", required=True)
    args = parser.parse_args(argv)
    repo = os.environ.get("GH_REPO", "")
    try:
        if args.command == "tag":
            authorize_tag(repo, str(args.tag), str(args.commit))
            print(f"authorized {args.tag} at {args.commit}")
        elif args.command == "manifest":
            manifest = create_candidate_manifest(
                CandidateInputs(
                    Path(args.directory),
                    Path(args.wheels),
                    Path(args.candidates),
                    ReleaseIdentity(str(args.tag), str(args.commit), args.run_id),
                )
            )
            print(f"bound {len(manifest.targets)} tested targets to run {manifest.run_id}")
        elif args.command == "verify-candidate":
            target = verify_candidate_target(
                Path(args.wheel),
                Path(args.wheel_evidence),
                Path(args.archive),
                Path(args.archive_evidence),
                str(args.target),
            )
            print(f"verified {target.target}: {target.wheel_sha256} {target.archive_sha256}")
        elif args.command == "assets":
            directory = Path(args.directory)
            if args.bundle or args.tag or args.commit:
                if not (args.bundle and args.tag and args.commit):
                    refuse("--bundle, --tag and --commit are supplied together")
                if Path(args.bundle).name != BUNDLE:
                    refuse(f"the bundle must be named {BUNDLE}")
                verify_assets(
                    repo,
                    directory,
                    Path(args.bundle),
                    ReleaseIdentity(str(args.tag), str(args.commit), args.run_id),
                )
            elif args.run_id is not None:
                refuse("--run-id requires --bundle, --tag and --commit")
            else:
                require_checksums(read_payloads(directory))
            print("payload inventory validated")
        elif args.command == "legacy-assets":
            verify_legacy_assets(
                repo,
                Path(args.directory),
                Path(args.bundle),
                ReleaseIdentity(str(args.tag), str(args.commit)),
            )
            print(f"verified {len(legacy_payload_names())} historical release payloads")
        else:
            publish(
                repo,
                Path(args.directory),
                Path(args.bundle),
                ReleaseIdentity(str(args.tag), str(args.commit), args.run_id),
            )
            print(f"published draft {args.tag}")
    except (TrustError, ValidationError, OSError) as error:
        print(f"release trust refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
