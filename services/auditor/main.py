"""twix-auditor: visibility + reach audits, outcome sampling, non-execution
breakers, and persona/bandit learning. Reads X only through burners and never
writes to X. Locally it trips breakers, marks stale assistant plans INTERRUPTED,
and prunes old history rows when audit.history_days is set.

Run on a timer:  python -m services.auditor.main        (single pass)
Dev loop:        python -m services.auditor.main --loop
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import datetime, timezone

from services.auditor import audit, history, learn
from services.common.config import settings
from services.common.db import connect
from services.common.locks import AUDIT_LOCK, file_lock
from services.common.transport import describe, failure_reason
from services.operator import assistant, scheduler
from services.worker import reader

log = logging.getLogger("twix.auditor")


def _maybe_trip(con, reason: str) -> None:
    with con:
        if scheduler.trip(con, reason, only_if_running=True):
            log.warning("Breaker tripped (%s)", reason)


async def run_pass(api, con, cfg, now: datetime, persona_path=learn.PERSONA_LEARNED) -> None:
    timeout = cfg.get("audit", {}).get("read_timeout_seconds", 120)
    try:
        reason = audit.evaluate_breakers(con, cfg, now)
        if reason:
            _maybe_trip(con, reason)
        visible = await asyncio.wait_for(audit.audit_visibility(api, con, cfg, now), timeout)
        sampled = await asyncio.wait_for(audit.sample_due(api, con, cfg, now), timeout)
        followed_back = await asyncio.wait_for(audit.sample_followers(api, con, cfg, now), timeout)
    except Exception as exc:
        reason = failure_reason(exc) or "audit_unavailable"
        with con:
            audit.record_audit(con, "audit_error", reason, now)
            audit.record_audit(con, "audit_health", "failed", now)
            scheduler.trip(con, reason, only_if_running=True)
        log.warning("Audit read failed (%s)", reason)
        return
    healthy = not reason and visible["ok"] and not sampled["reach_decayed"] and not sampled["unavailable"]
    with con:
        audit.record_audit(con, "audit_health", "ok" if healthy else "failed", now)
    learn.refresh_persona(con, cfg, path=persona_path, now=now)
    log.info("Audit done — visibility=%d sampled=%d follow-back checks=%d",
             visible["checked"], sampled["sampled"], followed_back)


async def run_once(cfg: dict) -> None:
    con = connect()
    try:
        now, opened = datetime.now(timezone.utc), False
        try:
            async with reader.open_reader(cfg) as api:  # one burner browser per pass, closed after
                opened = True
                await run_pass(api, con, cfg, now)
        except reader.BurnersBusy:
            log.info("Skipping audit reads: every discovery burner is busy")
        except reader.XUnreachable:
            log.warning("Skipping audit reads: x.com did not load (offline?)")
        except Exception as exc:
            if opened:
                raise
            with con:
                audit.record_audit(con, "audit_health", "failed", datetime.now(timezone.utc))
            _maybe_trip(con, failure_reason(exc) or "burner_unavailable")
            return
        assistant.recover(con, datetime.now(timezone.utc))
        history.prune(con, cfg.get("audit", {}).get("history_days"), now)
    except Exception as exc:
        log.error("Audit pass failed (%s)", describe(exc))
    finally:
        con.close()


async def run(loop: bool) -> None:
    cfg = settings()
    while True:
        with file_lock(AUDIT_LOCK) as acquired:
            if acquired:
                await run_once(cfg)
            elif not loop:
                raise SystemExit("An audit pass is already running")
            else:
                log.info("Skipping audit: another pass is running")
        if not loop:
            return
        await asyncio.sleep(900)  # matches the systemd timer


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("pydoll").setLevel(logging.WARNING)  # per-call CDP chatter
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="run every 15 minutes instead of once")
    args = ap.parse_args()
    asyncio.run(run(loop=args.loop))


if __name__ == "__main__":
    main()
