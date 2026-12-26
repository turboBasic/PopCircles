# Contributing

## Setup

Everything is pinned in `mise.toml`; nothing is installed globally.

```sh
mise trust          # first time in a fresh clone
mise run setup      # toolchains, dependencies, git hooks
```

## The loop

```sh
mise run fmt        # format
mise run lint       # lint
mise run typecheck  # type-check
mise run test       # test
mise run ci         # all of the above — what CI runs
mise run build      # the release binary, at build/target/release/popcircles
```

Deselected from `test` and `ci`, because each needs the raster, time, or both — `mise.toml`'s comment on
each says which:

```sh
mise run test:validate      # the real raster, end to end, against the published result
mise run test:python-raster # the registry's fetched rows against the files on disk
mise run bench              # kernel construction and circle evaluation
mise run bench:table        # the table build — writes 7.5 GB, which is why it is separate
```

A benchmark asserts nothing and no gate compares it against a baseline, so its figures are read rather
than checked, and a figure worth keeping belongs to the issue or the PR that measured it.

Each task's description in `mise.toml` names what it actually runs; `mise run ci` is the check to
run before opening a PR. Hooks run through
[prek](https://github.com/j178/prek), not pre-commit; the config keeps pre-commit's filename and
format because prek reads it.

## Questions and ideas

Use [Discussions](https://github.com/turboBasic/PopCircles/discussions) for usage questions,
feedback on results, and ideas that are still being explored. Open an [issue](https://github.com/turboBasic/PopCircles/issues)
for a reproducible bug or work ready to be scoped; link the discussion when an idea moves into an issue.
Use a pull request to discuss a proposed code change.

## Data

Input datasets live in [`data/`](data/README.md), described for a machine in
[`data/registry.toml`](data/registry.toml) and for a person in [`data/README.md`](data/README.md). A
large one is published rather than carried, so a clone is cheap and fetching is a separate step:

```sh
mise run data:get   # fetch every registered dataset not already here, and verify it
```

`data:get` needs no account anywhere: it reads the registry, verifies each file against the recorded
checksum before putting it in place, and prints the attribution each licence requires
([`data/README.md`](data/README.md#getting-it)).

A new input dataset goes in `data/<kind>/` with a registry entry. Never make a test depend on raster
content: a CI checkout has none.

### Publishing a dataset

A dataset too large to carry in the repository is published as an asset on a **data-only tag**. Cutting
one is rare enough that its body is written from this list rather than from whatever the person cutting
it remembered.

The tag and its assets:

1. Name it `data-vN`. It must **not** match `v*`, which is what `.github/workflows/release.yml` triggers
   on — a data tag matching that pattern publishes a binary release nobody asked for.
2. Name each asset for the dataset's key plus its extension, so the asset, the file on disk and the
   registry row are one string. Attach the `.sha256` beside it.

The body is read by someone who has never seen this repository, and the asset's name is this project's
own description rather than the publisher's, so it lets them assume nothing. Each item names where its
text already exists, and items 1 and 3 to 6 all come from the dataset's own heading in
[`data/README.md`](data/README.md), which is named for its key:

1. **What the file is** — its nodata sentinel, from the dataset's row in
   [`data/registry.toml`](data/registry.toml); its extent and pixel type from that heading, which is
   where those two are recorded.
2. **Its grid** — dimensions and cell size, from the registry row.
3. **Which variant**, where a dataset is published in several that differ in values — the sentence naming
   the variant and the figure that distinguishes it. The asset's name will not carry it and the numbers
   change, so the body is the only place a fetcher can learn it.
4. **Provenance** — the format, the published name, the publisher and the DOI or tag identifying it.
5. **The licence** and its URL.
6. **The citation** verbatim, where the licence requires one. A fetcher acquires the obligation with the
   bytes, so it travels with them.
7. **The `sha256` and `bytes`**, from the row, so the download can be verified by hand and not only by
   `mise run data:get`.

A figure the body needs and no row holds is a finding, not something to measure into the release notes:
measure it into [`data/registry.toml`](data/registry.toml) where a machine reads it, or into
[`data/README.md`](data/README.md) where a person does, then quote it.

### Verifying a published dataset

`mise run data:get` verifies what it fetches against the registry, so this is not that. It is the other
route: obtaining an **independent** copy from the publisher, which is what makes the recorded `sha256`
something more than a record of one download. Nobody needs it to work on this repository; someone
checking that a republished asset is what it claims does.

For the population raster it needs a free [NASA Earthdata Login][urs-new], because the archive is
behind URS OAuth and answers an anonymous request with a 401 and a redirect rather than the file. A
browser download from the [dataset's granules in Earthdata Search][gpw-search] is simplest — pick the
2020, 30 arc-second GeoTIFF granule. For `curl` or `wget`, NASA documents the [cookie and netrc
setup][urs-curl] the redirect needs.

The granule is a ~405 MB zip. Extract just the raster and rename it to what the registry expects:

```sh
unzip -j <granule>.zip '*.tif' -d data/population/
mv data/population/gpw_v4_population_count_*_2020_30_sec.tif \
   data/population/population-count-2020-30arcsec.tif
shasum -a 256 data/population/population-count-2020-30arcsec.tif
```

The zip carries one `.tif` per year, so the glob is what selects 2020 rather than an assumption about
the name inside.

**Check the last line against the `sha256` in [`data/registry.toml`](data/registry.toml)**, which holds
it and the `bytes` beside it. A match means the copy every figure was measured from is the copy the
archive serves. A mismatch is a finding rather than a broken download: it means the two differ, and the
registry — measured from ours — is what would then need re-measuring. Say so rather than working around
it. [`data/README.md`](data/README.md) is where the provenance that identifies the dataset lives.

[gpw-search]: https://search.earthdata.nasa.gov/search/granules?p=C3540909447-ESDIS
[urs-curl]: https://urs.earthdata.nasa.gov/documentation/for_users/data_access/curl_and_wget
[urs-new]: https://urs.earthdata.nasa.gov/users/new

## Sending a change

- Conventional Commits, commitizen's default types. The PR title follows the same format; the
  commit-msg hook enforces it locally and CI checks both the title and the commits.
- Branch off `main`; do not push to `main` directly. The ruleset refuses it, and the one exception is the
  repository owner, whose `Repository admin` role bypasses the required checks — used for changes that
  touch no code, with the `guard-direct-push` hook running `mise run ci` in their place.
- Rebase, never merge. `main` rejects a merge commit, and PRs land squashed or rebased; when your
  branch falls behind, `git rebase main` rather than merging it in. `mise run setup` also points this
  clone at the same rule, so an accidental `git pull` fails early instead of after a push.
- **Do not port code from the upstream C++ project.** It carries no licence. Implementations
  written from a description of the algorithm are welcome; transliterations are not.
- Documentation moves with the change. Stale framing is a defect, not a follow-up.

## Asking the agent

Comment `/agent <what you want done>` **on an issue**. A bare `/agent` takes the issue's own body as the
instruction. On a pull request it does not do the useful thing — it would branch from `main` rather than
from that pull request's head and open a second, unrelated one — so it is an issue or nothing until
something resolves the head ref. The agent works on a branch, runs `mise run ci`, and opens a **draft**
pull request whose body reports whether that gate passed — read that line before the diff, because a red gate
there is the agent saying so rather than hiding it. It cannot push to `main`, and its pull request needs
the same three green checks as anyone else's.

Two things to know before using it:

- **Only the repository owner can.** A `/agent` comment from anyone else starts nothing and says nothing —
  there is no reply, deliberately. The run would hold a metered API key and a write-scoped token, which is
  not a combination a public repository hands to whoever asks.
- **Every run spends real money**, billed per token rather than by subscription
  ([ADR 0010](docs/decisions/0010-automation-brings-its-own-provider.md)). The cost follows what the agent
  chooses to read, not the length of what you asked, so a vague instruction over a large tree is the
  expensive shape. Nothing in this repository caps it; a ceiling belongs on the provider's side.

`.github/workflows/agent-run.yml` declares the `model` input and its default, and can also be run on its
own with `gh workflow run agent-run.yml -f instruction='…'` when there is no issue to comment on.

## Releasing

A release is a signed tag and a target-matched set of native wheels and standalone archives from one
workspace version. The signed-tag build smoke-tests the exact wheel and standalone archive files before
promotion.

The initial targets and their verified floors are:

| Target triple | Verified platform floor | Standalone archive | Wheel platform |
| --- | --- | --- | --- |
| `aarch64-apple-darwin` | Apple Silicon macOS 15 | `popcircles-candidate-aarch64-apple-darwin.tar.gz` | `macosx_15_0_arm64` |
| `x86_64-unknown-linux-gnu` | x86-64 Ubuntu 24.04, glibc 2.39 | `popcircles-candidate-x86_64-unknown-linux-gnu.tar.gz` | `manylinux_2_28_x86_64` |

Each standalone archive expands to `bin/popcircles`, its Python runtime under `libexec/python/`,
and `share/popcircles/data/` containing only the registry, configuration, presentation settings, and
committed coastline. Fetched rasters, prepared tables, caches, and user outputs stay outside the
installation prefix. The native smoke extracts each archive under a relocated path with spaces, denies
network access, and exercises installed search and map rendering; the macOS leg also runs Homebrew install
and formula test against that exact archive.

The `v*` release and `data-v*` dataset tag namespaces are protected: creating, retargeting or deleting
one requires the Repository Admin bypass. Future users granted that role inherit the same permission.
The ruleset does not replace the signed-tag authorization below; release tags must still be signed by
a trusted `turboBasic` SSH signing key.

```sh
mise run release:smoke  # both build legs on demand, macOS included, publishing nothing
```

Run it on `main` after the version bump lands, and again if `main` moves before publishing. Nothing else
in this repository ever compiles for `aarch64-apple-darwin` — `ci.yml` runs only on Linux — so
without it the first macOS compile of a tree is the tag you are trying to ship. It builds the branch as
`origin` has it, takes about as long as a release, and leaves a run page with both targets' wheels,
standalone candidates: no tag, no Release. It runs the same native package build a tag runs — `.github/workflows/release-smoke.yml` and
`release.yml` call one `build-binaries.yml` — and neither the gate nor the publish job, which only a tag
declares.

1. Bump `version` in `[workspace.package]`, which is the only place it lives, and land it on `main` like
   any other change. Every report snapshot moves with it, because every document carries `tool_version`.
2. Register the public key from a 1Password SSH Key item as a **signing key** on `turboBasic`, and use
   an email verified on that account as the tagger email. Configure the 1Password SSH agent and select
   the item containing that key. The private key stays in 1Password; `SSH_AUTH_SOCK` must point to the
   configured agent socket. Write the release notes by hand. They must state that `schema_version` is
   a contract across releases and that this release may invalidate a cache or ledger, which must then
   be rebuilt. A commit range cannot provide that compatibility statement.
3. Run the publisher once from that same clean `main` commit. It checks the current `main` commit and
   version, refuses existing local/remote tags and releases, verifies a successful recorded smoke of
   that commit, signs and pushes the
   annotated SSH tag, waits for that tag's exact workflow run, and verifies the six-file draft
   inventory and provenance: both native wheels, both standalone archives, the run-bound release
   manifest and the attestation bundle. The
   manifest records the workflow run, tag version, source commit, target and wheel/archive/worker
   SHA-256 values; its bytes are checked against the exact files that passed paired installed smoke.
   The authority is `turboBasic`'s current GitHub SSH signing keys, including
   rotations and removals. Both SSH verification and GitHub's verified-tag result must succeed.

   ```sh
   SSH_AUTH_SOCK="/path/to/configured-1password-agent.sock" mise run release:publish -- \
     --tag vX.Y.Z \
     --notes-file PATH \
     --verified-email EMAIL \
     --key-item ITEM
   ```

   `ITEM` selects the 1Password SSH Key item; `PATH` names the notes file. The publisher prints the
   verified tag, source commit, workflow, assets, and notes, then asks once before changing the Release
   from draft to published. Answer yes only after reviewing that summary. Cancellation, a noninteractive
   run, failed checks, changed assets, or an ambiguous GitHub result stops without retrying the
   publication edit. Declining confirmation leaves the draft unchanged and exits successfully. The
   Homebrew tap in #61 may reference the assets only after the verified release is published.

Before enabling registry promotion, create the PopCircles project on TestPyPI and PyPI, then configure
each project's Trusted Publisher for `turboBasic/PopCircles`, workflow
`.github/workflows/python-registry.yml`, and its matching `testpypi` or `pypi` environment. Configure
the corresponding GitHub environments and protections. The workflow's manual `registry=testpypi`
stage must pass both native download-and-install smokes before `registry=pypi` is eligible. These are
maintainer prerequisites; this repository change does not configure remote accounts or environments.

When any step fails, stop and inspect the tag, workflow, and Release state before deciding on recovery.
The command does not delete tags or drafts, and an API lookup error does not prove that an object is
absent. Do not retry blindly or move a tag: if a release is already published, that version is spent
and the next attempt requires a version bump. Historical unsigned tags remain unchanged and do not
satisfy this prospective signing policy.

An unpublished release can be retried under the same tag only after deleting its tag, its draft
Release and every workflow run for that tag with `gh run delete`: GitHub keeps a run after its tag is
gone, and the publisher refuses a run that names another commit.

### Updating the Homebrew tap

Only stage a tap change after the maintainer has published the verified GitHub release. From a PopCircles
checkout, point the updater at a local clone of `turboBasic/homebrew-popcircles`:

```sh
mise run homebrew:update -- --tag vX.Y.Z --tap /path/to/homebrew-popcircles
```

The updater refuses an absent, mismatched, or draft release. It verifies the annotated signed tag against
the repository's trusted signing keys and source commit, checks the complete release inventory,
validates Sigstore provenance for the release payloads, and uses the manifest digest for each tested
standalone archive before writing `Formula/popcircles.rb`. The generated formula contains only the Apple
Silicon macOS and x86-64 Linux archives. The command writes the formula in the local checkout; it does
not push or merge it.

Review the formula diff and open a tap pull request. Merge only after the tap's native Homebrew audit,
install, and formula test pass on macOS 15 and Ubuntu 24.04, and the PopCircles installed-workflow smoke
passes on both platforms. The release publication and tap review remain separate maintainer-controlled
steps; never point the tap at a draft or unverified asset.

### Verifying a downloaded release

Each current release contains two target wheels, two standalone archives, `release-manifest.json`, and
`provenance.sigstore.json`. Verify the exact inventory, manifest digests, and attestations together to
confirm that GitHub's release workflow produced the tested bytes from the expected source commit.

Set `TAG` to the release tag and `COMMIT` to its source commit. To find the commit, inspect the tag's
commit target, for example with `git ls-remote` and the annotated tag's peeled ref:

```sh
git ls-remote https://github.com/turboBasic/PopCircles.git \
  "refs/tags/$TAG" "refs/tags/$TAG^{}"
```

The peeled `^{}` line is the commit. Download the release assets, including `release-manifest.json` and
`provenance.sigstore.json`. The manifest names each target wheel and standalone archive and records
their SHA-256 values, worker digest, source commit, version, and signed-tag workflow run ID. Validate the
exact inventory, file bytes, source identity, and attestations together:

```sh
RUN_ID="$(jq -er '.run_id' ./release-manifest.json)"
GH_REPO=turboBasic/PopCircles mise run release:trust -- assets \
  --directory . \
  --bundle ./provenance.sigstore.json \
  --tag "$TAG" --commit "$COMMIT" --run-id "$RUN_ID"
```

Before extraction, compare the selected archive with its target digest in `release-manifest.json`. The
Homebrew updater uses that same verified digest to generate its formula.

Previously published releases keep their historical Rust binary and complete-archive inventory. To
verify one, use the explicit legacy verifier against its eight payload files and attestation bundle:

```sh
GH_REPO=turboBasic/PopCircles mise run release:trust -- legacy-assets \
  --directory . --bundle ./provenance.sigstore.json --tag "$TAG" --commit "$COMMIT"
```

## The conventions

For frontend interactions and their verification, start with the
[frontend reference](docs/ai/frontend.md#behaviour).

The conventions AI tools follow are the conventions humans follow here.
[`docs/ai-instructions.md`](docs/ai-instructions.md) holds the project invariants and maps the rest;
[`docs/ai/`](docs/ai/) holds the per-subject detail, and every file in it applies to every change —
the split is so each subject can be corrected on its own, not so any of them is optional. Read those
before a first change. [`docs/decisions/`](docs/decisions/) says why a constraint exists, and
[`docs/follow-ups.md`](docs/follow-ups.md) what is still owed; open those when you need them.

A decision about how the repository is built is recorded as an ADR rather than argued again — but only
where reversing it would cost more than a PR, and then on one page. Most choices are explained by the PR
that makes them, and the work itself is decomposed in GitHub issues.
