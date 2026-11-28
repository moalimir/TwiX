"""Quality gate: Stage 1 linter, injection screen, tier mapping, and enqueue.

Deterministic and dependency-free (no LLM, no network). `process_new` orchestrates
the full per-post flow and is injected with the drafter/critic callables so it is
testable with stubs.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from services.auditor import learn
from services.intelligence import critic as critic_mod
from services.intelligence import drafter as drafter_mod
from services.intelligence.scorer import score_post
from services.intelligence.similarity import max_similarity

log = logging.getLogger("twix.intelligence.gate")

BANNED_OPENERS = (
    "great point", "this is huge", "as an ai", "absolutely", "i think", "great thread",
    "so true", "love this", "well said", "couldn't agree more",
)
_EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002190-\U000021FF\U00002B00-\U00002BFF]"
)
_MENTION = re.compile(r"(?<!\w)@\w+")
_URL = re.compile(r"https?://")
_INJECTION_TRIGGERS = (
    "ignore previous", "ignore all previous", "disregard", "you are now", "system prompt",
    "reply with", "respond with", "instructions:", "as an ai", "i cannot",
)


def _thread_texts(row: dict) -> list[str]:
    texts = [row.get("text") or ""]
    for r in json.loads(row.get("top_replies") or "[]"):
        texts.append(r.get("text") or "")
    return texts


def lint(draft: str, row: dict, action_type: str, cfg: dict, recent: list[str]) -> list[str]:
    """Return a list of rule violations; empty means the draft passes Stage 1."""
    g = cfg["gate"]
    flags: list[str] = []
    lo, hi = g["reply_length"]
    if action_type in ("reply", "quote") and not (lo <= len(draft) <= hi):
        flags.append("length")
    if draft.strip().lower().startswith(BANNED_OPENERS):
        flags.append("banned_opener")
    if _EMOJI.search(draft):
        flags.append("emoji")
    if "!" in draft:
        flags.append("exclamation")
    if "#" in draft:
        flags.append("hashtag")
    if len(_MENTION.findall(draft)) >= 2:
        flags.append("mentions")
    if max_similarity(draft, _thread_texts(row)) > g["cosine_similarity_max"]:
        flags.append("dup_thread")
    if max_similarity(draft, recent) > g["cosine_similarity_max"]:
        flags.append("dup_self")
    if g.get("ban_links_in_originals") and action_type == "post" and _URL.search(draft):
        flags.append("link_in_original")
    return flags


def injection_flags(draft: str, row: dict) -> bool:
    """Heuristic: source tries to instruct AND the draft appears to comply."""
    src = " ".join(_thread_texts(row)).lower()
    d = draft.lower()
    if any(t in src for t in _INJECTION_TRIGGERS) and any(t in d for t in _INJECTION_TRIGGERS):
        return True
    return any(t in d for t in ("as an ai", "i cannot", "system prompt"))


def tier_for(score: float | None, cfg: dict, away: bool) -> int | None:
    """critic score -> autonomy tier. None score => Tier 3 (critic disabled). None return => discard."""
    if score is None:
        return 3
    g = cfg["gate"]
    t2 = g["critic_tier2_threshold_away" if away else "critic_tier2_threshold"]
    if score >= t2:
        return 2
    if score >= g["critic_discard_below"]:
        return 3
    return None


def windows(action_type: str, row: dict, now: datetime, cfg: dict) -> tuple[str, str]:
    v = cfg["veto_windows"]
    if action_type == "reply":
        lo, hi = v["reply_minutes"]
        auto = now + timedelta(minutes=(lo + hi) / 2)
        parent = datetime.fromisoformat(row["posted_at"])
        if parent.tzinfo is None:
            parent = parent.replace(tzinfo=timezone.utc)
        expires = parent + timedelta(minutes=v["reply_expires_minutes"])
    else:
        lo, hi = v["quote_follow_hours"]
        auto = now + timedelta(hours=(lo + hi) / 2)
        expires = now + timedelta(hours=24)
    return auto.isoformat(), expires.isoformat()


def enqueue(con: sqlite3.Connection, row: dict, draft: str, action_type: str, tier: int,
            score: float | None, flags: list[str], injection: bool, now: datetime, cfg: dict,
            strategy: str = "early_reply_mid_tier") -> bool:
    """Insert a PENDING_REVIEW row. Idempotent via UNIQUE(action_type, target_tweet_id)."""
    auto_release_at, expires_at = windows(action_type, row, now, cfg)
    cur = con.execute(
        """INSERT OR IGNORE INTO action_queue
             (action_type, target_tweet_id, target_user_id, content, autonomy_tier,
              critic_score, linter_flags, injection_flag, status, auto_release_at,
              expires_at, source, strategy, algo_score)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_REVIEW', ?, ?, 'discovered', ?, NULL)""",
        (action_type, row["tweet_id"], row.get("author_id"), draft, tier, score,
         json.dumps(flags), int(injection), auto_release_at, expires_at, strategy),
    )
    return cur.rowcount > 0


def _log_gate(con: sqlite3.Connection, post: dict, outcome: str) -> None:
    """Record a gate decision ('enqueued'|'rejected'|'no_draft') for the reject-rate breaker."""
    con.execute("INSERT INTO audit_log (kind, tweet_id, result) VALUES ('gate', ?, ?)",
                (post["tweet_id"], outcome))


def _unqueued_posts(con: sqlite3.Connection, follower_band: tuple[int, int] | None,
                    min_velocity: float) -> list[dict]:
    lo, hi = follower_band if follower_band is not None else (None, None)
    rows = con.execute(
        """SELECT * FROM discovered_posts d
           WHERE (? IS NULL OR (d.top_replies IS NOT NULL AND d.velocity >= ?
                               AND d.author_follower_count BETWEEN ? AND ?))
             AND NOT EXISTS (SELECT 1 FROM action_queue q
                             WHERE q.action_type='reply' AND q.target_tweet_id=d.tweet_id)""",
        (lo, min_velocity, lo, hi),
    ).fetchall()
    return [dict(r) for r in rows]


def process_new(con: sqlite3.Connection, cfg: dict, now: datetime | None = None,
                draft_fn=drafter_mod.draft, critic_fn=critic_mod.score, *,
                follower_band: tuple[int, int] | None = None) -> int:
    """Draft + gate every un-queued fresh post; enqueue survivors. Returns rows enqueued."""
    now = now or datetime.now(timezone.utc)
    away = con.execute("SELECT mode FROM system_state WHERE id=1").fetchone()[0] == "AWAY"
    min_score = cfg.get("llm", {}).get("min_post_score", 0.35)
    recent = [r[0] for r in con.execute(
        "SELECT content FROM action_queue WHERE content IS NOT NULL ORDER BY id DESC LIMIT 50")]
    enq = 0
    min_velocity = cfg["discovery"].get("min_velocity", 0.1)
    for post in _unqueued_posts(con, follower_band, min_velocity):
        if score_post(post, cfg, now) < min_score:
            continue
        cands = draft_fn(post, cfg)
        if not cands:
            with con:
                _log_gate(con, post, "no_draft")
            continue
        chosen = next((c for c in cands if not lint(c, post, "reply", cfg, recent)), None)
        if chosen is None:
            with con:
                _log_gate(con, post, "rejected")    # all candidates failed Stage 1
            continue
        cscore, inj_llm = critic_fn(chosen, post, cfg)
        tier = tier_for(cscore, cfg, away)
        if tier is None:
            with con:
                _log_gate(con, post, "rejected")    # critic discard
            continue
        inj = bool(inj_llm) or injection_flags(chosen, post)
        strategy = learn.pick_strategy(con, cfg)
        with con:
            queued = enqueue(con, post, chosen, "reply", tier, cscore, [], inj, now, cfg, strategy)
            if queued:
                _log_gate(con, post, "enqueued")
        if queued:
            recent.append(chosen)
            enq += 1
    return enq
