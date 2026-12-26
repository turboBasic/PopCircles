---
id: 0022
status: superseded
date: 2026-11-29
scope: architecture
tags: [adr, popcircles]
superseded_by: 0024
---

# ADR 0022 — Rust coordinates installed-user workflows

> Superseded by [ADR 0024](0024-python-coordinates-installed-user-workflows.md).

## Decision

Rust coordinates installed-user search, data acquisition, territory coverage, and map workflows on Apple Silicon macOS and x86-64 Linux. Numeric population search remains in Rust, and the Rust library owns its published result document, which is the only contract between Rust and Python. Rust passes that document to private Python support for territory enrichment and rendering; Python does not call Rust back during these workflows. A required territory-coverage failure fails the command. Runtime discovery does not depend on Homebrew-specific paths or tools; the maintainer Gallery remains a separate Python-led workflow.

## Context

The installed-user workflow in issue #96 needs one public Rust command, while issue #378 fixes how it composes search and Python's existing coverage and rendering capabilities. ADR 0014 assigns combined workflow coordination to Python for checkout users; that ruling does not meet the installed-user requirement. ADR 0004 keeps the published document as the cross-language contract, and ADR 0020 keeps geometric territory coverage in Python.

The decision covers workflow ownership, not command syntax or runtime packaging. The downstream issues retain those choices and the feasibility checks for the private runtime on both initial platforms.

## Options

### Option 1: Rust coordinates installed-user workflows (SELECTED)

- Adopted because: the installed application has one public entry point while reusing the existing search, geometry, and rendering owners.
- Adopted because: the published result document keeps the language boundary explicit.
- Adopted despite: the Rust application must locate and report failures from its private Python support.

### Option 2: Python coordinates combined workflows

- Rejected because: installed users would still need to invoke or manage the Python workflow surface.
- Rejected despite: this preserves the current checkout workflow with the fewest integration changes.

### Option 3: Move coverage and rendering into Rust

- Rejected because: the existing Python geometry and rendering stack would need a substantial rewrite without evidence that it is small.
- Rejected despite: one implementation runtime could simplify installed support discovery.

## Consequences

Installed-user sequencing and failure propagation belong to Rust. Python owns geometric territory coverage and map rendering: it enriches and returns the published result document for coverage, then consumes that document to render the map. It does not perform numeric search or inspect population rasters, search tables, or ledgers. Required coverage errors cannot be hidden as successful numeric answers. The maintainer Gallery may continue to coordinate Rust and Python from its development command.

The private runtime must be discoverable without Homebrew-specific runtime paths. Reopen this ruling if the required Python support cannot be packaged for either initial platform while preserving that constraint.

## Links

- [Issue #378](https://github.com/turboBasic/PopCircles/issues/378) — the orchestration ruling.
- [Issue #96](https://github.com/turboBasic/PopCircles/issues/96) — the installed-user workflow.
- [ADR 0004](0004-the-published-document-is-the-only-contract.md) and [ADR 0020](0020-python-calculates-territory-coverage.md) — the result contract and Python coverage calculation.
