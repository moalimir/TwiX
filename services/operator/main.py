"""twix-operator: control bot (Telegram) + scheduler/dispatcher.

The sole dispatcher uses dry-run by default and the selected adapter when live.
It validates the private Telegram review chat before starting Telegram-backed
live dispatch. Dry-run dispatch can run without Telegram. Live dispatch without any
Telegram token needs execution.live_without_telegram: true; the dashboard is then
the only control surface and timed auto-release stays off.
Run (dev):  python -m services.operator.main
"""
from __future__ import annotations

import asyncio
import logging
import os
import random

from services.common.config import settings
from services.common.db import connect
from services.common.transport import describe
from services.operator import bot, scheduler
from services.operator.executor import live_enabled, make_executor
from services.operator.review import push_breaker_alerts

log = logging.getLogger("twix.operator")


def _dispatch_tick(cfg: dict, executor, recover: bool) -> dict:
    con = connect()
    try:
        con.execute("PRAGMA synchronous=FULL")
        if recover and scheduler.recover_execution(con):
            log.warning("Interrupted dispatch requires reconciliation")
        return scheduler.dispatch_one(con, cfg, executor, review_chat_id=bot.review_chat_id(),
                                      require_delivery=True)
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
            if res.get("status") not in ("idle", "paused", "cooldown", "outside_waking_hours"):
                log.info("tick: %s", res)
        except Exception:
            recover = True
            log.exception("dispatch failed")
        lo, hi = cfg["execution"]["scheduler_tick_minutes"]
        await asyncio.sleep(random.uniform(lo, hi) * 60)


async def notify_loop(app, cfg: dict) -> None:
    while True:
        try:
            await push_breaker_alerts(app)
        except Exception as exc:
            log.warning("Breaker alert delivery failed (%s)", describe(exc))
        try:
            await bot.push_new_cards(app, cfg)
        except Exception as exc:
            log.warning("Telegram notification failed (%s)", describe(exc))
        await asyncio.sleep(20)


async def run() -> None:
    cfg = settings()
    chat_id = bot.private_chat_id()
    if not bot.enabled() or chat_id is None:
        if not live_enabled(cfg):
            log.warning("Telegram configuration incomplete, running dry-run scheduler only")
        elif bot.enabled() or cfg["execution"].get("live_without_telegram") is not True:
            # A token with a bad chat ID is a misconfiguration, never a dashboard-only setup.
            raise SystemExit("Live dispatch requires TELEGRAM_BOT_TOKEN and a private TELEGRAM_CHAT_ID, "
                             "or execution.live_without_telegram: true with no Telegram token")
        else:
            # Timed release needs a delivered Telegram card. Approved rows can dispatch.
            log.warning("Live dispatch without Telegram: control it from the dashboard; "
                        "timed auto-release stays off")
        await scheduler_loop(cfg)
        return

    phase = "initialization"
    try:
        app = bot.build_app(cfg)
        async with app:
            tasks = []
            try:
                phase = "private chat validation"
                chat = await app.bot.get_chat(chat_id)
                if chat.id != chat_id or chat.type != "private":
                    raise SystemExit("TELEGRAM_CHAT_ID must identify the bot's private operator chat")
                phase = "polling startup"
                await app.start()
                # Telegram keeps the update filter from the last getUpdates call.
                await app.updater.start_polling(
                    allowed_updates=["message", "callback_query"], error_callback=bot.log_polling_error
                )
                log.info("Telegram bot started")
                phase = "operator runtime"
                tasks = [asyncio.create_task(scheduler_loop(cfg)), asyncio.create_task(notify_loop(app, cfg))]
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                try:
                    if app.updater.running:
                        await app.updater.stop()
                finally:
                    if app.running:
                        await app.stop()
    except Exception as exc:
        raise SystemExit(f"Telegram {phase} failed ({type(exc).__name__})") from None


class _OperatorLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        return message.replace(token, "[redacted]") if token else message


def main() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(_OperatorLogFormatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    asyncio.run(run())


if __name__ == "__main__":
    main()
