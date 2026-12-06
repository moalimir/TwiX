"""Refresh voice examples and adapt eligible plays from confirmed outcomes."""
from __future__ import annotations

import os
import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

PERSONA_LEARNED = Path(__file__).resolve().parents[2] / "config" / "prompts" / "persona_learned.md"
PLAYS = ("early_reply_mid_tier", "author_directed_question", "quote_amplify",
         "question_post", "thread", "warm_then_follow")


def strategy_for(action: str, text: str | None) -> str | None:
    question = (text or "").rstrip().endswith("?")
    if action == "reply":
        return "author_directed_question" if question else "early_reply_mid_tier"
    if action == "post":
        return "question_post" if question else None
    return {"quote": "quote_amplify", "thread": "thread",
            "like": "warm_then_follow", "follow": "warm_then_follow"}.get(action)


def measured_content(con: sqlite3.Connection, stage: str = "24h") -> list:
    return con.execute(
        """SELECT q.action_type, q.content, o.likes+o.replies+o.reposts,
                  (strftime('%s',l.executed_at)-strftime('%s',d.posted_at))/60.0
           FROM execution_ledger l
           JOIN action_queue q ON q.executed_tweet_id=l.executed_tweet_id AND q.action_type=l.action_type
           JOIN outcomes o ON o.id=(SELECT MAX(s.id) FROM outcomes s
                WHERE s.executed_tweet_id=l.executed_tweet_id AND s.sample_stage=?)
           LEFT JOIN discovered_posts d ON d.tweet_id=l.target_tweet_id
           WHERE q.status='EXECUTED' AND q.action_type IN ('reply','quote','post')
             AND q.content IS NOT NULL AND o.likes IS NOT NULL AND o.replies IS NOT NULL AND o.reposts IS NOT NULL
           ORDER BY l.executed_at DESC, l.id DESC LIMIT 200""", (stage,),
    ).fetchall()


def top_performers(con: sqlite3.Connection, limit: int = 10, stage: str = "24h") -> list[str]:
    ranked = sorted(measured_content(con, stage), key=lambda row: row[2], reverse=True)
    return list(dict.fromkeys(text for _, text, engagement, _ in ranked if engagement > 0))[:limit]


def refresh_persona(con: sqlite3.Connection, cfg: dict, path: Path = PERSONA_LEARNED,
                    now: datetime | None = None) -> int:
    """Replace learned examples atomically when the configured refresh is due."""
    now = now or datetime.now(timezone.utc)
    options = cfg.get("learning", {})
    previous = con.execute("SELECT MAX(sampled_at) FROM audit_log WHERE kind='persona_refresh'").fetchone()[0]
    due = (now - timedelta(days=options.get("persona_refresh_days", 7))).strftime("%Y-%m-%d %H:%M:%S")
    if previous is not None and previous > due and path.exists():
        return 0
    winners = top_performers(con, options.get("persona_top_n", 10))
    if not winners:
        return 0
    body = "# Learned persona samples\n\n" + "\n\n".join(
        "\n".join(f"> {line}" for line in text.splitlines()) for text in winners
    ) + "\n"
    temporary = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as staged:
            temporary = Path(staged.name)
            staged.write(body)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    with con:
        con.execute("INSERT INTO audit_log (kind,result,sampled_at) VALUES ('persona_refresh',?,?)",
                    (str(len(winners)), now.strftime("%Y-%m-%d %H:%M:%S")))
    return len(winners)


def _mean(values: list[bool]) -> float:
    return sum(values) / len(values)


def _rewards(con: sqlite3.Connection, content: list) -> dict[str, list[bool]]:
    rewards: dict[str, list[bool]] = {}
    for action, text, engagement, _ in content:
        play = strategy_for(action, text)
        if play:
            rewards.setdefault(play, []).append(engagement > 0)
    follows = [bool(result) for (result,) in con.execute(
        """SELECT c.followed_back FROM candidates c WHERE c.followed_back IN (0,1)
           AND datetime(c.followback_checked_at)>=datetime(c.followed_at,'+14 days')
           -- follow-backs to accounts that already followed us would inflate the warm-up reward
           AND (c.follows_us_at IS NULL OR datetime(c.follows_us_at)>datetime(c.followed_at))
           AND EXISTS (SELECT 1 FROM execution_ledger l WHERE l.action_type='follow' AND l.target_user_id=c.user_id)
           ORDER BY c.followback_checked_at DESC LIMIT 200"""
    )]
    if follows:
        rewards["warm_then_follow"] = follows
    return rewards


def strategy_scores(con: sqlite3.Connection) -> dict[str, float]:
    return {name: _mean(results) for name, results in _rewards(con, measured_content(con)).items()}


def allocate(scores: dict[str, float], strategies: list[str], explore: float) -> dict[str, float]:
    if not strategies:
        return {}
    if not 0 <= explore <= 1:
        raise ValueError("Invalid strategy exploration rate")
    base = explore / len(strategies)
    best = max(strategies, key=lambda name: scores.get(name, 0.0))
    return {name: base + ((1 - explore) if name == best else 0.0) for name in strategies}


@dataclass(frozen=True)
class GrowthPolicy:
    scores: dict[str, float]
    reply_share: float
    max_age_minutes: int


def growth_policy(con: sqlite3.Connection, cfg: dict) -> GrowthPolicy | None:
    growth = cfg.get("growth", {})
    if not growth.get("bandit_enabled"):
        return None
    content = measured_content(con)
    rewards = _rewards(con, content)
    if len(content) + len(rewards.get("warm_then_follow", ())) < max(1, growth.get("bandit_min_outcomes", 20)):
        return None

    reply_ratio, post_ratio = growth.get("reply_post_ratio", (70, 30))
    if min(reply_ratio, post_ratio) < 0 or reply_ratio + post_ratio <= 0:
        raise ValueError("Invalid reply/post ratio")
    baseline = reply_ratio / (reply_ratio + post_ratio)
    replies = [total > 0 for action, _, total, _ in content if action in ("reply", "quote")]
    originals = [total > 0 for action, _, total, _ in content if action == "post"]
    share = baseline
    if min(len(replies), len(originals)) >= 3:
        reply_rate, post_rate = _mean(replies), _mean(originals)
        if reply_rate + post_rate:
            share = min(1.0, baseline + 0.15, max(0.0, baseline - 0.15, reply_rate / (reply_rate + post_rate)))

    ceiling = cfg["discovery"]["max_post_age_minutes"]
    midpoint = max(1, ceiling // 2)
    early = [total > 0 for action, _, total, age in content if action == "reply" and age is not None
             and 0 <= age <= midpoint]
    later = [total > 0 for action, _, total, age in content if action == "reply" and age is not None
             and midpoint < age <= ceiling]
    age_limit = midpoint if min(len(early), len(later)) >= 3 and _mean(early) > _mean(later) else ceiling
    return GrowthPolicy({name: _mean(values) for name, values in rewards.items()}, share, age_limit)


def preferred_play(policy: GrowthPolicy, cfg: dict, eligible: set[str | None]) -> str | None:
    growth = cfg.get("growth", {})
    choices = list(dict.fromkeys(name for name in growth.get("strategies", PLAYS)
                                 if name in eligible and name in PLAYS))
    if len(choices) < 2:
        return None
    weights = allocate(policy.scores, choices, growth.get("bandit_explore_rate", 0.15))
    return random.choices(choices, weights=[weights[name] for name in choices])[0]
