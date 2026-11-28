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
python scripts/init_db.py        # creates data/state.db (WAL), idempotent
cp .env.example .env             # fill in secrets
python -m services.worker.main   # run a service directly during dev
```

`init_db.py` self-checks the schema and is safe to re-run.

## Status

Scaffold. `init_db.py` works; service entrypoints are stubs (see the `TODO(phase…)`
markers). Implement per [docs/PRD.md](docs/PRD.md) §9 roadmap, phase by phase.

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
