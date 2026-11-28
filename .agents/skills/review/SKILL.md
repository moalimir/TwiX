---
name: review
description: Review a change for correctness and invariants without editing
---

Review only; do not edit. Read `AGENTS.md`, the change, and the affected callers.

Report verified findings, most severe first, with `file:line`. Focus on correctness,
duplicate external actions, state transitions, SQLite semantics, time and cap
enforcement, blocking async work, trust boundaries, privacy, and missing regression
tests. For each finding, state the failure mode, consequence, smallest fix, and the
test it needs.

Omit style-only comments. If nothing material is wrong, say so and list the remaining
verification gaps.
