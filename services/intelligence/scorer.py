"""Pre-draft post scoring: which discovered posts are worth drafting on.

Combines freshness (newer is better within the age cap), engagement velocity, and
domain relevance (overlap with configured search terms). Returns 0-1.
"""
from __future__ import annotations

from datetime import datetime, timezone

from services.intelligence.similarity import jaccard


def _age_minutes(posted_at: str, now: datetime) -> float:
    d = datetime.fromisoformat(posted_at)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (now - d).total_seconds() / 60.0


def score_post(row: dict, cfg: dict, now: datetime | None = None) -> float:
    """0-1 score. Posts older than max_post_age_minutes score 0 (discard)."""
    now = now or datetime.now(timezone.utc)
    max_age = cfg["discovery"]["max_post_age_minutes"]
    age = _age_minutes(row["posted_at"], now)
    if not 0 <= age <= max_age:
        return 0.0

    freshness = 1.0 - (age / max_age)                       # 1 at post time, 0 at the cap
    velocity = min((row.get("velocity") or 0.0) / 10.0, 1.0)  # ~10 eng/min saturates
    terms = " ".join(cfg["discovery"].get("search_terms", []))
    relevance = jaccard(row.get("text") or "", terms)

    return round(0.5 * freshness + 0.3 * velocity + 0.2 * relevance, 3)
