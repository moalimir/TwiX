# TwiX — Project Overview

> Local-first, Human-on-the-Loop (HOTL) X growth and engagement system for a single, quality-focused account in a domain the operator chooses.

---

## 1. What this is

TwiX is a personal, locally-run system that helps one X (Twitter) account grow a credible, high-signal presence in a single domain of the operator's choosing — AI, finance, design, gaming, or any other niche. It discovers timely, high-quality posts to engage with, drafts sharp replies and quote-tweets in the operator's own voice, and routes every outbound action through a human review surface before it is published.

It is explicitly **low-volume and quality-first**: the operator sets conservative daily caps, deliberately far below mass-automation levels. The exact volume is not fixed yet — it is a tunable setting to be calibrated per account. It is not a mass-automation or spam tool, and its design actively works against behaving like one.

It runs entirely on one machine (laptop or home server) with no paid X API tier and no cloud dependency beyond optional LLM API calls.

## 2. Why it exists

Building authority on X in a fast-moving field rewards **being early and being substantive** in the right conversations. Doing that consistently by hand is a grind: it means watching a curated feed all day, catching posts in their first hour, and writing thoughtful replies before the thread saturates. TwiX automates the *watching, drafting, and pacing* while keeping a human firmly in control of *what actually gets said*.

The guiding trade is **quality over velocity**. One good reply in the first ten minutes of a thread beats ten generic replies an hour late.

## 3. Design philosophy

- **Quality over velocity.** Every interaction is filtered for freshness, novelty against the existing thread, and technical substance. Replies and quote-tweets are prioritized over plain reposts.
- **Human-on-the-Loop, not hands-off.** The operator steers, edits, or vetoes from a phone-friendly surface. The default posture is *review before send*. Unattended auto-release is an opt-in capability, gated behind calibration and safety checks — never the day-one default. The day-0 state is dry-run: writes are simulated and logged, not sent.
- **Strict identity and privilege isolation.** Read/discovery traffic runs only through cookie-authenticated burner accounts. Write traffic runs only through the operator's primary account via a local browser session. The LLM layer holds zero X credentials and no write tools.
- **Treat the platform as hostile input.** Every piece of scraped content (tweets, bios, replies) is untrusted. It can carry prompt-injection payloads aimed at the drafting LLM. The pipeline fences and screens it accordingly.
- **Fail-closed.** Any transport anomaly, challenge screen, visibility failure, reach decay, or quality-gate degradation halts all outbound writes until a human clears it.
- **Minimal moving parts.** Two long-running local processes plus one scheduled auditor, backed by a single SQLite file. No orchestration framework, no message broker, no second datastore of our own.

## 4. Scope

### In scope
- Discovery of fresh, relevant posts in the chosen domain from a curated private List and narrow keyword searches.
- Thread-context capture (author bio + top existing replies) so drafts never repeat points already made.
- Follow-back candidate harvesting and fit scoring.
- Multi-stage quality gating: deterministic linter, optional LLM critic, prompt-injection screen.
- A Telegram control surface for approve / edit / hold / drop, mode switches, content input and scheduling, and growth stats.
- Deterministic, jittered, capped execution of approved actions via local browser automation.
- Visibility + reach auditing and automatic circuit breakers.
- Original content: operator-submitted and scheduled posts via the bot, plus seeded ideation drafting.
- Outcome tracking with a feedback loop that tunes drafting from what actually performs, surfaced as growth stats.

### Out of scope
- High-volume posting, mass following/unfollowing, or follow-churn tactics.
- Automated DMs and bulk-automation modules (explicitly disabled).
- Any paid X API tier.
- Multi-account operation (one primary account per deployment).
- Cloud hosting of the pipeline itself.

## 5. Core technology stack

| Layer | Technology | Role |
| --- | --- | --- |
| Discovery / read | `vladkens/twscrape` (Python 3.10+) | Async GraphQL + search over cookie-authenticated burner sessions; per-account rate-limit tracking; `curl-cffi` TLS emulation. |
| Execution / write | `nirholas/XActions` (Node.js) | Local-first browser automation + MCP; self-healing GraphQL query-ID discovery; client-transaction signing; speed presets with jitter. Bulk and DM modules disabled. |
| State + rate ledger | SQLite (WAL mode) | Single `state.db`: ingestion store, idempotent work queue, authoritative rolling 24h budget ledger, state machine. |
| Intelligence | Python + Ollama / OpenRouter + local embeddings | Scoring, few-shot drafting in the operator's voice, semantic dedup, optional independent critic. Holds no credentials. |
| Control plane | Telegram bot | Phone-friendly draft cards with inline controls and operational commands. |
| Process mgmt | `systemd` user units (or `supervisord`) | Supervises two services + one timer with restart + fail-closed startup checks. |

> Dependency note: `twscrape` and `XActions` track a moving platform. Versions are pinned, and a weekly update check pulls upstream fixes. See `ARCHITECTURE.md` §"Dependency management". This is treated as a known, budgeted maintenance cost, not a one-time setup.

## 6. The pipeline at a glance

1. **Discover** — burner accounts poll a private curated List and run narrow searches; fresh posts and their thread context land in `state.db`.
2. **Draft + gate** — the intelligence layer scores a post, drafts 2–3 technical angles in the operator's voice, screens for injection, runs the deterministic linter, and (optionally) an independent critic. Survivors become `PENDING_REVIEW` rows.
3. **Review** — the Telegram bot pushes a draft card. The operator approves, edits, holds, or drops it. If configured for timed veto and the draft qualifies, it can auto-release when the window elapses.
4. **Execute** — the scheduler verifies caps and cooldowns, then hands exactly one approved action to the browser worker, logs the result, and waits out a randomized cooldown.
5. **Verify** — the auditor later confirms the action rendered publicly and that aggregate reach has not decayed; otherwise it trips a breaker.

## 7. Operating modes

| Mode | Trigger | Behavior |
| --- | --- | --- |
| **ACTIVE** | Default while the operator is reachable. | Full caps, normal thresholds, batch or timed-veto review. |
| **AWAY** | No human interaction for 24h. | Caps cut ~40–50%, stricter auto-release threshold, follows paused. |
| **PAUSED** | Any circuit breaker trips. | All outbound writes halted until a human clears the breaker. |

## 8. Honest risk statement

Unofficial scraping, cookie reuse, and automated engagement operate **outside X's Terms of Service**. X rotates GraphQL query IDs, updates transaction signing, and enforces anti-automation checkpoints. The circuit breakers and low volume *reduce* the risk of account action; they do not eliminate it. The primary account being grown is also the account that can be suspended. This cost is accepted knowingly, and the system is designed to degrade safely rather than to pretend the risk away.

## 9. Related documents

- `PRD.md` — product requirements, functional requirements, budgets, acceptance criteria, roadmap.
- `ARCHITECTURE.md` — system architecture, data model, lifecycle, security model, deployment.
