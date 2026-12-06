# TwiX health check · 5 December 2026

**Migration update.** This report records the review before removal of the XActions adapter and session importer. The current write paths are Patchright (default) and the extension. The custom-command retry and fallback findings are closed, and media verification now belongs to the browser path. Primary session import is gone. The browser composer, identity and extension job recovery findings remain open. The verification counts below describe the earlier revision.

**Keep this revision in dry-run.** The working tree selects Patchright 1.64.4 for browser writes. Its local driver starts, all repository test suites pass, and the previous database schema upgrades cleanly. The remaining release blockers concern what can be sent, under which account, and when a send can be retried.

Reviewed the tracked changes and new adapters, extension, fixtures and tests on `feat/content-engine` against commit `30077cf`. The shipped settings select `browser`, with dry-run enabled and follow-back auto-approval disabled. These findings describe the source tree. Runtime overrides and account sessions were outside the check.

## Live-write release blockers

| Priority | Finding | Correction and regression test |
| --- | --- | --- |
| P1 | **Approved text can differ from the outgoing text.** For posts and replies, both browser paths accept any nonempty composer. A stale draft or partially populated composer can be submitted. A returned post ID then satisfies the executor even though the operator approved different text. [Patchright](../scripts/browser_adapter.py#L200) · [Extension](../extension/twix-session/page_actions.js#L57) | Compare the final composer text with the approved content before sending. Use a page double with a different nonempty draft and assert that send is never called. |
| P1 | **An identity check can accept the wrong account.** Both browser paths extract the first handle-like string from the whole account switcher, which can include a display name. The optional XActions adapter validates that its session works but only uses the returned identity for its standalone check. A replaced session can make a write that the ledger attributes to the primary. [Browser identity](../scripts/browser_adapter.py#L108) · [Extension identity](../extension/twix-session/page_actions.js#L23) | Require an unambiguous account identity at dispatch and compare it with the configured primary. Cover an ambiguous account label and a valid session belonging to a different account. Both cases should stop before a write. |
| P1 | **A legacy command can retry a completed write.** Before the migration, every nonzero exit after launch required reconciliation. Exit codes 3 and 4 now restore the queue item for custom commands as well as built-in adapters. An existing command can return 3 after sending, for example if confirmation fails. This was confirmed with the existing fake subprocess. [Exit handling](../services/operator/executor.py#L151) · [Queue restoration](../services/operator/scheduler.py#L349) | Restrict the new exit-code contract to adapters that explicitly implement it. Check that a custom command returning 3 or 4 leaves the row uncertain, while built-in pre-send refusals keep their intended behavior. |
| P1 | **An extension job can outlive its dispatch.** A waiting job has no reference to the originating queue claim. If the adapter dies and the operator recovers the action as uncertain, the relay can still hand out the job within its 75-second window, even after reconciliation. [Job creation](../scripts/extension_adapter.py#L52) · [Relay claim](../services/dashboard/relay.py#L29) · [Operator recovery](../services/operator/scheduler.py#L196) | Bind the relay job to its queue claim. In a temporary database, interrupt a waiting job, recover the dispatcher and verify that the extension cannot claim the old job. |
| P1 for media | **Media verification transfers between adapters.** Setting only the legacy XActions verification flag made `media_upload_ready` return true with Patchright selected. An upgrade or path change can therefore authorize live media on an adapter the operator has never verified. [Media gate](../services/operator/executor.py#L62) | Bind verification to the selected adapter. Exercise both switch directions and require fresh verification for the new path. |

## Operational findings

| Priority | Finding | Correction and regression test |
| --- | --- | --- |
| P2 | **Health can report browser writes ready with no primary handle.** With the shipped empty handle and a configured Telegram surface, the probe returned “Off (dry run) via browser · ready”. For a built-in adapter it checks the Python executable. The adapter itself refuses to run without the handle. The separate X accounts panel checks an XActions session. [Health probe](../services/operator/health.py#L101) · [Browser guard](../scripts/browser_adapter.py#L254) | Report the configured path's prerequisites and label session verification separately. Test the absent-handle case and browser-only setup without XActions. |
| P2 | **An unknown write path selects the legacy command.** A typo in the YAML can run a configured XActions command while Health displays the unrecognized name. The dashboard choice list protects edits through the UI only. [Adapter selection](../services/operator/executor.py#L39) | Reject unknown explicit values before dispatch. Preserve the intended behavior for older configurations with no path. Test both cases. |
| P2 | **One unavailable target can stall the queue.** A target that disappears can produce the same retryable exit as a busy browser. The scheduler restores the original status without deferring the row. With two approved items, three simulated ticks selected the same unavailable item each time. An item without an expiry can do this indefinitely. [Browser refusal](../scripts/browser_adapter.py#L208) · [Restore path](../services/operator/scheduler.py#L349) | Distinguish item-specific failures from adapter-wide outages. Hold or defer the affected item and cover the case where a later eligible item should run. |
| P2 | **An interrupted follower scan can lose a proposal.** The worker commits “queued” in `followers_seen` before inserting the queue item. After a simulated interruption, the next scan skipped that follower. The recorded decision was “queued” and the queue contained zero matching rows. [Worker transaction](../services/worker/ingest.py#L449) | Commit the decision and queue insertion together. Interrupt between those steps and verify that retry creates exactly one item. |
| P2 | **An empty first scan loses the first new follower.** Baseline detection uses the existence of a follower row. After a successful empty scan, the next scan recorded the first qualifying follower as baseline. [Baseline check](../services/worker/ingest.py#L425) | Use the completed scan as the baseline marker. Cover an empty first scan followed by one qualifying follower. |

## Documentation and migration

The README, architecture, project overview, implementation plan, PRD and agent guide now distinguish the dedicated Patchright profile from sessions imported through XActions. The default browser sign-in uses Patchright and installed Chrome. The optional dashboard session import still requires Node.js and XActions, including for burner accounts.

The PRD still requires a supported X API adapter for its public pilot. It also calls for individual approval at the start of that pilot. The worker's optional follow-back auto-approval and its separate follower range are documented as implementation differences. Selecting Patchright does not establish a live acceptance result.

The working tree contains 18 untracked adapter, extension, dashboard and test files under `scripts/`, `extension/`, `services/` and `tests/`. They were included in this review. A checkout of the current commit alone lacks those files.

## Verification

| Check | Result |
| --- | --- |
| Python | All 22 `tests/test_*.py` scripts passed individually on Python 3.13.5. |
| JavaScript | `node --test tests/*.cjs` passed all 19 tests on Node 24.16.0. CI specifies Node 22. |
| Dependencies | Installed versions matched all five pins. `python -m pip check` passed. The local Patchright 1.64.4 driver started and exposed Chromium. |
| SQLite | Started from the schema at `30077cf`, seeded a paused operator and an approved item, and applied the current initializer twice. State and item survived. Schema self-check, integrity and foreign-key checks passed. |
| Static checks | Python parsing, JavaScript syntax, extension JSON and `git diff --check` passed. Relative document link targets were checked. |

Tests ran against a temporary source copy with synthetic state. Live X behavior, real Chrome profiles, real account sessions, Telegram delivery, model availability and the running installation remain unverified.
