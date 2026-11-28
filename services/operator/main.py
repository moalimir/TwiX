"""twix-operator: control bot (Telegram) + scheduler/dispatcher.

The ONLY privileged process — the sole invoker of the executor (dry-run by default,
XActions when live). Runs the scheduler loop and, when a token is set, the Telegram
bot concurrently.
Run (dev):  python -m services.operator.main
"""
from __future__ import annotations

import asyncio
import logging
import random

from services.common.config import settings
from services.common.db import connect
from services.operator import bot, scheduler
from services.operator.executor import make_executor

log = logging.getLogger("twix.operator")


def _dispatch_tick(cfg: dict, executor, recover: bool) -> dict:
    con = connect()
    try:
        con.execute("PRAGMA synchronous=FULL")
        if recover and scheduler.recover_execution(con):
            log.warning("Interrupted dispatch requires reconciliation")
        return scheduler.dispatch_one(con, cfg, executor)
    finally:
        con.close()


async def scheduler_loop(cfg: dict) -> None:
    executor = make_executor(cfg)
    recover = True
    while True:
        res: dict = {}
        try:
            res = await asyncio.to_thread(_dispatch_tick, cfg, executor, recover)
            recover = False
            if res.get("status") not in ("idle", "paused"):
                log.info("tick: %s", res)
        except Exception:
            recover = True
            log.exception("dispatch failed")
        if res.get("status") in ("executed", "dry_run"):
            lo, hi = cfg["budgets"]["active"]["cooldown_minutes"]   # inter-action cooldown
        else:
            lo, hi = cfg["execution"]["scheduler_tick_minutes"]     # idle tick
        await asyncio.sleep(random.uniform(lo, hi) * 60)


async def notify_loop(app, cfg: dict) -> None:
    seen: set = set()
    while True:
        try:
            await bot.push_new_cards(app, cfg, seen)
        except Exception as e:
            log.exception("notify failed: %s", e)
        await asyncio.sleep(20)


async def run() -> None:
    cfg = settings()
    tasks = [asyncio.create_task(scheduler_loop(cfg))]
    app = None
    if bot.enabled():
        app = bot.build_app(cfg)
        await app.initialize()
        await app.start()
        await app.updater.start_polling()
        tasks.append(asyncio.create_task(notify_loop(app, cfg)))
        log.info("telegram bot started")
    else:
        log.warning("TELEGRAM_BOT_TOKEN unset — bot disabled, running scheduler only")
    try:
        await asyncio.gather(*tasks)
    finally:
        if app is not None:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    asyncio.run(run())


if __name__ == "__main__":
    main()
