# TwiX — Ideas

Captured design ideas not yet implemented in the codebase.

---

## Gateway-style LLM provider (OpenAI-compatible / 9Router / subscription proxy)

Add a third LLM provider option alongside `ollama` and `openrouter` so TwiX can route chat completions (`drafter`, `screen`, `critic`) through a local OpenAI-compatible gateway or port (for example, `9Router` or a local subscription/OAuth proxy).

### Motivation

- Reuse existing AI subscriptions (e.g., ChatGPT Plus/Pro, Claude, Gemini) or multi-provider fallback tiers behind one local endpoint (`http://localhost:<port>/v1/chat/completions`) without adding provider-specific SDKs.
- Keep TwiX's `httpx`-based request/response path minimal: `services/intelligence/llm.py` already sends OpenAI-style `messages` payloads and reads `choices[0].message.content` for OpenRouter.

### Proposed shape (implemented as `llm.provider: gateway`; see the implementation plan)

- **`config/settings.yaml` (`llm:`):**
  - Support a gateway provider mode (e.g., `provider: gateway` or `openai_compatible`) with a configurable `gateway_url` (loopback by default) and optional auth env var (e.g., `LLM_GATEWAY_API_KEY`).
- **`services/intelligence/llm.py`:**
  - Extend `resolve_provider()`, `local_seed_config()`, and `complete()` to target `{gateway_url}/chat/completions` using `httpx`.
- **`.env.example`:**
  - Document optional gateway URL / API key variables.

### Invariants and constraints to preserve

1. **Local port does not mean local inference.** A gateway listening on `localhost` still forwards prompts to remote hosted providers. Keep the `llm.hosted_public_prompts: true` guard for discovery threads, and keep `local_seed_config()` routing operator `/draft <topic>` ideation seeds to local Ollama unless explicitly opted out.
2. **Keep embeddings on local Ollama.** `services/intelligence/similarity.py` (`embed()`) should continue calling local Ollama (`/api/embed`, `nomic-embed-text`) rather than sending dedup/similarity batches through a chat gateway.
3. **Strict raw JSON output.** `drafter.parse_candidates()`, `critic.screen()`, and `critic.score()` require raw JSON with no markdown code fences. Any model/route used behind a gateway must comply with strict JSON output so drafts are not silently deferred as `screen_unavailable`.
4. **Fail-safe behavior and privilege isolation.** Preserve `llm.complete()` returning `None` on timeouts, auth/token expiration, or rate limits so `gate.py` defers drafting cleanly. Never send X cookies, `.env` secrets, or Telegram credentials to the gateway.
5. **ToS and quota risk.** Routing consumer subscriptions via OAuth/proxies for automated background polling can hit session/rolling limits, token expiration, or violate the AI provider's consumer Terms of Service.

---

## Harness-backed intelligence (`llm.py` backend or scheduled agent automation)

The provider and scheduler alternatives below are deferred. The selected
direction is the on-demand difficult-reply workflow in the
[implementation plan](IMPLEMENTATION_PLAN.md).

Hook TwiX's intelligence step (`drafter`, `screen`, `critic`) to an existing agent harness (e.g., Antigravity / Antigravity SDK, or headless CLI harnesses such as `claude`, `codex`, or `qwen`) to take advantage of low-cost or subscription-included API capacity.

### Two integration patterns (not implemented)

1. **Harness as an `llm.py` backend (worker-driven):**
   - `services/worker/main.py` keeps owning the discovery + gating cadence.
   - Add a `harness` provider in `services/intelligence/llm.py` where `complete()` invokes a headless harness CLI (or Python SDK) in single-turn, non-interactive mode from an isolated empty working directory with tools disabled.
2. **Harness automation as the worker scheduler (harness-driven):**
   - Because `worker` and `operator` decouple cleanly through `data/state.db`, a scheduled harness automation (e.g., Antigravity `/schedule` / cron) runs `python -m services.worker.main --discovery-only --once`, evaluates unqueued `discovered_posts` rows, and hands proposals back through Python's deterministic `gate.py` validation (linter, embeddings, schema checks) into `action_queue` as `PENDING_REVIEW`.
   - `services/operator/main.py` stays completely unchanged as the sole Telegram + XActions dispatch authority.

### Critical invariants and risks

1. **Disable all agent tools on untrusted X content (top security constraint).** Scraped posts, bios, and replies are hostile untrusted inputs (`ARCHITECTURE.md` §6.1). Running an agent harness *with shell, file, or MCP tools enabled* on scraped threads upgrades a text prompt injection into local code/file/secret access (`.env`, `data/*.db`, browser profiles). Any harness call touching `discovered_posts` must run with **all tools disabled** in an empty/isolated directory, or delegate only strict text-in/JSON-out completion.
2. **Keep deterministic validation and writes in Python.** Even in harness-driven mode, `gate.py` should still own `lint()`, `embed()` dedup, `ranker.score_draft()`, `UNIQUE(action_type, target_tweet_id)`, and SQLite writes so an LLM turn cannot bypass safety gates or inject unscreened rows.
3. **Cold-start overhead and context bloat.** Agent harnesses normally load project instructions (`AGENTS.md`/`CLAUDE.md`), skills, and MCP servers on startup. For 3–7 LLM calls per discovered post (`draft` + `screen` + optional `critic`), strip workspace/MCP loading where possible or batch carefully so cycles stay fast and within quota.
4. **Embeddings stay on local Ollama.** Harness CLIs/SDKs are optimized for chat turns, not local cosine vectors; `services/intelligence/similarity.py` (`embed()`) should continue using local Ollama (`nomic-embed-text`).
5. **Strict JSON & quota limits.** Harnesses often wrap responses in markdown prose or code fences (`drafter.parse_candidates` and `critic.screen` require raw JSON), and automated background loops can still hit consumer harness session/weekly limits or Terms of Service restrictions.

---

## Playwright-assisted discovery session refresh

Add an on-demand command that reuses a dedicated, persistent Playwright browser profile for the discovery account. It removes the manual cookie copy-and-paste step when the browser already has a valid session.

1. Open the discovery profile. If X asks for sign-in or verification, the operator completes it in the browser.
2. Read only the `auth_token` and `ct0` cookies scoped to `x.com` and pass them in memory to the existing `twscrape` importer for `data/accounts.db`.
3. Run one read-only discovery cycle to verify the session. If a breaker is already active, report it and leave resuming to the operator.

Keep the profile outside the repository and separate from everyday Chrome and the primary publishing profile. Keep cookie values out of command arguments, the clipboard, and logs. Use the command on demand. If X has ended the browser session, the operator signs in again.

[Playwright persistent profiles](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context)

---

## Harness-assisted replies for difficult conversations

Add an on-demand drafting option for substantive comments, technical disagreements, and sensitive responses to inbound messages. The operator supplies a public thread or selects the message and the relevant conversation history. Routine interactions stay on the simpler path.

- **Build a compact context packet.** Include the thread or message excerpt, relevant replies, the goal of the response, and a few voice samples or operator-approved notes. Look up more context only when it could change the answer.
- **Decide what to contribute before writing.** Ask the model for the angle and its evidence first. Draft only if there is a useful contribution. Allow the harness to suggest asking a clarifying question, deferring to the operator, or skipping the response.
- **Keep the operator in control.** Show the draft, supporting context, and important uncertainties. Use TwiX's existing review flow for public replies. For private messages, provide a local preview the operator can copy and send. Hosted processing of private context is outside the planned release.
- **Keep browser work separate.** Use compact, bounded inputs and give the harness no access to authenticated browser sessions, local secrets, or send tools. Reuse the existing queue and ledger where applicable.

Compare this option with ordinary drafting on the same difficult examples. Measure how often the operator would use the response, editing time, factual corrections, and model calls.

See the [implementation plan](IMPLEMENTATION_PLAN.md) for the selected scope and acceptance tests.

---

## Natural-language operator commands

Let the operator describe what they want in plain words, in Telegram or the
dashboard, and have the LLM translate it into the existing control commands.
Examples: "pause until tomorrow morning", "queue a post about prefix caching for
9am", "drop everything older than an hour", "show me what failed the gate today".

### Shape (implemented; see ARCHITECTURE §3.3b)

- The LLM maps the request to a **proposal**: one or more calls from a fixed
  allow-list of the commands the bot and dashboard already expose (`/post`,
  `/schedule`, `/draft`, `/pause`, `/mode`, `/queue`, `/stats`, approve, hold,
  drop, and so on), with typed, validated arguments. It never gets a free-form
  shell, SQL, or executor access.
- The operator sees the parsed plan and confirms it with one tap before anything
  runs. Read-only queries (status, stats, reports) can run without the tap.
- Each confirmed step runs through the same handler as the typed command, so
  revision checks, caps, breakers, and `last_human_interaction_at` behave the
  same. The scheduler stays the sole dispatcher.
- Ambiguous or unsupported requests get a clarifying reply, not a guess.
- The operator's text is trusted input, but any quoted post or link inside it is
  still untrusted content and keeps the prompt fences.

