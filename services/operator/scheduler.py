"""Scheduler / dispatcher: the sole write authority (deterministic, no network).

One tick = exit-if-paused, expire overdue, promote Tier 2, cap-check, pop one ready
action, execute via the injected executor, write the ledger, enforce cooldown. The
executor (dry-run or XActions) is injected so the state machine is testable.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

log = logging.getLogger("twix.operator.scheduler")

WRITE_TYPES = ("reply", "quote", "post")   # count toward the daily writes cap
LEDGER_FMT = "%Y-%m-%d %H:%M:%S"           # matches execution_ledger.executed_at default


# ---- breakers --------------------------------------------------------------

def trip(con: sqlite3.Connection, reason: str) -> None:
    con.execute(
        "UPDATE system_state SET mode='PAUSED', breaker_reason=?, updated_at=datetime('now') WHERE id=1",
        (reason,),
    )


def clear(con: sqlite3.Connection, mode: str = "ACTIVE") -> None:
    con.execute(
        "UPDATE system_state SET mode=?, breaker_reason=NULL, updated_at=datetime('now') WHERE id=1",
        (mode,),
    )


# ---- state transitions -----------------------------------------------------

def expire_overdue(con: sqlite3.Connection, now: datetime) -> int:
    cur = con.execute(
        "UPDATE action_queue SET status='EXPIRED' "
        "WHERE status='PENDING_REVIEW' AND expires_at IS NOT NULL AND expires_at < ?",
        (now.isoformat(),),
    )
    return cur.rowcount


def promote_tier2(con: sqlite3.Connection, now: datetime) -> int:
    """Promote eligible Tier 2 items to AUTO_RELEASED — only if auto-release is enabled."""
    enabled = con.execute("SELECT auto_release_enabled FROM system_state WHERE id=1").fetchone()[0]
    if not enabled:
        return 0
    cur = con.execute(
        """UPDATE action_queue SET status='AUTO_RELEASED'
           WHERE status='PENDING_REVIEW' AND autonomy_tier=2 AND injection_flag=0
             AND auto_release_at IS NOT NULL AND auto_release_at <= ?
             AND (expires_at IS NULL OR expires_at > ?)""",
        (now.isoformat(), now.isoformat()),
    )
    return cur.rowcount


def caps_ok(con: sqlite3.Connection, action_type: str, now: datetime, cfg: dict, away: bool) -> bool:
    budget = cfg["budgets"]["away" if away else "active"]
    since = (now - timedelta(days=1)).strftime(LEDGER_FMT)
    if action_type in WRITE_TYPES:
        used = con.execute(
            f"SELECT COUNT(*) FROM execution_ledger "
            f"WHERE action_type IN ({','.join('?' * len(WRITE_TYPES))}) AND executed_at >= ?",
            (*WRITE_TYPES, since),
        ).fetchone()[0]
        return used < budget["writes_per_day"]
    if action_type == "follow":
        used = con.execute(
            "SELECT COUNT(*) FROM execution_ledger WHERE action_type='follow' AND executed_at >= ?",
            (since,),
        ).fetchone()[0]
        return used < budget["follows_per_day"]
    return True   # likes / bookmarks (Tier 1 warm-up) are uncapped


def pop_ready(con: sqlite3.Connection, now: datetime) -> dict | None:
    row = con.execute(
        """SELECT * FROM action_queue
           WHERE status IN ('APPROVED','AUTO_RELEASED')
             AND (scheduled_for IS NULL OR scheduled_for <= ?)
           ORDER BY CASE status WHEN 'APPROVED' THEN 0 ELSE 1 END, id
           LIMIT 1""",
        (now.isoformat(),),
    ).fetchone()
    return dict(row) if row else None


def dispatch_one(con: sqlite3.Connection, cfg: dict, executor, now: datetime | None = None) -> dict:
    """Run one tick. `executor(row, cfg, con) -> {dry_run} | {tweet_id} | {error}`."""
    now = now or datetime.now(timezone.utc)
    mode = con.execute("SELECT mode FROM system_state WHERE id=1").fetchone()[0]
    if mode == "PAUSED":
        return {"status": "paused"}

    expire_overdue(con, now)
    promote_tier2(con, now)
    con.commit()

    row = pop_ready(con, now)
    if row is None:
        return {"status": "idle"}
    if not caps_ok(con, row["action_type"], now, cfg, away=(mode == "AWAY")):
        return {"status": "cap_reached", "action_type": row["action_type"]}

    result = executor(row, cfg, con)

    if result.get("dry_run"):
        con.execute("UPDATE action_queue SET status='DRY_RUN' WHERE id=?", (row["id"],))
        con.commit()
        return {"status": "dry_run", "id": row["id"]}

    if result.get("error"):
        con.execute("UPDATE action_queue SET status='FAILED' WHERE id=?", (row["id"],))
        trip(con, result["error"])
        con.commit()
        return {"status": "failed", "id": row["id"], "reason": result["error"]}

    tid = result.get("tweet_id")
    con.execute(
        "INSERT INTO execution_ledger (action_type, target_tweet_id, executed_tweet_id, account) "
        "VALUES (?, ?, ?, ?)",
        (row["action_type"], row.get("target_tweet_id"), tid, result.get("account", "primary")),
    )
    con.execute("UPDATE action_queue SET status='EXECUTED', executed_tweet_id=? WHERE id=?",
                (tid, row["id"]))
    con.commit()
    return {"status": "executed", "id": row["id"], "tweet_id": tid}
