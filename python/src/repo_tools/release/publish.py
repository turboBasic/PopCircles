import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from pydantic import TypeAdapter, ValidationError

from repo_tools.release import trust

REPOSITORY = "turboBasic/PopCircles"
REPO_ROOT = Path(__file__).resolve().parents[4]
TAG_PATTERN = re.compile(r"v(?P<version>(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\Z")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}\Z")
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


def refuse(message: str) -> Never:
    raise ReleasePublishError(message)


def run(*arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 — argv only, validated tag and repository paths
            arguments, cwd=REPO_ROOT, capture_output=True, text=True, check=False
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
    remote = checked("git", "rev-parse", "origin/main")
    if commit != remote:
        refuse(f"main HEAD {commit[:12]} does not match origin/main {remote[:12]}")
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
    return Request(tag, commit, notes, verified_email, key_item.strip())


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
    except (ReleasePublishError, ValidationError) as error:
        print(f"release publish refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
