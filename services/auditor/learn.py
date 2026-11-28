"""Learning from outcomes: refresh the few-shot persona pool (FR-O5) and allocate
strategy budget with a multi-armed bandit (FR-E9).

top_performers / strategy_scores / allocate are pure db/data functions (tested);
refresh_persona writes a prompt file; pick_strategy adds epsilon-greedy randomness.
"""
from __future__ import annotations

import logging
import random
import sqlite3
from pathlib import Path

log = logging.getLogger("twix.auditor.learn")

PERSONA_LEARNED = Path(__file__).resolve().parents[2] / "config" / "prompts" / "persona_learned.md"


def _eng() -> str:
    return "COALESCE(o.likes,0)+COALESCE(o.replies,0)+COALESCE(o.reposts,0)"


def top_performers(con: sqlite3.Connection, limit: int = 10, stage: str = "24h") -> list[str]:
    rows = con.execute(
        f"""SELECT q.content, {_eng()} AS eng FROM outcomes o
             JOIN action_queue q ON q.executed_tweet_id = o.executed_tweet_id
             WHERE o.sample_stage=? AND q.content IS NOT NULL
             ORDER BY eng DESC LIMIT ?""",
        (stage, limit),
    ).fetchall()
    return [r[0] for r in rows]


def refresh_persona(con: sqlite3.Connection, cfg: dict, path: Path = PERSONA_LEARNED) -> int:
    """Write the top executed performers into the learned few-shot file. Returns count."""
    tops = top_performers(con, cfg.get("learning", {}).get("persona_top_n", 10))
    body = "# Learned persona samples (auto-generated from top performers)\n\n"
    body += "\n\n".join(f"> {t}" for t in tops)
    path.write_text(body)
    return len(tops)


def strategy_scores(con: sqlite3.Connection) -> dict[str, float]:
    rows = con.execute(
        f"""SELECT q.strategy, AVG({_eng()}) FROM outcomes o
             JOIN action_queue q ON q.executed_tweet_id = o.executed_tweet_id
             WHERE q.strategy IS NOT NULL GROUP BY q.strategy"""
    ).fetchall()
    return {s: float(avg or 0.0) for s, avg in rows}


def allocate(scores: dict[str, float], strategies: list[str], explore: float) -> dict[str, float]:
    """Epsilon-greedy weights: the best arm gets (1-explore) plus its equal share."""
    if not strategies:
        return {}
    base = explore / len(strategies)
    best = max(strategies, key=lambda s: scores.get(s, 0.0))
    return {s: base + ((1 - explore) if s == best else 0.0) for s in strategies}


def pick_strategy(con: sqlite3.Connection, cfg: dict) -> str:
    g = cfg.get("growth", {})
    strategies = g.get("strategies") or ["early_reply_mid_tier"]
    if not g.get("bandit_enabled"):
        return strategies[0]
    weights = allocate(strategy_scores(con), strategies, g.get("bandit_explore_rate", 0.15))
    return random.choices(strategies, weights=[weights[s] for s in strategies])[0]
