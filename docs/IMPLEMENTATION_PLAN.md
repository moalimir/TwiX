# TwiX implementation plan

Updated 2026-12-01. Planned work unless marked verified.

[Product requirements](PRD.md) · [Architecture](ARCHITECTURE.md) · [Ideas](Idea.md)

## Objective

Grow one X account on CS/AI/ML topics (niche or trending GitHub projects, ML
cheatsheets, interesting AI news) with high-quality posts in the operator's
voice. The machine sources and drafts; the operator judges and approves every
send. Optimize for low operator time, not volume. Growth comes from signal and
consistency.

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
| A Visual | tutorials, image cards, PDF, HTML | operator, by hand | `post_with_media` | caption draft only | No — manual, caption-only |
| B Curated take | AI news with the operator's angle | watched X accounts (Telegram later) | `quote` | filter, rank, dedup, draft take | Yes, review-gated |
| C Hard reply | comments, disagreements, corrections | inbound or selected public thread | `reply` | drafted via gateway | Yes, review-gated |
| D Original text | GitHub finds, cheatsheets, summaries | operator submit; trending feed later | `post` | draft post | Yes, review-gated |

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
- Media exists at no layer: no media column in `action_queue`, no media
  placeholder in the XActions command template, executor passes text `content`
  only. **Lane A stays manual.** Automating it would need a schema column, an
  executor placeholder, a render step (PDF to page-images, HTML to screenshot),
  and — unverified — an XActions CLI that performs X media upload. Out of scope
  until that external capability is confirmed.
- XActions is an operator-configured subprocess CLI returning one JSON
  confirmation; its command is currently unset, so the live write path is
  unverified. This is a known gap, not new code.

### Media reality

X embeds image and video only. PDF becomes rendered page-images or a link; HTML
becomes a screenshot or a link. Lane A posts are produced and uploaded by the
operator by hand; TwiX may draft the caption only.

## Voice profiles

Two profiles, selected by `action_type` in the drafter prompt:

- **Post voice** (`post`, `quote`): formal, sharp, concise. Avoid AI-slop tells
  (hedging, filler openers, listicle padding, em-dash sprawl, "it's not just X,
  it's Y").
- **Monday voice** (`reply`): sharp, snarky, sarcastic, direct. Only for
  replies, never originals.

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
the gate defers cleanly. Add the two voice-profile prompts in `config/prompts/`.
**Exit:** an offline fake and a configured gateway both return valid drafts; no
provider configured leaves the path off.

### 2. Original text posts (lane D)

Reuse the existing `post` write path. Entry = operator submit (`enqueue_manual`,
already `post`); a trending/GitHub feed adapter is optional later. Draft via the
gateway in post voice, run the existing gate (lint, dedup, grounding), write one
`PENDING_REVIEW` row, review in Telegram, finish in `DRY_RUN`. Add a grounding
rule: cite the repo/paper, never invent numbers or benchmarks. Then configure
and verify the live XActions `post` command with a single human-approved canary.
**Exit:** a grounded original post is reviewed and reaches `DRY_RUN`; the live
`post` canary is confirmed against X and the ledger.

### 3. Curated quote-takes (lane B)

Add a **watched-X-accounts source adapter** (twscrape, operator-set handle list)
producing normalized candidates. Treat all scraped content as untrusted: keep
the injection screen before any gateway call. Add an **intent router**: one
gateway call returns strict JSON `{intent: quote|skip, text, evidence}`; the
router proposes, the gate disposes. Reuse the `quote` write path, length checks,
and quote windows. Batch candidates into one review digest to protect operator
time. **Exit:** watched accounts yield quote-take drafts that pass the gate,
review in Telegram, and finish in `DRY_RUN`. Skip paths create no action.

### 4. Hard replies (lane C)

The on-demand difficult-reply workflow, in Monday voice. Start local: a CLI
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
Set per-type daily caps and cadence (operator-chosen; suggested start low and
conservative, e.g. 1–3 original posts/day, review-gated, until signal is
measured). Keep manual sending available throughout. **Exit:** the gateway lanes
raise acceptance or cut editing effort without adding factual corrections, within
acceptable latency and cost.

## Deferred / out of scope

- **Media automation (lane A).** Needs schema + executor + render + a verified
  media-capable XActions CLI. Revisit only after that capability is confirmed.
  Until then: operator posts visuals by hand, TwiX drafts captions only.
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
