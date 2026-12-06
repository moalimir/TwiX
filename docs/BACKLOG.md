# TwiX — Backlog (deferred / later)

Items intentionally out of the current build scope, captured so they are not lost.

## Deferred integrations

- **Broader harness integration.** Scheduled harness runs and a shared gateway provider are research options. The [implementation plan](IMPLEMENTATION_PLAN.md) starts with on-demand help for difficult conversations.

## Algorithm scorer hardening
- Auto-refresh and pin the vendored `xai-org/x-algorithm` ranker; detect drift from production ranking; fall back to the LLM critic when unavailable. See `ARCHITECTURE.md` §10.

## Open research
- Confirm current X ranking weights from the primary repo, not SEO blogs (blog numbers conflict).
- External-link penalty status (contested as of late 2025).
