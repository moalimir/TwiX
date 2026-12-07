"""Telegram review cards and optional overnight digest with durable receipts."""
from __future__ import annotations

import logging
import os
from contextlib import closing
from datetime import datetime, timedelta, timezone
from math import ceil

from services.common.db import connect
from services.common.transport import describe
from services.operator.executor import media_upload_ready
from services.operator.media import post_paths
from services.operator.queue_ops import APPROVABLE, HOLDABLE, OPEN, draft_revision, parse_queue_time
from services.operator.timing import effective_mode, local_time, veto_deadline, waking_hour

log = logging.getLogger("twix.operator.review")
CARD_CONTENT_LIMIT = 1800


def review_chat_id() -> str | None:
    return os.environ.get("TELEGRAM_CHAT_ID") or None


def release_state(con, cfg, now):
    enabled = con.execute("SELECT auto_release_enabled FROM system_state WHERE id=1").fetchone()[0]
    return bool(enabled), effective_mode(con, now, cfg)


def _timed(row, enabled, mode, cfg):
    return (enabled and row["autonomy_tier"] == 2 and row["status"] in ("PENDING_REVIEW", "AUTO_RELEASED")
            and not row["injection_flag"] and row["auto_release_at"]
            and (mode != "AWAY" or row["critic_score"] is not None
                 and row["critic_score"] >= cfg.get("gate", {}).get("critic_tier2_threshold_away", 9.0)))


def action_label(row):
    return f"{row['action_type']} with media" if row.get("media_paths") is not None else row["action_type"]


def card_text(row, cfg, now, runtime, delivered=None):
    title = f"#{row['id']} {action_label(row)} · Tier {row['autonomy_tier']} · {row['status']}"
    if row["action_type"] == "thread":
        title += " · review only"
    if row["injection_flag"]:
        title += " · INJECTION"
    details = []
    if row.get("source") == "curated" and row["status"] in OPEN:
        details.append(f"Review by {row['expires_at']}" if row["expires_at"] else "Review deadline unavailable")
    if row.get("media_paths") is not None:
        try:
            paths = post_paths(row["media_paths"], row["action_type"], row["content"])
        except ValueError:
            details.append("Media post is invalid or its attachment is unavailable")
        else:
            details.append(f"Attachments: {len(paths)}")
        if not media_upload_ready(cfg):
            details.append("Live media upload unverified")
    if row["target_tweet_id"]:
        details.append(f"https://x.com/i/status/{row['target_tweet_id']}")
    if row["target_user_id"] and row["action_type"] in ("follow", "unfollow"):
        details.append(f"https://x.com/i/user/{row['target_user_id']}")
    if row["critic_score"] is not None:
        details.append(f"Critic {row['critic_score']:g}/10")
    if row["algo_score"] is not None:
        details.append(f"Rank {row['algo_score']:.2f}")
    content = row["content"] or ""
    if len(content) > CARD_CONTENT_LIMIT:
        details.append("Preview clipped. Edit to fit before approving.")
    if row["autonomy_tier"] == 2 and row["status"] in OPEN:
        if runtime[1] == "PAUSED":
            details.append("Dispatch paused")
        elif _timed(row, *runtime, cfg):
            try:
                deadline = veto_deadline(row["auto_release_at"], row["created_at"], delivered or now.isoformat())
                if row["expires_at"] and deadline >= parse_queue_time(row["expires_at"]):
                    details.append("Manual approval required before expiry")
                else:
                    minutes = max(0, ceil((deadline - now).total_seconds() / 60))
                    details.append(f"Auto-release in {minutes} min" if minutes else "Auto-release eligible")
            except ValueError:
                details.append("Auto-release timing invalid")
        else:
            details.append("Manual approval required")
    text = "\n".join([title, *details])
    if content:
        text += "\n\n" + content[:CARD_CONTENT_LIMIT]
    return text


def controls(row):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    if row["status"] not in OPEN:
        return None
    qid = row["id"]
    buttons = []
    if (row["action_type"] != "thread" and row["status"] in APPROVABLE
            and len(row["content"] or "") <= CARD_CONTENT_LIMIT):
        revision = draft_revision(row["content"], row.get("media_paths"))
        buttons.append(InlineKeyboardButton("Approve", callback_data=f"approve:{qid}:{revision}"))
    if row["content"] is not None:
        buttons.append(InlineKeyboardButton("Edit", callback_data=f"edit:{qid}"))
    options = [InlineKeyboardButton("Drop", callback_data=f"drop:{qid}")]
    if row["status"] in HOLDABLE:
        options.insert(0, InlineKeyboardButton("Hold", callback_data=f"hold:{qid}"))
    return InlineKeyboardMarkup([buttons, options] if buttons else [options])


def save_receipt(con, qid, chat_id, message_id, timestamp, text, closed=False):
    with con:
        con.execute(
            """INSERT INTO review_cards (action_id, chat_id, message_id, delivered_at, rendered, closed)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(action_id,chat_id) DO UPDATE SET message_id=excluded.message_id,
               delivered_at=CASE WHEN review_cards.message_id=excluded.message_id THEN review_cards.delivered_at
                                 ELSE excluded.delivered_at END,
               rendered=excluded.rendered, closed=excluded.closed""",
            (qid, chat_id, message_id, timestamp, text, int(closed)),
        )


async def show_card(con, telegram_bot, chat_id, row, cfg, now=None):
    fixed_time = now
    now = now or datetime.now(timezone.utc)
    text = card_text(row, cfg, now, release_state(con, cfg, now))
    message = await telegram_bot.send_message(chat_id=chat_id, text=text, reply_markup=controls(row))
    delivered = fixed_time or datetime.now(timezone.utc)
    save_receipt(con, row["id"], chat_id, message.message_id, delivered.isoformat(), text,
                 row["status"] not in OPEN)


def _digest_due(row, now, cfg):
    if not cfg.get("telegram", {}).get("morning_digest"):
        return None
    created = local_time(parse_queue_time(row["created_at"]), cfg).replace(tzinfo=None)
    if waking_hour(created.hour, cfg):
        return None
    hour = cfg["telegram"].get("digest_hour", 8)
    due = created.replace(hour=hour, minute=0, second=0, microsecond=0)
    if due <= created:
        due += timedelta(days=1)
    return due <= local_time(now, cfg).replace(tzinfo=None)


async def push_new_cards(app, cfg: dict, now: datetime | None = None) -> None:
    from telegram.error import BadRequest

    chat_id = review_chat_id()
    if not chat_id:
        return
    fixed_time = now
    now = now or datetime.now(timezone.utc)
    with closing(connect()) as con:
        runtime = release_state(con, cfg, now)
        rows = [dict(row) for row in con.execute(
            """SELECT q.*, c.action_id AS has_receipt, c.message_id, c.delivered_at, c.rendered
               FROM action_queue q LEFT JOIN review_cards c ON c.action_id=q.id AND c.chat_id=?
               WHERE (c.action_id IS NULL AND q.status IN ('PENDING_REVIEW','AUTO_RELEASED'))
                  OR (c.closed=0 AND c.message_id IS NOT NULL)
                  OR (c.message_id IS NULL AND q.autonomy_tier=2 AND q.status='PENDING_REVIEW')
               ORDER BY q.id""", (chat_id,),
        )]
        digest = []
        for row in rows:
            if row["has_receipt"] is not None and row["message_id"] is None and not _timed(row, *runtime, cfg):
                continue
            if row["has_receipt"] is None and not _timed(row, *runtime, cfg):
                try:
                    due = _digest_due(row, now, cfg)
                except ValueError:
                    due = None
                if due is not None:
                    if due:
                        digest.append(row)
                    continue
            try:
                if row["message_id"] is None:
                    await show_card(con, app.bot, chat_id, row, cfg, fixed_time)
                    continue
                text = card_text(row, cfg, now, runtime, row["delivered_at"])
                if text == row["rendered"]:
                    continue
                try:
                    await app.bot.edit_message_text(chat_id=chat_id, message_id=row["message_id"], text=text,
                                                    reply_markup=controls(row))
                except BadRequest as exc:
                    error = str(exc).lower()
                    if "message to edit not found" in error or "message can't be edited" in error:
                        with con:
                            con.execute("DELETE FROM review_cards WHERE action_id=? AND chat_id=? AND message_id=?",
                                        (row["id"], chat_id, row["message_id"]))
                        continue
                    if "message is not modified" not in error:
                        raise
                with con:
                    con.execute("""UPDATE review_cards SET rendered=?, closed=?
                                   WHERE action_id=? AND chat_id=? AND message_id=?""",
                                (text, int(row["status"] not in OPEN), row["id"], chat_id, row["message_id"]))
            except Exception as exc:
                log.warning("Review delivery for #%s failed (%s)", row["id"], describe(exc))
        if digest:
            lines = [f"Morning digest · {len(digest)} drafts"]
            lines.extend(f"#{row['id']} {action_label(row)} · {(row['content'] or '')[:64]}" for row in digest[:15])
            lines.append("Use /queue to browse drafts or /queue <id> to open one.")
            await app.bot.send_message(chat_id=chat_id, text="\n".join(lines))
            with con:
                con.executemany(
                    """INSERT OR IGNORE INTO review_cards (action_id,chat_id,delivered_at,closed)
                       VALUES (?, ?, ?, 1)""",
                    [(row["id"], chat_id, now.isoformat()) for row in digest],
                )


async def push_breaker_alerts(app) -> None:
    chat_id = review_chat_id()
    if not chat_id:
        return
    with closing(connect()) as con:
        pending = con.execute(
            """SELECT a.id, a.result, a.sampled_at FROM audit_log a
               WHERE a.kind='breaker' AND NOT EXISTS (
                   SELECT 1 FROM breaker_alerts b WHERE b.event_id=a.id AND b.chat_id=?
               ) ORDER BY a.id LIMIT 20""", (chat_id,),
        ).fetchall()
        for event_id, reason, timestamp in pending:
            await app.bot.send_message(
                chat_id=chat_id,
                text=f"Breaker tripped · {reason.replace('_', ' ')}\n{timestamp} UTC\nCheck /status.",
            )
            with con:
                con.execute("INSERT OR IGNORE INTO breaker_alerts (event_id,chat_id) VALUES (?,?)",
                            (event_id, chat_id))
