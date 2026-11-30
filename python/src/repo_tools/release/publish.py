import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Never

from pydantic import TypeAdapter, ValidationError

from repo_tools.release import trust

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


def workspace_version() -> str:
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
    return versions[0]


def require_clean_main() -> str:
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
    remote_sha, separator, remote_ref = checked(
        "git", "ls-remote", "origin", "refs/heads/main"
    ).partition("\t")
    if not separator or remote_ref != "refs/heads/main" or not COMMIT_PATTERN.fullmatch(remote_sha):
        refuse("could not establish the current origin/main commit")
    if commit != remote_sha:
        refuse(f"main HEAD {commit[:12]} does not match current origin/main {remote_sha[:12]}")
    return commit


def require_no_tag(tag: str) -> None:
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
    version = workspace_version()
    if match.group("version") != version:
        refuse(f"tag {tag} does not match workspace version {version}")
    commit = require_clean_main()
    require_no_tag(tag)
    try:
        trust.require_absent(REPOSITORY, tag)
    except (trust.TrustError, ValidationError, OSError) as error:
        refuse(str(error))
    return Request(tag, commit, notes, verified_email, key_item.strip(), Path(agent))


def public_key(item: str) -> str:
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
    commit = require_clean_main()
    if commit != request.commit:
        refuse(f"main moved during release smoke: expected {request.commit}, found {commit}")
    require_no_tag(request.tag)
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
    result = run("git", "push", "origin", f"refs/tags/{request.tag}")
    warning_lines = [line for line in result.stderr.splitlines() if "bypass" in line.lower()]
    for line in warning_lines:
        print(f"GitHub tag ruleset bypass warning: {line}", file=sys.stderr)
    if result.returncode:
        refuse(
            f"push of {request.tag} was rejected; local tag left untouched: {result.stderr.strip()}"
        )


def execute(request: Request) -> None:
    smoke = run("mise", "run", "release:smoke")
    if smoke.returncode:
        refuse(f"release smoke failed; no tag was created: {smoke.stderr.strip()}")
    require_source(request)
    key = public_key(request.key_item)
    create_tag(request, key)
    push_tag(request)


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
        execute(request)
        print(f"pushed signed tag {request.tag} at {request.commit}")
    except (ReleasePublishError, ValidationError) as error:
        print(f"release publish refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
