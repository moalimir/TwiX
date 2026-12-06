"""Auditor core: outcome sampling, visibility + reach checks, non-execution breakers.

Pure helpers (visibility_ok, reach_decayed, due_for_sampling, the breaker metrics)
are deterministic and tested. The async fetchers read through an injected burner reader.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from services.operator.scheduler import BUDGET_TYPES, trip, visibility_unresolved

log = logging.getLogger("twix.auditor")

LEDGER_FMT = "%Y-%m-%d %H:%M:%S"


# ---- pure helpers ----------------------------------------------------------

def visibility_ok(reply_id: str, thread_reply_ids: list[str]) -> bool:
    """Our reply is visible iff it appears among the parent thread's fetched replies."""
    return str(reply_id) in {str(i) for i in thread_reply_ids}


def reach_decayed(engagements: list[int | None], run: int) -> bool:
    """True if the most recent `run` samples are all zero-engagement (silent derank)."""
    if run < 1 or len(engagements) < run:
        return False
    return all(e == 0 for e in engagements[-run:])


def due_for_sampling(con: sqlite3.Connection, now: datetime,
                     stages=(("1h", 60), ("24h", 1440))) -> list[tuple[str, str, str]]:
    """Executed actions whose 1h / 24h engagement sample is due and not yet taken."""
    due: list[tuple[str, str, str]] = []
    for stage, minutes in stages:
        latest = now - timedelta(minutes=minutes)
        # A late public count cannot establish the historical result.
        earliest = latest - timedelta(hours=1)
        rows = con.execute(
            """SELECT DISTINCT l.executed_tweet_id, l.action_type FROM execution_ledger l
               WHERE l.executed_at BETWEEN ? AND ? AND l.executed_tweet_id IS NOT NULL
                 AND l.action_type IN ('reply','quote','post') AND NOT EXISTS (
                   SELECT 1 FROM outcomes o WHERE o.executed_tweet_id=l.executed_tweet_id AND o.sample_stage=?
                 )""", (earliest.strftime(LEDGER_FMT), latest.strftime(LEDGER_FMT), stage),
        )
        due.extend((tweet_id, action, stage) for tweet_id, action in rows)
    return due


def record_outcome(con: sqlite3.Connection, tweet_id: str, action_type: str,
                   metrics: dict, stage: str, now: datetime | None = None) -> bool:
    cur = con.execute(
        """INSERT INTO outcomes
             (executed_tweet_id, action_type, likes, replies, reposts,
              profile_visits, follows_attributed, sample_stage, sampled_at)
           SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?
           WHERE NOT EXISTS (SELECT 1 FROM outcomes WHERE executed_tweet_id=? AND sample_stage=?)""",
        (tweet_id, action_type, metrics.get("likes"), metrics.get("replies"),
         metrics.get("reposts"), metrics.get("profile_visits"),
         metrics.get("follows_attributed"), stage, (now or datetime.now(timezone.utc)).strftime(LEDGER_FMT),
         tweet_id, stage),
    )
    return cur.rowcount == 1


def record_audit(con, kind: str, result: str, now: datetime, tweet_id: str | None = None) -> None:
    con.execute("INSERT INTO audit_log (kind, tweet_id, result, sampled_at) VALUES (?,?,?,?)",
                (kind, tweet_id, result, now.strftime(LEDGER_FMT)))


def audit_due(con, kind: str, now: datetime, interval: timedelta) -> bool:
    last = con.execute("SELECT MAX(sampled_at) FROM audit_log WHERE kind=?", (kind,)).fetchone()[0]
    return last is None or last <= (now - interval).strftime(LEDGER_FMT)


# ---- non-execution breakers ------------------------------------------------

def critic_reject_rate(con: sqlite3.Connection, now: datetime, window_h: int = 24) -> float:
    """Fraction of scored critic decisions that rejected a candidate in the window."""
    since = (now - timedelta(hours=window_h)).strftime(LEDGER_FMT)
    return con.execute(
        """SELECT AVG(result = 'rejected') FROM audit_log
           WHERE kind='critic_decision' AND result IN ('accepted','rejected') AND sampled_at BETWEEN ? AND ?""",
        (since, now.strftime(LEDGER_FMT)),
    ).fetchone()[0] or 0.0


def injection_count(con: sqlite3.Connection, now: datetime, window_h: int = 24) -> int:
    """Count flagged queue rows and gate injection events over the same window."""
    since = (now - timedelta(hours=window_h)).strftime(LEDGER_FMT)
    return con.execute(
        """SELECT (SELECT COUNT(*) FROM action_queue WHERE injection_flag=1 AND created_at>=?)
                + (SELECT COUNT(*) FROM audit_log WHERE kind='gate_injection' AND sampled_at>=?)""",
        (since, since),
    ).fetchone()[0]


def ledger_anomaly(con: sqlite3.Connection, now: datetime, cfg: dict) -> bool:
    """Writes in the last 24h exceeding the hard active ceiling = ledger anomaly."""
    since = (now - timedelta(days=1)).strftime(LEDGER_FMT)
    used = dict(con.execute("SELECT action_type, COUNT(*) FROM execution_ledger "
                            "WHERE executed_at>=? GROUP BY action_type", (since,)))
    budget = cfg["budgets"]["active"]
    return any(sum(used.get(action, 0) for action in actions) > budget[name]
               for name, actions in BUDGET_TYPES.items() if name in budget)


def evaluate_breakers(con: sqlite3.Connection, cfg: dict, now: datetime | None = None) -> str | None:
    """Return a breaker reason if any non-execution condition is tripped, else None."""
    now = now or datetime.now(timezone.utc)
    b = cfg.get("breakers", {})
    if critic_reject_rate(con, now) > b.get("critic_reject_rate_max", 0.60):
        return "critic_reject_rate"
    if injection_count(con, now) >= b.get("injection_spike_max", 3):
        return "injection_spike"
    since = (now - timedelta(days=1)).strftime(LEDGER_FMT)
    duplicates = con.execute(
        """SELECT COUNT(*) FROM audit_log WHERE kind IN ('gate_rejection','gate_injection') AND sampled_at>=?
           AND (instr(result, '"dup_self"')>0 OR instr(result, '"dup_thread"')>0)""", (since,),
    ).fetchone()[0]
    if duplicates >= b.get("duplicate_spike_max", 3):
        return "duplicate_spike"
    if ledger_anomaly(con, now, cfg):
        return "ledger_anomaly"
    return None


# ---- async checks through the burner reader (read-only) --------------------

async def fetch_metrics(api, tweet_id: str) -> dict:
    tweet = await api.tweet_details(int(tweet_id))
    if tweet is None:
        return {}
    counts = (tweet.likeCount, tweet.replyCount, tweet.retweetCount, tweet.quoteCount)
    if any(type(value) is not int or value < 0 for value in counts):
        return {}
    return {"likes": counts[0], "replies": counts[1], "reposts": counts[2] + counts[3]}


async def audit_visibility(api, con, cfg, now: datetime | None = None) -> dict:
    """Audit the latest confirmed replies at the configured number of checks per day."""
    now = now or datetime.now(timezone.utc)
    per_day = cfg.get("audit", {}).get("visibility_per_day", 2)
    if not visibility_unresolved(con) and not audit_due(con, "visibility_run", now, timedelta(days=1) / per_day):
        return {"ok": True, "checked": 0}
    recent = con.execute(
        """SELECT target_tweet_id, executed_tweet_id FROM execution_ledger
           WHERE action_type='reply' AND target_tweet_id IS NOT NULL AND executed_tweet_id IS NOT NULL
           ORDER BY executed_at DESC, id DESC LIMIT 2"""
    ).fetchall()
    results = []
    for parent_id, reply_id in recent:
        ids = [reply.id_str async for reply in api.tweet_replies(int(parent_id), limit=50)]
        visible = visibility_ok(reply_id, ids)
        results.append((reply_id, visible))
        if not visible:
            break
    if not results:
        return {"ok": True, "checked": 0}
    ok = all(visible for _, visible in results)
    with con:
        for reply_id, visible in results:
            record_audit(con, "visibility", "ok" if visible else "missing", now, reply_id)
        record_audit(con, "visibility_run", "ok" if ok else "visibility_fail", now)
        if not ok:
            trip(con, "visibility_fail", only_if_running=True)
    return {"ok": ok, "checked": len(results), "reason": None if ok else "visibility_fail"}


async def sample_due(api, con, cfg, now: datetime | None = None) -> dict:
    """Sample engagement without holding a transaction across burner reads."""
    now = now or datetime.now(timezone.utc)
    early, late = cfg.get("learning", {}).get("outcome_samples_minutes", (60, 1440))
    if not 0 < early < late - 60:
        raise ValueError("Invalid outcome sample ages")
    n = 0
    unavailable = False
    for tid, atype, stage in due_for_sampling(con, now, (("1h", early), ("24h", late))):
        metrics = await fetch_metrics(api, tid)
        with con:
            if metrics:
                n += record_outcome(con, tid, atype, metrics, stage, now)
            else:
                unavailable = True
                record_audit(con, "outcome", "unavailable", now, tid)
                trip(con, "outcome_unavailable", only_if_running=True)
    run = cfg.get("audit", {}).get("reach_zero_run", 3)
    cutoff = now - timedelta(minutes=cfg.get("audit", {}).get("reach_sample_minutes", 60))
    # The left join keeps unsampled replies in sequence so their NULL totals break a zero streak.
    rows = con.execute(
        """SELECT o.id, o.likes+o.replies+o.reposts FROM execution_ledger l
           JOIN discovered_posts d ON d.tweet_id=l.target_tweet_id
           LEFT JOIN outcomes o ON o.id=(SELECT MAX(s.id) FROM outcomes s
               WHERE s.executed_tweet_id=l.executed_tweet_id AND s.sample_stage='1h')
           WHERE l.action_type='reply' AND l.executed_tweet_id IS NOT NULL
             AND l.executed_at<=? AND d.velocity>=?
           ORDER BY l.executed_at DESC, l.id DESC LIMIT ?""",
        (cutoff.strftime(LEDGER_FMT), cfg.get("discovery", {}).get("min_velocity", 0.1), run),
    ).fetchall()
    decayed = reach_decayed([engagement for _, engagement in rows], run)
    if decayed:
        evidence = ",".join(str(sample_id) for sample_id, _ in rows)
        with con:
            con.execute("BEGIN IMMEDIATE")
            previous = con.execute("SELECT result FROM audit_log WHERE kind='reach' "
                                   "ORDER BY id DESC LIMIT 1").fetchone()
            if previous and previous[0] == evidence:
                decayed = False
            else:
                record_audit(con, "reach", evidence, now)
                trip(con, "reach_decay", only_if_running=True)
    return {"sampled": n, "reach_decayed": decayed, "unavailable": unavailable}


async def sample_followers(api, con, cfg, now: datetime) -> int:
    """Record the public follower count and confirm mature follow-backs when visible."""
    handle = cfg.get("discovery", {}).get("primary_handle")
    if not handle or not audit_due(con, "followers", now, timedelta(days=1)):
        return 0
    user = await api.user_by_login(handle.lstrip("@"))
    if user is None or type(user.followersCount) is not int or user.followersCount < 0:
        return 0

    due = [r[0] for r in con.execute(
        """SELECT c.user_id FROM candidates c
           WHERE c.followed_at<=? AND c.followback_checked_at IS NULL AND EXISTS (
               SELECT 1 FROM execution_ledger l WHERE l.action_type='follow' AND l.target_user_id=c.user_id
           )""", ((now - timedelta(days=14)).strftime(LEDGER_FMT),),
    )]
    followers = set()
    complete = False
    limit = cfg.get("audit", {}).get("followback_scan_limit", 5000)
    if due and limit > 0:
        if user.followersCount:
            followers = {f.id_str async for f in api.followers(user.id, limit=limit)}
        complete = (getattr(user, "protected", None) is False
                    and user.followersCount <= limit and len(followers) == user.followersCount)
    stamp = now.strftime(LEDGER_FMT)
    checks = [(stamp, int(uid in followers), uid) for uid in due if complete or uid in followers]
    with con:
        con.execute("INSERT OR IGNORE INTO follower_snapshots VALUES (?,?,?)",
                    (user.id_str, stamp, user.followersCount))
        con.executemany("UPDATE candidates SET followback_checked_at=?, followed_back=? "
                        "WHERE user_id=? AND followback_checked_at IS NULL", checks)
        record_audit(con, "followers", "ok", now)
    return len(checks)
