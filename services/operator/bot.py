"""Telegram control bot (python-telegram-bot v21). Live-only, config-gated.

LIVE / UNVERIFIED: needs TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID and the `telegram`
package; not exercised by the offline tests. telegram is imported lazily so the rest
of the operator service and its tests run without the dependency.

Commands: /status /pause /resume /mode /post /schedule /draft /edit /queue /stats
/killswitch. Buttons: Approve / Hold / Drop (edit via /edit <id> <text>).
"""
from __future__ import annotations

import logging
import os

from services.common.db import connect
from services.intelligence import drafter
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
        mode = con.execute("SELECT mode FROM system_state WHERE id=1").fetchone()[0]
        depth = con.execute(
            "SELECT COUNT(*) FROM action_queue WHERE status IN ('PENDING_REVIEW','HELD')").fetchone()[0]
        s = stats.format_stats(stats.compute(con))
    finally:
        con.close()
    await _reply(update, f"mode: {mode}\npending: {depth}\n\n{s}")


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
        scheduler.clear(con); con.commit()
        queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, "resumed (ACTIVE)")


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
        queue_ops.set_mode(con, arg); queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, f"mode: {arg}")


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
        return await _reply(update, "usage: /schedule <ISO-time> <text>")
    when, text = context.args[0], " ".join(context.args[1:])
    con = connect()
    try:
        qid = queue_ops.enqueue_manual(con, text, scheduled_for=when); queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, f"scheduled original #{qid} for {when}")


async def cmd_draft(update, context):
    if not _authed(update):
        return
    topic = " ".join(context.args)
    if not topic:
        return await _reply(update, "usage: /draft <topic>")
    cfg = context.application.bot_data["cfg"]
    cands = drafter.draft({"text": topic, "author_handle": "(seed)", "top_replies": None}, cfg)
    if not cands:
        return await _reply(update, "no draft (LLM not configured or returned SKIP)")
    con = connect()
    try:
        qid = queue_ops.enqueue_manual(con, cands[0], strategy="ideation"); queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, f"drafted original #{qid}:\n{cands[0]}")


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
    for name, fn in [("status", cmd_status), ("pause", cmd_pause), ("resume", cmd_resume),
                     ("killswitch", cmd_killswitch), ("mode", cmd_mode), ("post", cmd_post),
                     ("schedule", cmd_schedule), ("draft", cmd_draft), ("edit", cmd_edit),
                     ("queue", cmd_queue), ("stats", cmd_stats)]:
        app.add_handler(CommandHandler(name, fn))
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
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("Approve", callback_data=f"approve:{row['id']}"),
             InlineKeyboardButton("Hold", callback_data=f"hold:{row['id']}")],
            [InlineKeyboardButton("Drop", callback_data=f"drop:{row['id']}")],
        ])
        await app.bot.send_message(chat_id=chat_id, text=_card_text(row), reply_markup=kb)
