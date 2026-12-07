"""Bound each retention pass and preserve records used by review, learning and breakers."""
from datetime import datetime, timedelta

from services.operator.assistant import FINISHED


def prune(con, days: int | None, now: datetime) -> None:
    if days is None:
        return
    if type(days) is not int or days < 30:
        raise ValueError("audit.history_days must be null or a whole number of at least 30")
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with con:
        con.execute("""DELETE FROM discovered_posts WHERE rowid IN (
            SELECT rowid FROM discovered_posts AS p WHERE ingested_at < ?
            AND NOT EXISTS (SELECT 1 FROM action_queue WHERE target_tweet_id=p.tweet_id)
            AND NOT EXISTS (SELECT 1 FROM execution_ledger WHERE target_tweet_id=p.tweet_id)
            AND p.tweet_id NOT IN (SELECT last_reply_tweet_id FROM candidates WHERE last_reply_tweet_id IS NOT NULL)
            ORDER BY ingested_at LIMIT 500)""", (cutoff,))
    with con:
        con.execute("""DELETE FROM audit_log WHERE id IN (
            SELECT a.id FROM audit_log a WHERE a.sampled_at < ? AND a.kind!='breaker'
            AND NOT EXISTS (SELECT 1 FROM breaker_alerts WHERE event_id=a.id)
            AND EXISTS (SELECT 1 FROM audit_log newer WHERE newer.kind=a.kind AND newer.id>a.id)
            ORDER BY a.sampled_at LIMIT 500)""", (cutoff,))
    # SQLite can reuse the largest plan ID after deletion. Old Telegram buttons must never name a new plan.
    with con:
        con.execute(f"""DELETE FROM command_plans WHERE id IN (
            SELECT id FROM command_plans WHERE status IN ({",".join("?" for _ in FINISHED)})
            AND COALESCE(finished_at, created_at) < ? AND id < (SELECT MAX(id) FROM command_plans)
            ORDER BY id LIMIT 500)""", (*FINISHED, cutoff))
