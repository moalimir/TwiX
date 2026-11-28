"""Telegram control bot (python-telegram-bot). Live-only, config-gated.

LIVE / UNVERIFIED: needs TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID and the `telegram`
package; not exercised by the offline tests. telegram is imported lazily so the rest
of the operator service and its tests run without the dependency.

Commands: /status /pause /resume /mode /post /schedule /draft /edit /queue /stats
/killswitch /reconcile. Buttons: Approve / Hold / Drop (edit via /edit <id> <text>).
"""
from __future__ import annotations

import asyncio
import logging
import os

from services.common.db import connect
from services.intelligence import gate
from services.operator import queue_ops, scheduler, stats

log = logging.getLogger("twix.operator.bot")


def enabled() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN"))


def _authed(update) -> bool:
    cid = os.environ.get("TELEGRAM_CHAT_ID")
    return bool(cid) and str(update.effective_chat.id) == str(cid)


def _card_text(row: dict) -> str:
    return (f"#{row['id']} {row['action_type']} · tier {row['autonomy_tier']} · "
            f"src {row.get('source')}"
            + (" · review only" if row["action_type"] == "thread" else "")
            + (f" · INJECTION" if row.get("injection_flag") else "")
            + f"\n\n{row.get('content') or ''}")


async def _reply(update, text):
    await update.effective_message.reply_text(text)


# ---- command handlers ------------------------------------------------------

async def cmd_status(update, context):
    if not _authed(update):
        return
    con = connect()
    try:
        mode, reason = con.execute(
            "SELECT mode, breaker_reason FROM system_state WHERE id=1").fetchone()
        unresolved = con.execute(
            "SELECT id FROM action_queue WHERE status IN ('EXECUTING','EXECUTION_UNKNOWN') "
            "ORDER BY id LIMIT 1").fetchone()
        depth = con.execute(
            "SELECT COUNT(*) FROM action_queue WHERE status IN ('PENDING_REVIEW','HELD')").fetchone()[0]
        s = stats.format_stats(stats.compute(con))
    finally:
        con.close()
    detail = f"\nbreaker: {reason}" if reason else ""
    detail += f"\nunresolved action: #{unresolved[0]}" if unresolved else ""
    await _reply(update, f"mode: {mode}{detail}\npending: {depth}\n\n{s}")


async def cmd_pause(update, context):
    if not _authed(update):
        return
    con = connect()
    try:
        scheduler.trip(con, "manual_pause"); con.commit()
        queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, "PAUSED")


async def cmd_resume(update, context):
    if not _authed(update):
        return
    con = connect()
    try:
        ok = scheduler.clear(con); con.commit()
        queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, "resumed (ACTIVE)" if ok else "resolve the uncertain action before resuming")


async def cmd_killswitch(update, context):
    if not _authed(update):
        return
    con = connect()
    try:
        scheduler.trip(con, "killswitch"); con.commit()
    finally:
        con.close()
    await _reply(update, "KILLSWITCH — all writes halted")


async def cmd_mode(update, context):
    if not _authed(update):
        return
    arg = (context.args[0].upper() if context.args else "")
    if arg not in ("ACTIVE", "AWAY"):
        return await _reply(update, "usage: /mode active|away")
    con = connect()
    try:
        ok = queue_ops.set_mode(con, arg); queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, f"mode: {arg}" if ok else "mode unchanged. Check /status before resuming.")


async def cmd_post(update, context):
    if not _authed(update):
        return
    text = " ".join(context.args)
    if not text:
        return await _reply(update, "usage: /post <text>")
    con = connect()
    try:
        qid = queue_ops.enqueue_manual(con, text); queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, f"queued original #{qid} (PENDING_REVIEW)")


async def cmd_schedule(update, context):
    if not _authed(update):
        return
    if len(context.args) < 2:
        return await _reply(update, "usage: /schedule 2026-12-01T14:00:00Z <text>")
    when, text = context.args[0], " ".join(context.args[1:])
    con = connect()
    try:
        qid = queue_ops.enqueue_manual(con, text, scheduled_for=when)
        queue_ops.touch_human(con)
    except ValueError:
        message = "Use an ISO time with a UTC offset, for example /schedule 2026-12-01T14:00:00Z text"
    else:
        message = f"scheduled original #{qid} for {when}"
    finally:
        con.close()
    await _reply(update, message)


async def cmd_reconcile(update, context):
    if not _authed(update):
        return
    args = context.args
    if (len(args) < 2 or not args[0].isdigit() or args[1] not in ("sent", "unsent")
            or len(args) > (3 if args[1] == "sent" else 2)):
        return await _reply(update, "usage: /reconcile <id> sent [tweet_id] | /reconcile <id> unsent")
    try:
        qid = int(args[0])
        if not 0 < qid < 2**63:
            raise ValueError
    except ValueError:
        return await _reply(update, "invalid queue item ID")
    con = connect()
    try:
        ok = scheduler.reconcile(con, qid, args[1], args[2] if len(args) == 3 else None)
        queue_ops.touch_human(con)
    except ValueError as exc:
        message = str(exc)
    else:
        message = (f"#{qid} recorded as {args[1]}. Use /resume when ready."
                   if ok else f"#{qid} is not awaiting reconciliation")
    finally:
        con.close()
    await _reply(update, message)


async def cmd_draft(update, context):
    if not _authed(update):
        return
    topic = " ".join(context.args)
    if not topic:
        return await _reply(update, "usage: /draft <topic>")
    bot_data = context.application.bot_data
    async with bot_data["draft_lock"]:
        row = await asyncio.to_thread(_draft_seed, topic, bot_data["cfg"])
    if row is None:
        return await _reply(update, "No original draft passed the quality gate.")
    await _reply(update, _card_text(row))


def _draft_seed(topic: str, cfg: dict) -> dict | None:
    con = connect()
    try:
        qid = gate.process_seed(con, topic, cfg)
        queue_ops.touch_human(con)
        if qid is not None:
            return dict(con.execute("SELECT * FROM action_queue WHERE id=?", (qid,)).fetchone())
    finally:
        con.close()
    return None


async def cmd_edit(update, context):
    if not _authed(update):
        return
    if len(context.args) < 2 or not context.args[0].isdigit():
        return await _reply(update, "usage: /edit <id> <text>")
    qid, text = int(context.args[0]), " ".join(context.args[1:])
    con = connect()
    try:
        ok = queue_ops.edit(con, qid, text); queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, f"edited #{qid}" if ok else f"#{qid} not editable")


async def cmd_queue(update, context):
    if not _authed(update):
        return
    con = connect()
    try:
        rows = queue_ops.list_pending(con)
    finally:
        con.close()
    if not rows:
        return await _reply(update, "queue empty")
    await _reply(update, "\n".join(f"#{r['id']} {r['action_type']} t{r['autonomy_tier']}: "
                                   f"{(r.get('content') or '')[:60]}" for r in rows))


async def cmd_stats(update, context):
    if not _authed(update):
        return
    con = connect()
    try:
        s = stats.format_stats(stats.compute(con))
    finally:
        con.close()
    await _reply(update, s)


async def on_button(update, context):
    if not _authed(update):
        return
    q = update.callback_query
    await q.answer()
    action, _, qid = q.data.partition(":")
    qid = int(qid)
    con = connect()
    try:
        ok = {"approve": queue_ops.approve, "hold": queue_ops.hold, "drop": queue_ops.drop}[action](con, qid)
        queue_ops.touch_human(con)
    finally:
        con.close()
    await q.edit_message_text(f"#{qid} -> {action.upper()}" if ok else f"#{qid} unchanged ({action} rejected)")


def build_app(cfg: dict):
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler

    app = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
    app.bot_data["cfg"] = cfg
    app.bot_data["draft_lock"] = asyncio.Lock()
    for name, fn in [("status", cmd_status), ("pause", cmd_pause), ("resume", cmd_resume),
                     ("killswitch", cmd_killswitch), ("mode", cmd_mode), ("post", cmd_post),
                     ("schedule", cmd_schedule), ("draft", cmd_draft), ("edit", cmd_edit),
                     ("queue", cmd_queue), ("stats", cmd_stats), ("reconcile", cmd_reconcile)]:
        app.add_handler(CommandHandler(name, fn, block=name != "draft"))
    app.add_handler(CallbackQueryHandler(on_button))
    return app


async def push_new_cards(app, cfg: dict, seen: set) -> None:
    """Push a draft card for each new PENDING_REVIEW Tier 2/3 item not yet seen."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not chat_id:
        return
    con = connect()
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM action_queue WHERE status='PENDING_REVIEW' ORDER BY id")]
    finally:
        con.close()
    for row in rows:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        controls = [InlineKeyboardButton("Hold", callback_data=f"hold:{row['id']}")]
        if row["action_type"] != "thread":
            controls.insert(0, InlineKeyboardButton("Approve", callback_data=f"approve:{row['id']}"))
        kb = InlineKeyboardMarkup([
            controls,
            [InlineKeyboardButton("Drop", callback_data=f"drop:{row['id']}")],
        ])
        await app.bot.send_message(chat_id=chat_id, text=_card_text(row), reply_markup=kb)
