# TwiX

Local-first, Human-on-the-Loop X growth engine for one quality-focused account in a chosen domain.

Full docs: [docs/PROJECT_OVERVIEW.md](docs/PROJECT_OVERVIEW.md) ·
[docs/PRD.md](docs/PRD.md) · [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## Layout

- `services/worker` — ingestion + intelligence (no write privilege)
- `services/operator` — control bot + scheduler (sole write authority)
- `services/auditor` — visibility + reach checks, breakers
- `services/common` — shared config + db helpers
- `config/` — `settings.yaml` + prompt files
- `scripts/init_db.py` — create `data/state.db` (run first)
- `deploy/systemd` — unit files for a Linux host

## Quickstart (dev)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_db.py
```

Set the burner username and cookies in `TWIX_BURNER_USER` and
`TWIX_BURNER_COOKIES` before `add_account.py`. Use a burner session, never the
primary account's session. Configure your private List ID, narrow search terms,
the primary account's public handle, and the early-traction threshold in
`config/settings.yaml`. `discovery.min_velocity` defaults to 0.1 weighted
engagements per minute. The optional `discovery.primary_handle` accepts a handle
with or without `@`. The worker looks up its public follower count through the
burner each cycle and uses it to size reply and follow targets. If the count is
unavailable or that lookup times out, the worker still records fresh originals
and skips enrichment and drafting for the cycle. `init_db.py` self-checks the
schema, upgrades older databases, and is safe to re-run.

```bash
python scripts/add_account.py
python -m services.worker.main --discovery-only --once
```

Run `python -m services.worker.main --discovery-only` for the Phase 1 ingestion
soak. It polls on the configured jittered interval and skips drafting and the
quality gate. Check that enriched `discovered_posts` rows have author bios and up
to five reply snapshots, candidate recency comes from observed replies, and the burner remains
healthy for 72 hours. This is the PRD's Phase 1 acceptance check.

## Phase 2 drafting and calibration

1. Add three to five real samples of your writing as blockquotes in
   [persona_examples.md](config/prompts/persona_examples.md). The worker skips
   generation until at least three distinct samples are available.
2. Serve the configured chat model and `llm.embedding_model` (default
   `nomic-embed-text`) in Ollama. The similarity gate always uses local Ollama
   embeddings. The default `auto` setting uses loopback Ollama for all prompts.
   Hosted discovery requires explicit `llm.provider: openrouter` and
   `llm.hosted_public_prompts: true`. Use that mode only with public source
   threads and reviewed voice samples free of personal information. Telegram
   seeds always use Ollama, with `llm.local_ideation_model` for hosted setups.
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

## Phase 3 Telegram dry run

Run the idempotent schema upgrade with `python scripts/init_db.py` before
starting an existing installation. Configure the Telegram bot token and numeric
ID of your private chat with the bot in your local environment, then start
`python -m services.operator.main`. Live dispatch waits for the bot to validate
that chat and start polling.
Keep `execution.dry_run: true` and the database auto-release switch off.

- Queue a draft with `/post`, then use its card to edit, hold, approve, or drop it.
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

## Phase 4 audits and rollout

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
alert retry offline. The live acceptance check calls for 7–14 days of Tier 3-only
execution at 4–6 actions per day with clean reply visibility. Keep dry-run on
until that pilot is explicitly approved. During the pilot keep Tier 1 live
dispatch and Tier 2 auto-release disabled. See [the PRD](docs/PRD.md) §8–9 for
the acceptance criteria and rollout order.

## Notes

- **macOS dev:** run services directly (`python -m services.<name>.main`); the
  `deploy/systemd` units are for a Linux home server (macOS uses launchd).
- Auto-release is OFF by default (`system_state.auto_release_enabled = 0`). Keep it
  off until draft quality and reply visibility are validated.
- Install **XActions** separately (Node tool) and point it at the primary account's
  persistent browser profile. `twscrape` / `XActions` track a moving platform — see
  [ARCHITECTURE §10](docs/ARCHITECTURE.md).
- This operates outside X's Terms of Service; the account being grown can be
  actioned. Breakers reduce, not remove, that risk.
