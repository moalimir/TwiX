<div align="center">

<img src="services/dashboard/static/favicon.svg" width="72" alt="" />

# TwiX

**A local-first, human-on-the-loop growth engine for one X account.**
It finds conversations worth joining, drafts replies in your voice, and waits for
your say-so before anything goes out.

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab?logo=python&logoColor=white)](requirements.txt)
[![SQLite WAL](https://img.shields.io/badge/state-SQLite%20WAL-0f80cc?logo=sqlite&logoColor=white)](scripts/init_db.py)
[![Dry run by default](https://img.shields.io/badge/dispatch-dry%20run%20by%20default-2fb456)](config/settings.yaml)
[![Offline tests](https://img.shields.io/badge/tests-offline-6e56cf)](tests)

[Quickstart](#quickstart) · [Dashboard](#desktop-dashboard) · [Plain-words commands](#plain-words-commands) ·
[Architecture](docs/ARCHITECTURE.md) · [PRD](docs/PRD.md)

<br/>

<img src="docs/images/dashboard-overview.png" alt="TwiX dashboard overview: mode, rolling budgets, system state, growth counters and breakers" width="100%" />

</div>

## Why TwiX

Growth tools tend to either post blindly or need you glued to a feed. TwiX sits in
between: a deterministic scheduler, a durable rate ledger and a set of circuit
breakers do the boring, risky parts, and you stay the final reviewer.

- 🔎 **Read-only discovery** through burner accounts, isolated from the account that writes.
- ✍️ **Drafts with a quality gate:** injection screen, lint, similarity check, LLM critic and an offline ranker.
- 🧑‍⚖️ **You approve:** Telegram cards or a local dashboard, with edit, hold, drop and keyboard shortcuts.
- 💬 **Plain-words control:** "hold everything older than an hour" becomes a plan you confirm.
- 🛑 **Fails closed:** any auth, visibility, reach or rate anomaly pauses everything.
- 📈 **Learns slowly:** outcome sampling, persona refresh and an opt-in strategy bandit.
- 🏠 **Local-first:** one machine, one SQLite file, no cloud service of its own.


## How it works

```mermaid
flowchart LR
    D["Worker<br/>discovery (burners)"] --> I["Intelligence<br/>score → draft → screen → lint → critic"]
    I -->|queue rows| Q[("state.db<br/>queue · ledger · state")]
    Q --> R{"You review<br/>Telegram / dashboard"}
    A["Ask / /ask<br/>plain words"] -->|confirmed plan| Q
    R -->|approve| S["Scheduler<br/>caps · cooldowns · breakers"]
    S -->|sole writer| X["Executor<br/>dry run by default"]
    X --> U["Auditor<br/>visibility · reach · outcomes"]
    U -->|breakers · learning| Q
```

The LLM only ever writes SQLite rows. Only the scheduler calls the executor, and
live writes stay off until you turn them on in `config/settings.yaml`.

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_db.py                     # create or upgrade data/state.db (safe to re-run)
python -m services.dashboard.main --open      # local console on 127.0.0.1
```

Then run the services you need:

```bash
python -m services.worker.main --once         # discovery + drafting
python -m services.operator.main              # Telegram bot + scheduler (the only writer)
python -m services.auditor.main --loop        # audits, breakers, learning
```

Offline test suite (no network, no X, no LLM):

```bash
for t in tests/test_*.py; do python "$t" || exit 1; done
node --test tests/*.cjs
```

## Model routing

TwiX talks to Ollama, OpenRouter, or any OpenAI-compatible gateway. This checkout
uses a local 9Router gateway and picks the model and
reasoning effort per kind of work in `llm.gateway_tasks`:

| Task | Model | Effort | Why |
| --- | --- | --- | --- |
| `draft` | `cx/gpt-6-luna` | high | writing quality matters most |
| `screen`, `critic` | `cx/gpt-6-luna` | medium | structured checks |
| `assistant` | `cx/gpt-6-luna` | medium | plain-words commands with hosted planning enabled |
| `response` | `cx/gpt-6.1-terra` | medium | hard calls: respond, stay silent, or ask |

Overrides apply only on the gateway; Ollama keeps its local model. All of these
are editable under **Settings → Models**.

## Layout

| Path | Role |
| --- | --- |
| `services/worker` | ingestion + intelligence (no write privilege) |
| `services/operator` | control bot, scheduler (sole write authority), plain-words assistant |
| `services/auditor` | visibility + reach checks, breakers, learning |
| `services/intelligence` | scoring, drafting, quality gate, LLM client |
| `services/dashboard` | local desktop console (same powers as the bot, no dispatch) |
| `services/common` | shared config + db helpers |
| `config/` | `settings.yaml` + prompt files |
| `scripts/init_db.py` | create `data/state.db` (run first) |
| `scripts/browser_adapter.py` | browser write path: Pydoll (default, desktop), CloakBrowser (servers) |
| `scripts/browser_service.py` | optional always-on browser that keeps the session fresh |
| `extension/twix-session` | optional Chrome extension write path for your own Chrome |
| `deploy/systemd`, `deploy/launchd` | service units for Linux; launch agent generator for macOS |

Full docs: [Project overview](docs/PROJECT_OVERVIEW.md) · [PRD](docs/PRD.md) ·
[Architecture](docs/ARCHITECTURE.md) · [Implementation plan](docs/IMPLEMENTATION_PLAN.md) ·
[Backlog](docs/BACKLOG.md)

## Desktop dashboard

```bash
python -m services.dashboard.main --open   # or --port 8787 without opening a browser
```

Open the printed `http://127.0.0.1:8787/#token=…` URL once; the browser keeps the
token, so later visits need only `http://127.0.0.1:8787`. The token persists in
`data/dashboard_token` (mode 0600); pass `--new-token` to rotate it. When the
dashboard runs as a service, it prints the URL without the token so the token never
lands in a log; open it from the checkout with
`open "http://127.0.0.1:8787/#token=$(cat data/dashboard_token)"`. The console can do everything the Telegram bot does:

- **Overview:** mode, breaker, rolling caps, queue counts, expiring items, setup notices.
- **Ask:** describe what you want in plain words. Read-only questions answer at
  once; anything else becomes a plan you confirm (see below).
- **Review:** open and recent queues, `Open #id` lookup, source context, media
  previews, and keyboard shortcuts (J/K, A, E, H, D). Typing in the editor holds
  the item, like Telegram's Edit button. Approval needs the current draft revision.
- **Reports:** 14-day discovery, draft, dry-run and execution charts; acceptance by
  lane and action type; gate failures, lint flags, breakers, strategy scores, top
  performers, audience pipeline, and follower history.
- **Activity:** decisions, ledger, audit log, discoveries, outcomes, and candidates,
  each with CSV export.
- **Compose:** originals (scheduled or evergreen), media posts (JPEG/PNG/GIF/WebP up
  to 5 MB), sourced originals, topic drafts, reply help, engage actions, warm-up
  responses, private reply previews, and reconciliation.
- **Health & runs** shows discovery and audit results. Under **Run now**, the
  sign-in and check jobs use the dedicated TwiX browser profile. The extension token can be copied from Health.
- **Settings:** about 80 validated settings (discovery, schedule, budgets, gate,
  models, assistant, content, learning, audits). Saves go to
  `config/settings.local.yaml` (gitignored, mode 0600), which overrides
  `config/settings.yaml`. Dashboard runs use them at once; restart the worker,
  operator, and auditor to apply them there. The dashboard can select a write
  path. Live dispatch and live Tier 1 actions are locked
  in Settings. Timed auto-release is a separate database switch.
- Opt-in desktop alerts. Narrow windows get a scrolling section strip.

It runs beside the operator and never dispatches. Run
`python tests/test_dashboard.py` after changing it. In Telegram, `/health` runs
the same probes.

## Plain-words commands

Type what you want in the dashboard's **Ask** view or send `/ask <text>` in
Telegram: "hold every reply older than an hour", "queue a post about prefix
caching for 9am tomorrow", "what's the status?".

Ask uses local Ollama by default. For a hosted setup, install the model named in
`llm.local_ideation_model` (default fallback `llama3.1`), or explicitly enable
`assistant.hosted_planning` to share your request and open queue excerpts with
the configured provider.

1. The model turns the request into steps from a fixed
   allow-list: `status`, `queue`, `stats`, `pause`, `killswitch`, `resume`, `mode`,
   `post`, `draft`, `approve`, `hold`, `drop`, `edit`. No SQL, shell, files, or
   executor.
2. TwiX checks every argument and queue ID. One bad step refuses the whole plan;
   an unclear request gets a question back instead of a guess.
3. Read-only plans run at once. Everything else waits for **Confirm** (or the
   Telegram **Run** button) and expires after `assistant.confirm_minutes`.
   High-impact steps (`approve`, `resume`, `mode`) show red alerts and need a
   second confirmation. Approvals are pinned to the draft you saw.
4. Each step runs through the same handler as the typed command, so caps,
   breakers and revision checks still apply. Plans and per-step results are kept
   in `command_plans`; a confirm runs once, and a crash mid-run marks the plan
   `INTERRUPTED` rather than re-running it.

<img src="docs/images/dashboard-ask.png" alt="Ask view: a request, the proposed pause and status steps, and the Confirm and Cancel buttons" width="100%" />

Turn it off with `assistant.enabled: false`. Run `python tests/test_assistant.py`
after changing it.

## Operator guide

### Phase 1 discovery setup

**Account risk.** Read-only discovery runs in each burner account's own Chrome
profile, driven by Pydoll: TwiX opens the pages a reader would open and keeps
the data those pages load. Each lookup still reaches X through a signed-in
discovery account. Dry-run applies to writes. It does not turn off
discovery or auditor reads. TwiX has no measured suspension rate, and the
72-hour soak below tests availability only.

X generally requires express written permission for scraping, subject to
applicable law. Its automation rules also warn that scripting the website can
lead to permanent suspension. Browser-based discovery still sends automated
requests to X. [X Terms of Service](https://x.com/en/tos) ·
[X automation rules](https://help.x.com/en/rules-and-policies/x-automation)

For drafting without automated X access, leave the worker and auditor stopped,
keep execution in dry-run, and supply a public source URL and excerpt through
Compose or `/draft_public`. Review the draft and publish manually.

Sign in each discovery burner once: dashboard **Health → Run now → Sign in a
discovery burner**, or the command below. A visible Chrome window opens; sign
in as the burner (never the primary). TwiX names the profile after the account
in the gitignored `data/burner-profiles/`. Use a phone-verified burner: X refuses
search to accounts without one. **Check the discovery burners** confirms each
profile is still signed in. The browser write path uses a separate primary profile,
by default in the gitignored `data/browser-profile/`.
Configure your private List ID, narrow search terms,
the primary account's public handle, and the early-traction threshold in
`config/settings.yaml`. `discovery.min_velocity` defaults to 0.1 weighted
engagements per minute. Discovery can run without `discovery.primary_handle`.
The browser write path requires it. With a handle set, the worker looks up its
public follower count through the burner to size reply targets. Follow prospects
use `candidates.follow_band`. If the primary follower count is unavailable,
the worker can still record fresh originals and process watched-account quotes.
Reply targeting waits for a successful lookup. `init_db.py` self-checks the
schema, upgrades older databases, and is safe to re-run.

The dashboard's **Setup** view walks through these steps with buttons. Discovery reads
both X's classic page layout and its new web app, and writes use hooks for both.

```bash
python -m services.worker.reader login
python -m services.worker.main --discovery-only --once
```

Run `python -m services.worker.main --discovery-only` for the Phase 1 ingestion
soak. It polls on the configured jittered interval and skips drafting and the
quality gate. Check that enriched `discovered_posts` rows have author bios and up
to five reply snapshots, candidate recency comes from observed replies, and the burner remains
healthy for 72 hours. This is the PRD's Phase 1 acceptance check.

### Phase 2 drafting and calibration

1. Add three to five real samples of your writing as blockquotes in
   [persona_examples.md](config/prompts/persona_examples.md). The worker skips
   generation until at least three distinct samples are available.
2. Start Ollama and run `ollama list`. Set `llm.model` to an installed
   instruction-tuned chat model that can return the JSON the drafter and screen
   require. For the defaults, run `ollama pull llama3.1` and
   `ollama pull nomic-embed-text`. The similarity gate always uses the local
   `llm.embedding_model`. The default `auto` setting uses loopback Ollama for
   all prompts.
   Hosted discovery requires explicit `llm.provider: openrouter` and
   `llm.hosted_public_prompts: true`. Use that mode only with public source
   threads and reviewed voice samples free of personal information. Telegram
   seeds use Ollama with `llm.local_ideation_model` for hosted setups; set it to
   `null` to send seeds to the hosted provider too.
   This checkout sets `llm.provider: gateway` with a local 9Router at
   `http://127.0.0.1:20128/v1` (auth from `LLM_GATEWAY_API_KEY` in `.env`).
   `llm.gateway_tasks` picks the model and reasoning effort per kind of work
   (see [Model routing](#model-routing)). Embeddings still need a local Ollama model.
3. Run `python -m services.worker.main --once` to review proposed replies and quotes.
   The Telegram `/draft <topic>` command runs seeded originals through the same
   gate. Original posts require approval. Thread drafts show their parts for
   review and stay outside single-action dispatch.

Keep dry-run on and auto-release off while calibrating. Rate the selected draft
for each of 50–100 real discovery posts. Save a CSV with
`source_post_id,operator_acceptable,critic_score` or JSONL with the same keys.
Use true or false for acceptance. Record false with a blank score when no draft
was produced. A critic score is optional.

```sh
python scripts/evaluate_drafts.py labels.csv
```

The report checks the PRD's 70% acceptance target and shows disagreements at the
critic's discard and Tier 2 thresholds. The [offline ranker](vendor/x-algorithm/README.md)
uses pinned upstream weights with TwiX's engagement estimates. The production
checkpoint and viewer-history inputs are unavailable.

### Phase 3 Telegram dry run

1. Open [@BotFather](https://t.me/BotFather) in Telegram and send `/newbot`.
   Choose a display name and a username ending in `bot`. Copy the token it gives
   you. Open your new bot in a private chat and tap **Start**.
2. With the TwiX virtualenv active and the operator service stopped, run the
   command below. Paste the token at the hidden prompt, then send the displayed
   setup code to your bot in Telegram. The code identifies your private chat.

   ```bash
   python -c '
   import asyncio
   from getpass import getpass
   from secrets import token_hex
   from telegram import Bot
   from telegram.error import TelegramError

   async def main():
       token = getpass("BotFather token: ").strip()
       code = f"twix-{token_hex(4)}"
       input(f"Send {code} to your bot in a private chat, then press Enter. ")
       try:
           async with Bot(token) as bot:
               updates = await bot.get_updates(allowed_updates=["message"])
       except TelegramError as exc:
           raise SystemExit(f"Telegram lookup failed ({type(exc).__name__}).") from None
       for update in updates:
           message = update.message
           if message and message.chat.type == "private" and message.text == code:
               print(f"TELEGRAM_CHAT_ID={message.chat.id}")
               return
       raise SystemExit("Setup code not found. Check the bot username and run this again.")

   asyncio.run(main())
   '
   ```

3. In the repo root, copy `.env.example` to `.env` if needed. Fill in
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as bare values on separate lines.
   The token grants access to your bot. Keep it in your local, gitignored
   `.env` file.
4. Keep `execution.dry_run: true` and the database auto-release switch off. Run
   `python scripts/init_db.py`, then `python -m services.operator.main`. Wait for
   `Telegram bot started`, then send `/status` in your bot's private chat and
   confirm it shows `Dispatch dry run`. Live dispatch waits for the bot to
   validate that chat and start polling.

- Send `/post TwiX dry-run smoke test`, then use its card to edit, hold, approve,
  or drop it. The bot checks for new cards every 20 seconds.
  Edit holds the draft while you type and requires approval of the replacement.
  Use `/queue <id>` to reopen a card, or `/queue after <id>` to browse further.
- Use `/status` to see the current caps, last audit, and evergreen stock.
  Waking hours and the optional morning digest use `mode.timezone` or the
  machine's local time. Set `telegram.morning_digest: true` to receive overnight
  drafts together.
- With `execution.golden_hour: true`, an unscheduled original may wait until
  the next preferred local hour, including the next day. `/schedule` sets an
  explicit time that takes precedence over that preference within waking hours.
- `/like <tweet_id>` and `/bookmark <tweet_id>` queue capped Tier 1 actions.
  After a confirmed warm-up, record the target's verified like or reply with
  `/response <user_id> like|reply <evidence_tweet_id>`. Then `/follow <user_id>`
  can queue a review card. `/unfollow <user_id>` also requires approval.
  Discovery can propose warm-up likes with `content.auto_warmup_likes`.
  Tier 1 live dispatch has a separate opt-in.
- Use `/killswitch` to pause, then confirm the scheduler skips the next action.
  After `/resume`, an approved action inside its eligible window ends in
  `DRY_RUN` and has an audit entry. No dry run spends ledger capacity.

Run `python -B tests/test_phase3.py` for the simulated Telegram review flow and
`python -B tests/test_executor.py` for the CLI confirmation contract.

### Phase 4 audits and rollout

Run `python scripts/init_db.py` to add the audit tables. With the burner and
primary public handle configured, run `python -m services.auditor.main --loop`
or enable `twix-auditor.timer` on Linux. The auditor checks the two most recent
confirmed replies every 12 hours and polls for 1-hour and 24-hour engagement
samples every 15 minutes. A missed sampling window leaves that observation
unknown. When a breaker pauses the scheduler, the operator retries the Telegram
alert until delivery succeeds. Live dispatch requires the latest auditor pass
to be successful and at most 30 minutes old. After a visibility breaker, the
auditor retries on its next pass. `/resume` requires a passing visibility check.

`/stats` shows rolling action spend, follow-back among confirmed follows checked
after 14 days, replies with engagement at 24 hours, and net follower change
against the latest same-account snapshot at least 14 days earlier. It shows `n/a`
when an observation is missing. `audit.followback_scan_limit` defaults to 5,000
followers per scan. The auditor can confirm matches in a partial scan. An
absent candidate counts as a negative only when the primary account is public
and the scan covers its full follower list within the cap. `/stats` excludes
unknown outcomes, so the shown rate can overstate follow-back across all mature
follows. Public reads supply engagement counts and leave profile visits and
attributed follows unmeasured.

The auditor refreshes learned voice samples weekly from confirmed, engaged
content. `growth.bandit_enabled` defaults to `false`. With explicit opt-in and
at least 20 mature outcomes by default, the scheduler can favor eligible growth
plays, adjust the reply/post mix, and make discovery stricter within the
configured freshness limit. The `question_post` play covers originals ending in
a question mark. Plain originals stay eligible for scheduling and contribute to
the reply/post mix, with no bandit arm of their own.

Run `python -B tests/test_phase4.py` to verify a missing reply, a 429, and Telegram
alert retry offline. Live dispatch is still unverified. Keep dry-run on until
there is a verified, supported adapter and an explicitly approved Tier 3 pilot.
Keep Tier 1 live dispatch and Tier 2 auto-release off for the pilot.

### Sourced originals and difficult replies

Run `python scripts/init_db.py` to add source citations and excerpts to the
queue schema before restarting the services.

- Use `/draft_public <HTTPS source URL> <public excerpt>` for a standalone
  original grounded in a public repo, paper, or post. Supply the excerpt
  directly. TwiX keeps it with the review item, checks numeric claims on drafts
  and edits, and appends the citation. An explicitly enabled hosted provider can
  receive this material. `/draft <topic>` uses `llm.local_ideation_model`
  on Ollama, or the configured provider when that setting is `null`.
- Set `content.reply_help_enabled: true` to use `/reply_help <post ID>` on a
  fresh post already captured by discovery. Approve the Tier 3 draft from its
  Telegram review card before the usual reply expiry.
- Run `python scripts/draft_response.py` for a private reply preview. Enter a
  goal and one-line excerpt at the hidden prompts. The command uses local Ollama
  and prints the result in Terminal. Add `--public`, or set
  `llm.private_replies_hosted: true`, only when both inputs can go to the
  configured provider. The dashboard's Compose view offers the same preview.

The [implementation plan](docs/IMPLEMENTATION_PLAN.md) tracks offline checks
and remaining operator acceptance work.

## User services

Create the virtual environment and initialize the schema in the checkout first.
On Linux, point the user units at the checkout using a stable symlink. From the
repository root, run:

```sh
mkdir -p ~/.local/share ~/.config/systemd/user
ln -s "$PWD" ~/.local/share/twix
cp deploy/systemd/* ~/.config/systemd/user/
systemctl --user daemon-reload
```

Start the services you want by name, e.g. `systemctl --user start twix-dashboard.service`.
Use `twix-auditor.timer` for periodic audits. On macOS, generate launch agents
with `python deploy/launchd/render.py ~/Library/LaunchAgents`. Load each desired
agent with `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.twix.dashboard.plist`,
substituting the service name. Regenerate the plists if the checkout moves.
If `9router` is on your PATH, the generator also writes `local.twix.gateway.plist`,
which keeps the local LLM gateway on 127.0.0.1:20128 running.

The always-on browser (`twix-browser.service`, `local.twix.browser.plist`) is
optional. Load it only after setting `execution.browser.cdp_url`. On Linux it
runs under `xvfb-run`, so install Xvfb first (for example `apt install xvfb`)
along with Google Chrome, or CloakBrowser for the `cloakbrowser` engine.

## History retention

Set `audit.history_days` to an integer of at least 30 to enable cleanup during
audit passes. The default `null` keeps existing history. Each pass removes up
to 500 old rows per table from unreferenced discoveries, routine audit events
and terminal plans. Breaker events, the latest event of each kind, queue and
ledger evidence, active plans and the highest plan ID are retained. Run
`python scripts/init_db.py` after updating to install the discovery and retention indexes.

## Notes

- Auto-release is OFF by default (`system_state.auto_release_enabled = 0`). Keep it
  off until draft quality and reply visibility are validated.
- Live writes have two paths (`execution.write_path`, Settings → Write path). Dry run
  still decides whether anything is sent.
  - `browser` is the default. `execution.browser.engine` picks how it drives the
    dedicated profile:
    - `pydoll` (default, desktop): `pydoll-python==3.0.1` from `requirements.txt`
      and an installed Google Chrome. Clicks follow human-like mouse paths.
    - `cloakbrowser`: CloakBrowser's patched Chromium, for servers without real
      desktop hardware. Install it from `requirements-engines.txt` and set up your
      own CloakHQ license key (`python -m cloakbrowser login`). TwiX never reads
      the key or bundles the binary. The binary checks the key online at every
      launch; a failure pauses TwiX with nothing sent. The free key allows one
      concurrent session, which is enough: TwiX runs one browser for one account,
      and the profile lock keeps sign-in, checks and writes from overlapping.
      CloakHQ's license (v1.3) reserves the latest major browser version for paid
      subscriptions.

    A profile built by Chrome cannot switch to CloakBrowser, or back: set a new
    `execution.browser.profile_dir` and sign in again.
    Under **Health → Run now**, **Sign in the primary (TwiX browser)** opens the
    dedicated profile. **Check the primary (TwiX browser)** checks its signed-in
    handle against `discovery.primary_handle`. Both jobs can run in dry-run mode.

    **Always-on browser (optional).** By default the browser opens for each action.
    To keep one session running and refreshed, run
    `python scripts/browser_service.py` as a service (`twix-browser` in
    `deploy/`), then set `execution.browser.cdp_url: http://127.0.0.1:9222`.
    The service refreshes `x.com/home` every `keepalive_minutes` through the
    read-only identity check, and trips the breaker when that check says pause. To sign in on the always-on browser, set
    `execution.browser.offscreen: false` so its window is visible. On a Linux
    server it needs a display: the systemd unit runs it under `xvfb-run`.
    The debugging port controls the signed-in account. It binds to `127.0.0.1`
    only; never expose it, and use an SSH tunnel for remote access. On a server,
    use a static residential or ISP IP with matching time zone and locale.
  - `extension` (optional, desktop) runs actions in the primary account's own Chrome profile. Load
    `extension/twix-session` as an unpacked extension, or reload it after upgrading.
    Set the primary handle in **Settings → Discovery** and its numeric account ID
    in **Settings → Write path**.
    Copy the dashboard token from **Health** into the extension options, enable
    **Run approved TwiX actions in this profile**, and save. Keep Chrome open.
    The relay uses the account ID for claims. Login credentials stay in Chrome.

  Select the path explicitly and restart the operator to apply changes. There is
  no automatic failover. An unknown `write_path` blocks live writes until you
  select a supported path. Only the browser path accepts media,
  with a separate `execution.browser.media_upload_verified` setting, off by default.

  Both paths depend on X's web interface and await live verification. Read-only
  discovery uses separate burner accounts, each in its own Chrome profile. [X automation rules](https://help.x.com/en/rules-and-policies/x-automation)
