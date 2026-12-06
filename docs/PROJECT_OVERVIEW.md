# TwiX — Project Overview

> Local-first, Human-on-the-Loop (HOTL) X growth and engagement system for a single, quality-focused account in a domain the operator chooses.

---

## 1. What this is

TwiX helps one operator find worthwhile X conversations and contribute in their
own voice. Routine discovery and drafts go through the existing Telegram review
workflow. On-demand drafting helps with substantive comments, technical
disagreements, and replies to sensitive inbound messages.

It is explicitly **low-volume and quality-first**: the operator sets conservative daily caps, deliberately far below mass-automation levels. The exact volume is not fixed yet — it is a tunable setting to be calibrated per account. It is not a mass-automation or spam tool, and its design actively works against behaving like one.

The application and its state run on one machine. The bot uses Telegram, and
discovery uses X. Local drafting and review require no paid X API access.
Private-message drafts use local inference and a local preview.

## 2. Why it exists

Building authority on X in a fast-moving field rewards **being early and being substantive** in the right conversations. Doing that consistently by hand is a grind: it means watching a curated feed all day, catching posts in their first hour, and writing thoughtful replies before the thread saturates. TwiX automates the *watching, drafting, and pacing* while keeping a human firmly in control of *what actually gets said*.

The guiding trade is **quality over velocity**. One good reply in the first ten minutes of a thread beats ten generic replies an hour late.

## 3. Design philosophy

- **Quality over velocity.** Every interaction is filtered for freshness, novelty against the existing thread, and technical substance. Replies and quote-tweets are prioritized over plain reposts.
- **Operator review.** Dry-run is the default. Difficult public replies always require manual approval. For private-message drafts, the operator reviews and sends the response directly in X.
- **Identity and privilege isolation.** Discovery and publishing identities stay separate. Models and harnesses receive no X credentials or write tools. The scheduler owns any supported live adapter.
- **Treat the platform as hostile input.** Every piece of scraped content (tweets, bios, replies) is untrusted. It can carry prompt-injection payloads aimed at the drafting LLM. The pipeline fences and screens it accordingly.
- **Fail-closed.** Any transport anomaly, challenge screen, visibility failure, reach decay, or quality-gate degradation halts all outbound writes until a human clears it.
- **Minimal moving parts.** Two long-running local processes plus one scheduled auditor, backed by a single SQLite file. No orchestration framework, no message broker, no second datastore of our own.

## 4. Scope

### In scope
- Discovery of fresh, relevant posts in the chosen domain from a curated private List and narrow keyword searches.
- Thread-context capture (author bio + top existing replies) so drafts never repeat points already made.
- Follow-back candidate harvesting and fit scoring.
- Multi-stage quality gating: deterministic linter, optional LLM critic, prompt-injection screen.
- A Telegram control surface for approve / edit / hold / drop, mode switches, content input and scheduling, and growth stats, plus a local desktop dashboard with the same powers and fuller reports. Neither one dispatches.
- Dry-run dispatch with durable caps and history. Any automated public publishing needs a supported adapter and a separate live pilot.
- Visibility + reach auditing and automatic circuit breakers.
- Original content: operator-submitted and scheduled posts, local ideation, and sourced originals with citations.
- Outcome tracking with a feedback loop that tunes drafting from what actually performs, surfaced as growth stats.
- On-demand public reply review in Telegram and private reply previews in Terminal.

### Out of scope
- High-volume posting, mass following/unfollowing, or follow-churn tactics.
- Automated DMs, inbox polling, bulk engagement, and X website scripting by the harness.
- Any official X API dependency, for drafting, review, or publishing.
- Multi-account operation (one primary account per deployment).
- Cloud hosting of the pipeline itself.

## 5. Core technology stack

| Layer | Technology | Role |
| --- | --- | --- |
| Discovery / read | Pydoll on installed Chrome, twscrape parsers | Each burner reads in its own Chrome profile: TwiX opens the List, search, post, and profile pages and keeps the GraphQL data they load. One short browser session per cycle. |
| Execution / write | Dry-run by default. The browser path drives the dedicated profile with Pydoll (default, desktop) or CloakBrowser (servers), per action or through an always-on browser service. | The Chrome extension is the second option. Both await live verification. Each path goes live after its live check. TwiX uses no official X API. |
| State + rate ledger | SQLite (WAL mode) | Single `state.db`: ingestion store, idempotent work queue, authoritative rolling 24h budget ledger, state machine. |
| Intelligence | Python, Ollama or a configured hosted provider, and local embeddings | Routine scoring and drafting. On-demand drafting uses bounded context and one completion call. |
| Control plane | Telegram bot + local dashboard | Phone-friendly draft cards with inline controls and operational commands; a loopback desktop console for review, control, reports, and health. |
| Process mgmt | `systemd` user units (or `supervisord`) | Supervises two services + one timer with restart + fail-closed startup checks. |

> Discovery depends on changing X behavior. Verify dependency updates before applying them to a running setup. See [architecture](ARCHITECTURE.md#10-dependency-management).

## 6. The pipeline at a glance

1. **Discover** — burner accounts poll a private curated List and run narrow searches; fresh posts and their thread context land in `state.db`.
2. **Draft + gate** — the intelligence layer scores a post, drafts 2–3 technical angles in the operator's voice, screens for injection, runs the deterministic linter, and (optionally) an independent critic. Survivors become `PENDING_REVIEW` rows.
3. **Review** — the Telegram bot pushes a draft card. The operator approves, edits, holds, or drops it. A difficult private reply stays in a local preview outside this queue.
4. **Execute** — the scheduler applies caps and cooldowns and records the dry-run result. A separately verified live adapter is required to send an approved public action through TwiX.
5. **Verify** — the auditor later confirms the action rendered publicly and that aggregate reach has not decayed; otherwise it trips a breaker.

## 7. Operating modes

| Mode | Trigger | Behavior |
| --- | --- | --- |
| **ACTIVE** | Default while the operator is reachable. | Full caps, normal thresholds, batch or timed-veto review. |
| **AWAY** | No human interaction for 24h. | Caps cut ~40–50%, stricter auto-release threshold, follows paused. |
| **PAUSED** | Any circuit breaker trips. | All outbound writes halted until a human clears the breaker. |

## 8. Discovery and publishing risks

The worker and auditor make authenticated reads from X in burner browser profiles.
Separate credentials keep the primary publishing session out of discovery.
X can still restrict or suspend accounts, and TwiX has no measured ban rate.
The same risk applies to browser automation. X generally requires written
permission for scraping and explicitly prohibits scripting its website.
[X Terms of Service](https://x.com/en/tos) · [X automation rules](https://help.x.com/en/rules-and-policies/x-automation)

Operators can use the existing public-excerpt drafting workflow and publish
manually without running discovery or the auditor. See the [operator guide](../README.md#phase-1-discovery-setup).

## 9. Related documents

- `PRD.md` — product requirements, functional requirements, budgets, acceptance criteria, roadmap.
- `ARCHITECTURE.md` — system architecture, data model, lifecycle, security model, deployment.
- [Implementation plan](IMPLEMENTATION_PLAN.md) — verified baseline, delivery phases, tests, and release criteria.
