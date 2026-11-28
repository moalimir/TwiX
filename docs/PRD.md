# TwiX — Product Requirements Document (PRD)

| | |
| --- | --- |
| **Product** | TwiX — local-first HOTL X growth engine |
| **Owner** | Operator (single user) |
| **Status** | Draft v1 |
| **Last updated** | 2026-11-28 |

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

## 3. Non-goals

- Not a mass-engagement or follow-churn tool.
- No automated DMs, no bulk automation.
- No paid X API tier; no cloud-hosted pipeline.
- No multi-account management.
- No guarantee of follower growth targets — the product optimizes *quality and safety of engagement*, not vanity metrics.

## 4. Users and context

Single operator, technically capable, running the system on their own hardware and residential network. Primary steering happens from a phone (Telegram) during the day; the system must behave safely overnight and during multi-day absences.

## 5. Functional requirements

### 5.1 Discovery (FR-D)
- **FR-D1** Poll a private X List of 40–80 relevant accounts (researchers, builders, commentators — whoever defines the chosen domain) every 20–30 minutes (jittered) via burner sessions.
- **FR-D2** Run narrow keyword searches (operator-defined keywords for the chosen domain) filtered to English, non-reply originals with early traction.
- **FR-D3** For posts under 45 minutes old passing velocity thresholds, fetch the author bio and top 5 existing replies into context.
- **FR-D4** Harvest active commenters from mid-tier threads in the domain as follow candidates; record follower count, following/follower ratio, and recent posting dates. Size reply/follow targets relative to the account's own current follower count (≈2–20×), recomputed as it grows, not a fixed absolute band.
- **FR-D5** Discovery performs **zero outbound writes**. Read-only, burner identities only.

### 5.2 Intelligence and quality gate (FR-I)
- **FR-I1** Score candidate posts by freshness, reply/bookmark velocity, and domain relevance; discard posts older than 45 minutes.
- **FR-I2** Draft 2–3 concise technical angles (edge case, concrete comparison, second-order implication) in the operator's voice using 3–5 few-shot samples, or return `SKIP`.
- **FR-I3 — Injection screen (required).** Before drafting, treat all scraped thread text as untrusted and fence it. After drafting, reject any draft that (a) echoes instructions found in the source, (b) is off-topic relative to the parent post, or (c) contains content not grounded in the thread. Flag on `action_queue.injection_flag`.
- **FR-I4 — Stage 1 deterministic linter.** Reject drafts that violate length bounds (40–240 chars for replies), contain banned bot openers, emojis, exclamation marks, hashtags, ≥2 `@mentions`, or exceed a 0.78 cosine similarity against the parent post or existing replies (local embeddings). Also reject external links in original posts (move them to a follow-up reply or the bio, since links are deboosted).
- **FR-I5 — Stage 2 independent critic (optional, config-gated).** Separate evaluator grades technical specificity, novelty, human cadence, and factual grounding 1–10. Mapping: ≥8.5 (≥9.0 in AWAY) → Tier 2 eligible; 7.0–8.4 → Tier 3; <7.0 → discard + log. When disabled, all drafts default to Tier 3 (human-only).
- **FR-I6** The intelligence layer holds no X credentials and no write tools. It only writes proposal rows into `state.db`.
- **FR-I7 — Cross-time self-dedup.** Also reject drafts above the cosine threshold against the operator's own recent executed posts/replies (from `execution_ledger` content), preventing repeated takes across different threads.
- **FR-I8 — Ideation drafting.** On an operator seed (topic/angle sent via the bot, `source=ideation`), the drafter expands it into original post/thread candidates for review — same quality gate, no discovery parent.
- **FR-I9 — Algorithm-aware scoring.** Score each draft with a locally vendored copy of X's open-source ranker (`xai-org/x-algorithm`) and prefer the top-predicted candidate. Weights come versioned from the repo and are re-pulled on update; never hardcode blog-reported numbers. Store the predicted score in `action_queue.algo_score`.
- **FR-I10 — Negative-signal gate.** Estimate block / mute / report / "show less" risk for a draft and drop high-risk ones — these signals cut account-wide reach, not just the single post. Record the risk in `linter_flags`.
- **FR-I11 — Author-engagement bias.** Prefer replies that invite the original author to respond (an author-engaged reply is the highest-weight signal) and that create curiosity driving profile visits (tracked in `outcomes.profile_visits`).

### 5.3 Control plane (FR-C)
- **FR-C1** Push a formatted draft card per `PENDING_REVIEW` item with inline controls: **Approve Now**, **Edit**, **Hold**, **Drop**. Tier 2 cards show a countdown to auto-release.
- **FR-C2** Support commands: `/mode away`, `/mode active`, `/pause`, `/resume`, `/status` (remaining 24h caps, queue depth, last audit result, active breaker).
- **FR-C3 — Inactivity detector.** If no human command or tap for 24h, switch to AWAY: cut caps ~40–50%, raise auto-release threshold to 9.0, pause follows.
- **FR-C4** Every operator action updates `system_state.last_human_interaction_at`.
- **FR-C5 — Content input.** The operator submits original content via the bot: `/post <text>` queues a Tier 3 original (`source=manual`); `/schedule <when> <text>` sets `scheduled_for`; `/draft <topic>` triggers ideation drafting (FR-I8); `/queue` lists pending items.
- **FR-C6 — Evergreen buffer.** Pre-approved originals (`source=manual`, no `scheduled_for`) are held in the queue and dripped by the scheduler during low-discovery windows to keep cadence natural.
- **FR-C7 — Stats.** `/stats` reports 14-day follow-back %, reply→engagement rate, net follower delta, and actions spent (serves G8).
- **FR-C8 — Morning digest.** Optionally batch the overnight queue into one digest message to swipe through, instead of N separate cards.
- **FR-C9 — Kill-switch.** `/killswitch` sets `system_state=PAUSED` immediately, a hard stop independent of the automatic breakers.

### 5.4 Autonomy tiers (FR-A)
- **FR-A1** **Tier 1 — Full auto:** discovery scrapes, scoring, warm-up likes, research bookmarks. Runs within caps + jitter, no card.
- **FR-A2** **Tier 2 — Timed veto (opt-in):** high-confidence replies (15–25 min window) and quotes/vetted follows (2–4h window) auto-release when the timer expires if not vetoed and still before `expires_at`. Disabled by default; enabled only after calibration.
- **FR-A3** **Tier 3 — Strict human-only:** original posts/threads, mega-account replies, borderline drafts, periodic unfollows. Holds until approved; transitions to `EXPIRED` if untouched.
- **FR-A4 — Default posture.** On a fresh deployment the system runs in **dry-run** (FR-E8): writes are simulated and logged, never executed. Beyond dry-run, auto-release is OFF and everything is Tier 3 (batch review). Live writes, then Tier 2 timed veto, are unlocked by explicit config only after the operator validates draft quality and reply visibility.

### 5.5 Execution (FR-E)
- **FR-E1** A deterministic scheduler is the sole component authorized to invoke the browser worker.
- **FR-E2** On each jittered tick the scheduler: checks `system_state` (exit if PAUSED); expires overdue `PENDING_REVIEW` items; promotes eligible Tier 2 items past `auto_release_at`; skips items whose `scheduled_for` is in the future; verifies rolling 24h caps from `execution_ledger`; pops **at most one** ready action; executes it live, or in dry-run logs the intended action to `audit_log` without a browser write; enforces a randomized 3–12 min cooldown.
- **FR-E3** Execution runs through the operator's primary account's persistent browser profile on the residential IP. Bulk-automation and DM modules disabled.
- **FR-E4** Every executed write appends an immutable row to `execution_ledger` with the resulting tweet ID.
- **FR-E5** Caps are enforced from the ledger (source of truth), never from an in-process counter.
- **FR-E6 — Triggered warm-up.** Do not queue a follow on a fixed timer. Require a prior warm-up interaction (reply or like) AND a positive response from the target (they liked or replied); only then queue the follow.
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

- **NFR-1 Local-first.** Runs on one machine; the only external calls are optional LLM API requests. No operator PII leaves the machine.
- **NFR-2 Resilience.** Services auto-restart with backoff; restart never resets caps (ledger is durable). WAL mode; `busy_timeout=5000`.
- **NFR-3 Stealth.** Jittered intervals, human-hours gating, randomized cooldowns, persistent browser profile, residential IP for writes, burner egress separable from the primary.
- **NFR-4 Idempotency.** `action_queue` enforces `UNIQUE(action_type, target_tweet_id)`; no action is executed twice.
- **NFR-5 Auditability.** `execution_ledger` is append-only and immutable.
- **NFR-6 Maintainability.** Pinned dependencies; weekly upstream update check; two services + one timer; readable, commented-where-non-obvious code.
- **NFR-7 Privacy/security.** LLM layer credential-free; scraped content treated as untrusted; secrets in a local config file never logged.

## 8. Acceptance criteria (per phase)

- **AC-1 (Phase 1):** 72h of continuous ingestion with zero outbound writes; `discovered_posts` populated with correct thread context; no burner cooldown lockouts.
- **AC-2 (Phase 2):** Linter + injection screen reject a labelled test set correctly; drafts on 50–100 real ingested posts are rated acceptable by the operator at ≥70%.
- **AC-3 (Phase 3):** Full state machine exercised in dry-run (`PENDING_REVIEW → APPROVED/EXPIRED`) with the Telegram card loop, auto-release still OFF.
- **AC-4 (Phase 4):** Breakers verified by fault injection (forced 429, forced hidden reply); 7–14 days of Tier 3-only execution at 4–6 actions/day with clean reply visibility before Tier 2 is unlocked.

## 9. Roadmap

1. **Phase 1 — Foundation + read pipeline (Week 1).** Init `state.db` (WAL); configure 1–2 burners in twscrape via cookies; build List poller + top-5 reply enricher; validate ingestion, zero writes.
2. **Phase 2 — Intelligence + quality gate (Week 2).** Candidate scorer; write personal few-shot style file; Stage 1 linter + local embeddings; injection screen; negative-signal gate; vendor and wire X's open-source ranker (`xai-org/x-algorithm`) as the algorithm-aware scorer; calibrate the critic offline against 50–100 real posts.
3. **Phase 3 — Control plane + dry run (Week 3).** Telegram bot (approval cards + `/post`, `/schedule`, `/draft`, `/queue`, `/stats`, `/killswitch`); content-input + ideation lane; wire XActions to the primary browser in dry-run/manual-approval; test full transitions with auto-release OFF.
4. **Phase 4 — Breakers, outcomes, gradual autonomy (Week 4).** Visibility + reach auditor and breakers live; outcome sampling + persona feedback loop (FR-O5) on. Leave dry-run, then run Tier 3-only live at a low fixed rate for 7–14 days; verify clean visibility; then unlock Tier 2 timed veto and AWAY throttling. Once outcome data accumulates, enable the strategy-portfolio bandit (FR-E9).

## 10. Open questions

- Burner egress: separate proxy per burner, or accept IP correlation with the primary? (Security trade — see ARCHITECTURE §Security.)
- Critic model choice: local (Ollama) for cost/privacy vs. hosted (OpenRouter) for judgment quality.
- Few-shot corpus size and refresh cadence for the operator's voice.
- Vet `xai-org/x-algorithm` directly (weights, license, maintenance) before vendoring the scorer; blog-reported weights are unreliable.
