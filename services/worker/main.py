"""twix-worker: ingestion + intelligence. No write privilege.

Scaffold entrypoint — pipeline stages are not yet implemented.
Run (dev):  python -m services.worker.main
"""
from __future__ import annotations

import asyncio
import logging

from services.common.config import settings
from services.common.db import connect, mode

log = logging.getLogger("twix.worker")


async def run() -> None:
    cfg = settings()
    con = connect()
    try:
        log.info(
            "worker up — mode=%s, list_poll=%smin",
            mode(con), cfg["discovery"]["list_poll_minutes"],
        )
        # TODO(phase1): List poller + search collector + context enricher (twscrape)
        # TODO(phase2): scorer + drafter + injection screen + linter + critic
        log.warning("scaffold: ingestion/intelligence not implemented yet")
    finally:
        con.close()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(run())


if __name__ == "__main__":
    main()
