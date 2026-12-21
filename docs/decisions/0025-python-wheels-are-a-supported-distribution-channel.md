---
id: 0025
status: accepted
date: 2026-12-21
scope: build
tags: [adr, popcircles]
---

# ADR 0025 — Python wheels are a supported distribution channel

## Decision

Publish platform wheels for the public `popcircles` Python command alongside the complete standalone
archives. The wheels and archives come from the same release source and are each verified on their
supported platform before promotion; Homebrew continues to install the complete archive.

## Context

Issue [#103](https://github.com/turboBasic/PopCircles/issues/103) closed PyPI distribution as not
planned while the public installed command was a standalone Rust executable. Issue
[#434](https://github.com/turboBasic/PopCircles/issues/434) makes Python the installed command and
requests wheels for managed Python environments, while retaining complete archives for users without
a Python environment. The two native platform gates remain required before the existing route is retired.

## Options

### Option 1 (SELECTED): publish platform wheels and complete archives

- Adopted because: managed Python environments can install the public command directly.
- Adopted because: complete archives preserve a toolchain-free install and the Homebrew contract.
- Adopted despite: each release must verify and promote more target-specific artifacts.

### Option 2: keep complete archives as the only public channel

- Rejected because: Python users would still need a separately managed application runtime.
- Rejected despite: it keeps the release inventory and verification path smaller.

## Consequences

Wheel publication requires exact artifact identity, native installation checks, and trusted release
promotion. A wheel must not be published from an unverified or separately rebuilt worker. Homebrew
continues to consume the complete release archive under ADR 0023. Reopen this ruling if either supported
platform cannot pass the native wheel gate.

## Links

- [Issue #434](https://github.com/turboBasic/PopCircles/issues/434) — the distribution change.
- [Issue #103](https://github.com/turboBasic/PopCircles/issues/103) — the earlier PyPI decision.
