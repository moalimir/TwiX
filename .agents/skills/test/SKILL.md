---
name: test
description: Run focused offline verification without editing
---

Test only; do not edit. Read `AGENTS.md` and pick the smallest relevant scope.

Use temporary state and offline fakes. Never access live X, Telegram, an LLM
provider, browser profiles, secrets, or `data/state.db`. Run focused checks first and
broader tests only when shared behavior changed.

Report the exact commands, their results, the risk left uncovered, and the likely
source of any failure. Never report a check as passed unless it actually ran.
