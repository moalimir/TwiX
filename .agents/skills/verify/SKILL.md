---
name: verify
description: Final review plus test gate for a change before it ships
---

Follow `AGENTS.md`. Review the change and affected callers, then run the narrowest
relevant offline tests. Keep review findings and test evidence separate.

Do not edit unless explicitly asked to fix findings. Return release blockers first,
then test results, verification gaps, and residual risk.
