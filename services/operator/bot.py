"""Telegram control bot (python-telegram-bot). Live-only, config-gated.

Live polling needs TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, and the `telegram`
package. Offline tests use a fake Telegram transport.

Commands: /status /pause /resume /mode /post /schedule /draft /draft_public /reply_help
/edit /queue /stats /health /killswitch /reconcile /like /bookmark /response /follow /unfollow /ask.
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from services.common.db import audit_healthy, connect
from services.intelligence import gate, grounding
from services.operator import assistant, health, media, queue_ops, review, scheduler, stats
from services.operator.executor import confirmed_tweet_id, live_enabled
from services.operator.review import push_new_cards, review_chat_id
from services.worker.ingest import target_follower_band

log = logging.getLogger("twix.operator.bot")


def enabled() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN"))


def private_chat_id() -> int | None:
    value = review_chat_id()
    if value and len(value) <= 16 and value.isascii() and value.isdecimal():
        chat_id = int(value)
        if 0 < chat_id < 2**52 and str(chat_id) == value:
            return chat_id
    return None


def _authed(update) -> bool:
    chat_id = private_chat_id()
    chat, sender = update.effective_chat, update.effective_user
    return (chat_id is not None and chat is not None and chat.type == "private"
            and sender is not None and chat.id == sender.id == chat_id)


def _operator(update) -> bool:
    if not _authed(update):
        return False
    with closing(connect()) as con:
        queue_ops.touch_human(con)
    return True


def _queue_id(value: str) -> int | None:
    if value.isascii() and value.isdecimal() and len(value) <= 19:
        qid = int(value)
        if 0 < qid < 2**63:
            return qid
    return None


def _x_id(value: str) -> str | None:
    return confirmed_tweet_id(value) if len(value) <= 20 else None


async def _reply(update, text):
    await update.effective_message.reply_text(text)


# ---- command handlers ------------------------------------------------------

async def cmd_status(update, context):
    if not _operator(update):
        return
    cfg = context.application.bot_data["cfg"]
    now = datetime.now(timezone.utc)
    con = connect()
    try:
        mode, reason, followers = con.execute(
            "SELECT mode, breaker_reason, primary_follower_count FROM system_state WHERE id=1").fetchone()
        unresolved = con.execute(
            "SELECT id FROM action_queue WHERE status IN ('EXECUTING','EXECUTION_UNKNOWN') "
            "ORDER BY id LIMIT 1").fetchone()
        depth = con.execute(
            "SELECT COUNT(*) FROM action_queue WHERE status IN ('PENDING_REVIEW','HELD','AUTO_RELEASED')").fetchone()[0]
        audit = con.execute(
            """SELECT kind, CASE WHEN kind='reach' THEN 'decay detected' ELSE result END, sampled_at
               FROM audit_log WHERE kind IN ('visibility','reach','audit_error','outcome')
               ORDER BY sampled_at DESC, id DESC LIMIT 1"""
        ).fetchone()
        caps = scheduler.remaining_caps(con, now, cfg, mode)
        auditor_ready = audit_healthy(con, now)
        buffer = con.execute(
            """SELECT COUNT(*) FROM action_queue WHERE action_type='post' AND source='manual'
               AND status='APPROVED' AND scheduled_for IS NULL"""
        ).fetchone()[0]
        s = stats.format_stats(stats.compute(con))
    finally:
        con.close()
    live = live_enabled(cfg)
    lines = [f"Mode {mode}", "Dispatch live" if live else "Dispatch dry run", f"Queue depth {depth}",
             f"Evergreen buffer {buffer}/{cfg.get('content', {}).get('evergreen_buffer_min', 5)}"]
    if reason:
        lines.append(f"Breaker {reason}")
    if cfg.get("discovery", {}).get("primary_handle"):
        if followers is None:
            lines.append("Routine targeting awaits the first primary follower count.")
        elif target_follower_band(cfg, followers) is None:
            lines.append(f"Last sample · {followers} followers. The relative target range falls outside the "
                         "configured follower limits. Use watched accounts for curated quotes or "
                         "/draft_public for a sourced original.")
    if unresolved:
        lines.append(f"Unresolved action #{unresolved[0]}")
    if live:
        lines.append("Auditor health · " + ("fresh" if auditor_ready else "stale or unavailable"))
    labels = ("writes", "follows", "warm-ups", "unfollows")
    remaining = caps.values() if mode != "PAUSED" else (0, 0, 0, 0)
    lines.append("Remaining in 24h · " + " · ".join(f"{n} {name}" for name, n in zip(labels, remaining)))
    lines.append(f"Last audit · {audit[0]} {audit[1]} · {audit[2]} UTC" if audit else "Last audit · pending")
    await _reply(update, "\n".join(lines) + f"\n\n{s}")


async def cmd_pause(update, context):
    if not _authed(update):
        return
    con = connect()
    try:
        scheduler.trip(con, "manual_pause", only_if_running=True)
        queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, "PAUSED")


async def cmd_resume(update, context):
    if not _operator(update):
        return
    with closing(connect()) as con:
        message = resume(con, context.application.bot_data["cfg"])
    await _reply(update, message)


def resume(con, cfg: dict) -> str:
    """Clear a breaker only when visibility and, for live dispatch, the auditor allow it."""
    with con:
        con.execute("BEGIN IMMEDIATE")
        if scheduler.visibility_unresolved(con):
            return "PAUSED. Wait for the auditor to confirm reply visibility before resuming."
        if live_enabled(cfg) and not audit_healthy(con, datetime.now(timezone.utc)):
            return "PAUSED. Wait for a successful auditor pass before resuming."
        if scheduler.clear(con):
            return "resumed (ACTIVE)"
        return "resolve the uncertain action before resuming"


async def cmd_killswitch(update, context):
    if not _authed(update):
        return
    with closing(connect()) as con:
        message = killswitch(con)
    await _reply(update, message)


def killswitch(con) -> str:
    with con:
        scheduler.trip(con, "killswitch", only_if_running=True)
        pending = con.execute("SELECT id, status FROM action_queue "
                              "WHERE status IN ('EXECUTING','EXECUTION_UNKNOWN') ORDER BY id LIMIT 1").fetchone()
        queue_ops.touch_human(con)
    message = "PAUSED. New dispatches are blocked."
    if pending:
        detail = "was already claimed and may still finish" if pending[1] == "EXECUTING" else "awaits reconciliation"
        message += f" Action #{pending[0]} {detail}."
    return message


async def cmd_mode(update, context):
    if not _authed(update):
        return
    arg = (context.args[0].upper() if context.args else "")
    if arg not in ("ACTIVE", "AWAY"):
        with closing(connect()) as con:
            queue_ops.touch_human(con)
        return await _reply(update, "usage: /mode active|away")
    con = connect()
    try:
        ok = queue_ops.set_mode(con, arg)
        queue_ops.touch_human(con)
    finally:
        con.close()
    await _reply(update, f"mode: {arg}" if ok else "mode unchanged. Check /status before resuming.")


async def cmd_post(update, context):
    if not _operator(update):
        return
    text = " ".join(context.args)
    if not text:
        return await _reply(update, "usage: /post <text>")
    con = connect()
    try:
        qid = queue_ops.enqueue_manual(con, text)
    finally:
        con.close()
    await _reply(update, f"queued original #{qid} (PENDING_REVIEW)")


async def ingest_media(update, context):
    if not _operator(update):
        return
    message = update.effective_message
    if message.photo:
        attachment, suffix = message.photo[-1], ".jpg"
    else:
        attachment = message.document
        mime = (attachment.mime_type or "") if attachment else ""
        if not mime.startswith("image/"):
            return
        suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                  "image/webp": ".webp"}.get(mime, ".img")
    message_id = _queue_id(str(message.message_id))
    if message_id is None:
        return
    path = media.MEDIA_DIR / f"{update.effective_chat.id}-{message_id}{suffix}"
    paths = [str(path)]
    caption = message.caption or ""
    has_link = any(entity.type in ("url", "text_link") for entity in message.caption_entities)
    if gate.lint_media_post(caption, paths, has_link=has_link):
        return await _reply(update, "Use a caption with 1–280 characters and no links.")

    from telegram.error import TelegramError

    try:
        if not media.local_directory():
            raise OSError("unsafe media directory")
        media.MEDIA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not media.file_ready(path):
            with NamedTemporaryFile(dir=media.MEDIA_DIR, prefix=".download-") as staged:
                remote = await context.bot.get_file(attachment.file_id)
                await remote.download_to_drive(custom_path=Path(staged.name))
                if not media.file_ready(Path(staged.name)):
                    raise OSError("incomplete media download")
                try:
                    os.link(staged.name, path)
                except FileExistsError:
                    # A concurrent delivery may have already saved this image.
                    if not media.file_ready(path):
                        raise
    except (OSError, RuntimeError, TelegramError) as exc:
        log.warning("Telegram media download failed (%s)", type(exc).__name__)
        return await _reply(update, "Image download failed. Send the image again to retry.")

    try:
        with closing(connect()) as con:
            qid = queue_ops.enqueue_manual(con, caption, media_paths=paths)
    except ValueError:
        return await _reply(update, "Image unavailable. Send the image again to retry.")
    await _reply(update, f"Media post #{qid} · open with /queue {qid}.")


async def cmd_schedule(update, context):
    if not _operator(update):
        return
    if len(context.args) < 2:
        return await _reply(update, "usage: /schedule 2026-12-01T14:00:00Z <text>")
    when, text = context.args[0], " ".join(context.args[1:])
    con = connect()
    try:
        qid = queue_ops.enqueue_manual(con, text, scheduled_for=when)
    except ValueError:
        message = "Use an ISO time with a UTC offset, for example /schedule 2026-12-01T14:00:00Z text"
    else:
        message = f"scheduled original #{qid} for {when}"
    finally:
        con.close()
    await _reply(update, message)


async def cmd_reconcile(update, context):
    if not _operator(update):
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
    except ValueError as exc:
        message = str(exc)
    else:
        message = (f"#{qid} recorded as {args[1]}. Use /resume when ready."
                   if ok else f"#{qid} is not awaiting reconciliation")
    finally:
        con.close()
    await _reply(update, message)


async def cmd_draft(update, context):
    if not _operator(update):
        return
    topic = " ".join(context.args)
    if not topic:
        return await _reply(update, "usage: /draft <topic>")
    bot_data = context.application.bot_data
    async with bot_data["draft_lock"]:
        row = await asyncio.to_thread(_draft_seed, topic, bot_data["cfg"])
    if row is None:
        return await _reply(update, "No original draft passed the quality gate.")
    await _reply(update, review.card_text(row, bot_data["cfg"], datetime.now(timezone.utc), (False, "ACTIVE")))


def _draft_seed(topic: str, cfg: dict) -> dict | None:
    con = connect()
    try:
        qid = gate.process_seed(con, topic, cfg)
        if qid is not None:
            return dict(con.execute("SELECT * FROM action_queue WHERE id=?", (qid,)).fetchone())
    finally:
        con.close()
    return None


async def cmd_draft_public(update, context):
    if not _operator(update):
        return
    args = context.args
    excerpt = " ".join(args[1:])
    if not args or not grounding.valid_source(args[0], excerpt):
        return await _reply(update, "Use /draft_public <HTTPS source URL> <public excerpt> (up to 3500 characters).")
    bot_data = context.application.bot_data
    async with bot_data["draft_lock"]:
        qid = await asyncio.to_thread(_draft_public, args[0], excerpt, bot_data["cfg"])
    await _reply(update, f"Queued original #{qid} for review." if qid else "No original passed the quality gate.")


def _draft_public(url: str, excerpt: str, cfg: dict) -> int | None:
    with closing(connect()) as con:
        return gate.process_sourced_post(con, url, excerpt, cfg)


async def cmd_reply_help(update, context):
    if not _operator(update):
        return
    bot_data = context.application.bot_data
    cfg = bot_data["cfg"]
    if cfg.get("content", {}).get("reply_help_enabled") is not True:
        return await _reply(update, "Public reply help is disabled.")
    if len(context.args) != 1 or (tweet_id := _x_id(context.args[0])) is None:
        return await _reply(update, "Use /reply_help <post ID>.")
    async with bot_data["draft_lock"]:
        qid = await asyncio.to_thread(_draft_reply, tweet_id, cfg)
    await _reply(update, f"Queued reply #{qid} for review." if qid else
                 "No reply queued. Select a fresh, discovered post with no tracked reply or quote.")


def _draft_reply(tweet_id: str, cfg: dict) -> int | None:
    with closing(connect()) as con:
        return gate.process_reply_help(con, tweet_id, cfg)


async def cmd_edit(update, context):
    if not _operator(update):
        return
    if len(context.args) < 2 or (qid := _queue_id(context.args[0])) is None:
        return await _reply(update, "Use /edit <id> <text>")
    text = " ".join(context.args[1:])
    con = connect()
    try:
        ok = queue_ops.edit(con, qid, text)
    finally:
        con.close()
    await _reply(update, f"Edited #{qid}." if ok else f"#{qid} unchanged. Check its status and source claims.")


async def cmd_queue(update, context):
    if not _operator(update):
        return
    args = context.args
    if len(args) == 1 and (qid := _queue_id(args[0])) is not None:
        with closing(connect()) as con:
            row = con.execute("SELECT * FROM action_queue WHERE id=?", (qid,)).fetchone()
            if row is None:
                return await _reply(update, "Queue item unavailable.")
            return await review.show_card(con, context.bot, review_chat_id(), dict(row),
                                          context.application.bot_data["cfg"])

    after = 0
    if args:
        if len(args) != 2 or args[0] != "after" or (after := _queue_id(args[1])) is None:
            return await _reply(update, "Use /queue, /queue <id>, or /queue after <id>.")
    with closing(connect()) as con:
        rows = queue_ops.list_pending(con, limit=21, after=after)
    if not rows:
        return await _reply(update, "Queue empty.")
    lines = [f"#{r['id']} {review.action_label(r)} · {(r['content'] or '')[:60]}" for r in rows[:20]]
    lines.append("Open a draft with /queue <id>.")
    if len(rows) > 20:
        lines.append(f"See more with /queue after {rows[19]['id']}.")
    await _reply(update, "\n".join(lines))


async def cmd_stats(update, context):
    if not _operator(update):
        return
    con = connect()
    try:
        s = stats.format_stats(stats.compute(con))
    finally:
        con.close()
    await _reply(update, s)


async def cmd_health(update, context):
    if not _operator(update):
        return
    cfg = context.application.bot_data["cfg"]

    def probe():
        with closing(connect()) as con:
            return health.format_health(health.check(con, cfg))

    await _reply(update, await asyncio.to_thread(probe))


async def cmd_reaction(update, context):
    if not _operator(update):
        return
    action = update.effective_message.text.split()[0].split("@")[0][1:].lower()
    args = context.args
    if len(args) != 1 or (tid := _x_id(args[0])) is None:
        return await _reply(update, f"Use /{action} <tweet_id>.")
    with closing(connect()) as con, con:
        qid = queue_ops.enqueue_reaction(con, action, tid, queue_ops.known_author(con, tid))
    await _reply(update, f"Queued Tier 1 {action} #{qid}." if qid else "That action already exists for this post.")


async def cmd_response(update, context):
    if not _operator(update):
        return
    args = context.args
    if (len(args) != 3 or args[1] not in ("like", "reply")
            or (uid := _x_id(args[0])) is None or (evidence := _x_id(args[2])) is None):
        return await _reply(update, "Use /response <user_id> like|reply <evidence_tweet_id>.")
    with closing(connect()) as con:
        ok = queue_ops.record_response(con, uid, args[1], evidence)
    await _reply(update, "Warm-up response recorded." if ok else "No eligible warm-up or response already recorded.")


async def cmd_relationship(update, context):
    if not _operator(update):
        return
    action = update.effective_message.text.split()[0].split("@")[0][1:].lower()
    args = context.args
    if len(args) != 1 or (uid := _x_id(args[0])) is None:
        return await _reply(update, f"Use /{action} <user_id>.")
    with closing(connect()) as con:
        qid = queue_ops.enqueue_relationship(con, action, uid)
    await _reply(update, f"Queued {action} #{qid} for human review." if qid else "Ineligible or already queued.")


async def edit_reply(update, context):
    message = update.effective_message
    prompt = message.reply_to_message
    if not prompt or not prompt.from_user or prompt.from_user.id != context.bot.id:
        return
    text = prompt.text or ""
    prefix = "Reply with the full replacement for draft #"
    if not text.startswith(prefix) or (qid := _queue_id(text[len(prefix):])) is None or not _operator(update):
        return
    with closing(connect()) as con:
        ok = queue_ops.edit(con, qid, message.text or "")
    await _reply(update, f"Updated #{qid}. It now requires approval."
                 if ok else f"#{qid} unchanged. Check its status and source claims.")


def _plan_markup(plan: dict):
    if not plan["needs_confirm"]:
        return None
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    high = any(s["risk"] == "high" for s in plan["steps"])
    return InlineKeyboardMarkup([[InlineKeyboardButton("Run anyway" if high else "Run", callback_data=f"plan:run:{plan['id']}"),
                                  InlineKeyboardButton("Cancel", callback_data=f"plan:cancel:{plan['id']}")]])


def _ask(request: str, cfg: dict) -> dict | str:
    with closing(connect()) as con:
        try:
            return assistant.propose(con, cfg, request, "telegram")
        except assistant.InputError as exc:
            return str(exc)


async def cmd_ask(update, context):
    if not _operator(update):
        return
    request = " ".join(context.args)
    if not request:
        return await _reply(update, "Use /ask <what you want in plain words>.")
    bot_data = context.application.bot_data
    async with bot_data["draft_lock"]:
        plan = await asyncio.to_thread(_ask, request, bot_data["cfg"])
    if isinstance(plan, str):
        return await _reply(update, plan)
    await update.effective_message.reply_text(assistant.format_plan(plan), reply_markup=_plan_markup(plan))


def _plan_button(action: str, plan_id: int, cfg: dict) -> str:
    with closing(connect()) as con:
        try:
            if action == "cancel":
                return assistant.format_plan(assistant.cancel(con, plan_id))
            return assistant.format_plan(assistant.confirm(con, cfg, plan_id))
        except assistant.Conflict as exc:
            return str(exc)


async def on_plan_button(update, context):
    if not _operator(update):
        return
    query = update.callback_query
    parts = (query.data or "").split(":")
    plan_id = _queue_id(parts[2]) if len(parts) == 3 else None
    action = parts[1] if len(parts) == 3 else ""
    if plan_id is None or action not in ("run", "cancel"):
        return await query.answer("Unavailable action")
    await query.answer("Running…" if action == "run" else "Cancelling…")
    bot_data = context.application.bot_data
    # Running a plan can draft. Cancelling only updates its queue state.
    async with bot_data["draft_lock"] if action == "run" else nullcontext():
        text = await asyncio.to_thread(_plan_button, action, plan_id, bot_data["cfg"])
    await query.edit_message_text(text[:4000])


async def on_button(update, context):
    if not _operator(update):
        return
    query = update.callback_query
    action, _, raw_id = (query.data or "").partition(":")
    raw_id, _, revision = raw_id.partition(":")
    qid = _queue_id(raw_id)
    if qid is None or action not in ("approve", "hold", "drop", "edit"):
        return await query.answer("Unavailable action")
    with closing(connect()) as con:
        if action == "edit":
            queue_ops.hold(con, qid)
            row = con.execute("SELECT * FROM action_queue WHERE id=?", (qid,)).fetchone()
            ok = row is not None and row["status"] == "HELD" and row["content"] is not None
        elif action == "approve":
            ok = bool(revision) and queue_ops.approve(con, qid, revision=revision)
        else:
            ok = {"hold": queue_ops.hold, "drop": queue_ops.drop}[action](con, qid)
    await query.answer(f"#{qid} updated" if ok else f"#{qid} unchanged. Open the current card with /queue {qid}.")
    if action == "edit" and ok:
        from telegram import ForceReply

        await update.effective_message.reply_text(f"Reply with the full replacement for draft #{qid}",
                                                  reply_markup=ForceReply())


def log_polling_error(exc: Exception) -> None:
    log.warning("Telegram polling failed (%s)", type(exc).__name__)


async def _log_handler_error(_update, context) -> None:
    log.warning("Telegram update handler failed (%s)", type(context.error).__name__)


def build_app(cfg: dict):
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

    app = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
    app.bot_data["cfg"] = cfg
    app.bot_data["draft_lock"] = asyncio.Lock()
    for name, fn in [("status", cmd_status), ("pause", cmd_pause), ("resume", cmd_resume),
                     ("killswitch", cmd_killswitch), ("mode", cmd_mode), ("post", cmd_post),
                     ("schedule", cmd_schedule), ("draft", cmd_draft), ("draft_public", cmd_draft_public),
                     ("reply_help", cmd_reply_help), ("edit", cmd_edit),
                     ("queue", cmd_queue), ("stats", cmd_stats), ("health", cmd_health), ("reconcile", cmd_reconcile),
                     ("like", cmd_reaction), ("bookmark", cmd_reaction), ("response", cmd_response),
                     ("follow", cmd_relationship), ("unfollow", cmd_relationship), ("ask", cmd_ask)]:
        app.add_handler(CommandHandler(name, fn, block=name not in ("draft", "draft_public", "reply_help", "health", "ask")))
    app.add_handler(CallbackQueryHandler(on_plan_button, pattern=r"^plan:", block=False))
    app.add_handler(CallbackQueryHandler(on_button))
    # Keep pause and kill-switch commands responsive while Telegram downloads an image.
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, ingest_media, block=False))
    app.add_handler(MessageHandler(filters.TEXT & filters.REPLY & ~filters.COMMAND, edit_reply))
    app.add_error_handler(_log_handler_error)
    return app
