# TwiX — Product Requirements Document (PRD)

| | |
| --- | --- |
| **Product** | TwiX — local-first HOTL X growth engine |
| **Owner** | Operator (single user) |
| **Status** | Draft v2 |
| **Last updated** | 2026-11-30 |

---

## 1. Problem statement

Growing a credible X account in any chosen domain rewards early, substantive engagement in the right threads. Doing this by hand is time-expensive and easy to do late or inconsistently. Off-the-shelf growth bots optimize volume, produce generic output, and get accounts suppressed or banned. There is no small, local, quality-first tool that keeps a human in control while handling the watching, drafting, and pacing.

## 2. Goals

- **G1 — Quality presence.** Build a high-signal presence in the operator's chosen domain, measured by relevant engagement, not raw follower count.
- **G2 — Disciplined low volume.** Sustain a deliberately low daily volume (exact caps set per account and calibrated over time, not fixed up front) without looking automated.
- **G3 — Authentic voice.** Produce replies, quotes, and original commentary grounded in thread context and the operator's own writing style, free of bot phrasing.
- **G4 — Targeted reciprocal growth.** Find active, relevant peers likely to follow back, engage them with substance before following.
- **G5 — HOTL resilience.** Keep the operator able to steer/edit/veto when available; run conservatively and safely when away.
- **G6 — Account protection.** Enforce isolation, pacing, caps, and fail-closed breakers to protect account standing and reply visibility.
- **G7 — Minimal, educational, maintainable.** Few moving parts, readable code, one datastore; a system one person can fully understand and keep running.
- **G8 — Measurable growth.** Track the real objective, not vanity metrics: 14-day follow-back rate, reply→engagement rate, and net follower delta — surfaced via `/stats` and fed back into drafting.
- **G9 — Adaptive, algorithm-aligned growth.** Treat growth as a portfolio of plays optimized against X's own open-source ranker and real measured outcomes, not a fixed recipe.
- **G10 — Better difficult responses.** Help the operator handle technical disagreements, substantive comments, and sensitive replies to inbound messages. Evaluate editorial usefulness and factual grounding before engagement metrics.

## 3. Non-goals

- Not a mass-engagement or follow-churn tool.
- Private-message assistance is draft-only. Automated DMs, inbox polling, and unsolicited outreach are out of scope.
- The local drafting and review workflow needs no paid X API tier. Automated public publishing requires a supported X API path and a separate release decision.
- No multi-account management.
- No guarantee of follower growth targets — the product optimizes *quality and safety of engagement*, not vanity metrics.

## 4. Users and context

Single operator, technically capable, running the system on their own hardware and residential network. Primary steering happens from a phone (Telegram) during the day; the system must behave safely overnight and during multi-day absences.

## 5. Functional requirements

### 5.1 Discovery (FR-D)
- **FR-D1** Poll a private X List of 40–80 relevant accounts (researchers, builders, commentators — whoever defines the chosen domain) every 20–30 minutes (jittered) via burner sessions.
- **FR-D2** Run narrow keyword searches (operator-defined keywords for the chosen domain) filtered to English, non-reply originals with early traction.
- **FR-D3** For posts under 45 minutes old passing velocity thresholds, fetch the author bio and top 5 existing replies into context.
- **FR-D4** Harvest active commenters from relevant threads as follow candidates. Record follower count, following/follower ratio and recent posting dates. The target design sizes reply and follow prospects relative to the primary's current follower count (about 2–20×). The current worker applies the multiplier to reply targets and uses a separate configurable `candidates.follow_band` for follow prospects.
- **FR-D5** Discovery performs **zero outbound writes**. Read-only, burner identities only.

### 5.2 Intelligence and quality gate (FR-I)
- **FR-I1** Score candidate posts by freshness, reply/bookmark velocity, and domain relevance; discard posts older than 45 minutes.
- **FR-I2** Draft 2–3 concise technical angles (edge case, concrete comparison, second-order implication) in the operator's voice using 3–5 few-shot samples, or return `SKIP`.
- **FR-I3 — Injection screen (required).** Before drafting, treat all scraped thread text as untrusted and fence it. After drafting, reject any draft that (a) echoes instructions found in the source, (b) is off-topic relative to the parent post, or (c) contains content not grounded in the thread. Flag on `action_queue.injection_flag`.
- **FR-I4 — Stage 1 deterministic linter.** Reject drafts that violate length bounds (40–240 chars for replies), contain banned bot openers, emojis, exclamation marks, hashtags, ≥2 `@mentions`, or exceed a 0.78 cosine similarity against the parent post or existing replies (local embeddings). The linter can reject links in original draft bodies. Sourced originals include the operator's citation within the length limit and recheck numeric claims after edits.
- **FR-I5 — Stage 2 independent critic (optional, config-gated).** Separate evaluator grades technical specificity, novelty, human cadence, and factual grounding 1–10. Mapping: ≥8.5 (≥9.0 in AWAY) → Tier 2 eligible; 7.0–8.4 → Tier 3; <7.0 → discard + log. When disabled, all drafts default to Tier 3 (human-only).
- **FR-I6** The intelligence layer holds no X credentials and no write tools. It only writes proposal rows into `state.db`.
- **FR-I7 — Cross-time self-dedup.** Also reject drafts above the cosine threshold against the operator's own recent executed posts/replies (from `execution_ledger` content), preventing repeated takes across different threads.
- **FR-I8 — Ideation drafting.** On an operator seed (topic/angle sent via the bot, `source=ideation`), the drafter expands it into original post/thread candidates for review — same quality gate, no discovery parent.
- **FR-I9 — Algorithm-aware scoring.** Score each draft with a locally vendored copy of X's open-source ranker (`xai-org/x-algorithm`) and prefer the top-predicted candidate. Weights come versioned from the repo and are re-pulled on update; never hardcode blog-reported numbers. Store the predicted score in `action_queue.algo_score`.
- **FR-I10 — Negative-signal gate.** Estimate block / mute / report / "show less" risk for a draft and drop high-risk ones — these signals cut account-wide reach, not just the single post. Record the risk in `linter_flags`.
- **FR-I11 — Author-engagement bias.** Prefer replies that invite the original author to respond (an author-engaged reply is the highest-weight signal) and that create curiosity driving profile visits (tracked in `outcomes.profile_visits`).
- **FR-I12 — Difficult replies.** On demand, analyze one operator-selected conversation using bounded context. Return a draft with evidence, a clarifying question, or a recommendation to skip. The drafting model receives no X credentials, authenticated browser access, or write tools.
- **FR-I13 — Private reply drafting.** Accept an operator-supplied inbound excerpt and goal at hidden prompts. Use local inference by default; `llm.private_replies_hosted` opts into the configured hosted provider. Preview in the terminal or the local dashboard. Keep the excerpt and response out of Telegram, logs, and durable state. The operator sends the final message manually.

### 5.3 Control plane (FR-C)
- **FR-C1** Push a formatted draft card per `PENDING_REVIEW` item with inline controls: **Approve Now**, **Edit**, **Hold**, **Drop**. Tier 2 cards show a countdown to auto-release.
- **FR-C2** Support commands: `/mode away`, `/mode active`, `/pause`, `/resume`, `/status` (remaining 24h caps, queue depth, last audit result, active breaker).
- **FR-C3 — Inactivity detector.** If no human command or tap for 24h, switch to AWAY: cut caps ~40–50%, raise auto-release threshold to 9.0, pause follows.
- **FR-C4** Every operator action updates `system_state.last_human_interaction_at`.
- **FR-C5 — Content input.** `/post <text>` queues a Tier 3 original (`source=manual`), `/schedule <when> <text>` sets `scheduled_for`, and `/draft <topic>` triggers local ideation (FR-I8). `/draft_public <URL> <excerpt>` grounds a new original in operator-supplied public material. `/queue` lists pending items.
- **FR-C6 — Evergreen buffer.** Pre-approved originals (`source=manual`, no `scheduled_for`) are held in the queue and dripped by the scheduler during low-discovery windows to keep cadence natural.
- **FR-C7 — Stats.** `/stats` reports 14-day follow-back %, reply→engagement rate, net follower delta, and actions spent (serves G8).
- **FR-C8 — Morning digest.** Optionally batch the overnight queue into one digest message to swipe through, instead of N separate cards.
- **FR-C9 — Kill-switch.** `/killswitch` sets `system_state=PAUSED` immediately, a hard stop independent of the automatic breakers.
- **FR-C10 — Difficult public reply intake.** The opt-in `/reply_help <post ID>` command queues an eligible public reply through the existing gate and Tier 3 cards, with revision checks and the standard reply expiry.
- **FR-C11 — Desktop console.** An optional loopback dashboard offers every control-plane action above, plus reports, health probes, validated settings, one-shot discovery and audit runs, and the discovery session. It changes queue and state rows only and never dispatches.

### 5.4 Autonomy tiers (FR-A)
- **FR-A1 — Background processing.** Routine discovery and scoring can run unattended. Keep the existing live Tier 1 reaction path disabled for this rollout.
- **FR-A2 — Timed veto (deferred).** The existing Tier 2 mechanism stays off. Any future use requires a review of eligible action types, calibration, and a separate operator decision.
- **FR-A3 — Strict human-only.** Difficult public replies always enter Tier 3 with no auto-release time. Respect the existing expiry rule regardless of the routine lane's settings. Private drafts remain outside dispatch.
- **FR-A4 — Default posture.** Dry-run is the default (FR-E8). Any supported live pilot begins with individually approved actions and the auditor running.

### 5.5 Execution (FR-E)
- **FR-E1** A deterministic scheduler is the sole component authorized to invoke the configured live adapter. The harness supplies proposals only.
- **FR-E2** On each jittered tick the scheduler: checks `system_state` (exit if PAUSED); expires overdue `PENDING_REVIEW` items; promotes eligible Tier 2 items past `auto_release_at`; skips items whose `scheduled_for` is in the future; verifies rolling 24h caps from `execution_ledger`; pops **at most one** ready action; executes it live, or in dry-run logs the intended action to `audit_log` without a browser write; enforces a randomized 3–12 min cooldown.
- **FR-E3** The live rollout requires a supported X API adapter that verifies the publishing identity and keeps it separate from discovery. Manual sending in X remains available. The current implementation includes a browser adapter (the configured default) with three engines — Zendriver on installed Chrome (default), CloakBrowser for servers, and Patchright as a fallback — and a Chrome extension adapter. Both have offline coverage only. The supported-API release criterion remains open.
- **FR-E4** Every executed write appends an immutable row to `execution_ledger` with the resulting tweet ID.
- **FR-E5** Caps are enforced from the ledger (source of truth), never from an in-process counter.
- **FR-E6 — Triggered warm-up.** Do not queue a follow on a fixed timer. Require a prior warm-up interaction (reply or like) AND a positive response from the target (they liked or replied); only then queue the follow.
  The current worker also proposes reciprocal follows for qualifying accounts already following the primary. That path skips the warm-up and defaults to human review. Its optional `followback.auto_approve` setting can mark Tier 3 rows approved without an individual review, outside the FR-A4 pilot criteria.
- **FR-E7 — Golden-hour scheduling.** Prefer posting original content when the operator's own audience is most active (derived from historical engagement timing), within waking hours.
- **FR-E8 — Dry-run.** A config flag runs execution in dry-run: intended actions are logged to `audit_log` (`kind=dry_run`), never sent and never written to `execution_ledger`. The queue item moves to a terminal `DRY_RUN` status so it is not re-dispatched. This is the day-0 default.
- **FR-E9 — Strategy portfolio + bandit.** Maintain several growth plays (early-reply-to-mid-tier, author-directed question, quote-amplify, question-post, thread, warm-then-follow). Tag each action with `action_queue.strategy`. A multi-armed bandit over `outcomes` shifts daily budget toward what converts for this account/niche (explore/exploit), always bounded by the hard caps.
- **FR-E10 — Adaptive mix + freshness.** The reply:post ratio (~70/30 baseline) and the freshness window adapt from observed outcomes rather than staying fixed, within ceilings.

### 5.6 Observability and breakers (FR-O)
- **FR-O1 — Visibility audit.** Twice daily, a burner fetches the parent threads of the two most recent replies. If a reply is absent or spam-folded, trip the breaker.
- **FR-O2 — Reach-decay audit (required).** Sample engagement on recent replies ~1h after posting. A run of zero engagement in active threads flags a possible silent derank and trips the breaker. (Addresses enforcement that hides reach without hiding the reply.)
- **FR-O3 — Breakers.** Flip `system_state` to PAUSED and alert on any of: Cloudflare challenge / HTTP 403–429 spike / expired cookie in the worker; failed visibility audit; failed reach audit; critic rejection rate >60% over 24h or repeated near-duplicate drafts; injection-flag spike; budget-ledger anomaly attempting to exceed hard ceilings.
- **FR-O4** Breakers are fail-closed: once tripped, no writes occur until a human issues `/resume`.
- **FR-O5 — Outcome sampling + learning.** The auditor samples engagement on executed actions at ~1h and ~24h into `outcomes`. Top performers are promoted into the few-shot persona pool and poor performers demoted, closing the quality loop (serves G3 and G8).

## 6. Operational budgets

The numbers below are **example starting defaults, not fixed targets.** The right volume for an account is unknown up front and is calibrated over time; tune these in `config/settings.yaml`. What matters is the *mechanism* — hard ceilings enforced from the ledger — more than the specific figures.

| Parameter | ACTIVE | AWAY (24h+ idle) | PAUSED |
| --- | --- | --- | --- |
| Posts / quotes / replies per day | 10–12 | 4–6 | 0 |
| Targeted follows per day | 15–20 (post warm-up) | 0 | 0 |
| Tier 2 auto-release threshold | critic ≥ 8.5 | critic ≥ 9.0 | blocked |
| Inter-action cooldown | 3–12 min (random) | 8–20 min (random) | halted |
| Reply post-age cap (`expires_at`) | 55 min from parent | 55 min | n/a |

All caps are **hard ceilings** enforced against `execution_ledger`. Exceeding them is a breaker condition, not a soft warning. Within those ceilings the actual pacing is **dynamic** — it flexes with burner health, reach trend, and which strategy is currently winning — never a fixed daily script.

## 7. Non-functional requirements

- **NFR-1 Local-first.** Runs on one machine. Telegram and X are external services used by their respective workflows. Public text may reach a hosted model only with explicit configuration. Private reply assistance uses local inference and local output.
- **NFR-2 Resilience.** Services auto-restart with backoff; restart never resets caps (ledger is durable). WAL mode; `busy_timeout=5000`.
- **NFR-3 Predictable operation.** Keep bounded jobs, waking hours, durable cooldowns, rate limits, and operator-visible stops. Account health and platform restrictions take precedence over throughput.
- **NFR-4 Idempotency.** `action_queue` enforces `UNIQUE(action_type, target_tweet_id)`; no action is executed twice.
- **NFR-5 Auditability.** `execution_ledger` is append-only and immutable.
- **NFR-6 Maintainability.** Pinned dependencies; weekly upstream update check; two services + one timer; readable, commented-where-non-obvious code.
- **NFR-7 Privacy/security.** LLM layer credential-free; scraped content treated as untrusted; secrets in a local config file never logged.

## 8. Acceptance criteria (per phase)

- **AC-1 (Phase 1):** 72h of continuous ingestion with zero outbound writes; `discovered_posts` populated with correct thread context; no burner cooldown lockouts.
- **AC-2 (Phase 2):** Linter + injection screen reject a labelled test set correctly; drafts on 50–100 real ingested posts are rated acceptable by the operator at ≥70%.
- **AC-3 (Phase 3):** Full state machine exercised in dry-run (`PENDING_REVIEW → APPROVED/EXPIRED`) with the Telegram card loop, auto-release still OFF.
- **AC-4 (Phase 4):** Breakers verified by fault injection (forced 429, forced hidden reply). If automated public publishing is approved, verify one confirmed, manually approved action before a 7–14 day low-volume Tier 3 pilot. Keep Tier 2 off throughout.
- **AC-5 (Difficult replies):** A public draft passes existing reply checks and reaches `DRY_RUN` after manual approval. Stale, duplicate, or unsafe drafts create no dispatchable action. A private draft is reviewed locally without retaining the message or sending it to another service. Compare editorial quality and effort against routine drafting on the same cases.

## 9. Roadmap

1. **Foundation, discovery, and Telegram.** The first live keyword cycle and a Telegram approval-to-dry-run action passed. Finish the soak, session recovery, and repeatable service startup.
2. **Routine drafting.** Choose a suitable model and calibrate the existing quality gate against operator ratings (AC-2).
3. **Difficult replies.** The local preview and public Tier 3 queue pass offline tests. Validate editorial quality and effort on real public posts and redacted private examples (AC-5).
4. **Optional live dispatch.** Verify a supported adapter, account identity, auditor health, reconciliation, and the kill switch. Run the approved Tier 3 pilot (AC-4). Timed veto and the bandit remain separate opt-ins.

See the [implementation plan](IMPLEMENTATION_PLAN.md) for the work breakdown,
test cases, and release criteria.

## 10. Open questions

- Which provider can enforce the required isolation and reliably return bounded JSON for difficult replies?
- Which public action types can use an approved X API path, and which should stay manual?
- Critic model choice: local (Ollama) for cost/privacy vs. hosted (OpenRouter) for judgment quality.
- Few-shot corpus size and refresh cadence for the operator's voice.
- Re-evaluate the vendored scorer against operator ratings before giving it more weight in selection.
