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

## Status

The worker implements discovery, drafting, and the quality gate. The operator
implements the review queue, scheduler, and dry-run execution. The auditor
implements visibility and reach checks. See [docs/PRD.md](docs/PRD.md) §9 for
the staged validation before live execution.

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
