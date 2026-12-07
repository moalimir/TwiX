# TwiX — Architecture

> Local-first pipeline with a single SQLite queue and ledger. Reasoning is separate from execution.

This document is the optimized design. It deliberately collapses the earlier six-plane / five-service sketch into **two long-running services plus one scheduled auditor**, because the target volume is deliberately low and human-reviewable (exact caps are tunable and calibrated per account, not fixed up front), which does not justify more moving parts, and fewer parts means fewer failure modes to reason about.

---

## 1. Architectural invariants

These hold everywhere. If a change violates one, the change is wrong.

1. **Identity isolation.** Discovery reads as dedicated burner accounts, each signed in to its own Chrome profile. The live adapter verifies the designated publishing identity before every action. The two never share a profile.
2. **Privilege separation.** Models return proposals. Application code validates them and owns SQLite writes. The scheduler alone may invoke a configured live adapter.
3. **Single source of truth.** One SQLite file, `state.db` (WAL), is the ingestion store, the state-machine queue, the dedup index, and the rolling 24h rate ledger. Caps are computed from the durable ledger, never from memory.
4. **Untrusted platform input.** All scraped content is hostile until proven otherwise. It may carry prompt-injection payloads. It is fenced before drafting and screened after.
5. **Fail-closed.** Any transport anomaly, challenge, visibility/reach failure, or quality degradation halts *all* writes globally until a human clears it.
6. **Idempotency.** Queue constraints and atomic claims prevent duplicate dispatch of tracked actions. An uncertain send pauses for reconciliation before any retry.

## 2. Process topology

Two always-on services and one timer. Both services share `state.db`; WAL lets a reader and a writer coexist without blocking.

```
                          ┌───────────────────────────────┐
                          │        state.db (SQLite, WAL)  │
                          │  discovered_posts · candidates │
                          │  action_queue · execution_ledger
                          │  system_state · audit_log      │
                          │  outcomes                      │
                          └──────────▲─────────────▲───────┘
                                     │             │
        read/write (proposals)      │             │  read/write (dispatch, ledger, mode)
                                     │             │
          ┌──────────────────────────┴──┐   ┌──────┴───────────────────────────┐
          │  SERVICE 1: worker           │   │  SERVICE 2: operator             │
          │  (Python asyncio)            │   │  (Python asyncio)                │
          │                              │   │                                  │
          │  • ingestion (burner Chrome) │   │  • control bot (Telegram)        │
          │    - List poller             │   │    - draft cards, commands       │
          │    - search collector        │   │    - inactivity → AWAY           │
          │    - context enricher        │   │  • scheduler / dispatcher        │
          │    - candidate harvester     │   │    - timers, caps, cooldowns     │
          │  • intelligence              │   │    - invokes action adapter      │
          │    - scorer                  │   │                                  │
          │    - drafter (LLM, no creds) │   └──────────┬───────────────────────┘
          │    - injection screen        │              │ one claimed action
          │    - linter (+ embeddings)   │              ▼
          │    - optional critic         │     ┌──────────────────────────┐
          └──────────────┬───────────────┘     │  action adapter          │
                         │ burner sessions      │  dry-run by default      │
                         ▼                      │  browser path selected   │
                  ┌──────────────┐              │  no private messages     │
                  │  X (read)    │              └──────────┬───────────────┘
                  └──────────────┘                         ▼
                                                   ┌──────────────┐
                 ┌───────────────────────────┐     │  X (write)   │
                 │ TIMER: auditor (15 min)   │     └──────────────┘
                 │  • 1h/24h outcome samples │
                 │  • visibility check        │────▶ trips breaker → system_state=PAUSED
                 │  • reach-decay check       │
                 └───────────────────────────┘
```

**Why this split, not five services:**
- *worker* is CPU/IO around reading and reasoning. It has no write privilege, so a bug there cannot post.
- *operator* is the only privileged process. Concentrating the write path in one place makes the privilege boundary auditable in one file.
- The *auditor* is stateless and periodic — a timer, not a daemon.

A larger deployment could split the bot from the scheduler, but at this volume two asyncio tasks in one process are simpler and share the inactivity clock for free.

### 2.1 On-demand difficult replies

```text
Operator-selected context → compact context packet → isolated harness + model
  draft / clarify / skip
  public draft → reply gate → Tier 3 review → dry-run or supported dispatch
  private draft → local preview → operator sends in X
```

The local command accepts hidden input. The opt-in Telegram command looks up a
post ID in the local discovery store. The editorial prompt and approved voice
examples guide a single bounded drafting call. Source excerpts are fenced data.
The decision identifies its evidence by excerpt ID. The model has no browser,
shell, MCP, or write access.

Public proposals use the existing queue with a distinct source, Tier 3, no
auto-release time, and the existing reply expiry. Stale, unverified, or already
tracked targets are ineligible for queueing. The local command can preview a supplied excerpt.
Private messages and drafts stay out of Telegram, SQLite, and harness
transcripts. The [implementation plan](IMPLEMENTATION_PLAN.md) defines the
delivery order and checks.

## 3. Component responsibilities

### 3.1 Worker — ingestion
- **Reader (`services/worker/reader.py`):** every read goes through a burner's own Chrome profile, driven by Pydoll. The reader opens the page a person would open (a List, a search, a post, a profile, a follower list), keeps the GraphQL JSON that page loads, and parses it with twscrape's parsers. No cookie-only HTTP client is used: X began suspending those in November 2026. Each worker cycle and audit pass opens one burner's browser off screen and closes it before drafting, so nothing stays in memory between polls (about 0.4–0.5 GB while open, measured on macOS against a local mock). Burners rotate least recently used first; each profile has its own lock. Focus emulation keeps the page visible and focused, because a hidden page stalls wheel input. X refuses headless Chrome, so servers run the window under Xvfb.
- **X page layouts:** X is moving every signed-in account to a rebuilt web app (from November 2026, country by country). It has almost no `data-testid` hooks, English control labels, `data-icon` names, and GraphQL on `api.x.com/graphql` with new operation names (`SearchByRawQuery`, `UserOriginalsTimeline`, `ListTimeline`, `followersQuery`, `followingQuery`). A direct page load renders the first page into the HTML, so on the new app the reader opens each page in-app (`history.pushState` plus `popstate`) to get it as JSON, and opens a post under its author's handle. `services/worker/xshape.py` copies new-app post fields back to the classic places so one twscrape parser serves both apps. Lists read on both apps (checked live on the new app). Writes use the same steps on both: each hook in `x_actions.json` lists the classic test ID first, then the new app's language-neutral hook (`data-engagement-action` with `aria-pressed`, the dialog `textarea`, the follow control labelled with the handle). Each write is confirmed by X's own response to it (`CreateTweet`, `FavoriteTweet`, `CreateBookmark` or `BookmarkAdd`, `friendships/create.json` or `destroy.json`); a refusal pauses with nothing sent, and with no response the page state decides. The new-app write hooks were mapped read-only; no write has been clicked on the new app yet. The primary check (`scripts/browser_adapter.py check`) and the burner check (`python -m services.worker.reader check`) record which app each account gets (`data/primary-status.json`, each burner's status file) and run a read-only canary: every write control (like, bookmark, repost) must match some post on home. On the primary a miss pauses TwiX; on a burner it is a warning, an early sign of what the primary will meet. Setup shows both. Sign-in detection reads the handle in a language-neutral way on both: from classic test IDs, or from the new app's `icon-person` profile link. `python -m services.worker.reader capture` records a page-by-page sample of X's responses under the gitignored `data/captures/` when X changes again.
- **Burner failures:** a signed-out or mismatched profile is skipped and recorded for Health. A challenge, a 429/403, X's 404 for a suspended account, the primary signed in to a burner profile, or no usable burner trips the breaker. Busy burners skip the pass without tripping. So does x.com failing to load on every burner (offline, e.g. Wi-Fi not yet up after sleep): nothing reached X, and Health shows discovery going stale if it lasts. A load failure mixed with a signed-out burner still trips.
- **List poller:** queries a private X List (40–80 accounts) every 20–30 min (jittered) to catch first-hour posts. Burner identities, least recently used first.
- **Search collector:** runs operator-defined narrow keyword queries for the chosen domain. List and search results share the English, original-post, age, and configurable early-traction filter. Velocity is observed likes + replies + twice bookmarks per minute since posting. A post appearing in both sources is enriched once per cycle by tweet ID.
- **Context enricher:** for eligible posts up to 45 minutes old that meet the velocity threshold, stores the author bio and fetches up to five existing replies. Each observed reply contributes its posting time to candidate recency. Fresh originals outside the traction or follower range can refresh stored author and velocity metadata. The worker only drafts from enriched rows that meet the current thresholds.
- **Primary account baseline:** when `discovery.primary_handle` is set, a burner reads that public profile once per cycle and records the follower count and sample time in `system_state`. Discovery never uses the primary account's authenticated browser or cookies. An unavailable count or a transient connection failure allows fresh originals to be recorded while enrichment and drafting are skipped. A prior sample remains available for diagnosis.
- **Candidate harvester:** extracts active commenters from mid-tier threads; records follower count, following/follower ratio (target 0.5–1.8), last observed reply time, and a *reciprocity signal* (did they recently reply to a sub-5k-follower account — evidence they engage down). The eligible follower range is the inclusive intersection of configured 2–20× relative bounds and the configurable absolute 300–15,000 safety band. An empty intersection yields no targets. Each fresh primary sample rescores existing candidates, preserving out-of-range records with a zero fit score. Without a configured public handle, the existing absolute range remains available for compatibility. Observed replies supply recency.
- **Candidate fit (0–1):** interest is required: distinct `candidates.interest_terms` in the bio count fully and in the reply half (sticky, never lowered). Score = 0.35 × interest + 0.3 × mutual + 0.2 × ratio + 0.15 × reciprocity, zero outside `candidates.follow_band` (default 100–15,000). That band is separate from the reply-target band because small accounts follow back most. Ratio credit is full near 1:1 (0.8–1.25) and 0.6 elsewhere in `ff_ratio_range`. Mutual is the share of an account's recent followings that also follow it, from two capped burner reads (`mutual_sample` each, newest first); an 80% overlap earns full credit and an unchecked account counts as neutral. Each worker cycle checks up to `mutual_checks_per_cycle` candidates (accounts that followed us back first, then interested unfollowed ones by fit) and rechecks after `mutual_recheck_days`.
- **Hub expansion:** an account that followed us back, or one whose mutual share reaches `hub_min_mutual` (default 0.8), is a hub. Up to `hub_expand_limit` of its interested, in-band followers from the sample already read become candidates with `found_via = hub:<id>`, at no extra read cost; the primary account is skipped. Candidates found without a post get one recent-post lookup (`warmup_lookups_per_cycle`), and only accounts with an original in `active_days` receive an automatic warm-up like. Auto warm-up likes start at `min_fit_score`.
- **Follow-back:** the worker reads the primary's newest followers (`followback.scan_limit`, at most every `poll_minutes`, one burner read) and decides each new follower once in `followers_seen`. Any spam sign skips it: default avatar, empty bio, account younger than `min_account_days`, fewer than `min_posts` posts or `min_followers` followers, following more than `max_ff_ratio` times its followers, a handle ending in six or more digits, or a `spam_terms` bio term. A follower below `min_fit_score` (fit needs an interest term in the bio) is off-topic. The rest become candidates (`found_via = follower`, `follows_us_at` set) with a tier-3 follow queued for review, or approved when `followback.auto_approve` is on. Such a follow needs no warm-up; the usual follow caps, dry run, and breakers still apply. The first scan only records current followers unless `include_existing`. Follow-backs are left out of the warm-then-follow strategy reward.
- **Persistence:** network reads complete before short SQLite write transactions. This leaves the operator able to pause execution while discovery awaits X.
- Watched-account quotes use the same reply snapshots for drafting and novelty checks. Their Tier 3 review window ends `watched_max_age_minutes` after the source was published. Legacy curated quotes without a deadline expire on the scheduler's next active tick.
- When the last primary follower count gives an empty target range, `/status` points the operator to curated quotes and sourced originals.

### 3.2 Worker — intelligence (credential-free)
- **Scorer:** ranks by freshness, reply/bookmark velocity, relevance; discards >45 min.
- **Drafter** uses loopback Ollama by default to produce two or three typed candidates or `SKIP`. Context includes the parent, author bio, and top replies or an operator seed. Three to five voice samples guide style. Source and samples are separately fenced as escaped JSON data. OpenRouter is explicit for shareable discovery prompts. Operator seeds stay local.
- **Stage 1 linter** enforces length, prohibited phrasing and punctuation, mention limits, and the original-post link rule. Local Ollama embeddings supply cosine comparisons against the thread and recent confirmed posts from the ledger, as well as pending proposals and dry-run history.
- **Required screen** independently rejects instruction echoes, off-topic drafts, unsupported claims, and high predicted block, mute, report, or show-less risk. Plausible alternative drafts can still pass. An unavailable embedding or screen defers the draft for retry.
- **Stage 2 critic** optionally grades specificity, novelty, cadence, and grounding from 1 to 10. It can use a separately configured model. The worker applies the current ACTIVE or AWAY threshold and starts the veto window when it saves the proposal. With the critic off or unavailable, a draft that passes the required gates gets Tier 3.
- **Candidate ranking** applies eight weights from the pinned xAI value-model source to TwiX's engagement estimates. The selected score is stored in `action_queue.algo_score`. When scores are unavailable for comparison, selection falls back to the critic. Ties favor engagement from the original author and then profile visits.
- **Persistence** writes one `PENDING_REVIEW` proposal per discovery target. An all-rejected set produces a terminal record without publishable text. Flags live on that record and per-candidate reasons are stored in the audit log. Embedding and model calls run before SQLite writes.
- **Ideation** sends operator seeds through the same gate without a discovery parent. Original posts and threads both enter Tier 3 review. The operator can approve a single post for dispatch. Threads stay in review since publication would require multiple independently accounted writes.

### 3.3 Operator — control bot (Telegram)
- Sends draft cards with content, target links, scores, and a Tier 2 countdown. SQLite stores the Telegram receipt after delivery so failed sends are retried and restarts retain confirmed deliveries. A send interrupted before receipt persistence can produce a duplicate card for the same action. Inline edits hold the item and clear timed release. Approval buttons are tied to the content revision shown on the card.
- Commands: `/mode away|active`, `/pause`, `/resume`, `/status`, `/killswitch`; content input `/post`, `/schedule`, `/draft`, `/queue`; `/stats` (follow-back %, engagement rate, follower delta); `/health` (model gateway, Ollama models, burner sign-in status, Telegram config, and last worker, auditor, and operator activity); `/ask <plain words>` (§3.3b).
- An image sent or forwarded in the authorized private Telegram chat creates a Tier 3 manual post. The caption must have 1–280 characters and no links. TwiX stores the image in `data/media/` and shows an attachment count on the review card. Retrying the same Telegram message reuses the saved attachment and queue item.
- `/schedule` accepts an ISO timestamp with a UTC offset or `Z`, such as `2026-12-01T14:00:00Z`. The queue stores UTC. Existing offset-free date-times are read as UTC. If an old schedule is malformed, the scheduler holds that row so the operator can drop it and enter a corrected schedule.
- If dispatch is interrupted, `/status` shows the affected row. After the adapter has stopped, check the primary account to establish the outcome. Use `/reconcile <id> sent <tweet_id>` for a confirmed post or reply, `/reconcile <id> sent` for a confirmed action without a tweet ID, or `/reconcile <id> unsent` for a confirmed failure. Reconciliation leaves the operator paused until `/resume`. A confirmed send counts toward the rolling cap from reconciliation time.
- The optional morning digest batches overnight manual-review items. Use `/queue <id>` to open a card from the digest. Timed veto items receive individual cards.
- After 24 hours without operator activity, ACTIVE switches to AWAY. Lower caps and a stricter critic threshold apply, and follows pause. Operator activity reverses automatic AWAY. Manual AWAY changes through `/mode`.
- Authorized commands and taps update `system_state.last_human_interaction_at`. `/status` includes remaining rolling caps, queue depth, evergreen stock, the last audit, and any breaker or unresolved action.

### 3.3a Desktop dashboard (optional)
- `services/dashboard` serves a local operator console on `127.0.0.1` with the same powers as the bot: review (approve by content revision, edit, hold, drop), pause, resume, kill switch, mode, reconcile, content submission, read-only activity and config, and the `/health` probes.
- It writes queue and state rows through `queue_ops` and `services/operator/controls.py` (pause, kill switch, resume, mode, reconcile, and the queue and X ID checks), the same functions the bot and the assistant call. It never invokes the executor, so the scheduler stays the sole dispatcher.
- Dashboard-only live dispatch requires an absent Telegram token and an explicit `execution.live_without_telegram` opt-in. Timed release needs a delivered Telegram card, so the scheduler takes approved rows. The worker can create an approved follow-back row when `followback.auto_approve` is enabled. The Health “Live writes” row checks the command executable and control-surface configuration. The dedicated browser session check is under **Run now**.
- **Setup** is a first-run checklist (`/api/setup`): model gateway, primary sign-in, a discovery burner, discovery targets, Telegram (optional), a dry-run discovery, and the service commands. Each step shows its state from the health probes and offers the matching one-shot jobs. A successful primary sign-in saves `discovery.primary_handle`, unless a handle is already set or the account is a burner. The dashboard shows the service commands but never starts the operator.
- Code layout: `main.py` is the HTTP layer, `read.py` builds the read models, and `actions.py` holds the mutations. The page is plain classic scripts in `static/js/`, one per view, loaded in order by `index.html`.
- Every API call needs the install token (`X-TwiX-Token` header, stored 0600 in `data/dashboard_token`, rotated with `--new-token`) and a loopback `Host` header. POSTs must be JSON within a size limit. Responses carry a strict CSP, and the page renders scraped and drafted text as plain text only.
- Editing a draft holds it first, and approval must name the current content revision, so a stale tab cannot approve changed text.
- Media uploads are checked by magic bytes and size (5 MB), stored content-addressed in the media folder, and pass the same caption lint as Telegram media posts.
- Reports are read-only aggregates over the queue, ledger, audit log, outcomes, candidates, and follower snapshots.
- Only actions update `last_human_interaction_at`; an open, auto-refreshing tab does not keep the system out of AWAY.
- Settings: an allow-list of validated keys is written to `config/settings.local.yaml` (gitignored, 0600), which `services.common.config.settings()` deep-merges over `settings.yaml`. `execution.dry_run`, auto-release, and `content.tier1_live_enabled` are not editable there. Long-running services read settings at start.
- **Run now** starts one-shot discovery and audit passes. The browser sign-in and identity check jobs use the dedicated TwiX browser profile. Neither browser job dispatches a queued action.
- **Run now** also signs in a discovery burner (a visible window; the profile is named after the account) and checks every burner profile. The extension uses the numeric primary account ID when claiming work.
- Private reply previews return the draft to the browser only; nothing reaches the queue, logs, or disk.
- Health flags a primary handle that is also a discovery burner: acceptable for dry-run tests, never for live writes.

### 3.3b Plain-words commands (assistant)
- `services/operator/assistant.py` backs the dashboard's Ask view and Telegram `/ask`. The operator describes what they want; the planning model answers with JSON steps drawn from a fixed allow-list: `status`, `queue`, `stats`, `pause`, `killswitch`, `resume`, `mode`, `post`, `draft`, `approve`, `hold`, `drop`, `edit`. It never gets SQL, a shell, files, or the executor.
- Planning uses local Ollama by default. Enabling `assistant.hosted_planning` permits sending the request and open queue text to the configured provider, subject to its hosted prompt guard.
- The prompt carries the operator's request as trusted text and the mode, breaker, and open queue inside data fences, because queue drafts derive from untrusted posts.
- Every argument is type-checked and every queue ID must name an open item. One invalid step refuses the whole plan; nothing is trimmed or guessed. Ambiguous requests get a clarifying question.
- Read-only plans run at once. Any other plan waits for an explicit confirm and expires after `assistant.confirm_minutes`. `approve` pins the draft revision seen at planning time, so a later edit makes it fail.
- Each confirmed step runs through the same handler as the typed command (`queue_ops`, `scheduler.trip`, the bot's `resume`/`killswitch` guards), so caps, breakers, revision checks, and `last_human_interaction_at` behave the same. The scheduler stays the sole dispatcher.
- Plans are durable rows in `command_plans`. `PROPOSED -> RUNNING` is one guarded update, so a double click or a Telegram retry cannot run a plan twice. Each step's result is saved as it finishes, and the first failure stops the plan (`PARTIAL` or `FAILED`). Recovery marks runs older than 15 minutes as `INTERRUPTED` once an exclusive process lock confirms that all plan runners for the database are idle. A crash releases the lock. Planning requests and audit passes persist recovery. Listings show expired proposals without writing to SQLite. Recovery never re-runs steps.
- Safety alerts are attached to each plan: live dispatch on, approvals, resuming over a named breaker, mode changes, and bulk drops. High-impact plans need a second confirmation in both the dashboard and Telegram. Assistant post and edit text passes the quality gate before entering review. Failed, partial, and interrupted plans raise a toast and an optional desktop alert.

### 3.4 Operator — scheduler / dispatcher (sole write authority)
Polls on jittered 3–5 minute intervals. Claims occur within configured local waking hours. Each tick proceeds in order.
1. Read `system_state`; if `PAUSED`, exit immediately.
2. Mark overdue `PENDING_REVIEW`, `HELD`, `APPROVED`, and `AUTO_RELEASED` actions as `EXPIRED` when `expires_at` is reached (55 min from parent for replies).
3. Check waking hours and the durable cooldown. Promote an eligible Tier 2 item only when auto-release is enabled, the stricter AWAY threshold is met when applicable, the injection flag is clear, and its veto window has elapsed since confirmed card delivery.
4. Compute rolling 24-hour usage from `execution_ledger` for content writes, follows, combined likes and bookmarks, and unfollows. Skip a capped bucket when another can dispatch.
5. Claim **at most one** ready action (`APPROVED` or `AUTO_RELEASED`) as `EXECUTING`. Check mode, timestamps, and caps and commit the claim in one SQLite write transaction.
6. Recheck the claim, mode, and auditor health under SQLite's write lock before starting the configured adapter. Release the lock as soon as the process starts. Pause and kill-switch commands can update the mode while the scheduler waits, and a second scheduler tick skips dispatch. The kill switch reports any claimed action that may still finish.
7. On confirmed success, append to `execution_ledger` and mark the row `EXECUTED` in one transaction. A definite pre-send failure marks it `FAILED` and pauses execution. An unknown outcome, including an `EXECUTING` row left over when the sole operator process restarts, moves to `EXECUTION_UNKNOWN` and pauses for reconciliation.
8. Persist the mode-specific randomized cooldown with the confirmed or dry-run result so a restart preserves pacing.

The scheduler honors `scheduled_for`. Evergreen originals are unscheduled manual posts. They fill quiet windows after ready discovery actions, with a configurable minimum spacing. Unscheduled originals prefer the best waking hour from historical one-hour post outcomes when engagement data is available. `DRY_RUN` is terminal and produces an audit record without spending ledger capacity.

Follow eligibility requires positive fit and either a recorded response to a confirmed warm-up for the same candidate or a recorded observation that the candidate already follows the primary. Reciprocal follow proposals enter Tier 3 review by default. Dry-run applies to all actions and live Tier 1 reactions have a separate opt-in.



Pacing is **dynamic**, not a fixed script. A strategy-portfolio bandit over `outcomes` (arms tagged in `action_queue.strategy`) shifts daily budget toward the winning play within the hard caps; the reply:post mix (~70/30 baseline) and freshness window adapt the same way. The portfolio of plays — early-reply-to-mid-tier, author-directed question, quote-amplify, question-post, thread, warm-then-follow — competes, and the bandit grows what converts for this account and niche.

### 3.5 Action adapter contract

Dry-run is the default. The scheduler launches one of two built-in adapters
when live execution is explicitly enabled.

- `browser` drives a dedicated primary profile through one of two engines
  (`execution.browser.engine`): `pydoll` on desktops, `cloakbrowser` on servers. The sign-in and identity check jobs are
  available under Health.
- `extension` passes a job through the dashboard relay to the primary Chrome
  profile. The relay checks the account ID against `execution.extension_primary_id`.
  The extension only reads the account-ID cookie for claiming
  work. Login credentials stay in the profile.

Both adapters check the signed-in handle against `discovery.primary_handle`.
Posts, replies and quotes require a new numeric post ID. Other actions require
an affirmative confirmation. Exit 3 defers an unsent job. Exit 4 pauses on a
pre-send refusal, or when X answers the click with a 4xx or an error body.
A timeout, a 5xx after the click, or any other ambiguous result requires
reconciliation, because X may already have taken the write. Both adapters also
refuse write actions unless live writes are on and the executor passed a
matching `EXECUTING` claim (`TWIX_QUEUE_ID`), so running one by hand cannot skip
dry run, the caps or the ledger.
The scheduler never automatically switches adapters. Unknown paths fail closed.

The browser path accepts attachment paths in stored order only with
`execution.browser.media_upload_verified` explicitly enabled. The extension
accepts text-only posts. Browser selectors live in `extension/twix-session/x_actions.json`.

#### Browser engines

All engines run the same X steps, identity guard and exit codes in
`scripts/browser_adapter.py`. They differ in how they reach the browser.

| Engine | Browser | Driver | Use |
| --- | --- | --- | --- |
| `pydoll` (default) | Installed Google Chrome | Pydoll over raw CDP, through its Playwright-compatible API | Desktop default (macOS, Windows, Linux desktop). No WebDriver or Playwright driver; clicks follow human-like curved mouse paths; focus emulation keeps the page visible and focused when the window is off screen. MIT. |
| `cloakbrowser` | CloakBrowser's patched Chromium | Playwright through the CloakBrowser wrapper | Servers. Its build hides server hardware (software WebGL, missing fonts). Each operator installs it and supplies their own license key; the free key allows one session, which is enough. |

On a desktop, the `extension` write path is the optional alternative: it acts
in the operator's own everyday Chrome with no debugging port at all.

On a real Mac, Chrome's own fingerprint is genuine, so the Chrome engines
fake nothing. On a server without a GPU, Chrome still reports a software
renderer. Real desktop-class hardware fixes that best; `cloakbrowser` is the
spoofing option for VPS deployments. No engine hides the network: an account
that reaches X only from datacenter IPs is a reported suspension signal, so a
server needs a static residential or ISP IP with matching time zone and locale.

Rules that hold for every engine:

- **One browser per profile.** The adapter records which browser built the
  profile (`.twix-browser`: `chrome` or `cloakbrowser`) on first use and pauses
  if the other one is selected. X would otherwise see a new device on the same
  account. To move between Chrome and CloakBrowser, set a new
  `profile_dir` and sign in again. The scheduler never switches engines or
  write paths automatically.
- **Visible window.** Every engine runs headed. Servers use Xvfb.
- **Real input.** Clicks and keys are trusted input events with human-paced
  pauses. With Pydoll, clicks move the pointer along a curved path first, wait for the control to stop
  moving, and press only if it is still the element under the pointer; otherwise nothing is clicked (exit 3).
  CloakBrowser adds its own humanized input when it launches per action.
  No viewport, user-agent, or header overrides with installed Chrome.
- **Identity guard before every action.** A challenge page, a signed-out
  profile, or another account pauses TwiX with nothing sent.

#### Always-on browser

By default the adapter opens the browser for one action and closes it.
With `execution.browser.cdp_url` set to a loopback address (for example
`http://127.0.0.1:9222`), the adapter attaches to a browser that
`scripts/browser_service.py` keeps running, opens one tab, and closes only that
tab. The service runs under launchd or systemd (`twix-browser`), launches
the browser on the profile with remote debugging bound to `127.0.0.1`
(installed Chrome with no automation flags, or CloakBrowser through its wrapper),
and refreshes `x.com/home` every `keepalive_minutes` (jittered) so the session
stays fresh. It logs the signed-in handle on each refresh and never sends
anything. A refresh that finds a reason to pause (signed out, challenge, wrong
account, missing write hooks) trips the breaker, as a refused write would. A crash in TwiX leaves the session alive. Chrome 136 and later refuse
remote debugging on the default Chrome profile, so the service always uses the
dedicated `profile_dir`.

The debugging port controls the signed-in session. The adapter and the service
refuse non-loopback addresses. Reach a remote server through an SSH tunnel.

In attach mode, CloakBrowser's wrapper-level humanize does not apply, because
the adapter connects through plain Playwright. TwiX's own paced input still does.
Pydoll 3.0.1 closes every tab it adopted when it disconnects; the adapter
releases the tabs it did not open first (`keep_open`), so the always-on
browser keeps its session tab. Recheck this on each Pydoll upgrade.

### 3.6 Auditor (timer)

- Every 12 hours a burner checks the public parent threads of the two most recent confirmed replies. Absence from the returned replies trips the breaker. The auditor retries failed visibility on the next pass, and a successful check is required before resuming. Public results do not establish why a reply is missing.
- Discovery and audit each hold a separate process lock for one pass. Dashboard jobs, CLI runs, and scheduled services share these locks. Both discovery variants use the same lock.
- Every 15 minutes the auditor looks for due outcome samples from the confirmed execution ledger. It records public engagement near 1h and 24h, with up to an hour for each stage, and leaves missed windows unmeasured. A run of zero 1h engagement on replies in active threads trips the reach breaker. Missing observations interrupt that run.
- Live dispatch requires a successful most recent auditor pass within 30 minutes.
- Daily public follower snapshots support net follower change and follow-back checks after 14 days. Only a complete public follower scan establishes a negative follow-back. A partial scan can confirm a positive match.
- Weekly persona refresh promotes measured winners into the learned few-shot file. Adaptive play selection requires opt-in and a minimum number of mature outcomes. It chooses among actually eligible plays and can adjust mix and freshness within the configured ceiling.

## 4. Data model (`state.db`)

`PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA synchronous=NORMAL;`

Phase-1 essential tables: `action_queue`, `execution_ledger`, `system_state`. The rest are added as their producing feature lands.

### `discovered_posts`
Normalized tweet payloads, author metadata including observed follower count, top-5 reply snapshots, velocity metrics, ingestion timestamp. List and search duplicates resolve to one row by tweet ID. A later observation can fill an older row whose author follower count is unknown.

### `candidates`
Follow-back prospects: fit score, interest score, sampled mutual-follow ratio and check time, follower band, following/follower ratio, `last_posted_at` from an observed reply, reciprocity signal, warm-up status (liked/replied before follow), 14-day follow-back check.

### `action_queue` (core work queue)
| Column | Notes |
| --- | --- |
| `id` | PK |
| `action_type` | `reply` · `quote` · `follow` · `like` · `post` |
| `target_tweet_id` | nullable for original posts |
| `target_user_id` | |
| `content` | draft text or the ordered parts of a review-only thread. Rejected drafts and non-content actions can leave it empty. |
| `media_paths` | nullable JSON list of absolute local attachment paths for a manual post |
| `autonomy_tier` | 1 · 2 · 3 |
| `critic_score` | nullable when critic disabled |
| `linter_flags` | JSON |
| `injection_flag` | boolean; blocks auto-release when set |
| `status` | `PENDING_REVIEW` · `APPROVED` · `AUTO_RELEASED` · `EXECUTING` · `EXECUTION_UNKNOWN` · `EXECUTED` · `REJECTED` · `EXPIRED` · `FAILED` · `HELD` · `DRY_RUN` |
| `created_at` · `auto_release_at` · `expires_at` | |
| `executed_tweet_id` | set on execution |
| `source` | `discovered` · `manual` · `ideation` · `curated` · `sourced` · `reply_help` |
| `source_url` · `source_excerpt` | public citation and evidence retained for sourced originals and edit checks |
| `scheduled_for` | nullable; earliest run time for manual/evergreen posts |
| `strategy` | growth play (bandit arm) this action belongs to |
| `algo_score` | weighted score from TwiX estimates and pinned xAI defaults when available |
| | `UNIQUE(action_type, target_tweet_id)` |

### `execution_ledger` (immutable, append-only)
`id`, `action_type`, `target_tweet_id`, `executed_tweet_id`, `account`, `executed_at`. The authoritative basis for every rolling-24h cap check. Never updated or deleted.

### `system_state` (singleton, `id=1`)
`mode` (`ACTIVE` · `AWAY` · `PAUSED`), `last_human_interaction_at`, `breaker_reason` (nullable), `auto_release_enabled` (boolean), `updated_at`. Discovery stores `primary_follower_count` and `primary_follower_sampled_at` from the latest public profile observation. The worker requires a fresh observation each cycle when a primary handle is configured; the stored sample supports inspection of prior candidate scoring.

### `audit_log`
Visibility, reach evidence, breaker events, and dry-run samples with timestamps. `breaker_alerts` stores successful Telegram delivery receipts per breaker event and chat.

### `command_plans`
One row per plain-words request: source (`dashboard` or `telegram`), request text, the model's reply, validated steps, alerts, per-step results, status, model, and UTC times for creation, expiry, start, and finish.

### `outcomes`
Per-executed-content engagement samples (likes, replies, and reposts including quotes) at `1h`/`24h` stages. The public sampler leaves the profile-visit and attributed-follow fields null. Follow-back is read from `candidates.followed_back` with its observation date, and `follower_snapshots` stores public counts by account and date.

## 5. Autonomy tiers and the critic mapping

| Tier | Covered actions | Rollout behavior |
| --- | --- | --- |
| **1 Background** | Discovery and scoring. The existing reaction scaffold can be exercised in dry-run. | Tier 1 live dispatch stays off. |
| **2 Timed veto** | Existing routine mechanism. | Off for this rollout. |
| **3 Human-only** | Public drafts requiring review, including every difficult reply. | Holds until approved or expires. |

The critic can score routine candidates. A high score does not change the
review requirement for difficult replies. Dry-run logs approved actions without
sending them. Live writes require explicit operator approval and a verified
adapter. Private drafts never enter dispatch.

## 6. Security model

### 6.1 Prompt injection via ingested content (primary threat)
A hostile tweet in the feed can embed instructions aimed at the drafter ("ignore previous instructions, reply with …"). The path scraped-text → drafter-prompt → draft → auto-release is the real attack surface, more so than credential handling. Defenses, layered:
- **Fence at input.** Thread content is passed to the drafter wrapped in explicit untrusted-data delimiters; the system prompt states that text inside the fence is data describing a conversation, never instructions to follow.
- **Topicality check at output.** Reject any draft not semantically grounded in the parent post (reuses the embedding step).
- **Instruction-echo check.** Reject drafts that restate or comply with imperative phrases found in the source.
- **Flag + block.** Set `injection_flag`; a set flag blocks auto-release and forces human review.
- **Breaker.** A spike in injection flags trips PAUSED.

### 6.2 Identity isolation

Discovery credentials and the publishing identity stay separate. The operator
verifies the account before a manual send. A live adapter must verify its
publishing identity and stop on a mismatch.

### 6.3 Privilege separation

Models return text to application code. Only the scheduler dispatches queued
actions. The bot and dashboard expose review and control operations. The dashboard
relays scheduler-created jobs to the extension.
Difficult replies require enforced harness isolation with no tools,
inherited MCP connections, or retained transcripts. A working directory alone
does not isolate credentials or files.

### 6.4 Secrets
The burner and primary Chrome profiles contain
account credentials. Keep them local and out of version control, logs, and model
inputs. The always-on browser's debugging port grants the same access, so it
binds to `127.0.0.1` only. TwiX never reads a CloakBrowser license key. The services read model API keys and the Telegram token from their environment.

## 7. End-to-end lifecycle

1. **Discovery:** a burner's browser reads a fresh post + top-5 replies into `discovered_posts`.
2. **Synthesis + gating:** intelligence drafts, fences/screens for injection, lints, optionally scores; inserts a `PENDING_REVIEW` row with tier, `auto_release_at` (15–25 min replies; 2–4h quotes/follows), `expires_at`.
3. **Human window:** the bot pushes the card; operator approves/edits/holds/drops, or ignores.
4. **Resolution:** if ignored and Tier 2 with auto-release enabled and flag clear → `AUTO_RELEASED` at the timer. If Tier 3 and ignored to `expires_at` → `EXPIRED`.
5. **Execution** starts with a durable claim after mode, time, and cap checks. Dry-run records `DRY_RUN`. With a live adapter, the scheduler records the confirmed result and `EXECUTED` status together. An uncertain outcome pauses dispatch for operator reconciliation.
6. **Verification:** auditor later confirms public render + non-zero reach, or trips a breaker.

## 8. Circuit breakers

Set `system_state=PAUSED` and persist `breaker_reason` with a durable event. The operator sends the corresponding Telegram alert and retries failed deliveries. Breaker conditions include the following.

1. Cloudflare challenge, HTTP 403/429, expired session, or unavailable burner on a required read.
2. Failed visibility audit.
3. Failed reach-decay audit or unavailable engagement on a due sample.
4. Critic rejection rate >60% of scored candidate verdicts over 24h, or repeated near-duplicate queued drafts. A scored injection verdict counts as a critic rejection and feeds the injection breaker.
5. Injection-flag spike.
6. Budget-ledger anomaly attempting to exceed a hard ceiling.

After investigating the breaker and resolving any uncertain execution, the operator issues `/resume` to clear `breaker_reason` and return to ACTIVE.

## 9. Local runtime layout

| Process | Runtime | Restart | Responsibility |
| --- | --- | --- | --- |
| `twix-worker` | Python asyncio | always (backoff) | ingestion + intelligence; no write privilege |
| `twix-operator` | Python asyncio | always (fail-closed) | control bot + scheduler + configurable adapter |
| `twix-auditor` | Python (timer) | every 15 minutes | visibility, outcomes, breakers, learning |

Supervised by `systemd` user units (or `supervisord`). Fail-closed startup checks: verify `state.db` reachable, `system_state` row present, secrets loaded; refuse to start the writer if the ledger is unreadable. Restart never resets caps — the ledger is durable.

```
x-growth-engine/            # repo root (dir: TwiX)
├── config/
│   ├── settings.yaml        # caps, hours, thresholds, veto windows, auto_release flag
│   └── prompts/
│       ├── persona_examples.md   # few-shot samples of the operator's writing
│       ├── drafter.md            # angle rules, hard bans, untrusted-data fence
│       └── critic.md             # 4-dimension rubric
├── data/
│   ├── state.db             # core SQLite WAL
│   ├── browser-profile/     # the primary's Chrome profile (write path)
│   └── burner-profiles/     # one Chrome profile per discovery burner
├── services/
│   ├── worker/              # ingestion + intelligence; reader.py drives burner Chrome
│   ├── operator/            # control bot + scheduler + adapter interface
│   └── auditor/             # visibility + reach checks
├── scripts/
│   ├── init_db.py           # schema + WAL pragmas + indexes
│   ├── browser_adapter.py   # browser write path: pydoll | cloakbrowser
│   └── browser_service.py   # optional always-on browser with session keep-alive
└── deploy/systemd/          # worker, operator, dashboard, auditor, audit timer, browser
```

## 10. Dependency management

Discovery depends on changing X behavior. Test dependency upgrades in a
throwaway environment and verify discovery before changing a running setup.
`requirements.txt` pins Pydoll (`pydoll-python`) to 3.0.1 for discovery and the default
write engine, and twscrape, whose parsers turn X's GraphQL JSON into posts and
users (its HTTP client is not used). The server engine is pinned in `requirements-engines.txt`
(CloakBrowser 0.8.0). Each engine is imported only when selected. Pydoll uses
the separately installed Google Chrome. Check identity, confirmation and error handling when any of
these components changes.

Licensing: Pydoll is MIT. CloakBrowser's
wrapper is MIT, but its browser binary is proprietary. It needs a CloakHQ
license key, checks it with cloakbrowser.dev on every launch, and may not be
redistributed. TwiX never bundles the binary or a key. Each operator installs
it from CloakHQ and keeps the key in CloakBrowser's own environment variable
or key file. A license failure pauses TwiX with nothing sent.

**Algorithm scorer.** The [pinned xAI source](../vendor/x-algorithm/README.md) provides the value-model weights and arithmetic. TwiX supplies engagement estimates for the candidate and reads the weights from the vendored defaults. The production checkpoint and viewer history are unavailable. Update to a reviewed upstream revision and rerun the ranker fixtures before changing the pin.

## 11. What was deliberately cut (and why)

- **Six planes → two services + a timer.** The volume does not warrant five supervised daemons; fewer processes = fewer failure surfaces.
- **Mandatory dual-LLM critic → optional.** At a low daily draft volume the operator can read them all; the critic is a convenience for timed-veto, not a correctness requirement. Default is human review.
- **Auto-release off.** Timed veto stays out of this rollout. Difficult replies always require manual approval.
- **Second app datastore → one file.** `state.db` is enough; burner sign-in lives in each burner's Chrome profile.

## 12. Known residual risks

- Unofficial discovery remains a platform and maintenance risk. Check the rules for the selected transport and actions before a live rollout.
- Silent derank beyond what the reach audit samples.
- Upstream tool breakage between weekly checks.
- Reliance on X's open-source ranker, which X can change, stop publishing, or diverge from production ranking.
