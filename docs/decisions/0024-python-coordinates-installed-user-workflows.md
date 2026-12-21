---
id: 0024
status: accepted
date: 2026-12-21
scope: architecture
tags: [adr, popcircles]
---

# ADR 0024 — Python coordinates installed-user workflows

## Decision

At the distribution cutover, Python coordinates installed-user search, data acquisition, territory
coverage, and map workflows. Rust owns numeric population work, raster and cache handling, and search
ledgers behind a private versioned subprocess boundary; the maintainer Gallery keeps its own workflow.

## Context

Issue [#434](https://github.com/turboBasic/PopCircles/issues/434) changes the public installed command
from the Rust-led runtime decided in ADR 0022 to the Python-led application used for the maintained
checkout workflows. The cutover depends on native wheel and archive gates on both supported platform
floors, so previously released artifacts retain their current route until those gates pass.

The published result document remains the only cross-language result contract. Python may calculate
territory coverage from that document and registered geometry, but must not inspect population rasters,
cache headers, or ledgers.

## Options

### Option 1 (SELECTED): Python coordinates and Rust handles numerical work

- Adopted because: one public command can own validation, sequencing, coverage, rendering, and output safety.
- Adopted because: Rust retains the numeric implementation and its independently usable development command.
- Adopted despite: the release must package and verify Python and Rust together on each target platform.

### Option 2: Rust coordinates installed workflows

- Rejected because: the requested Python command would otherwise remain only private runtime support.
- Rejected despite: the existing Rust command and release route already provide installed orchestration.

## Consequences

The Python command owns installed argument parsing and workflow sequencing after the cutover. It invokes
one Rust worker operation at a time through the private protocol; neither side invokes the other
recursively. Rust continues to own population calculations and published result serialization. A failed
native gate keeps the existing release route available; changing workflow ownership again requires a
new ruling.

## Links

- [Issue #434](https://github.com/turboBasic/PopCircles/issues/434) — the installed command and release cutover.
- [ADR 0004](0004-the-published-document-is-the-only-contract.md) and [ADR 0020](0020-python-calculates-territory-coverage.md) — result and coverage boundaries.
