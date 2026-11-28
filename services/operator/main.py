"""twix-operator: control bot (Telegram) + scheduler/dispatcher.

The ONLY privileged process — the sole invoker of the XActions browser worker.
Scaffold entrypoint — bot handlers and dispatch loop are not yet implemented.
Run (dev):  python -m services.operator.main
"""
from __future__ import annotations

import asyncio
import logging

from services.common.config import settings
from services.common.db import connect, mode

log = logging.getLogger("twix.operator")


async def scheduler_tick(cfg: dict) -> None:
    con = connect()
    try:
        if mode(con) == "PAUSED":
            log.info("PAUSED — no writes this tick")
            return
        # TODO(phase3): expire overdue PENDING_REVIEW; promote eligible Tier 2;
        #   check rolling 24h caps vs execution_ledger; pop ONE ready action;
        #   invoke XActions; append ledger; enforce randomized cooldown.
        log.warning("scaffold: scheduler/dispatch not implemented yet")
    finally:
        con.close()


async def run() -> None:
    cfg = settings()
    log.info("operator up — auto_release default off; review posture = batch")
    # TODO(phase3): run Telegram bot task + scheduler loop concurrently
    await scheduler_tick(cfg)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(run())


if __name__ == "__main__":
    main()
