"""Queue mutations behind the control bot: approve / edit / hold / drop, manual
content, mode switches. Deterministic db ops — testable without Telegram.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

OPEN = ("PENDING_REVIEW", "HELD")


def parse_queue_time(value: str, *, require_offset: bool = False) -> datetime:
    """Read a queue timestamp as an aware UTC instant, including legacy UTC values."""
    if not isinstance(value, str) or ("T" not in value and " " not in value):
        raise ValueError("expected an ISO date and time")
    instant = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if instant.tzinfo is None:
        if require_offset:
            raise ValueError("schedule needs a UTC offset or Z")
        instant = instant.replace(tzinfo=timezone.utc)
    try:
        return instant.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("timestamp is outside the UTC date range") from exc


def touch_human(con: sqlite3.Connection) -> None:
    con.execute(
        "UPDATE system_state SET last_human_interaction_at=datetime('now'), "
        "updated_at=datetime('now') WHERE id=1"
    )
    con.commit()


def approve(con: sqlite3.Connection, qid: int, now: datetime | None = None) -> bool:
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT expires_at, scheduled_for FROM action_queue
               WHERE id=? AND status IN ('PENDING_REVIEW','HELD') AND action_type!='thread'""",
            (qid,),
        ).fetchone()
        if row is None:
            return False
        expiry, schedule = row
        try:
            if expiry is not None and parse_queue_time(expiry) <= (now or datetime.now(timezone.utc)):
                return False
            if schedule is not None:
                parse_queue_time(schedule)
        except ValueError:
            return False
        con.execute("UPDATE action_queue SET status='APPROVED' WHERE id=?", (qid,))
    return True


def drop(con: sqlite3.Connection, qid: int) -> bool:
    cur = con.execute(
        "UPDATE action_queue SET status='REJECTED' WHERE id=? AND status IN ('PENDING_REVIEW','HELD','AUTO_RELEASED')",
        (qid,),
    )
    con.commit()
    return cur.rowcount > 0


def hold(con: sqlite3.Connection, qid: int) -> bool:
    cur = con.execute(
        "UPDATE action_queue SET status='HELD' WHERE id=? AND status='PENDING_REVIEW'", (qid,))
    con.commit()
    return cur.rowcount > 0


def edit(con: sqlite3.Connection, qid: int, text: str) -> bool:
    cur = con.execute(
        "UPDATE action_queue SET content=? WHERE id=? AND status IN ('PENDING_REVIEW','HELD')",
        (text, qid),
    )
    con.commit()
    return cur.rowcount > 0


def enqueue_manual(con: sqlite3.Connection, text: str, action_type: str = "post",
                   scheduled_for: str | None = None, strategy: str = "question_post") -> int:
    """Queue an operator-submitted original (Tier 3, source=manual). Returns row id."""
    if scheduled_for is not None:
        scheduled_for = parse_queue_time(scheduled_for, require_offset=True).isoformat()
    cur = con.execute(
        """INSERT INTO action_queue
             (action_type, content, autonomy_tier, status, source, scheduled_for, strategy)
           VALUES (?, ?, 3, 'PENDING_REVIEW', 'manual', ?, ?)""",
        (action_type, text, scheduled_for, strategy),
    )
    con.commit()
    return cur.lastrowid


def list_pending(con: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = con.execute(
        "SELECT * FROM action_queue WHERE status IN ('PENDING_REVIEW','HELD') ORDER BY id LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def set_mode(con: sqlite3.Connection, mode: str) -> bool:
    assert mode in ("ACTIVE", "AWAY", "PAUSED"), f"bad mode: {mode}"
    with con:
        cur = con.execute(
            """UPDATE system_state SET mode=?, updated_at=datetime('now') WHERE id=1
               AND (?='PAUSED' OR (mode!='PAUSED' AND NOT EXISTS (
                 SELECT 1 FROM action_queue WHERE status IN ('EXECUTING','EXECUTION_UNKNOWN')
               )))""",
            (mode, mode),
        )
    return cur.rowcount == 1
