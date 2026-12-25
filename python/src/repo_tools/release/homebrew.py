import argparse
import re
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Never

from pydantic import TypeAdapter, ValidationError

from repo_tools.release import trust

REPOSITORY = "turboBasic/PopCircles"
GITHUB_URL = f"https://github.com/{REPOSITORY}"
TAG_PATTERN = re.compile(r"v(?P<version>(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\Z")
CHECKSUM_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}\Z")


class HomebrewUpdateError(Exception):
    pass


def refuse(message: str) -> Never:
    raise HomebrewUpdateError(message)


def run(*arguments: str) -> str:
    result = subprocess.run(  # noqa: S603 — fixed commands with validated tag arguments
        arguments, capture_output=True, text=True, check=False
    )
    if result.returncode:
        refuse(f"{arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def require_published_release(tag: str) -> None:
    metadata = TypeAdapter(dict[str, object]).validate_json(
        run("gh", "release", "view", tag, "--repo", REPOSITORY, "--json", "tagName,isDraft")
    )
    if metadata.get("tagName") != tag or metadata.get("isDraft") is not False:
        refuse(f"release {tag} is absent, mismatched, or still a draft")


def source_commit(tag: str) -> str:
    remote = run(
        "git",
        "ls-remote",
        f"https://github.com/{REPOSITORY}.git",
        f"refs/tags/{tag}",
        f"refs/tags/{tag}^{{}}",
    )
    refs: dict[str, str] = {}
    for line in remote.splitlines():
        if "\t" not in line:
            refuse(f"git returned a malformed ref for tag {tag}")
        parts = line.split("\t", 1)
        refs[parts[1]] = parts[0]
    commit = refs.get(f"refs/tags/{tag}^{{}}", "")
    if not COMMIT_PATTERN.fullmatch(commit):
        refuse(f"tag {tag} is missing or is not an annotated tag")
    return commit


def checksum(directory: Path, target: str) -> str:
    manifest = trust.read_candidate_manifest(directory / trust.MANIFEST)
    item = next((entry for entry in manifest.targets if entry.target == target), None)
    digest = item.archive_sha256 if item is not None else ""
    if not CHECKSUM_PATTERN.fullmatch(digest):
        refuse(f"malformed candidate archive digest for {target}")
    return digest


def formula(version: str, mac_checksum: str, linux_checksum: str) -> str:
    return f"""class Popcircles < Formula
  desc "Population search and circle maps for PopCircles"
  homepage "https://github.com/turboBasic/PopCircles"
  license "MIT"

  on_macos do
    on_arm do
      url "{GITHUB_URL}/releases/download/v{version}/" +
        "popcircles-candidate-aarch64-apple-darwin.tar.gz"
      sha256 "{mac_checksum}"
    end
  end

  on_linux do
    on_intel do
      url "{GITHUB_URL}/releases/download/v{version}/" +
        "popcircles-candidate-x86_64-unknown-linux-gnu.tar.gz"
      sha256 "{linux_checksum}"
    end
  end

  preserve_rpath

  def install
    prefix.install Dir["*"]
  end

  test do
    assert_match version.to_s, shell_output("#{{bin}}/popcircles --version")
    assert_predicate prefix/"libexec/python/bin/python3.14", :executable?
    assert_predicate prefix/"share/popcircles/data/registry.toml", :file?
  end
end
"""


def tap_formula(tap: Path) -> Path:
    if tap.is_symlink() or not tap.is_dir() or not (tap / ".git").exists():
        refuse("--tap must name a local Git checkout")
    formula_directory = tap / "Formula"
    formula_path = formula_directory / "popcircles.rb"
    if (
        formula_directory.is_symlink()
        or not formula_directory.is_dir()
        or formula_path.is_symlink()
    ):
        refuse("--tap must contain a real Formula directory and a regular formula path")
    return formula_path


def write_formula(path: Path, contents: str) -> None:
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".popcircles-", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(contents)
        temporary_path.chmod(0o644)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def stage_formula(tag: str, tap: Path) -> Path:
    match = TAG_PATTERN.fullmatch(tag)
    if match is None:
        refuse("--tag must be a stable vMAJOR.MINOR.PATCH release tag")
    formula_path = tap_formula(tap)
    version = match.group("version")
    require_published_release(tag)
    commit = source_commit(tag)
    with TemporaryDirectory(prefix="popcircles-homebrew-") as temporary:
        directory = Path(temporary)
        run("gh", "release", "download", tag, "--repo", REPOSITORY, "--dir", str(directory))
        trust.authorize_tag(REPOSITORY, tag, commit, require_absent_release=False)
        trust.verify_assets(
            REPOSITORY,
            directory,
            directory / trust.BUNDLE,
            trust.ReleaseIdentity(tag, commit),
        )
        mac_checksum = checksum(directory, trust.TRIPLES[0])
        linux_checksum = checksum(directory, trust.TRIPLES[1])
    write_formula(formula_path, formula(version, mac_checksum, linux_checksum))
    return formula_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Stage a formula from a verified published release"
    )
    parser.add_argument("--tag", required=True)
    parser.add_argument("--tap", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        path = stage_formula(str(args.tag), args.tap)
    except (HomebrewUpdateError, trust.TrustError, ValidationError, OSError) as error:
        print(f"Homebrew formula update refused: {error}", file=sys.stderr)
        return 1
    print(f"staged {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
