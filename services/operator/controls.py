"""Operator controls shared by the Telegram bot, the dashboard, and the assistant.

Each surface parses its own input format, then calls these so pause, kill switch,
resume, mode, and reconcile behave and read the same everywhere.
"""
from __future__ import annotations

from datetime import datetime, timezone

from services.common.db import audit_healthy
from services.operator import queue_ops, scheduler
from services.operator.executor import confirmed_tweet_id, live_enabled

MODES = ("ACTIVE", "AWAY")


def queue_id(value) -> int | None:
    """Return a positive SQLite row ID from an int or a decimal string, else None."""
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    return value if type(value) is int and 0 < value < 2**63 else None


def x_id(value) -> str | None:
    """Return a numeric X post or user ID, else None."""
    return confirmed_tweet_id(value) if isinstance(value, str) and len(value) <= 20 else None


def parse_mode(value) -> str | None:
    return value.upper() if isinstance(value, str) and value.upper() in MODES else None


def pause(con) -> str:
    with con:
        scheduler.trip(con, "manual_pause", only_if_running=True)
    queue_ops.touch_human(con)
    return "PAUSED"


def killswitch(con) -> str:
    with con:
        scheduler.trip(con, "killswitch", only_if_running=True)
        pending = con.execute(f"SELECT id, status FROM action_queue WHERE status IN ({queue_ops.marks(queue_ops.UNRESOLVED)}) "
                              "ORDER BY id LIMIT 1", queue_ops.UNRESOLVED).fetchone()
    queue_ops.touch_human(con)
    message = "PAUSED. New dispatches are blocked."
    if pending:
        detail = "was already claimed and may still finish" if pending[1] == "EXECUTING" else "awaits reconciliation"
        message += f" Action #{pending[0]} {detail}."
    return message


def resume(con, cfg: dict) -> tuple[bool, str]:
    """Clear a breaker only when visibility and, for live dispatch, the auditor allow it."""
    with con:
        con.execute("BEGIN IMMEDIATE")
        if scheduler.visibility_unresolved(con):
            return False, "PAUSED. Wait for the auditor to confirm reply visibility before resuming."
        if live_enabled(cfg) and not audit_healthy(con, datetime.now(timezone.utc)):
            return False, "PAUSED. Wait for a successful auditor pass before resuming."
        if scheduler.clear(con):
            return True, "resumed (ACTIVE)"
        return False, "Resolve the uncertain action before resuming."


def set_mode(con, value) -> tuple[bool, str]:
    """Switch between ACTIVE and AWAY. Raises ValueError for any other mode."""
    mode = parse_mode(value)
    if mode is None:
        raise ValueError("Mode must be ACTIVE or AWAY")
    if queue_ops.set_mode(con, mode):
        return True, f"Mode {mode}"
    return False, "Mode unchanged. Resume a paused system or resolve the uncertain action first."


def reconcile(con, qid, outcome, tweet_id=None) -> tuple[bool, str]:
    """Record an uncertain action as sent or unsent. Raises ValueError for bad input."""
    qid = queue_id(qid)
    if qid is None or outcome not in ("sent", "unsent"):
        raise ValueError("Give a queue item ID and outcome sent or unsent")
    if tweet_id is not None:
        tweet_id = x_id(str(tweet_id)) if outcome == "sent" else None
        if tweet_id is None:
            raise ValueError("A posted ID is numeric and only applies to sent")
    if not scheduler.reconcile(con, qid, outcome, tweet_id):
        return False, f"#{qid} is not awaiting reconciliation"
    return True, f"#{qid} recorded as {outcome}. Resume when ready."
