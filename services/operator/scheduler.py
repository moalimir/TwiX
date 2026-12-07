"""Scheduler / dispatcher: the sole write authority (deterministic, no network).

Claim one ready action in SQLite before invoking the injected executor. Record
the outcome separately so an interrupted send cannot be replayed.
"""
from __future__ import annotations

import logging
import random
import sqlite3
from datetime import datetime, timedelta, timezone

from services.auditor import learn
from services.common.db import audit_healthy
from services.common.transport import describe
from services.operator.executor import (
    WRITE_TYPES, claim_can_launch, confirmed_tweet_id, live_enabled, media_upload_ready,
)
from services.operator.queue_ops import UNRESOLVED, marks, parse_queue_time, propose_due_unfollow, relationship_ready
from services.operator.timing import audience_hour, effective_mode, evergreen, local_time, veto_deadline, waking_hour

log = logging.getLogger("twix.operator.scheduler")

LEDGER_FMT = "%Y-%m-%d %H:%M:%S"           # matches execution_ledger.executed_at default
BUDGET_TYPES = {
    "writes_per_day": WRITE_TYPES,
    "follows_per_day": ("follow",),
    "warmups_per_day": ("like", "bookmark"),
    "unfollows_per_day": ("unfollow",),
}
ACTION_BUDGET = {action: name for name, actions in BUDGET_TYPES.items() for action in actions}


# ---- breakers --------------------------------------------------------------

def trip(con: sqlite3.Connection, reason: str, *, only_if_running: bool = False) -> bool:
    cur = con.execute(
        """UPDATE system_state SET mode='PAUSED', away_automatic=0, breaker_reason=?, updated_at=datetime('now')
           WHERE id=1 AND (mode!='PAUSED' OR (?=0 AND breaker_reason IS NOT ?))""",
        (reason, int(only_if_running), reason),
    )
    if cur.rowcount and reason not in ("manual_pause", "killswitch"):
        con.execute("INSERT INTO audit_log (kind,result) VALUES ('breaker',?)", (reason,))
    return cur.rowcount == 1


def visibility_unresolved(con: sqlite3.Connection) -> bool:
    latest = con.execute(
        """SELECT result FROM audit_log WHERE kind='visibility_run'
           OR (kind='breaker' AND result='visibility_fail') ORDER BY id DESC LIMIT 1"""
    ).fetchone()
    if latest is None:
        latest = con.execute("SELECT breaker_reason FROM system_state WHERE id=1").fetchone()
    return bool(latest and latest[0] == "visibility_fail")


def clear(con: sqlite3.Connection, mode: str = "ACTIVE") -> bool:
    if visibility_unresolved(con):
        return False
    cur = con.execute(
        f"""UPDATE system_state SET mode=?, away_automatic=0, breaker_reason=NULL, updated_at=datetime('now')
           WHERE id=1 AND NOT EXISTS (
             SELECT 1 FROM action_queue WHERE status IN ({marks(UNRESOLVED)})
           )""",
        (mode, *UNRESOLVED),
    )
    return cur.rowcount == 1


# ---- state transitions -----------------------------------------------------

def expire_overdue(con: sqlite3.Connection, now: datetime) -> int:
    expired = []
    for qid, expiry in con.execute(
        """SELECT id, expires_at FROM action_queue WHERE (expires_at IS NOT NULL OR source='curated')
           AND status IN ('PENDING_REVIEW','HELD','APPROVED','AUTO_RELEASED')"""
    ):
        try:
            if expiry is not None and parse_queue_time(expiry) > now:
                continue
        except ValueError:
            log.warning("Invalid expiry on queue item %s", qid)
        expired.append((qid,))
    return con.executemany("UPDATE action_queue SET status='EXPIRED' WHERE id=?", expired).rowcount


def promote_tier2(con: sqlite3.Connection, now: datetime, away_threshold: float = 9.0, *,
                  review_chat_id: str | None = None, require_delivery: bool = False) -> int:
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
    for qid, release, expiry, created, delivered in con.execute(
        """SELECT q.id, q.auto_release_at, q.expires_at, q.created_at, c.delivered_at
           FROM action_queue q LEFT JOIN review_cards c
           ON c.action_id=q.id AND c.chat_id=? AND c.message_id IS NOT NULL
           WHERE q.status='PENDING_REVIEW' AND q.autonomy_tier=2 AND q.injection_flag=0 AND q.media_paths IS NULL
             AND q.auto_release_at IS NOT NULL AND (?!='AWAY' OR q.critic_score>=?)""",
        (review_chat_id, mode, away_threshold),
    ):
        if require_delivery and delivered is None:
            continue
        try:
            if veto_deadline(release, created, delivered) <= now and (expiry is None or parse_queue_time(expiry) > now):
                due.append((qid,))
        except ValueError:
            log.warning("Invalid auto-release window on queue item %s", qid)
    return con.executemany("UPDATE action_queue SET status='AUTO_RELEASED' WHERE id=?", due).rowcount


def remaining_caps(con, now: datetime, cfg: dict, mode: str) -> dict[str, int]:
    budget = cfg["budgets"]["away" if mode == "AWAY" else "active"]
    since = (now - timedelta(days=1)).strftime(LEDGER_FMT)
    used = dict(con.execute("SELECT action_type, COUNT(*) FROM execution_ledger "
                            "WHERE executed_at >= ? GROUP BY action_type", (since,)))
    return {
        name: 0 if mode == "AWAY" and name == "follows_per_day" else
        max(0, budget.get(name, 0) - sum(used.get(action, 0) for action in actions))
        for name, actions in BUDGET_TYPES.items()
    }


def caps_ok(con: sqlite3.Connection, action_type: str, now: datetime, cfg: dict, away: bool) -> bool:
    return remaining_caps(con, now, cfg, "AWAY" if away else "ACTIVE").get(ACTION_BUDGET.get(action_type), 0) > 0


def pop_ready(con: sqlite3.Connection, now: datetime, *, eligible=lambda row: True, choose=None) -> dict | None:
    bad_schedules = []
    ready = []
    for row in con.execute(
        """SELECT * FROM action_queue
           WHERE (status='APPROVED' OR (status='AUTO_RELEASED' AND injection_flag=0)) AND action_type!='thread'
           ORDER BY (action_type='post' AND source='manual' AND scheduled_for IS NULL),
                    CASE status WHEN 'APPROVED' THEN 0 ELSE 1 END, id"""
    ):
        try:
            if row["scheduled_for"] is None or parse_queue_time(row["scheduled_for"]) <= now:
                candidate = dict(row)
                if eligible(candidate):
                    ready.append(candidate)
                    if choose is None:
                        break
        except ValueError:
            log.warning("Holding queue item %s with an invalid schedule", row["id"])
            bad_schedules.append((row["id"],))
    if bad_schedules:
        con.executemany("UPDATE action_queue SET status='HELD' WHERE id=?", bad_schedules)
    return (choose(ready) if choose else ready[0]) if ready else None


def _adaptive_dispatch(con, cfg, now, policy: learn.GrowthPolicy, ready: list[dict]) -> dict:
    first = ready[0]
    peers = [row for row in ready if row["status"] == first["status"] and evergreen(row) == evergreen(first)]
    scheduled = next((row for row in peers if row["scheduled_for"] is not None), None)
    if scheduled:
        return scheduled
    types = {row["action_type"] for row in peers}
    if "post" in types and types.intersection(("reply", "quote")):
        since = (now - timedelta(days=1)).strftime(LEDGER_FMT)
        replies, posts = con.execute(
            """SELECT COALESCE(SUM(action_type IN ('reply','quote')),0), COALESCE(SUM(action_type='post'),0)
               FROM execution_ledger WHERE executed_at>=?""", (since,),
        ).fetchone()
        skip = ("post",) if replies < (replies + posts + 1) * policy.reply_share else ("reply", "quote")
        peers = [row for row in peers if row["action_type"] not in skip]
    plays = [learn.strategy_for(row["action_type"], row["content"]) for row in peers]
    preferred = learn.preferred_play(policy, cfg, set(plays))
    return next((row for row, play in zip(peers, plays) if preferred and play == preferred), peers[0])


def _record_execution(con, row, tweet_id, account) -> None:
    cur = con.execute(
        "UPDATE action_queue SET status='EXECUTED', executed_tweet_id=? WHERE id=? AND status=?",
        (tweet_id, row["id"], row["status"]),
    )
    if cur.rowcount != 1:
        raise RuntimeError("execution claim changed")
    con.execute(
        "INSERT INTO execution_ledger (action_type, target_tweet_id, target_user_id, executed_tweet_id, account) "
        "VALUES (?, ?, ?, ?, ?)",
        (row["action_type"], row["target_tweet_id"], row["target_user_id"], tweet_id, account),
    )
    if row["target_user_id"] and row["action_type"] in ("reply", "like"):
        con.execute("UPDATE candidates SET warmup_at=datetime('now'), warmup_status=? WHERE user_id=?",
                    ("replied" if row["action_type"] == "reply" else "liked", row["target_user_id"]))
    if row["action_type"] == "follow":
        con.execute("UPDATE candidates SET followed_at=datetime('now') WHERE user_id=?", (row["target_user_id"],))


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
            if evergreen(row):
                con.execute("UPDATE system_state SET last_evergreen_at=datetime('now') WHERE id=1")
    return True


def dispatch_one(con: sqlite3.Connection, cfg: dict, executor, now: datetime | None = None, *,
                 jitter=random.uniform, review_chat_id: str | None = None, require_delivery: bool = False) -> dict:
    fixed_time = now
    with con:
        con.execute("BEGIN IMMEDIATE")
        now = now or datetime.now(timezone.utc)
        mode = effective_mode(con, now, cfg)
        if mode == "PAUSED":
            return {"status": "paused"}
        live = live_enabled(cfg)
        if live and not audit_healthy(con, now):
            trip(con, "audit_stale")
            return {"status": "audit_stale"}
        if mode == "AWAY":
            con.execute("UPDATE system_state SET mode='AWAY', away_automatic=1 WHERE id=1 AND mode='ACTIVE'")
        if con.execute(
            f"SELECT 1 FROM action_queue WHERE status IN ({marks(UNRESOLVED)}) LIMIT 1", UNRESOLVED
        ).fetchone():
            return {"status": "execution_pending"}

        expire_overdue(con, now)
        hour = local_time(now, cfg).hour
        try:
            awake = waking_hour(hour, cfg)
        except ValueError:
            trip(con, "invalid_waking_hours")
            return {"status": "invalid_waking_hours"}
        if not awake:
            return {"status": "outside_waking_hours"}
        propose_due_unfollow(con, now)
        next_dispatch, last_evergreen = con.execute(
            "SELECT next_dispatch_at, last_evergreen_at FROM system_state WHERE id=1"
        ).fetchone()
        if next_dispatch and parse_queue_time(next_dispatch) > now:
            return {"status": "cooldown"}

        promote_tier2(con, now, cfg.get("gate", {}).get("critic_tier2_threshold_away", 9.0),
                      review_chat_id=review_chat_id, require_delivery=require_delivery)
        caps = remaining_caps(con, now, cfg, mode)
        content = cfg.get("content", {})
        preferred = audience_hour(con, cfg)
        quiet_since = (now - timedelta(minutes=cfg.get("discovery", {}).get("max_post_age_minutes", 45))).strftime(LEDGER_FMT)
        active_discovery = con.execute(
            """SELECT 1 FROM action_queue WHERE source='discovered' AND action_type IN ('reply','quote')
               AND status='PENDING_REVIEW' AND created_at BETWEEN ? AND ? LIMIT 1""",
            (quiet_since, now.strftime(LEDGER_FMT)),
        ).fetchone()
        evergreen_due = not last_evergreen or now - parse_queue_time(last_evergreen) >= timedelta(
            minutes=content.get("evergreen_interval_minutes", 120)
        )
        capped = []

        def eligible(row):
            action = row["action_type"]
            if action not in ACTION_BUDGET:
                return False
            if row["media_paths"] is not None and (
                row["status"] != "APPROVED" or row["autonomy_tier"] != 3 or (live and not media_upload_ready(cfg))
            ):
                return False
            if action in ("follow", "unfollow") and not relationship_ready(con, action, row["target_user_id"]):
                return False
            if action == "unfollow" and (row["status"] != "APPROVED" or row["autonomy_tier"] != 3):
                return False
            if action == "follow" and row["autonomy_tier"] not in (2, 3):
                return False
            if row["autonomy_tier"] == 1 and live and not content.get("tier1_live_enabled"):
                return False
            if row["status"] == "AUTO_RELEASED" and require_delivery:
                receipt = con.execute(
                    "SELECT delivered_at FROM review_cards WHERE action_id=? AND chat_id=? AND message_id IS NOT NULL",
                    (row["id"], review_chat_id),
                ).fetchone()
                if not receipt or not row["auto_release_at"] or veto_deadline(
                    row["auto_release_at"], row["created_at"], receipt[0]
                ) > now:
                    return False
            if evergreen(row) and (active_discovery or not evergreen_due):
                return False
            if action == "post" and row["scheduled_for"] is None and preferred is not None and hour != preferred:
                return False
            if caps[ACTION_BUDGET[action]] == 0:
                capped.append(action)
                return False
            return True

        policy = learn.growth_policy(con, cfg)
        choose = (lambda ready: _adaptive_dispatch(con, cfg, now, policy, ready)) if policy else None
        row = pop_ready(con, now, eligible=eligible, choose=choose)
        if row is None:
            if capped:
                return {"status": "cap_reached", "action_type": capped[0]}
            return {"status": "idle"}
        lo, hi = cfg["budgets"]["away" if mode == "AWAY" else "active"]["cooldown_minutes"]
        if not 0 <= lo <= hi:
            raise ValueError("invalid cooldown range")
        con.execute("UPDATE action_queue SET status='EXECUTING', strategy=? WHERE id=?",
                    (learn.strategy_for(row["action_type"], row["content"]), row["id"]))

    qid = row["id"]
    restore_status = row["status"]
    row["status"] = "EXECUTING"

    def record_cooldown():
        completed = fixed_time or datetime.now(timezone.utc)
        deadline = completed + timedelta(minutes=jitter(lo, hi))
        con.execute(
            """UPDATE system_state SET next_dispatch_at=?, last_evergreen_at=COALESCE(?, last_evergreen_at)
               WHERE id=1""",
            (deadline.isoformat(), completed.isoformat() if evergreen(row) else None),
        )

    try:
        with con:
            result = executor(row, cfg, con) if claim_can_launch(con, qid) else {"blocked": "paused"}
            if blocked := result.get("blocked"):
                con.execute("UPDATE action_queue SET status=? WHERE id=? AND status='EXECUTING'",
                            (restore_status, qid))
                if blocked == "audit_stale" or result.get("trip"):
                    trip(con, blocked, only_if_running=True)
                return {"status": blocked}
            if result.get("dry_run"):
                con.execute("UPDATE action_queue SET status='DRY_RUN' WHERE id=?", (qid,))
                record_cooldown()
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
                record_cooldown()
                return {"status": "executed", "id": qid, "tweet_id": tid}
            reason = error or "execution_unconfirmed"
    except Exception as exc:
        log.error("Dispatch outcome for queue item %s could not be saved (%s)", qid, describe(exc))
        reason = "execution_interrupted"

    recover_execution(con, reason)
    return {"status": "execution_unknown", "id": qid, "reason": reason}
