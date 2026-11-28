---
name: implement
description: Make the smallest complete change, with callers and a focused test
---

Follow `AGENTS.md` and Ponytail. Trace affected callers, make the smallest complete,
readable change, and preserve validation and failure behavior. Add a focused test
for non-trivial logic, then run the relevant tests.

Do not commit, push, touch secrets or live state, or enable live writes. Report the
behavior changed, the files touched, the tests run, and the residual risk.
