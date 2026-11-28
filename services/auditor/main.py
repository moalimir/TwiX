"""twix-auditor: visibility + reach audits, outcome sampling, non-execution
breakers, and persona/bandit learning. Read-only (burner); trips breakers only.

Run on a timer:  python -m services.auditor.main        (single pass)
Dev loop:        python -m services.auditor.main --loop
"""
from __future__ import annotations

import argparse
import asyncio
import logging

from services.auditor import audit, learn
from services.common.config import settings
from services.common.db import connect, mode
from services.operator import scheduler
from services.worker.ingest import make_api

log = logging.getLogger("twix.auditor")


def _maybe_trip(con, reason: str) -> None:
    if mode(con) != "PAUSED":
        scheduler.trip(con, reason)
        con.commit()
        log.warning("BREAKER tripped: %s", reason)


async def run_once(cfg: dict) -> None:
    api = make_api()
    con = connect()
    try:
        vis = await audit.audit_visibility(api, con, cfg)
        if not vis.get("ok"):
            _maybe_trip(con, vis["reason"])

        s = await audit.sample_due(api, con, cfg)
        if s.get("reach_decayed"):
            _maybe_trip(con, "reach_decay")

        reason = audit.evaluate_breakers(con, cfg)
        if reason:
            _maybe_trip(con, reason)

        learn.refresh_persona(con, cfg)
        log.info("audit done — sampled=%d reach_decayed=%s", s.get("sampled", 0), s.get("reach_decayed"))
    except Exception as e:  # a read error must not take the process down
        log.exception("audit pass failed: %s", e)
    finally:
        con.close()


async def run(loop: bool) -> None:
    cfg = settings()
    while True:
        await run_once(cfg)
        if not loop:
            return
        await asyncio.sleep(3600)  # hourly in dev; production uses the systemd timer


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="keep running hourly instead of one pass")
    args = ap.parse_args()
    asyncio.run(run(loop=args.loop))


if __name__ == "__main__":
    main()
