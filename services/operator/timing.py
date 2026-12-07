"""Local scheduling rules over UTC queue and outcome records."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from services.operator.queue_ops import parse_queue_time


def local_time(instant: datetime, cfg: dict) -> datetime:
    zone = cfg.get("mode", {}).get("timezone")
    return instant.astimezone(ZoneInfo(zone)) if zone else instant.astimezone()


def validate_waking_hours(hours):
    if not isinstance(hours, (list, tuple)) or len(hours) != 2 or any(type(h) is not int for h in hours):
        raise ValueError("waking hours require two whole hours")
    start, end = hours
    if not 0 <= start <= 23 or not 0 <= end <= 24:
        raise ValueError("start must be 0–23 and end must be 0–24")
    return start, end


def waking_hour(hour: int, cfg: dict) -> bool:
    start, end = validate_waking_hours(cfg.get("mode", {}).get("waking_hours", (0, 24)))
    return start == end or (start <= hour < end if start < end else hour >= start or hour < end)


def effective_mode(con, now: datetime, cfg: dict) -> str:
    mode, stamp = con.execute(
        "SELECT mode, COALESCE(last_human_interaction_at, updated_at) FROM system_state WHERE id=1"
    ).fetchone()
    if mode == "ACTIVE" and stamp and now - parse_queue_time(stamp) >= timedelta(
        hours=cfg.get("mode", {}).get("away_after_hours", 24)
    ):
        return "AWAY"
    return mode


def evergreen(row: dict) -> bool:
    return row["action_type"] == "post" and row["source"] == "manual" and row["scheduled_for"] is None


def audience_hour(con, cfg: dict) -> int | None:
    if not cfg["execution"].get("golden_hour"):
        return None
    by_hour: dict[int, list[int]] = {}
    for timestamp, total in con.execute(
        """SELECT l.executed_at, COALESCE(o.likes,0)+COALESCE(o.replies,0)+COALESCE(o.reposts,0)
           FROM outcomes o JOIN execution_ledger l ON l.executed_tweet_id=o.executed_tweet_id
           WHERE o.sample_stage='1h' AND l.action_type='post'
           ORDER BY l.executed_at DESC, o.id DESC LIMIT 100"""
    ):
        hour = local_time(parse_queue_time(timestamp), cfg).hour
        if waking_hour(hour, cfg):
            by_hour.setdefault(hour, []).append(total)
    if any(any(samples) for samples in by_hour.values()):
        return max(by_hour, key=lambda hour: (sum(by_hour[hour]) / len(by_hour[hour]), len(by_hour[hour])))
    return None


def veto_deadline(release: str, created: str, delivered: str | None = None) -> datetime:
    deadline = parse_queue_time(release)
    if delivered is None:
        return deadline
    window = max(timedelta(), deadline - parse_queue_time(created))
    return max(deadline, parse_queue_time(delivered) + window)
