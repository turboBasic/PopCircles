---
id: 0026
status: accepted
date: 2026-12-23
scope: architecture
tags: [adr, popcircles]
---

# ADR 0026 — Homebrew installs the complete release archive

## Decision

The Homebrew formula installs the complete published PopCircles archive for its target and does not
build or assemble the application itself. Platform wheels are an additional distribution channel under
ADR 0025; they do not replace the archive installed by Homebrew.

## Context

ADR 0023 tied the Homebrew archive to issue #103's earlier decision that PyPI distribution was out of
scope. Issue [#434](https://github.com/turboBasic/PopCircles/issues/434) and ADR
[0025](0025-python-wheels-are-a-supported-distribution-channel.md) now add verified wheels for managed
Python environments. That channel change does not alter Homebrew's complete-archive install contract or
the existing release authorization and provenance checks.

## Options

### Option 1 (SELECTED): Homebrew installs the complete target archive

- Adopted because: the formula consumes the same target-specific application that passed release verification.
- Adopted despite: Homebrew availability follows publication of the maintainer-controlled release.

### Option 2: Homebrew assembles a Python environment from wheels

- Rejected because: the formula would create a second installation assembly path beside the verified archive.
- Rejected despite: wheels let managed Python users install the command without a standalone archive.

## Consequences

The formula selects the supported target archive, with version and checksum from the authorized release.
It does not define a bottle or build step, and user data stays outside the formula prefix. Wheel
publication does not change this rule. Reopen it if the complete archive cannot be installed on a
supported Homebrew platform.

## Links

- [Issue #61](https://github.com/turboBasic/PopCircles/issues/61) — Homebrew installation.
- [ADR 0013](0013-release-authorization-trusts-a-github-account.md) — release source authorization.
- [ADR 0025](0025-python-wheels-are-a-supported-distribution-channel.md) — Python wheel distribution.
