"""Scheduler / dispatcher: the sole write authority (deterministic, no network).

Claim one ready action in SQLite before invoking the injected executor. Record
the outcome separately so an interrupted send cannot be replayed.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from services.operator.executor import WRITE_TYPES, confirmed_tweet_id
from services.operator.queue_ops import parse_queue_time

log = logging.getLogger("twix.operator.scheduler")

LEDGER_FMT = "%Y-%m-%d %H:%M:%S"           # matches execution_ledger.executed_at default


# ---- breakers --------------------------------------------------------------

def trip(con: sqlite3.Connection, reason: str) -> None:
    con.execute(
        "UPDATE system_state SET mode='PAUSED', breaker_reason=?, updated_at=datetime('now') WHERE id=1",
        (reason,),
    )


def clear(con: sqlite3.Connection, mode: str = "ACTIVE") -> bool:
    cur = con.execute(
        """UPDATE system_state SET mode=?, breaker_reason=NULL, updated_at=datetime('now')
           WHERE id=1 AND NOT EXISTS (
             SELECT 1 FROM action_queue WHERE status IN ('EXECUTING','EXECUTION_UNKNOWN')
           )""",
        (mode,),
    )
    return cur.rowcount == 1


# ---- state transitions -----------------------------------------------------

def expire_overdue(con: sqlite3.Connection, now: datetime) -> int:
    expired = []
    for qid, expiry in con.execute(
        """SELECT id, expires_at FROM action_queue WHERE expires_at IS NOT NULL
           AND status IN ('PENDING_REVIEW','HELD','APPROVED','AUTO_RELEASED')"""
    ):
        try:
            if parse_queue_time(expiry) > now:
                continue
        except ValueError:
            log.warning("Invalid expiry on queue item %s", qid)
        expired.append((qid,))
    return con.executemany("UPDATE action_queue SET status='EXPIRED' WHERE id=?", expired).rowcount


def promote_tier2(con: sqlite3.Connection, now: datetime, away_threshold: float = 9.0) -> int:
    """Promote eligible Tier 2 items to AUTO_RELEASED — only if auto-release is enabled."""
    enabled, mode = con.execute("SELECT auto_release_enabled, mode FROM system_state WHERE id=1").fetchone()
    if not enabled or mode == "AWAY":
        con.execute(
            """UPDATE action_queue SET status='PENDING_REVIEW' WHERE status='AUTO_RELEASED'
               AND (?=0 OR critic_score IS NULL OR critic_score < ?)""",
            (enabled, away_threshold),
        )
    if not enabled:
        return 0
    due = []
    for qid, release, expiry in con.execute(
        """SELECT id, auto_release_at, expires_at FROM action_queue
           WHERE status='PENDING_REVIEW' AND autonomy_tier=2 AND injection_flag=0
             AND auto_release_at IS NOT NULL AND (?!='AWAY' OR critic_score>=?)""",
        (mode, away_threshold),
    ):
        try:
            if parse_queue_time(release) <= now and (expiry is None or parse_queue_time(expiry) > now):
                due.append((qid,))
        except ValueError:
            log.warning("Invalid auto-release window on queue item %s", qid)
    return con.executemany("UPDATE action_queue SET status='AUTO_RELEASED' WHERE id=?", due).rowcount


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
    bad_schedules = []
    ready = None
    for row in con.execute(
        """SELECT * FROM action_queue
           WHERE (status='APPROVED' OR (status='AUTO_RELEASED' AND injection_flag=0)) AND action_type!='thread'
           ORDER BY CASE status WHEN 'APPROVED' THEN 0 ELSE 1 END, id"""
    ):
        try:
            if row["scheduled_for"] is None or parse_queue_time(row["scheduled_for"]) <= now:
                ready = dict(row)
                break
        except ValueError:
            log.warning("Holding queue item %s with an invalid schedule", row["id"])
            bad_schedules.append((row["id"],))
    if bad_schedules:
        con.executemany("UPDATE action_queue SET status='HELD' WHERE id=?", bad_schedules)
    return ready


def _record_execution(con, row, tweet_id, account) -> None:
    cur = con.execute(
        "UPDATE action_queue SET status='EXECUTED', executed_tweet_id=? WHERE id=? AND status=?",
        (tweet_id, row["id"], row["status"]),
    )
    if cur.rowcount != 1:
        raise RuntimeError("execution claim changed")
    con.execute(
        "INSERT INTO execution_ledger (action_type, target_tweet_id, executed_tweet_id, account) "
        "VALUES (?, ?, ?, ?)",
        (row["action_type"], row["target_tweet_id"], tweet_id, account),
    )


def recover_execution(con: sqlite3.Connection, reason: str = "execution_interrupted") -> bool:
    """Called by the sole operator at startup or after a dispatch unwinds."""
    with con:
        cur = con.execute("UPDATE action_queue SET status='EXECUTION_UNKNOWN' WHERE status='EXECUTING'")
        if cur.rowcount:
            trip(con, reason)
            return True
    return False


def reconcile(con: sqlite3.Connection, qid: int, outcome: str, tweet_id: str | None = None) -> bool:
    """Resolve an uncertain send after the operator checks the external outcome."""
    if outcome not in ("sent", "unsent") or (outcome == "unsent" and tweet_id is not None):
        raise ValueError("invalid reconciliation outcome")
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT * FROM action_queue WHERE id=? AND status='EXECUTION_UNKNOWN'
               AND (SELECT mode FROM system_state WHERE id=1)='PAUSED'""",
            (qid,),
        ).fetchone()
        if row is None:
            return False
        if outcome == "unsent":
            con.execute("UPDATE action_queue SET status='FAILED' WHERE id=?", (qid,))
        else:
            if row["action_type"] in WRITE_TYPES:
                tweet_id = confirmed_tweet_id(tweet_id, row["target_tweet_id"])
                if tweet_id is None:
                    raise ValueError("sent requires the new numeric tweet ID")
            elif tweet_id is not None:
                raise ValueError("this action does not produce a tweet ID")
            _record_execution(con, row, tweet_id, "primary")
    return True


def dispatch_one(con: sqlite3.Connection, cfg: dict, executor, now: datetime | None = None) -> dict:
    with con:
        con.execute("BEGIN IMMEDIATE")
        now = now or datetime.now(timezone.utc)
        mode = con.execute("SELECT mode FROM system_state WHERE id=1").fetchone()[0]
        if mode == "PAUSED":
            return {"status": "paused"}
        if con.execute(
            "SELECT 1 FROM action_queue WHERE status IN ('EXECUTING','EXECUTION_UNKNOWN') LIMIT 1"
        ).fetchone():
            return {"status": "execution_pending"}

        expire_overdue(con, now)
        promote_tier2(con, now, cfg.get("gate", {}).get("critic_tier2_threshold_away", 9.0))
        row = pop_ready(con, now)
        if row is None:
            return {"status": "idle"}
        if not caps_ok(con, row["action_type"], now, cfg, away=(mode == "AWAY")):
            return {"status": "cap_reached", "action_type": row["action_type"]}
        con.execute("UPDATE action_queue SET status='EXECUTING' WHERE id=?", (row["id"],))

    qid = row["id"]
    row["status"] = "EXECUTING"
    try:
        with con:
            result = executor(row, cfg, con)
            if result.get("dry_run"):
                con.execute("UPDATE action_queue SET status='DRY_RUN' WHERE id=?", (qid,))
                return {"status": "dry_run", "id": qid}

            error = result.get("error")
            if error and not result.get("uncertain"):
                con.execute("UPDATE action_queue SET status='FAILED' WHERE id=?", (qid,))
                trip(con, error)
                return {"status": "failed", "id": qid, "reason": error}

            writes_content = row["action_type"] in WRITE_TYPES
            tid = confirmed_tweet_id(result.get("tweet_id"), row["target_tweet_id"]) if writes_content else None
            confirmed = tid is not None if writes_content else result.get("ok") is True
            if not error and confirmed:
                _record_execution(con, row, tid, result.get("account", "primary"))
                return {"status": "executed", "id": qid, "tweet_id": tid}
            reason = error or "execution_unconfirmed"
    except Exception as exc:
        log.error("Dispatch outcome for queue item %s could not be saved (%s)", qid, type(exc).__name__)
        reason = "execution_interrupted"

    recover_execution(con, reason)
    return {"status": "execution_unknown", "id": qid, "reason": reason}
