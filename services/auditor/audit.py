"""Auditor core: outcome sampling, visibility + reach checks, non-execution breakers.

Pure helpers (visibility_ok, reach_decayed, due_for_sampling, the breaker metrics)
are deterministic and tested. twscrape is imported lazily inside the async fetchers.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

log = logging.getLogger("twix.auditor")

LEDGER_FMT = "%Y-%m-%d %H:%M:%S"
WRITE_TYPES = ("reply", "quote", "post")


# ---- pure helpers ----------------------------------------------------------

def visibility_ok(reply_id: str, thread_reply_ids: list[str]) -> bool:
    """Our reply is visible iff it appears among the parent thread's fetched replies."""
    return str(reply_id) in {str(i) for i in thread_reply_ids}


def reach_decayed(engagements: list[int], run: int) -> bool:
    """True if the most recent `run` samples are all zero-engagement (silent derank)."""
    if len(engagements) < run:
        return False
    return all(e == 0 for e in engagements[-run:])


def _age_min(ledger_ts: str, now: datetime) -> float:
    d = datetime.strptime(ledger_ts, LEDGER_FMT).replace(tzinfo=timezone.utc)
    return (now - d).total_seconds() / 60.0


def due_for_sampling(con: sqlite3.Connection, now: datetime,
                     stages=(("1h", 60), ("24h", 1440))) -> list[tuple[str, str, str]]:
    """Executed actions whose 1h / 24h engagement sample is due and not yet taken."""
    due: list[tuple[str, str, str]] = []
    rows = con.execute(
        "SELECT executed_tweet_id, action_type, executed_at FROM execution_ledger "
        "WHERE executed_tweet_id IS NOT NULL"
    ).fetchall()
    for tid, atype, ts in rows:
        taken = {r[0] for r in con.execute(
            "SELECT sample_stage FROM outcomes WHERE executed_tweet_id=?", (tid,))}
        age = _age_min(ts, now)
        for stage, mins in stages:
            if age >= mins and stage not in taken:
                due.append((tid, atype, stage))
    return due


def record_outcome(con: sqlite3.Connection, tweet_id: str, action_type: str,
                   metrics: dict, stage: str) -> None:
    con.execute(
        """INSERT INTO outcomes
             (executed_tweet_id, action_type, likes, replies, reposts,
              profile_visits, follows_attributed, sample_stage)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (tweet_id, action_type, metrics.get("likes"), metrics.get("replies"),
         metrics.get("reposts"), metrics.get("profile_visits"),
         metrics.get("follows_attributed"), stage),
    )


# ---- non-execution breakers ------------------------------------------------

def critic_reject_rate(con: sqlite3.Connection, now: datetime, window_h: int = 24) -> float:
    """rejected / (enqueued + rejected) over the window, from gate decision logs."""
    since = (now - timedelta(hours=window_h)).strftime(LEDGER_FMT)
    rej = con.execute(
        "SELECT COUNT(*) FROM audit_log WHERE kind='gate' AND result='rejected' AND sampled_at>=?",
        (since,)).fetchone()[0]
    enq = con.execute(
        "SELECT COUNT(*) FROM audit_log WHERE kind='gate' AND result='enqueued' AND sampled_at>=?",
        (since,)).fetchone()[0]
    total = rej + enq
    return rej / total if total else 0.0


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
    used = con.execute(
        f"SELECT COUNT(*) FROM execution_ledger "
        f"WHERE action_type IN ({','.join('?' * len(WRITE_TYPES))}) AND executed_at>=?",
        (*WRITE_TYPES, since)).fetchone()[0]
    return used > cfg["budgets"]["active"]["writes_per_day"]


def evaluate_breakers(con: sqlite3.Connection, cfg: dict, now: datetime | None = None) -> str | None:
    """Return a breaker reason if any non-execution condition is tripped, else None."""
    now = now or datetime.now(timezone.utc)
    b = cfg.get("breakers", {})
    if critic_reject_rate(con, now) > b.get("critic_reject_rate_max", 0.60):
        return "critic_reject_rate"
    if injection_count(con, now) >= b.get("injection_spike_max", 3):
        return "injection_spike"
    if ledger_anomaly(con, now, cfg):
        return "ledger_anomaly"
    return None


# ---- twscrape-backed async checks (read-only, burner) ----------------------

async def fetch_metrics(api, tweet_id: str) -> dict:
    t = await api.tweet_details(int(tweet_id))
    if t is None:
        return {}
    return {"likes": t.likeCount, "replies": t.replyCount,
            "reposts": (t.retweetCount or 0) + (t.quoteCount or 0)}


async def audit_visibility(api, con, cfg, now: datetime | None = None) -> dict:
    """Check the two most recent executed replies still render in their parent threads."""
    from twscrape import gather
    now = now or datetime.now(timezone.utc)
    recent = con.execute(
        "SELECT target_tweet_id, executed_tweet_id FROM execution_ledger "
        "WHERE action_type='reply' AND executed_tweet_id IS NOT NULL ORDER BY id DESC LIMIT 2"
    ).fetchall()
    for parent_id, reply_id in recent:
        ids = [r.id_str for r in await gather(api.tweet_replies(int(parent_id), limit=50))]
        ok = visibility_ok(reply_id, ids)
        con.execute("INSERT INTO audit_log (kind, tweet_id, result) VALUES ('visibility', ?, ?)",
                    (reply_id, "ok" if ok else "missing"))
        if not ok:
            con.commit()
            return {"ok": False, "reason": "visibility_fail", "tweet_id": reply_id}
    con.commit()
    return {"ok": True}


async def sample_due(api, con, cfg, now: datetime | None = None) -> dict:
    """Sample due outcomes; trip reach breaker on a run of zero-engagement replies."""
    now = now or datetime.now(timezone.utc)
    n = 0
    for tid, atype, stage in due_for_sampling(con, now):
        m = await fetch_metrics(api, tid)
        if m:
            record_outcome(con, tid, atype, m, stage)
            n += 1
    con.commit()
    run = cfg.get("audit", {}).get("reach_zero_run", 3)
    eng = [ (r[0] or 0) + (r[1] or 0) + (r[2] or 0) for r in con.execute(
        "SELECT likes, replies, reposts FROM outcomes WHERE action_type='reply' "
        "AND sample_stage='1h' ORDER BY id DESC LIMIT ?", (run,))]
    eng.reverse()
    decayed = reach_decayed(eng, run)
    return {"sampled": n, "reach_decayed": decayed}
