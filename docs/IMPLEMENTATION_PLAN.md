# TwiX implementation plan

Updated 2026-12-01. Planned work unless marked verified.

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
- Media has no layer today: no media column in `action_queue`, no media
  placeholder in the XActions command template, executor passes text `content`
  only. **Phase 6 adds the queue, review, and dry-run layers** (bot photo
  ingest, a nullable media column, an executor placeholder), reusing `post`
  rather than a new action type. **Live media posting stays gated** on an
  external XActions CLI that can perform X media upload, which is unverified.
- XActions is an operator-configured subprocess CLI returning one JSON
  confirmation; its command is currently unset, so the live write path is
  unverified. This is a known gap, not new code.

### Media reality

X embeds image and video only. PDF becomes rendered page-images or a link; HTML
becomes a screenshot or a link. The operator forwards an image with a caption to
the bot (or posts by hand); TwiX queues, reviews, and dry-runs it, and may draft
the caption or render a markdown card to PNG. Live posting waits on a
media-capable adapter.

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

### 0. Stabilize the baseline (in flight)

Land the uncommitted hardening: Telegram `allowed_updates` polling fix,
dispatch-mode line in `/status`, the drafter warning on invalid candidates, and
real search terms. Run the read-only discovery soak; confirm an expired session
is reported and the breaker holds. **Exit:** routine discovery and Telegram
review run cleanly without any new code.

### 1. 9Router gateway provider (the spine)

Add the `gateway` provider to `llm.py` (`resolve_provider`, `local_seed_config`,
`complete`) targeting `{gateway_url}/chat/completions`. Add `config/settings.yaml`
keys (gateway URL, optional auth env var) and `.env.example` entries. Enforce
strict raw-JSON output; `complete()` returns `None` on timeout/auth/rate-limit so
the gate defers cleanly. The `gateway` provider, the settings/env keys, and the
two voice-profile prompts (Sharp Peer for replies/quotes, formal for originals)
are landed on `feat/content-engine`. Remaining: fill
`config/prompts/persona_examples.md` with at least three real samples — drawn
from a reference account the operator designates, since the operator has no prior
content of this kind — before judging draft quality; today it holds only
placeholders, so every draft inherits generic voice.
**Exit:** an offline fake and a configured gateway both return valid drafts (met);
real 9Router endpoint and persona samples pending.

### 2. Original text posts (lane D)

Reuse the existing `post` write path. Source = operator submit
(`enqueue_manual`, already `post`), plus content replicated or adapted from the
curated accounts that lane B already surfaces — no dedicated GitHub adapter,
since many accounts already post trending repos and lane B covers them. Draft
via the gateway in post voice, run the existing gate (lint, dedup, grounding),
write one `PENDING_REVIEW` row, review in Telegram, finish in `DRY_RUN`. Add a
**deterministic grounding check**: every number, version, or benchmark in a
draft must appear verbatim in the cited source the operator supplied — a regex
check, no LLM — because a wrong fact posted as the operator's own is the costliest
failure. Still cite the repo/paper. Configure and verify the live XActions `post`
command with a single human-approved canary; this send-path work runs in parallel
and does not block drafting, which reaches `DRY_RUN` with no live path.
**Exit:** a grounded original post is reviewed and reaches `DRY_RUN`; the live
`post` canary is confirmed against X and the ledger.

### 3. Curated quote-takes (lane B) — landed

`ingest.fetch_watched` pulls recent original posts from
`discovery.watched_accounts`; `ingest.curated_posts` normalizes fresh originals;
`gate.process_curated` drafts one quote-take per post — quote-only (the drafter
restricts candidates and applies the Sharp Peer voice, so no separate
intent-router module is needed), Tier 3, no auto-release, `source='curated'`,
reusing the existing lint, injection screen, dedup, and atomic duplicate guard.
The worker runs the lane each cycle after discovery. **Exit (met offline):**
watched posts yield quote-take drafts that pass the gate and reach `DRY_RUN`;
skip paths create no action. Pending: real persona samples, a batched Telegram
review digest, and the live `quote` canary.

### 4. Hard replies (lane C)

The on-demand difficult-reply workflow, in Sharp Peer voice. Start local: a CLI
(`scripts/draft_response.py`) takes an operator goal and selected context, makes
one gateway call, and validates strict JSON `{decision: draft|clarify|skip,
rationale, evidence}`. Keep private text out of command arguments and shell
history. Then integrate the public path through the existing reply gate behind an
opt-in `/reply-help <post ID>` in `bot.py`, Tier 3, no auto-release. Keep gateway
calls off the bot event loop and outside SQLite write transactions. The private
path stays local-only: no private text in SQLite, Telegram, logs, or remote
requests, and no public fallback if local inference fails. **Exit:** a valid
public reply reviews in Telegram and finishes in `DRY_RUN`; a private excerpt
drafts locally with no send path.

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

Let the operator forward an image with a caption to the bot and have TwiX queue,
review, and dry-run it as a `post` with media — reusing the `post` write type,
not a new action type, so caps, scheduler, and gate stay untouched. Four pieces:

- **Bot ingest:** a `MessageHandler(filters.PHOTO | filters.Document.IMAGE)` in
  `bot.py` downloads the Telegram file to a local path, takes `message.caption`,
  and enqueues a `post` row referencing the path.
- **Schema:** one nullable `media_paths` column on `action_queue` (a JSON list of
  local file paths, not blobs); idempotent add in `init_db.py`.
- **Executor:** a `{media}` placeholder in the XActions command template so the
  CLI receives the paths; the confirmation path is unchanged (still a `tweet_id`).
- **Gate:** a lint branch for media posts (caption length, require at least one
  file).

These pieces are adapter-independent: the whole forward → queue → review →
`DRY_RUN` path builds and tests offline now, with a focused test. **Live posting
is gated** on the external XActions CLI actually performing X media upload
(chunked INIT/APPEND/FINALIZE to a `media_id` attached to the tweet); TwiX only
passes paths. Live media is a real write, so it keeps human approval and the same
canary verification as any send. **Exit:** a forwarded image is queued, reviewed,
and reaches `DRY_RUN`; live posting is enabled only once a media-capable adapter
is confirmed and canary-verified.

## Deferred / out of scope

- **Live media posting.** The forward → queue → review → dry-run path ships in
  Phase 6; going live is gated on a verified media-capable XActions CLI. Until
  then media reaches `DRY_RUN` only, and the operator can still post by hand. An
  optional local markdown-to-PNG card render (Playwright) sent to Telegram is a
  convenience on top.
- **Retweet.** Use `quote` instead.
- **Telegram-channel news source.** Add later as a second source adapter; no
  pipeline change required.
- **Automated send without a human tap.** X requires prior written approval for
  AI-powered automated replies and retweets. The human approval is the
  compliance boundary; never wire auto-release for these types.
  [X automation rules](https://help.x.com/en/rules-and-policies/x-automation)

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

## Behavioral humanization

Two layers, split by where the behavior lives:

- **Timing — TwiX, already present.** The scheduler executes only within
  `waking_hours`, jitters its tick (`scheduler_tick_minutes`), randomizes the
  cooldown between actions (`cooldown_minutes`), jitters discovery polling
  (`list_poll_minutes`), and caps per-type daily volume from the durable ledger.
  Extend only if a gap shows: optional jitter on the daily caps and occasional
  skipped slots so volume is not suspiciously flat.
- **In-session browser behavior — XActions adapter, not TwiX.** Mouse paths,
  typing cadence, scroll, dwell, and non-deterministic element interaction happen
  inside the browser session, which TwiX does not drive — it shells out to the
  adapter CLI and reads one JSON confirmation. So human-like interaction is an
  **adapter requirement**, listed alongside the adapter's other capabilities
  (media upload, confirmation contract). TwiX has no browser and cannot add mouse
  movement; do not plan it as TwiX code.

This is pacing to stay within human norms for one human-approved account, not a
way to bypass X rules. Automated posting that X requires approval for still needs
it; humanization does not grant that permission.
