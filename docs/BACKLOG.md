# TwiX — Backlog (deferred / later)

Items intentionally out of the current build scope, captured so they are not lost.

## Control-plane UX
- **Telegram Mini App.** A richer, more stylish interface than inline-button cards: a web app inside Telegram for swipe review, live queue, `/stats` charts, and strategy toggles. (Operator note, 2026-11-28.) A local web dashboard reading `state.db` is an alternative.

## Stealth / tooling ownership
- **Self-owned stealth.** Vendor `twscrape` and `XActions` as git submodules under `vendor/` behind thin adapters, with a re-appliable patch set (per-session UA/TLS rotation, human timing curves, typo-then-correct typing, viewport/profile variance, daily action-type mix). Do this only where a measured stealth gap bites. See `ARCHITECTURE.md` §10.

## Algorithm scorer hardening
- Auto-refresh and pin the vendored `xai-org/x-algorithm` ranker; detect drift from production ranking; fall back to the LLM critic when unavailable. See `ARCHITECTURE.md` §10.

## Open research
- Confirm current X ranking weights from the primary repo, not SEO blogs (blog numbers conflict).
- External-link penalty status (contested as of late 2025).
