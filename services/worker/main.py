"""twix-worker: ingestion + intelligence. No write privilege.

Run (dev):  python -m services.worker.main [--once] [--discovery-only]
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import random
from datetime import datetime, timezone

from services.auditor import learn
from services.common.config import settings
from services.common.db import connect, mode
from services.common.locks import DISCOVERY_LOCK, file_lock
from services.common.transport import describe, failure_reason
from services.intelligence import gate
from services.operator.scheduler import trip
from services.worker import ingest, reader

log = logging.getLogger("twix.worker")


async def _cycle(cfg, discovery_only):
    con = connect()
    try:
        if mode(con) == "PAUSED":
            log.info("PAUSED — skipping ingestion cycle")
            return
        policy = None if discovery_only else learn.growth_policy(con, cfg)
        cycle_cfg = cfg if policy is None else {
            **cfg, "discovery": {**cfg["discovery"], "max_post_age_minutes": policy.max_age_minutes}
        }
        watched = []
        async with reader.open_reader(cfg) as api:  # one burner browser for the reads, closed before drafting
            n_posts, n_cand, band = await ingest.run_cycle(api, con, cycle_cfg, enqueue_warmups=not discovery_only)
            n_mutual, n_hub = await ingest.check_mutuals(api, con, cfg, datetime.now(timezone.utc))
            n_lookups = await ingest.prepare_warmups(api, con, cfg, datetime.now(timezone.utc),
                                                     enqueue_warmups=not discovery_only)
            n_new, n_back = (0, 0) if discovery_only else await ingest.check_new_followers(
                api, con, cfg, datetime.now(timezone.utc))
            if not discovery_only:
                tweets = await ingest.fetch_watched(api, cfg)
                watched = await ingest.curated_posts(api, con, tweets, datetime.now(timezone.utc), cfg)
        n_drafts = n_quotes = 0
        if not discovery_only and band is not None:
            n_drafts = gate.process_new(con, cfg, follower_band=band, policy=policy)
        if not discovery_only:
            n_quotes = gate.process_curated(con, watched, cfg)
        log.info("cycle done — posts=%d candidates=%d mutual checks=%d hub finds=%d post lookups=%d "
                 "new followers=%d follow-backs=%d drafts=%d quotes=%d", n_posts, n_cand, n_mutual, n_hub,
                 n_lookups, n_new, n_back, n_drafts, n_quotes)
    except Exception as e:  # ingestion must never crash the loop
        reason = failure_reason(e)
        if reason:
            with con:
                trip(con, reason, only_if_running=True)
        log.warning("Ingestion cycle failed (%s)", f"{reason}, {describe(e)}" if reason else describe(e))
    finally:
        con.close()


async def run(once: bool = False, discovery_only: bool = False) -> None:
    cfg = settings()
    while True:
        with file_lock(DISCOVERY_LOCK) as acquired:
            if acquired:
                await _cycle(cfg, discovery_only)
            elif once:
                raise SystemExit("A discovery cycle is already running")
            else:
                log.info("Skipping discovery: another cycle is running")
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
    logging.getLogger("pydoll").setLevel(logging.WARNING)  # per-call CDP chatter
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--discovery-only", action="store_true", help="skip drafting and queue creation")
    args = ap.parse_args()
    asyncio.run(run(once=args.once, discovery_only=args.discovery_only))


if __name__ == "__main__":
    main()
