"""Growth metrics for /stats (serves G8). Reads ledger, candidates, outcomes.

follower_delta needs a follower-count history we do not yet snapshot, so it is
reported as n/a rather than guessed.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

LEDGER_FMT = "%Y-%m-%d %H:%M:%S"


def _writes(con, since):
    return con.execute(
        "SELECT COUNT(*) FROM execution_ledger "
        "WHERE action_type IN ('reply','quote','post') AND executed_at >= ?", (since,)
    ).fetchone()[0]


def _follows(con, since):
    return con.execute(
        "SELECT COUNT(*) FROM execution_ledger WHERE action_type='follow' AND executed_at >= ?",
        (since,)
    ).fetchone()[0]


def compute(con: sqlite3.Connection, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    d1 = (now - timedelta(days=1)).strftime(LEDGER_FMT)
    d7 = (now - timedelta(days=7)).strftime(LEDGER_FMT)

    checked = con.execute(
        "SELECT COUNT(*) FROM candidates WHERE followback_checked_at IS NOT NULL").fetchone()[0]
    backs = con.execute("SELECT COUNT(*) FROM candidates WHERE followed_back=1").fetchone()[0]
    total_out = con.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0]
    engaged = con.execute(
        "SELECT COUNT(*) FROM outcomes "
        "WHERE COALESCE(likes,0)+COALESCE(replies,0)+COALESCE(reposts,0) > 0").fetchone()[0]

    return {
        "writes_24h": _writes(con, d1),
        "follows_24h": _follows(con, d1),
        "writes_7d": _writes(con, d7),
        "follows_7d": _follows(con, d7),
        "followback_pct": round(100 * backs / checked, 1) if checked else None,
        "engagement_rate_pct": round(100 * engaged / total_out, 1) if total_out else None,
        "follower_delta": "n/a (needs follower snapshots)",
    }


def format_stats(s: dict) -> str:
    fb = f"{s['followback_pct']}%" if s["followback_pct"] is not None else "n/a"
    er = f"{s['engagement_rate_pct']}%" if s["engagement_rate_pct"] is not None else "n/a"
    return (f"writes 24h/7d: {s['writes_24h']}/{s['writes_7d']}\n"
            f"follows 24h/7d: {s['follows_24h']}/{s['follows_7d']}\n"
            f"follow-back: {fb}\n"
            f"engagement rate: {er}\n"
            f"follower delta: {s['follower_delta']}")
