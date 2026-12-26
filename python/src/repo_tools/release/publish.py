import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Never

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from repo_tools.release import smoke, trust

REPOSITORY = "turboBasic/PopCircles"
REPO_ROOT = Path(__file__).resolve().parents[4]
TAG_PATTERN = re.compile(r"v(?P<version>(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\Z")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}\Z")
PUBLIC_KEY_PATTERN = re.compile(
    r"(?:ssh-(?:ed25519|rsa)|ecdsa-sha2-[A-Za-z0-9-]+|"
    r"sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-[A-Za-z0-9-]+@openssh\.com) "
    r"[A-Za-z0-9+/]+={0,3}(?: [^\r\n]*)?\Z"
)
TOOLS = ("cargo", "gh", "git", "mise", "op", "ssh-keygen")
RUN_APPEAR_TIMEOUT_S = 90
RUN_COMPLETION_TIMEOUT_S = 90 * 60
RUN_POLL_INTERVAL_S = 3
SMOKE_PAGE_SIZE = 100


def expected_release_assets(tag: str) -> frozenset[str]:
    match = TAG_PATTERN.fullmatch(tag)
    if match is None:
        refuse("release asset inventory requires a stable release tag")
    return frozenset((*trust.promoted_payload_names(match.group("version")), trust.BUNDLE))


class ReleasePublishError(Exception):
    pass


@dataclass(frozen=True)
class Request:
    tag: str
    commit: str
    notes_file: Path
    verified_email: str
    key_item: str
    signing_agent: Path


class ListedRun(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    database_id: int = Field(alias="databaseId")
    head_branch: str = Field(alias="headBranch")
    head_sha: str = Field(alias="headSha")
    status: str
    conclusion: str | None = None
    url: str


class SmokeRepository(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    full_name: str


class SmokeArtifact(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    name: str


class RecordedSmokeRun(ListedRun):
    model_config = ConfigDict(strict=True, extra="ignore")

    database_id: int = Field(alias="id")
    head_branch: str
    head_sha: str
    url: str = Field(alias="html_url")
    event: str
    path: str
    repository: SmokeRepository
    created_at: str


class WorkflowJob(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    name: str
    status: str
    conclusion: str | None = None
    url: str

    @classmethod
    def from_actions_api(cls, payload: dict[str, object]) -> WorkflowJob:
        return cls.model_validate({**payload, "url": payload.get("html_url")})


class WorkflowRun(ListedRun):
    jobs: list[WorkflowJob]


class ReleaseAsset(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    name: str
    verified_digest: str | None = None


class RemoteReleaseAsset(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    name: str
    digest: str


class DraftRelease(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    database_id: int = Field(alias="databaseId")
    tag_name: str = Field(alias="tagName")
    is_draft: bool = Field(alias="isDraft")
    url: str
    assets: list[ReleaseAsset]


def phase(label: str) -> None:
    # Before each external call, so a 1Password prompt can be attributed to it.
    print(f"{datetime.now().astimezone():%H:%M:%S} {label}", flush=True)


def refuse(message: str) -> Never:
    raise ReleasePublishError(message)


def run(*arguments: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 — argv only, validated tag and repository paths
            arguments, cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False
        )
    except OSError as error:
        refuse(f"could not run {arguments[0]}: {error}")


def checked(*arguments: str) -> str:
    result = run(*arguments)
    if result.returncode:
        refuse(f"{arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def workspace_versions() -> tuple[str, str]:
    phase("preflight workspace metadata")
    metadata = TypeAdapter(dict[str, object]).validate_json(
        checked("cargo", "metadata", "--format-version", "1", "--no-deps")
    )
    packages = TypeAdapter(list[dict[str, object]]).validate_python(
        metadata.get("packages"), strict=True
    )
    versions = [
        package.get("version") for package in packages if package.get("name") == "popcircles-cli"
    ]
    if len(versions) != 1 or not isinstance(versions[0], str):
        refuse("cargo metadata did not identify exactly one popcircles-cli version")
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    python_version = project.get("version")
    if not isinstance(python_version, str):
        refuse("pyproject.toml does not identify exactly one Python project version")
    return versions[0], python_version


def validate_release_versions(rust_version: str, python_version: str, tag: str) -> None:
    if rust_version != python_version:
        refuse(
            f"Cargo version {rust_version} does not match Python project version {python_version}"
        )
    if tag != rust_version:
        refuse(f"tag v{tag} does not match workspace version {rust_version}")


def require_clean_main(stage: str) -> str:
    branch = checked("git", "rev-parse", "--abbrev-ref", "HEAD")
    if branch != "main":
        refuse(f"release source must be checked out on main, found {branch}")
    if checked("git", "status", "--porcelain", "--untracked-files=all"):
        refuse("release source must have a clean working tree")
    commit = checked("git", "rev-parse", "HEAD")
    if not COMMIT_PATTERN.fullmatch(commit):
        refuse("HEAD is not a full commit SHA")
    tracking = checked("git", "rev-parse", "origin/main")
    if commit != tracking:
        refuse(f"main HEAD {commit[:12]} does not match origin/main {tracking[:12]}")
    phase(f"{stage} origin/main lookup")
    remote_sha, separator, remote_ref = checked(
        "git", "ls-remote", "origin", "refs/heads/main"
    ).partition("\t")
    if not separator or remote_ref != "refs/heads/main" or not COMMIT_PATTERN.fullmatch(remote_sha):
        refuse("could not establish the current origin/main commit")
    if commit != remote_sha:
        refuse(f"main HEAD {commit[:12]} does not match current origin/main {remote_sha[:12]}")
    return commit


def require_no_tag(tag: str, stage: str) -> None:
    phase(f"{stage} local and origin tag lookup")
    local = run("git", "show-ref", "--verify", "--quiet", f"refs/tags/{tag}")
    if local.returncode == 0:
        refuse(f"local tag {tag} already exists")
    if local.returncode != 1:
        refuse(f"could not establish local tag state for {tag}: {local.stderr.strip()}")
    remote = checked("git", "ls-remote", "origin", f"refs/tags/{tag}")
    if remote:
        refuse(f"origin tag {tag} already exists")


def require_notes(path: Path) -> Path:
    try:
        resolved = path.expanduser().resolve(strict=True)
        if not resolved.is_file() or not resolved.read_text(encoding="utf-8").strip():
            refuse("release notes file must be a readable nonempty file")
    except (OSError, UnicodeError) as error:
        refuse(f"release notes file is not readable: {error}")
    return resolved


def preflight(tag: str, notes_file: Path, verified_email: str, key_item: str) -> Request:
    match = TAG_PATTERN.fullmatch(tag)
    if match is None:
        refuse("tag must have the form vX.Y.Z with no leading zeroes")
    if (
        not verified_email.strip()
        or "@" not in verified_email
        or any(character.isspace() for character in verified_email)
    ):
        refuse("supply a GitHub-verified tagger email with --verified-email")
    if not key_item.strip() or any(character in key_item for character in "\r\n"):
        refuse("select a 1Password SSH Key item with --key-item")
    notes = require_notes(notes_file)
    missing = [tool for tool in TOOLS if shutil.which(tool) is None]
    if missing:
        refuse(f"required release tools are missing from PATH: {', '.join(missing)}")
    agent = os.environ.get("SSH_AUTH_SOCK")
    if not agent or not Path(agent).is_socket():
        refuse("SSH_AUTH_SOCK must name the configured 1Password signing-agent socket")
    rust_version, python_version = workspace_versions()
    validate_release_versions(rust_version, python_version, match.group("version"))
    commit = require_clean_main("preflight")
    require_no_tag(tag, "preflight")
    phase("preflight GitHub release lookup")
    try:
        trust.require_absent(REPOSITORY, tag)
    except (trust.TrustError, ValidationError, OSError) as error:
        refuse(str(error))
    return Request(tag, commit, notes, verified_email, key_item.strip(), Path(agent))


def public_key(item: str) -> str:
    phase("public-key read")
    result = run("op", "item", "get", item, "--fields", "label=public key")
    if result.returncode:
        refuse(f"1Password could not read the public key field: {result.stderr.strip()}")
    value = result.stdout.strip()
    if not PUBLIC_KEY_PATTERN.fullmatch(value):
        refuse("the selected 1Password item has no valid public key field")
    with NamedTemporaryFile(mode="w", encoding="utf-8", prefix="release-public-key-") as key_file:
        key_file.write(" ".join(value.split(" ", 2)[:2]) + "\n")
        key_file.flush()
        checked("ssh-keygen", "-l", "-f", key_file.name)
    return " ".join(value.split(" ", 2)[:2])


def require_source(request: Request) -> None:
    commit = require_clean_main("source re-check")
    if commit != request.commit:
        refuse(f"main moved during release smoke: expected {request.commit}, found {commit}")
    require_no_tag(request.tag, "source re-check")
    phase("source re-check GitHub release lookup")
    try:
        trust.require_absent(REPOSITORY, request.tag)
    except (trust.TrustError, ValidationError, OSError) as error:
        refuse(str(error))


def create_tag(request: Request, key: str) -> None:
    if not request.signing_agent.is_socket():
        refuse("the configured 1Password signing-agent socket is no longer available")
    env = os.environ.copy()
    env["SSH_AUTH_SOCK"] = str(request.signing_agent)
    env["GIT_COMMITTER_EMAIL"] = request.verified_email
    phase("tag signing")
    result = run(
        "git",
        "-c",
        "gpg.format=ssh",
        "-c",
        f"user.signingkey=key::{key}",
        "-c",
        f"user.email={request.verified_email}",
        "tag",
        "-s",
        "-m",
        f"Release {request.tag}",
        request.tag,
        request.commit,
        env=env,
    )
    if result.returncode:
        refuse(f"could not create signed tag {request.tag}: {result.stderr.strip()}")
    object_type = checked("git", "cat-file", "-t", f"refs/tags/{request.tag}")
    tagged_commit = checked("git", "rev-parse", f"refs/tags/{request.tag}^{{}}")
    if object_type != "tag" or tagged_commit != request.commit:
        refuse(f"created tag {request.tag} is not an annotated tag for {request.commit}")


def push_tag(request: Request) -> None:
    phase("tag push")
    result = run("git", "push", "origin", f"refs/tags/{request.tag}")
    warning_lines = [line for line in result.stderr.splitlines() if "bypass" in line.lower()]
    for line in warning_lines:
        print(f"GitHub tag ruleset bypass warning: {line}", file=sys.stderr)
    if result.returncode:
        refuse(
            f"push of {request.tag} was rejected; local tag left untouched: {result.stderr.strip()}"
        )


def matching_release_runs(tag: str) -> list[ListedRun]:
    result = run(
        "gh",
        "run",
        "list",
        "--repo",
        REPOSITORY,
        "--workflow",
        "release.yml",
        "--event",
        "push",
        "--branch",
        tag,
        "--limit",
        "100",
        "--json",
        "databaseId,headBranch,headSha,status,conclusion,url",
    )
    if result.returncode:
        refuse(f"release workflow lookup failed: {result.stderr.strip()}")
    try:
        runs = TypeAdapter(list[ListedRun]).validate_json(result.stdout)
    except ValidationError as error:
        refuse(f"release workflow lookup returned malformed data: {error}")
    if any(item.head_branch != tag for item in runs):
        refuse(f"release workflow lookup returned a run for a different tag than {tag}")
    return runs


def find_release_run(tag: str, commit: str) -> ListedRun:
    deadline = time.monotonic() + RUN_APPEAR_TIMEOUT_S
    while True:
        runs = matching_release_runs(tag)
        if len(runs) > 1:
            refuse(f"multiple release workflow runs found for {tag}; inspect them manually")
        if runs:
            candidate = runs[0]
            if candidate.head_sha != commit:
                refuse(
                    f"release workflow run {candidate.url} names {candidate.head_sha}, "
                    f"expected {commit}; if a deleted tag of the same name left it behind, "
                    "delete that run with `gh run delete` before retrying"
                )
            return candidate
        if time.monotonic() >= deadline:
            refuse(f"no release workflow run for {tag} appeared within {RUN_APPEAR_TIMEOUT_S}s")
        time.sleep(RUN_POLL_INTERVAL_S)


def required_target_jobs(jobs: list[WorkflowJob]) -> dict[str, list[WorkflowJob]]:
    return {
        f"{triple} release target": [
            job
            for job in jobs
            if job.name.strip().casefold() == f"build / release target ({triple})"
        ]
        for triple in trust.TRIPLES
    }


def required_jobs(jobs: list[WorkflowJob]) -> dict[str, list[WorkflowJob]]:
    found = {
        name: [job for job in jobs if job.name.strip().casefold() == name]
        for name in ("authorize", "gate", "attest", "publish")
    }
    return found | required_target_jobs(jobs)


def recorded_smoke_candidates(commit: str, page: int) -> list[RecordedSmokeRun]:
    result = run(
        "gh",
        "api",
        f"repos/{REPOSITORY}/actions/workflows/release-smoke.yml/runs?branch=main&event=workflow_dispatch&head_sha={commit}&per_page={SMOKE_PAGE_SIZE}&page={page}",
    )
    if result.returncode:
        refuse(f"recorded smoke lookup failed on page {page}: {result.stderr.strip()}")
    try:
        payload = TypeAdapter(dict[str, object]).validate_json(result.stdout)
        runs = TypeAdapter(list[RecordedSmokeRun]).validate_python(payload.get("workflow_runs"))
    except ValidationError as error:
        refuse(f"recorded smoke lookup page {page} returned malformed data: {error}")
    return runs


def recorded_smoke_run(commit: str) -> RecordedSmokeRun:
    if not COMMIT_PATTERN.fullmatch(commit):
        refuse("recorded smoke lookup requires a full commit SHA")
    page = 1
    while True:
        candidates = recorded_smoke_candidates(commit, page)
        candidates.sort(key=lambda item: (item.created_at, item.database_id), reverse=True)
        for candidate in candidates:
            if (
                candidate.repository.full_name != REPOSITORY
                or candidate.path != ".github/workflows/release-smoke.yml"
                or candidate.head_branch != "main"
                or candidate.event != "workflow_dispatch"
                or candidate.head_sha != commit
                or candidate.status != "completed"
                or candidate.conclusion != "success"
            ):
                continue
            jobs = recorded_smoke_jobs(candidate.database_id)
            targets = required_target_jobs(jobs)
            invalid = [
                name
                for name, matches in targets.items()
                if len(matches) != 1
                or matches[0].status != "completed"
                or matches[0].conclusion != "success"
            ]
            if invalid:
                continue
            names = recorded_smoke_artifacts(candidate.database_id)
            if set(smoke.ARTIFACTS) <= names:
                return candidate
        if len(candidates) < SMOKE_PAGE_SIZE:
            break
        page += 1
    refuse("no successful recorded smoke for this commit; run `mise run release:smoke --ref main`")


def recorded_smoke_jobs(run_id: int) -> list[WorkflowJob]:
    jobs: list[WorkflowJob] = []
    page = 1
    while True:
        result = run(
            "gh",
            "api",
            f"repos/{REPOSITORY}/actions/runs/{run_id}/jobs?per_page={SMOKE_PAGE_SIZE}&page={page}",
        )
        if result.returncode:
            refuse(f"could not read jobs for recorded smoke run {run_id}: {result.stderr.strip()}")
        try:
            payload = TypeAdapter(dict[str, object]).validate_json(result.stdout)
            rows = TypeAdapter(list[dict[str, object]]).validate_python(
                payload.get("jobs"), strict=True
            )
            jobs.extend(WorkflowJob.from_actions_api(row) for row in rows)
        except ValidationError as error:
            refuse(f"recorded smoke run {run_id} returned malformed jobs: {error}")
        if len(rows) < SMOKE_PAGE_SIZE:
            return jobs
        page += 1


def recorded_smoke_artifacts(run_id: int) -> set[str]:
    names: set[str] = set()
    page = 1
    while True:
        result = run(
            "gh",
            "api",
            f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page={SMOKE_PAGE_SIZE}&page={page}",
        )
        if result.returncode:
            refuse(
                f"could not read artifacts for recorded smoke run {run_id}: {result.stderr.strip()}"
            )
        try:
            payload = TypeAdapter(dict[str, object]).validate_json(result.stdout)
            rows = TypeAdapter(list[SmokeArtifact]).validate_python(payload.get("artifacts"))
        except ValidationError as error:
            refuse(f"recorded smoke run {run_id} returned malformed artifacts: {error}")
        names.update(artifact.name for artifact in rows)
        if len(rows) < SMOKE_PAGE_SIZE:
            return names
        page += 1


def verify_workflow_jobs(jobs: list[WorkflowJob]) -> None:
    required = required_jobs(jobs)
    missing = [name for name, matches in required.items() if not matches]
    ambiguous = [name for name, matches in required.items() if len(matches) > 1]
    if missing or ambiguous:
        refuse(
            f"release workflow required jobs are missing={missing or 'none'} "
            f"ambiguous={ambiguous or 'none'}"
        )
    failures = [
        f"{name}: {job.conclusion or job.status} ({job.url})"
        for name, matches in required.items()
        for job in matches
        if job.status != "completed" or job.conclusion != "success"
    ]
    if failures:
        refuse(f"release workflow required jobs did not all succeed: {'; '.join(failures)}")


def view_release_run(run_id: int) -> WorkflowRun:
    result = run(
        "gh",
        "run",
        "view",
        str(run_id),
        "--repo",
        REPOSITORY,
        "--json",
        "databaseId,headBranch,headSha,status,conclusion,jobs,url",
    )
    if result.returncode:
        refuse(f"could not read release workflow run {run_id}: {result.stderr.strip()}")
    try:
        return WorkflowRun.model_validate_json(result.stdout)
    except ValidationError as error:
        refuse(f"release workflow run {run_id} returned malformed data: {error}")


def wait_for_release_run(tag: str, commit: str) -> WorkflowRun:
    listed = find_release_run(tag, commit)
    deadline = time.monotonic() + RUN_COMPLETION_TIMEOUT_S
    while True:
        current = view_release_run(listed.database_id)
        if (
            current.database_id != listed.database_id
            or current.head_branch != tag
            or current.head_sha != commit
            or current.url != listed.url
        ):
            refuse(f"release workflow run {listed.url} changed identity while polling")
        required = required_jobs(current.jobs)
        for name, matches in required.items():
            for job in matches:
                # gh reports "" for a job that has not concluded
                if job.conclusion and job.conclusion != "success":
                    refuse(
                        f"release workflow required job {name} concluded "
                        f"{job.conclusion}: {job.url}"
                    )
        if current.status == "completed":
            if current.conclusion != "success":
                refuse(
                    f"release workflow run {current.url} concluded "
                    f"{current.conclusion or 'without a conclusion'}"
                )
            verify_workflow_jobs(current.jobs)
            return current
        if current.status not in {"queued", "in_progress", "requested", "waiting", "pending"}:
            refuse(f"release workflow run {current.url} has unknown status {current.status}")
        if time.monotonic() >= deadline:
            refuse(
                f"release workflow run {current.url} did not complete "
                f"within {RUN_COMPLETION_TIMEOUT_S}s"
            )
        time.sleep(RUN_POLL_INTERVAL_S)


def read_draft_release(tag: str) -> DraftRelease:
    result = run(
        "gh",
        "release",
        "view",
        tag,
        "--repo",
        REPOSITORY,
        "--json",
        "databaseId,tagName,isDraft,url,assets",
    )
    if result.returncode:
        refuse(f"could not read draft release {tag}: {result.stderr.strip()}")
    try:
        release = DraftRelease.model_validate_json(result.stdout)
    except ValidationError as error:
        refuse(f"draft release {tag} returned malformed data: {error}")
    if release.tag_name != tag:
        refuse(f"draft release has tag {release.tag_name}, expected {tag}")
    if not release.is_draft:
        refuse(f"release {release.url} is already published; expected a draft")
    names = [asset.name for asset in release.assets]
    expected = expected_release_assets(tag)
    missing = sorted(expected - set(names))
    extra = sorted(set(names) - expected)
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if missing or extra or duplicates:
        refuse(
            f"draft asset inventory mismatch: missing={missing or 'none'} "
            f"extra={extra or 'none'} duplicates={duplicates or 'none'}"
        )
    return release


def verify_draft_assets(
    tag: str, commit: str, directory: Path, run_id: int | None = None
) -> DraftRelease:
    if not directory.is_dir() or any(directory.iterdir()):
        refuse("release asset download directory must be a fresh empty directory")
    release = read_draft_release(tag)
    result = run(
        "gh",
        "release",
        "download",
        tag,
        "--repo",
        REPOSITORY,
        "--dir",
        str(directory),
    )
    if result.returncode:
        refuse(f"could not download draft assets for {tag}: {result.stderr.strip()}")
    downloaded = list(directory.iterdir())
    names = [path.name for path in downloaded]
    expected = expected_release_assets(tag)
    missing = sorted(expected - set(names))
    extra = sorted(set(names) - expected)
    invalid = sorted(path.name for path in downloaded if path.is_symlink() or not path.is_file())
    if missing or extra or invalid:
        refuse(
            f"downloaded asset inventory mismatch: missing={missing or 'none'} "
            f"extra={extra or 'none'} invalid={invalid or 'none'}"
        )
    env = os.environ.copy()
    env["GH_REPO"] = REPOSITORY
    trust_args = [
        "assets",
        "--directory",
        str(directory),
        "--bundle",
        str(directory / trust.BUNDLE),
        "--tag",
        tag,
        "--commit",
        commit,
    ]
    if run_id is not None:
        trust_args.extend(["--run-id", str(run_id)])
    result = run(
        "mise",
        "run",
        "release:trust",
        "--",
        *trust_args,
        env=env,
    )
    if result.returncode:
        refuse(f"release assets for {tag} failed trust verification: {result.stderr.strip()}")
    verified_assets = [
        asset.model_copy(update={"verified_digest": _sha256(directory / asset.name)})
        for asset in release.assets
    ]
    return release.model_copy(update={"assets": verified_assets})


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as asset_file:
            for block in iter(lambda: asset_file.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as error:
        refuse(f"could not hash verified release asset {path.name}: {error}")
    return f"sha256:{digest.hexdigest()}"


def read_remote_asset_digests(release_id: int) -> dict[str, str]:
    result = run(
        "gh",
        "api",
        f"repos/{REPOSITORY}/releases/{release_id}/assets",
        "--paginate",
        "--slurp",
    )
    if result.returncode:
        refuse(f"could not read remote release asset digests: {result.stderr.strip()}")
    try:
        pages = TypeAdapter(list[list[RemoteReleaseAsset]]).validate_json(result.stdout)
    except ValidationError as error:
        refuse(f"remote release assets returned malformed data: {error}")
    assets = [asset for page in pages for asset in page]
    digests = {asset.name: asset.digest for asset in assets}
    if len(digests) != len(assets) or any(
        not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) for digest in digests.values()
    ):
        refuse("remote release assets have duplicate names or missing SHA-256 digests")
    return digests


def notes_content(path: Path) -> str:
    try:
        notes = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        refuse(f"release notes file is no longer readable: {error}")
    if not notes.strip():
        refuse("release notes file is empty")
    return notes


def require_verified_draft_unchanged(tag: str, verified: DraftRelease) -> DraftRelease:
    current = read_draft_release(tag)
    if current.database_id != verified.database_id:
        refuse("draft release changed while awaiting confirmation")
    if {asset.name for asset in current.assets} != {asset.name for asset in verified.assets}:
        refuse("draft asset inventory changed while awaiting confirmation")
    digests = {asset.name: asset.verified_digest for asset in verified.assets}
    if any(digest is None for digest in digests.values()):
        refuse("verified asset digests are unavailable; refusing to publish")
    if read_remote_asset_digests(current.database_id) != digests:
        refuse("draft asset contents changed while awaiting confirmation")
    return current


def promote_verified_draft(
    request: Request, workflow_run: WorkflowRun, release: DraftRelease
) -> bool:
    notes = notes_content(request.notes_file)
    print(f"Release tag: {request.tag}")
    print(f"Source commit: {request.commit}")
    print(f"Verified workflow: {workflow_run.url}")
    print(f"Draft release: {release.url}")
    print("Verified assets:")
    for name in sorted(expected_release_assets(request.tag)):
        print(f"  {name}")
    print("Release notes:")
    print(notes, end="" if notes.endswith("\n") else "\n")
    if not sys.stdin.isatty():
        refuse("interactive terminal required to publish the verified draft")
    try:
        answer = input("Publish this verified release? [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().casefold() not in {"y", "yes"}:
        print("publication cancelled; the draft remains unchanged")
        return False
    require_verified_draft_unchanged(request.tag, release)
    if notes_content(request.notes_file) != notes:
        refuse("release notes changed while awaiting confirmation")
    result = run(
        "gh",
        "release",
        "edit",
        request.tag,
        "--repo",
        REPOSITORY,
        "--draft=false",
        "--notes-file",
        str(request.notes_file),
    )
    if result.returncode:
        refuse(
            f"could not confirm publication of {request.tag}; inspect GitHub before retrying: "
            f"{result.stderr.strip()}"
        )
    print(f"published verified release {request.tag}")
    return True


def execute(request: Request) -> WorkflowRun:
    phase("recorded release smoke lookup")
    smoke_run = recorded_smoke_run(request.commit)
    print(f"verified recorded release smoke {smoke_run.url}")
    require_source(request)
    key = public_key(request.key_item)
    create_tag(request, key)
    push_tag(request)
    phase("waiting for release workflow")
    return wait_for_release_run(request.tag, request.commit)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create and publish a verified signed release")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--notes-file", type=Path, required=True)
    parser.add_argument("--verified-email", required=True)
    parser.add_argument("--key-item", required=True)
    args = parser.parse_args(argv)
    try:
        request = preflight(args.tag, args.notes_file, args.verified_email, args.key_item)
        print(f"release preflight passed for {request.tag} at {request.commit}")
        workflow_run = execute(request)
        with TemporaryDirectory(prefix="release-publish-") as temporary:
            release = verify_draft_assets(
                request.tag, request.commit, Path(temporary), workflow_run.database_id
            )
            print(f"pushed signed tag {request.tag} at {request.commit}")
            print(f"verified release workflow {workflow_run.url}")
            print(f"verified draft release {release.url} with {len(release.assets)} assets")
            promote_verified_draft(request, workflow_run, release)
    except (ReleasePublishError, ValidationError) as error:
        print(f"release publish refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
