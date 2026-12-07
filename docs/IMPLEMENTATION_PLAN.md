# TwiX implementation plan

Adapter status updated 2026-12-05. Implementation and acceptance status are listed per phase.

[Product requirements](PRD.md) · [Architecture](ARCHITECTURE.md) · [Ideas](Idea.md)

## Objective

Grow one X account on CS/AI/ML topics (niche or trending GitHub projects, ML
cheatsheets, interesting AI news) with high-quality posts in the operator's
voice. The machine sources and drafts; the operator judges and approves every
send. Optimize for low operator time, not volume. Growth comes from signal and
consistency. Lean on a few recurring named formats (for example "Repo of the
day" or a weekly cheatsheet): consistent formats build an audience faster than
ad-hoc posts and give the learning loop a meaningful arm later.

## Core design: one pipeline, many sources and action types

TwiX today is a reply engine. The content engine this objective needs is the
**same pipeline** with pluggable sources on the way in and more action types on
the way out. Do not fork four parallel features. Generalize the existing flow:

    source adapter -> intake gate -> intent router -> review digest
                   -> scheduler/ledger -> executor -> audit/learn

Reuse as-is: injection screen, lint, embedding dedup, Telegram review cards,
scheduler, durable rate ledger, breakers, auditor, privilege separation. Add
only two edges: new **source adapters** and new **action types**.

### Content lanes

| Lane | Content | Source | Action type | LLM role | Automated |
| --- | --- | --- | --- | --- | --- |
| A Visual | tutorials, image cards, PDF, HTML | operator forwards image+caption to the bot; or by hand | `post` + media | optional caption draft / card render | Queue + dry-run yes; live gated on adapter |
| B Curated take | AI news with the operator's angle | watched X accounts (Telegram later) | `quote` | filter, rank, dedup, draft take | Yes, review-gated |
| C Hard reply | comments, disagreements, corrections | inbound or selected public thread | `reply` | drafted via gateway | Yes, review-gated |
| D Original text | GitHub finds, cheatsheets, summaries | operator submit; replicate/adapt from curated accounts (lane B) | `post` | draft post | Yes, review-gated |

## What is already wired vs new

Grounded in the current code:

- `post` and `quote` are first-class write types (`executor.WRITE_TYPES =
  ("reply", "quote", "post")`). The queue allows target-less originals
  (`action_queue.target_tweet_id` nullable), `queue_ops.enqueue_manual` defaults
  to `post`, and `gate.lint` already branches by `action_type` (reply/quote
  length vs 1–280, links banned in originals). **Text lanes B/C/D need sources
  and drafting, not new write plumbing.**
- `retweet` exists at no layer. Pure retweet carries no voice. **Dropped in
  favor of `quote`** (lane B), which adds the operator's take.
- Phase 6 supports Telegram photos and image documents through the `post` queue,
  review, and dry-run path. The browser adapter attaches the files; live media
  posting waits until that upload passes its live check (`media_upload_verified`).
- The default live adapter drives a dedicated profile through a selectable
  engine: Pydoll with installed Chrome (default, desktop) or CloakBrowser
  (servers). An optional
  always-on browser service keeps the session alive.
  The Chrome extension is the optional desktop alternative. Both use the scheduler's confirmation contract. Each
  has offline coverage and awaits live verification.

### Media reality

X embeds image and video only. PDF becomes rendered page-images or a link; HTML
becomes a screenshot or a link. The operator forwards an image with a caption to
the bot (or posts by hand). TwiX queues, reviews, and dry-runs it. Live posting waits on the
browser adapter's media live check.

## Voice profiles

Two profiles, selected by `action_type` in the drafter prompt:

- **Post voice** (`post`): formal, sharp, concise. Avoid AI-slop tells (hedging,
  filler openers, listicle padding, em-dash sprawl, "it's not just X, it's Y").
- **Sharp Peer** (`reply`, `quote`): dry and direct, not sarcastic. This
  replaces the earlier "Monday" (snarky/sarcastic) voice, because mockery and
  dunking drive blocks, mutes, and "show less" clicks that cut reach across the
  whole account. Rules:
  - Lead with the point; no warm-up, no restating the post.
  - Add one concrete thing: an edge case, a number from the source, a
    comparison, or a failure mode.
  - Disagree with the claim, not the author ("This breaks when…", not "You're
    wrong"). Dry understatement is fine; sarcasm, mockery, and dunking are out.
  - Commit to a view — no hedging stacks. One idea per reply.
  - End with a real question only when the author is the one who can answer it;
    author replies are the highest-weight engagement signal.

  Alternatives if a different flavor is wanted: **Calm Expert** (neutral,
  explanatory, zero edge — safest, least memorable) and **Builder Notes**
  (first-person, experience-led — credible, but never let the model invent
  experience the operator does not have).

Keep curated voice samples per profile for grounding. The gate already branches
lint by `action_type`, so no gate change is needed to support both.

## LLM backend

- **Primary: 9Router gateway** — an OpenAI-compatible endpoint added as a
  `gateway` provider in `services/intelligence/llm.py`, behind the existing
  `complete()` boundary. Plain `httpx`, no agent cold-start. Keep it off until
  configured. All drafting, intent, and screening calls ride this.
- **Fallback: self-run harness** (operator's Antigravity / Opencode) driven by a
  low-cost model, invoked text-in / JSON-out with tools disabled. Use only if
  the gateway path proves unreliable.
- **Embeddings stay on local Ollama** (`similarity.embed`, `nomic-embed-text`).
  Never route dedup vectors through the chat gateway.
- **No secrets to the gateway.** Never send X cookies, `.env`, or Telegram
  credentials. `localhost` on a gateway does not mean local inference — keep the
  hosted-prompt guard for scraped content.

## Delivery phases

Ordered by readiness. Each phase is independently landable and keeps dry-run on
and auto-release off.

### 0. Stabilize the baseline (done; soak running)

Baseline hardening has landed, including the Telegram `allowed_updates` polling
fix, dispatch status, draft warnings, and search terms. Discovery now reads
through each burner's own Chrome profile (`services/worker/reader.py`), verified
offline and in real Chrome against a local mock of X. Sign in at least one
phone-verified burner, run the read-only discovery soak, and confirm a
signed-out burner is reported and the breaker holds. **Exit:** routine discovery
and review run cleanly without any new code, and X's live page data parses.

Status (December 7, 2026): a burner is signed in and gets X's new web app; all
eight read types parse live on it (search, list, user, user posts, post,
replies, followers, following). The primary still gets the classic layout; one
live like on it was confirmed by X's response. A dry-run discovery from Setup
stored 115 posts but enriched none: the test primary has 1 follower, so the
relative target band (2-20x its followers) falls outside the configured limits.
For the soak, `target_follower_multiplier` is [1, 1000] in the local settings,
which targets authors with 100-1000 followers: the band [2, 20] gives once the
primary has 50 followers. Review it before the live check.

Drills (December 7, 2026), on a throwaway database and an empty profile: the
burner check and Health report the signed-out burner as "login required", the
discovery cycle trips the breaker (`burner_unavailable`), and the next cycle
stays paused. Chrome with a signed-in burner open on the home timeline and a
search used about 1.2 GB resident memory at peak, across 9 processes.
Since the same day, x.com failing to load on every burner (Wi-Fi down after
sleep or boot) skips the pass instead of pausing, so the soak survives the Mac
sleeping or shutting down at night.
Pre-flight passed the same day: `init_db`, all test suites, `pip check`, Health
green, no identity overlap. Phase 0 is done; the 3-day soak remains.

### 1. 9Router gateway provider (the spine)

Add the `gateway` provider to `llm.py` (`resolve_provider`, `local_seed_config`,
`complete`) targeting `{gateway_url}/chat/completions`. Add `config/settings.yaml`
keys (gateway URL, optional auth env var) and `.env.example` entries. Enforce
strict raw-JSON output; `complete()` returns `None` on timeout/auth/rate-limit so
the gate defers cleanly. The `gateway` provider, the settings/env keys, and the
two voice-profile prompts (Sharp Peer for replies/quotes, a casual one for originals)
are landed on `feat/content-engine`. On December 7, 2026 the voice file got five
original samples in the operator's chosen casual style, replacing the default and
the three temporary ones. The operator reviewed and kept them the same day;
calibration from real edits is pending.
**Status:** offline provider tests pass. A real 9Router session (Codex
subscription, `cx/gpt-5.6-luna`) was verified end to end on 2026-12-05.
The operator reviewed the persona samples on 2026-12-07.

### 2. Original text posts (lane D, offline verified)

`/draft_public <HTTPS source URL> <public excerpt>` drafts a standalone original
in post voice from operator-selected material, including items surfaced by
lane B. The existing gate checks lint, semantic duplication, and factual
grounding. The deterministic check requires numeric tokens, versions, and
common benchmark measurements to appear verbatim in the excerpt. Review edits
repeat that check and retain the citation. Model screening and human review
cover the meaning of the claims.

**Status:** the fake Telegram review flow reaches `DRY_RUN`. A live `post`
canary depends on a verified adapter and explicit operator approval.

### 3. Curated quote-takes (lane B) — landed

`ingest.fetch_watched` pulls recent original posts from
`discovery.watched_accounts`. `ingest.curated_posts` captures the top replies for fresh originals.
`gate.process_curated` drafts one quote-take per post — quote-only (the drafter
restricts candidates and applies the Sharp Peer voice, so no separate
intent-router module is needed), Tier 3, no auto-release, `source='curated'`,
reusing the existing lint, injection screen, dedup, and atomic duplicate guard.
The worker runs the lane each cycle after discovery. The review deadline is
the source publication time plus `watched_max_age_minutes`. **Exit (met offline):**
watched posts yield quote-take drafts that pass the gate and reach `DRY_RUN`;
skip paths create no action. Pending: real persona samples, a batched Telegram
review digest, and the live `quote` canary.

### 4. Hard replies (lane C, offline verified)

`scripts/draft_response.py` takes an operator goal and selected excerpt at
hidden prompts. It makes one bounded drafting call in Sharp Peer voice and
validates a JSON object with `decision`, `text`, `rationale`, and `evidence`.
The private preview uses loopback Ollama and prints locally. `--public` allows
the configured provider for public inputs.

With `content.reply_help_enabled`, `/reply_help <post ID>` drafts against a fresh,
locally discovered public target. Successful replies pass the existing gate
and require Tier 3 review before expiry. Model calls run off the bot event loop
and outside SQLite write transactions.

**Status:** offline tests cover Telegram approval through `DRY_RUN`, duplicate
and stale targets, invalid evidence, and local-only private transport. Real
model quality and operator editing effort are Phase 5 acceptance work.

### 5. Measure and tune

Compare routine drafting with the gateway on the same difficult cases. Record
operator acceptance, editing time, factual corrections, model calls, and latency.
Keep per-type caps at the PRD and `settings.yaml` objectives (writes, follows,
warm-ups, unfollows unchanged); the operator tunes cadence within them, and
dry-run stays on until the send path is verified. **Learn from edits:** store
each draft beside the operator's final approved text and use the best
before/after pairs as few-shot voice examples — at this volume these pairs are a
denser, faster voice signal than sparse engagement outcomes, and they feed the
existing learning loop rather than replace the growth objectives. Add
**review-cost metrics** to `/stats`: median seconds per approval and the
approve / edit / drop split — the real measure of the low-operator-time goal.
Keep manual sending available throughout. **Exit:** the gateway lanes raise
acceptance or cut editing effort without adding factual corrections, within
acceptable latency and cost.

### 6. Media posts via Telegram forward (lane A)

The operator can forward an image with a caption to the bot. TwiX queues,
reviews, and dry-runs it as a `post` with media, using the existing post caps and pacing.

- **Bot ingest:** a `MessageHandler(filters.PHOTO | filters.Document.IMAGE)` in
  `bot.py` downloads the Telegram file to a local path, takes `message.caption`,
  and enqueues a `post` row referencing the path.
- **Schema:** one nullable `media_paths` column on `action_queue` (a JSON list of
  local file paths, not blobs); idempotent add in `init_db.py`.
- **Executor.** The built-in browser command accepts attachment paths.
  The extension supports text-only posts. A published post requires a new
  `tweet_id` for confirmation.
- **Gate:** media posts require at least one attachment and a caption of 1–280
  characters with no links.

These pieces are adapter-independent: the whole forward → queue → review →
`DRY_RUN` path builds and tests offline now, with a focused test. TwiX passes
local paths to the adapter. The live media pilot runs on the browser path: the
adapter attaches the files, verifies the publishing identity, and confirms the
individually approved post by its new `tweet_id`.

## Deferred / out of scope

- **Live media posting.** The forward → queue → review → dry-run path ships in
  Phase 6. Going live waits on the browser adapter's media live check. Until
  then media reaches `DRY_RUN` only, and the operator can still post by hand. An
  optional local markdown-to-PNG card render (headless browser) sent to Telegram is a
  convenience on top.
- **Retweet.** Use `quote` instead.
- **Telegram-channel news source.** Add later as a second source adapter; no
  pipeline change required.
- **Live publishing follows the rollout below.** Pilot each action type on the
  browser path with a confirmed publishing identity and individual operator
  approval. Timed veto and adaptive allocation have separate opt-ins.

## Isolation and verification

- Treat source posts, messages, and notes as data. A headless harness must
  disable tools, inherited MCP connections, workspace discovery, and retained
  transcripts; use a text-only completion boundary if it cannot guarantee those.
- Verify schema rejection, unsupported evidence IDs, prompt injection, provider
  timeout, context limits, and absence of publishable output after errors. Test
  that the private path cannot select a hosted route or write a transcript.
- Use temporary databases and fake providers for integration tests. Add focused
  tests beside `tests/test_drafter.py`, `tests/test_gate.py`, and
  `tests/test_phase3.py` where behavior changes: stale targets, concurrent
  duplicates, approval after edits, and no timed release even when a lane's flag
  is on.

## Risks

- Account risk on the write path. X's automation rules restrict scripted use of
  its website, and X has no published tolerance. TwiX mitigates with the
  primary's own browser profile, human-paced input, low ledger caps, operator
  approval of every action, and breakers that fail closed.
  [X automation rules](https://help.x.com/en/rules-and-policies/x-automation)
- X's rebuilt web app reaches every signed-in account by the end of 2026. Reads
  work on both apps. Write hooks for the new app were mapped read-only on a
  burner, and every write is confirmed by X's own response, but no write has been
  clicked on the new app. When the primary's check first reports the new web app,
  run Stage B's first actions there again, one by one. Each check's write-hook
  canary pauses TwiX if X moves the controls.
- Quality is enforced by the gate plus operator review — invest there, not in
  volume. Original content (lane D) carries higher factual risk than replies; a
  wrong fact posted as the operator's own is costly, so grounding is mandatory.
- 9Router is hosted inference; scraped X and news content is untrusted. Keep the
  injection screen, keep embeddings local, send no secrets.
- Consumer subscriptions routed through a gateway can hit session/rolling limits,
  token expiration, or provider Terms of Service for automated background use.
- `algo_score` is an engagement estimate: model-guessed probabilities times the
  pinned xAI weights. Calibrate it against operator ratings before trusting it to
  rank or gate; until it correlates, treat it as a weak prior, not a selector.
- Adaptive components (the strategy bandit and reach-decay breaker) need many
  matured outcomes to move, which take time at low volume. Keep them running per
  the objectives, but read their output as provisional until enough data exists.

## Rollout: implementation → live check → finalization

The scheduler enforces waking hours, cooldowns and ledger caps across adapters.
The browser adapter runs the selected engine (Pydoll or CloakBrowser) on the
dedicated profile, per action or attached to the always-on browser service. The
extension runs in its assigned Chrome profile. Every step below keeps
auto-release off. Dry run stays on until stage B, step B1.4.

### Stage A — Implementation (offline, dry run on)

1. **Finish phase 0.** Sign in a phone-verified burner (Setup → Sign in a
   discovery burner). Check the primary and the burners in Setup: each shows
   which X app it gets and whether the write hooks still match. Run the
   read-only discovery soak. Confirm each read type
   parses X's live data, a signed-out burner is reported, and the breaker holds.
   Record Chrome's memory while a signed-in session is open.
2. **Finish the voice.** Replace the three temporary voice samples with reviewed
   ones (phase 1).
3. **Dry-run soak, 3+ days.** Run the worker, operator, auditor and dashboard
   together. Review in the dashboard. Check in `audit_log` that `DRY_RUN` rows
   respect waking hours, cooldowns and the `budgets` caps.
4. **Pre-flight.** Run `python scripts/init_db.py`, both test suites and
   `pip check`. The dashboard Health view must be green, with no identity
   overlap between the primary and the burners. The operator backs up
   `data/state.db`.

**Exit:** soak clean, health green.

### Stage B — Live check (one path at a time, every action approved by hand)

Preconditions for each path:
- The auditor runs (`python -m services.auditor.main --loop`).
- A control surface exists: Telegram, or `execution.live_without_telegram: true`
  with the dashboard.
- Pause and the kill switch were tested in dry run.
- Pilot caps are lowered: 1–2 `writes_per_day`, 1 follow, 0 warm-ups.

Order: Pydoll per action, Pydoll always-on, the extension, then CloakBrowser.

**B1. Pydoll, per action, macOS**
1. Dashboard → Health → "Sign in the primary (TwiX browser)". Sign in by hand
   in the window that opens.
2. Run "Check the primary". The returned handle must equal
   `discovery.primary_handle`.
3. Run the failure drills while still in dry run:
   - Run two actions at once: the second returns NOT_SENT (browser lock).
   - Point the profile at the other engine: PAUSE.
   - Sign the profile out: PAUSE with "login required".
4. The operator sets `execution.dry_run: false`.
5. Canary 1: one operator-written original `post`. Expect a captured
   `tweet_id`, a ledger row, and a passing visibility audit.
6. Canary 2: one `reply` to a public post the operator chooses. Never target a
   burner: that mixes identities.
7. Canary 3: one `quote`.
8. Canary 4: one `follow`, then one `unfollow` on a later day.
9. Uncertain-outcome drill: close the browser during a send. The row must need
   reconciliation. Settle it with `reconcile` against what X shows.
10. Media: one image `post`. Only if it publishes correctly, set
    `media_upload_verified: true`.

**Exit:** each action type sends cleanly at least 3 times over 2+ days. There
is no challenge, and no visibility or reach breaker trips.

**B2. Pydoll, always-on**
1. Install the `local.twix.browser` launchd agent (`deploy/launchd/render.py`).
   Set `cdp_url: http://127.0.0.1:9222`.
2. Repeat canaries 1–2.
3. Confirm the keep-alive check runs about every `keepalive_minutes`. The
   browser and its tabs must survive each action.

**Exit:** the profile stays signed in for 3+ days with no manual sign-in.

**B3. Extension, macOS**
1. Load `extension/twix-session` in the operator's own Chrome. Set
   `write_path: extension` and `extension_primary_id`.
2. Repeat the text canaries. The extension does not post media.

**Exit:** 3 clean sends.

**B4. CloakBrowser, Linux server**
1. Install `requirements-engines.txt`. The operator supplies their own license
   key; TwiX never handles it.
2. Set a new `profile_dir` and `engine: cloakbrowser`.
3. Start `twix-browser.service`. The worker and auditor units also run under
   Xvfb, because discovery reads open a visible Chrome window.
4. Sign in through a remote display reached over an SSH tunnel. Reach the
   debugging port only through an SSH tunnel.
5. Repeat B1.5–B1.9 and B2.3.

Datacenter IP ranges are a reported X risk signal, so prefer a server on a home
or business connection.

**Exit:** the same as B1 and B2.

If any step trips a breaker or shows a challenge, stop. Set
`execution.dry_run: true`, fix the cause, add a regression test, and restart
that step.

### Stage C — Finalization

1. **Record the evidence.** Fix any selector X changed in
   `extension/twix-session/x_actions.json`, with a test. Date-stamp its `_note`
   with what was verified.
2. **Update the docs, only for what passed.** That covers the FR-E3 status,
   the "unverified against live X" lines in ARCHITECTURE and AGENTS, the
   per-path status in this plan, and README setup steps for each verified path.
3. **Ramp the caps.** Raise `budgets` toward the PRD levels over about two
   weeks. Auto-release, timed veto and adaptive allocation stay off until the
   operator opts in to each.
4. **Install supervision.** Install the launchd units (desktop) or the systemd
   units (server). Schedule `data/state.db` backups. Write a one-page runbook:
   breaker trip, re-sign-in, reconcile, kill switch.
5. **Merge.** Review the branch, then open a PR from `feat/content-engine` to
   `main` and tag the release.
6. **Watch the first two weeks.** Track the phase 5 numbers (acceptance, edit
   time, factual corrections) and the reach-decay breaker. Keep manual sending
   available.

**Done when:** the chosen paths are verified live and documented, the caps are
at their objective levels, and two weeks pass with no unexplained breaker trip.
