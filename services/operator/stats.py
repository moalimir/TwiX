"""Growth metrics from confirmed actions and comparable outcome samples."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from services.operator.scheduler import BUDGET_TYPES, LEDGER_FMT


def compute(con: sqlite3.Connection, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime(LEDGER_FMT)
    spent = {}
    for days, suffix in ((1, "24h"), (7, "7d")):
        since = (now - timedelta(days=days)).strftime(LEDGER_FMT)
        counts = dict(con.execute(
            "SELECT action_type, COUNT(*) FROM execution_ledger WHERE executed_at BETWEEN ? AND ? GROUP BY action_type",
            (since, stamp),
        ))
        spent.update({f"{bucket.removesuffix('_per_day')}_{suffix}": sum(counts.get(action, 0) for action in actions)
                      for bucket, actions in BUDGET_TYPES.items()})
        spent[f"spent_{suffix}"] = sum(counts.values())

    checked, backs = con.execute(
        """SELECT COUNT(*), COALESCE(SUM(c.followed_back),0) FROM candidates c
           WHERE c.followed_back IN (0,1) AND c.followback_checked_at<=?
             AND datetime(c.followback_checked_at)>=datetime(c.followed_at, '+14 days') AND EXISTS (
                   SELECT 1 FROM execution_ledger l WHERE l.action_type='follow' AND l.target_user_id=c.user_id
             )""", (stamp,),
    ).fetchone()
    sampled, engaged = con.execute(
        """SELECT COUNT(*), COALESCE(SUM(o.likes+o.replies+o.reposts>0),0)
           FROM outcomes o WHERE o.id IN (
               SELECT MAX(s.id) FROM outcomes s WHERE s.sample_stage='24h' AND s.sampled_at<=?
                 AND EXISTS (SELECT 1 FROM execution_ledger l WHERE l.action_type='reply'
                       AND l.executed_tweet_id=s.executed_tweet_id AND l.executed_at<=?)
               GROUP BY s.executed_tweet_id
           ) AND o.likes IS NOT NULL AND o.replies IS NOT NULL AND o.reposts IS NOT NULL""", (stamp, stamp),
    ).fetchone()

    follower_delta = None
    latest = con.execute(
        "SELECT primary_user_id, sampled_at, follower_count FROM follower_snapshots WHERE sampled_at<=? "
        "ORDER BY sampled_at DESC LIMIT 1", (stamp,),
    ).fetchone()
    if latest:
        baseline = con.execute(
            """SELECT follower_count FROM follower_snapshots WHERE primary_user_id=? AND sampled_at<=datetime(?, '-14 days')
               ORDER BY sampled_at DESC LIMIT 1""", (latest[0], latest[1]),
        ).fetchone()
        if baseline:
            follower_delta = latest[2] - baseline[0]

    return {
        **spent,
        "followback_pct": round(100 * backs / checked, 1) if checked else None,
        "followback_checked": checked,
        "engagement_rate_pct": round(100 * engaged / sampled, 1) if sampled else None,
        "replies_sampled": sampled,
        "follower_delta": follower_delta,
    }


def format_stats(s: dict) -> str:
    fb = f"{s['followback_pct']}% ({s['followback_checked']} checked)" if s["followback_pct"] is not None else "n/a"
    er = f"{s['engagement_rate_pct']}% ({s['replies_sampled']} sampled)" if s["engagement_rate_pct"] is not None else "n/a"
    delta = s["follower_delta"]
    return (f"Actions spent 24h/7d · {s['spent_24h']}/{s['spent_7d']}\n"
            f"Writes · {s['writes_24h']}/{s['writes_7d']}\n"
            f"Follows · {s['follows_24h']}/{s['follows_7d']}\n"
            f"Warm-ups · {s['warmups_24h']}/{s['warmups_7d']}\n"
            f"Unfollows · {s['unfollows_24h']}/{s['unfollows_7d']}\n"
            f"Follow-back at 14d · {fb}\n"
            f"Replies with engagement at 24h · {er}\n"
            f"Net followers over 14d · {delta if delta is not None else 'n/a'}")
