---
id: 0023
status: superseded
date: 2026-11-30
scope: architecture
tags: [adr, popcircles]
superseded_by: 0026
---

# ADR 0023 — Homebrew installs the complete release archive

> Superseded by [ADR 0026](0026-homebrew-installs-the-complete-release-archive.md).

## Decision

The Homebrew formula installs the complete PopCircles archive for its target from a published release.
It does not rebuild the Rust executable or private Python runtime. The formula may be updated only from
a published release that passes the repository's existing release authorization and provenance checks.

## Context

Issue [#61](https://github.com/turboBasic/PopCircles/issues/61) requires a complete installation for
users without a checkout or language toolchains. The target platforms are set by
[#96](https://github.com/turboBasic/PopCircles/issues/96). The release contract in
[issue #28](https://github.com/turboBasic/PopCircles/issues/28) specifies versioned assets and
verification; [#101](https://github.com/turboBasic/PopCircles/issues/101) now assembles a complete
target archive, while [#103](https://github.com/turboBasic/PopCircles/issues/103) closed as not planned
and PyPI distribution is out of scope. The selected channel is the
`turboBasic/homebrew-popcircles` tap. Homebrew recommends this repository naming convention in its
[tap documentation](https://docs.brew.sh/Taps). The archive lets the formula install the package
already smoke-tested on the supported platform floors without maintaining a second Python dependency
environment.

## Options

### Option 1 (SELECTED): install the complete release archive

- Adopted because: it reuses the target-specific Rust and private Python package already verified by
  the release workflow.
- Adopted because: users need neither a Rust toolchain nor a Python installation to use the command.
- Adopted despite: the tap update follows release publication, so Homebrew availability follows the
  maintainer-controlled GitHub release.

### Option 2: build the Rust executable and Python runtime in the formula

- Rejected because: it requires a formula to reproduce two target-native packaging pipelines already
  owned and verified by the release workflow.
- Rejected despite: source-built formulae are conventional and would avoid downloading a complete
  archive.

### Option 3: install Python package resources into a formula-owned environment

- Rejected because: [#103](https://github.com/turboBasic/PopCircles/issues/103) closed PyPI publication as not planned, and the formula would duplicate the private runtime.
- Rejected despite: formula-managed Python resources could be updated independently of the application
  archive.

## Consequences

The formula selects only the supported target archive and does not define a bottle or build step. Its
version and checksum come from the published release. Formula changes must preserve the archive's
generic install layout and keep user data outside the formula prefix. Reopen this decision if the
complete archives cannot be installed on either supported Homebrew platform.

## Links

- [Issue #61](https://github.com/turboBasic/PopCircles/issues/61) — Homebrew installation.
- [ADR 0013](0013-release-authorization-trusts-a-github-account.md) — release source authorization.
- [ADR 0022](0022-rust-coordinates-installed-user-workflows.md) — installed-user workflow boundary.
