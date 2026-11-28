"""twix-worker: ingestion + intelligence. No write privilege.

Run (dev):  python -m services.worker.main [--once] [--discovery-only]
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import random

from services.common.config import settings
from services.common.db import connect, mode
from services.intelligence import gate
from services.worker import ingest

log = logging.getLogger("twix.worker")


async def run(once: bool = False, discovery_only: bool = False) -> None:
    cfg = settings()
    api = ingest.make_api()
    while True:
        con = connect()
        try:
            if mode(con) == "PAUSED":
                log.info("PAUSED — skipping ingestion cycle")
            else:
                n_posts, n_cand, band = await ingest.run_cycle(api, con, cfg, enqueue_warmups=not discovery_only)
                n_drafts = 0
                if not discovery_only and band is not None:
                    n_drafts = gate.process_new(con, cfg, follower_band=band)
                log.info("cycle done — posts=%d candidates=%d drafts=%d", n_posts, n_cand, n_drafts)
        except Exception as e:  # ingestion must never crash the loop
            log.exception("ingestion cycle failed: %s", e)
        finally:
            con.close()
        if once:
            return
        base = cfg["discovery"]["list_poll_minutes"]
        delay = random.uniform(base * 0.8, base * 1.2) * 60  # jitter ~20-30 min
        log.info("sleeping %.1f min", delay / 60)
        await asyncio.sleep(delay)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--discovery-only", action="store_true", help="skip drafting and queue creation")
    args = ap.parse_args()
    asyncio.run(run(once=args.once, discovery_only=args.discovery_only))


if __name__ == "__main__":
    main()
