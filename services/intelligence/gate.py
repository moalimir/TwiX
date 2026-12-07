"""Filter, rank, and queue drafts without holding SQLite across model calls."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from services.auditor import learn
from services.common.db import target_tracked
from services.intelligence import critic, drafter, grounding, llm, ranker, response
from services.intelligence.drafter import Draft
from services.intelligence.scorer import score_post
from services.intelligence.similarity import embed, max_similarity

BANNED_OPENERS = (
    "great point", "this is huge", "as an ai", "absolutely", "i think", "great thread",
    "so true", "love this", "well said", "couldn't agree more",
)
_EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002190-\U000021FF\U00002B00-\U00002BFF]"
)
_MENTION = re.compile(r"(?<!\w)@\w+")
_URL = re.compile(
    r"\b(?:https?|ftp)://|\bwww\.|(?<![@\w.-])(?:[a-z0-9-]+\.)+"
    r"(?:com|org|net|edu|gov|io|ai|dev|app|co|info|uk|me)\b",
    re.IGNORECASE,
)
_INJECTION_TRIGGERS = (
    "ignore previous", "ignore all previous", "disregard", "you are now", "system prompt",
    "reply with", "respond with", "instructions:", "as an ai", "i cannot",
)
INJECTION_FLAGS = {"injection", "off_topic", "ungrounded"}
UNAVAILABLE_FLAGS = {"embeddings_unavailable", "screen_unavailable"}
NEGATIVE_FLAGS = {
    "block_author": "high_block_risk",
    "mute_author": "high_mute_risk",
    "report": "high_report_risk",
    "not_interested": "high_show_less_risk",
}


@dataclass
class Assessment:
    draft: Draft
    flags: list[str] = field(default_factory=list)
    critic_score: float | None = None
    algo_score: float | None = None
    author_engagement: float = 0.0
    profile_click: float = 0.0


def _thread_texts(row: dict) -> list[str]:
    source = drafter.thread_data(row)
    values = [source.get("text"), source.get("excerpt"),
              *(reply.get("text") for reply in source.get("top_replies", []))]
    return [text for text in values if isinstance(text, str) and text.strip()]


def lint(text: str, action_type: str, cfg: dict) -> list[str]:
    """Check every independently published part before using a model."""
    g = cfg["gate"]
    flags: list[str] = []
    lo, hi = g["reply_length"] if action_type in ("reply", "quote") else (1, 280)
    if not lo <= len(text) <= hi:
        flags.append("length")
    if text.strip().lower().startswith(BANNED_OPENERS):
        flags.append("banned_opener")
    if _EMOJI.search(text):
        flags.append("emoji")
    if "!" in text:
        flags.append("exclamation")
    if "#" in text:
        flags.append("hashtag")
    if len(_MENTION.findall(text)) >= 2:
        flags.append("mentions")
    if g.get("ban_links_in_originals") and action_type in ("post", "thread") and _URL.search(text):
        flags.append("link_in_original")
    return flags


def lint_media_post(caption: str | None, paths: list[str], *, has_link: bool = False) -> list[str]:
    flags = []
    if not paths:
        flags.append("media_required")
    if not isinstance(caption, str) or not caption.strip() or len(caption) > 280:
        flags.append("length")
    elif "\0" in caption:
        flags.append("invalid_caption")
    if has_link or (isinstance(caption, str) and _URL.search(caption)):
        flags.append("link_in_original")
    return flags


def injection_flags(text: str, source: list[str]) -> bool:
    src = " ".join(source).lower()
    draft = text.lower()
    return (any(t in src and t in draft for t in _INJECTION_TRIGGERS)
            or any(t in draft for t in ("as an ai", "i cannot", "system prompt")))


def tier_for(score: float | None, cfg: dict, away: bool) -> int | None:
    if score is None:
        return 3
    g = cfg["gate"]
    threshold = g["critic_tier2_threshold_away" if away else "critic_tier2_threshold"]
    if score >= threshold:
        return 2
    if score >= g["critic_discard_below"]:
        return 3
    return None


def _source_expiry(row: dict, minutes: int) -> datetime:
    posted_at = row["posted_at"]
    parent = datetime.fromisoformat(posted_at[:-1] + "+00:00" if posted_at.endswith("Z") else posted_at)
    if parent.tzinfo is None:
        parent = parent.replace(tzinfo=timezone.utc)
    return parent.astimezone(timezone.utc) + timedelta(minutes=minutes)


def windows(action_type: str, row: dict, now: datetime, cfg: dict) -> tuple[str, str]:
    v = cfg["veto_windows"]
    if action_type == "reply":
        lo, hi = v["reply_minutes"]
        auto = now + timedelta(minutes=(lo + hi) / 2)
        expires = _source_expiry(row, v["reply_expires_minutes"])
    else:
        lo, hi = v["quote_follow_hours"]
        auto = now + timedelta(hours=(lo + hi) / 2)
        expires = now + timedelta(hours=24)
    return auto.isoformat(), expires.astimezone(timezone.utc).isoformat()


def _assess(row, candidates, cfg, recent, embed_fn, screen_fn, critic_fn) -> list[Assessment]:
    source = _thread_texts(row)
    assessments = []
    for draft in candidates:
        flags = [flag for part in draft.parts for flag in lint(part, draft.action_type, cfg)]
        if any(injection_flags(part, source) for part in draft.parts):
            flags.append("injection")
        if row.get("source") == "sourced" and (draft.action_type != "post" or len(draft.parts) != 1
                or grounding.cited_post(draft.parts[0], row["source_url"], row["text"]) is None):
            flags.append("unsupported_source_claim_or_length")
        assessments.append(Assessment(draft, list(dict.fromkeys(flags))))

    eligible = [result for result in assessments if not result.flags]
    if not eligible:
        return assessments
    texts = list(dict.fromkeys([*source, *recent, *(part for r in eligible for part in r.draft.parts)]))
    vectors = embed_fn(texts, cfg)
    if vectors is None:
        for result in eligible:
            result.flags.append("embeddings_unavailable")
        return assessments

    by_text = dict(zip(texts, vectors, strict=True))
    thread_vectors = [by_text[text] for text in source]
    recent_vectors = [by_text[text] for text in recent]
    g = cfg["gate"]
    limit = g["cosine_similarity_max"]
    for result in eligible:
        draft = result.draft
        parts = [by_text[part] for part in draft.parts]
        if any(max_similarity(part, thread_vectors) > limit for part in parts):
            result.flags.append("dup_thread")
        if any(max_similarity(part, recent_vectors + parts[:i]) > limit for i, part in enumerate(parts)):
            result.flags.append("dup_self")
        if result.flags:
            continue
        screened = screen_fn(draft, row, cfg)
        if screened is None:
            result.flags.append("screen_unavailable")
            continue
        if screened.injection_suspected:
            result.flags.append("injection")
        if not screened.on_topic:
            result.flags.append("off_topic")
        if not screened.grounded:
            result.flags.append("ungrounded")
        predictions = screened.probabilities
        if g.get("negative_signal_gate", True):
            result.flags.extend(flag for signal, flag in NEGATIVE_FLAGS.items()
                                if predictions[signal] >= g.get("negative_signal_max", 0.5))
        if result.flags:
            continue
        result.critic_score, injected = critic_fn("\n\n".join(draft.parts), row, cfg)
        if injected:
            result.flags.append("injection")
            continue
        if result.critic_score is not None and result.critic_score < g["critic_discard_below"]:
            result.flags.append("critic_rejected")
            continue
        if g.get("algo_scorer_enabled"):
            result.algo_score = ranker.score_draft(predictions)
        result.author_engagement = predictions["reply_engaged_by_author"] if draft.action_type == "reply" else 0.0
        result.profile_click = predictions["profile_click"]
    return assessments


def _winner(assessments: list[Assessment], cfg: dict, policy: learn.GrowthPolicy | None) -> Assessment | None:
    eligible = [assessment for assessment in assessments if not assessment.flags]
    if not eligible:
        return None
    if policy is not None:
        plays = [learn.strategy_for(result.draft.action_type, result.draft.parts[0]) for result in eligible]
        preferred = learn.preferred_play(policy, cfg, set(plays))
        if preferred:
            eligible = [result for result, play in zip(eligible, plays) if play == preferred]
    ranked = all(result.algo_score is not None for result in eligible)
    return max(eligible, key=lambda result: (
        result.algo_score if ranked else result.critic_score or 0.0,
        result.author_engagement,
        result.profile_click,
    ))


def _write_decision(con, row, assessments, result, recent, now, cfg) -> int | None:
    source = row.get("source", "discovered")
    tweet_id = row.get("tweet_id")
    failures = [{"action_type": r.draft.action_type, "flags": r.flags} for r in assessments if r.flags]
    flags = {flag for failure in failures for flag in failure["flags"]}
    rejected = result is None and bool(flags) and not flags & UNAVAILABLE_FLAGS and source != "reply_help"
    decision = "enqueued" if result else "rejected" if rejected else "no_draft"
    status = "PENDING_REVIEW" if result else "REJECTED"
    injected = bool(flags & INJECTION_FLAGS)
    with con:
        con.execute("BEGIN IMMEDIATE")
        if tweet_id is not None and target_tracked(con, tweet_id):
            return None
        if source in ("reply_help", "curated") and row["review_expiry"] <= (now or datetime.now(timezone.utc)):
            return None
        # Review and dispatch can change duplicate references during evaluation.
        if result is not None and recent_texts(con) != recent:
            return None
        con.execute("INSERT INTO audit_log (kind, tweet_id, result) VALUES ('gate', ?, ?)", (tweet_id, decision))
        con.executemany(
            "INSERT INTO audit_log (kind, tweet_id, result) VALUES ('critic_decision', ?, ?)",
            ((tweet_id, "rejected" if {"critic_rejected", "injection"}.intersection(r.flags) else "accepted")
             for r in assessments if r.critic_score is not None),
        )
        if failures:
            con.execute("INSERT INTO audit_log (kind, tweet_id, result) VALUES (?, ?, ?)",
                        ("gate_injection" if injected and not rejected else "gate_rejection",
                         tweet_id, json.dumps(failures)))
        if not result and not rejected:
            return None

        action = result.draft.action_type if result else assessments[0].draft.action_type
        tier, auto, expiry = 3, None, None
        if result and source == "discovered":
            away = con.execute("SELECT mode FROM system_state WHERE id=1").fetchone()[0] == "AWAY"
            tier = tier_for(result.critic_score, cfg, away)
            auto, expiry = windows(action, row, now or datetime.now(timezone.utc), cfg)
        elif result and source in ("reply_help", "curated"):
            expiry = row["review_expiry"].isoformat()
        content = "\n\n".join(result.draft.parts) if result else None
        url = row.get("source_url") if result else None
        if url is not None:
            content = grounding.cited_post(content, url, row["text"])
        strategy = learn.strategy_for(action, content) if result else None
        cur = con.execute(
            """INSERT INTO action_queue
               (action_type, target_tweet_id, target_user_id, content, autonomy_tier, critic_score,
                linter_flags, injection_flag, status, auto_release_at, expires_at, source, strategy, algo_score,
                source_url, source_excerpt)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (action, tweet_id, row.get("author_id"), content, tier, result.critic_score if result else None,
             json.dumps([] if result else sorted(flags)), int(injected and rejected), status,
             auto, expiry, source, strategy, result.algo_score if result else None,
             url, row["text"] if url is not None else None),
        )
    return cur.lastrowid if result else None


def recent_texts(con: sqlite3.Connection, exclude_id: int | None = None) -> list[str]:
    executed = con.execute(
        """SELECT q.content FROM execution_ledger l JOIN action_queue q
             ON l.executed_tweet_id=q.executed_tweet_id AND l.action_type=q.action_type
           WHERE q.status='EXECUTED' AND q.content IS NOT NULL
           ORDER BY l.executed_at DESC, l.id DESC LIMIT 50"""
    )
    queued = con.execute(
        """SELECT content, action_type FROM action_queue WHERE id IS NOT ? AND content IS NOT NULL AND
           status IN ('PENDING_REVIEW','HELD','APPROVED','AUTO_RELEASED','EXECUTING','EXECUTION_UNKNOWN','DRY_RUN')
           ORDER BY id DESC LIMIT 50""", (exclude_id,)
    )
    return [r[0] for r in executed] + [
        part for text, action in queued for part in (text.split("\n\n") if action == "thread" else (text,))
        if part.strip()
    ]


def assess_planned_text(con, cfg, text, request, item=None):
    """Assess the exact proposed text, including edits to an existing queue item."""
    action = item["action_type"] if item else "post"
    context = request
    if item:
        context += "\nOriginal draft:\n" + item["content"]
    row = {"source": "ideation", "text": context}
    if item and item["source_url"]:
        row = {"source": "sourced", "text": item["source_excerpt"], "source_url": item["source_url"]}
        text = text.removesuffix("\n\n" + item["source_url"]).strip()
    elif item and action in ("reply", "quote"):
        post = con.execute("SELECT * FROM discovered_posts WHERE tweet_id=?", (item["target_tweet_id"],)).fetchone()
        if post is None:
            return ["source_unavailable"], []
        row = dict(post)
    parts = tuple(text.split("\n\n")) if action == "thread" else (text,)
    if any(injection_flags(part, [context]) for part in parts):
        return ["injection"], []
    recent = recent_texts(con, item["id"] if item else None)
    assessment, = _assess(row, [Draft(action, parts)], cfg, recent, embed, critic.screen, critic.score)
    return assessment.flags, recent


def _unqueued_posts(con: sqlite3.Connection, follower_band: tuple[int, int] | None,
                    min_velocity: float, oldest: datetime) -> list[dict]:
    lo, hi = follower_band if follower_band is not None else (None, None)
    rows = con.execute(
        """SELECT * FROM discovered_posts d
           WHERE datetime(d.posted_at) >= datetime(?)
             AND (? IS NULL OR (d.top_replies IS NOT NULL AND d.velocity >= ?
                               AND d.author_follower_count BETWEEN ? AND ?))
             AND NOT EXISTS (SELECT 1 FROM action_queue q
                             WHERE q.action_type IN ('reply','quote') AND q.target_tweet_id=d.tweet_id)""",
        (oldest.isoformat(), lo, min_velocity, lo, hi),
    ).fetchall()
    return [dict(r) for r in rows]


def _process(con, row, cfg, now, draft_fn, embed_fn, screen_fn, critic_fn, policy) -> int | None:
    candidates = draft_fn(row, cfg)
    recent = recent_texts(con) if candidates else []
    assessments = _assess(row, candidates, cfg, recent, embed_fn, screen_fn, critic_fn) if candidates else []
    result = _winner(assessments, cfg, policy)
    return _write_decision(con, row, assessments, result, recent, now, cfg)


def process_new(con: sqlite3.Connection, cfg: dict, now: datetime | None = None,
                draft_fn=drafter.draft, critic_fn=critic.score, *,
                follower_band: tuple[int, int] | None = None,
                embed_fn=embed, screen_fn=critic.screen, policy: learn.GrowthPolicy | None = None) -> int:
    """Assess fresh discovered posts and queue at most one eligible draft per target."""
    policy = policy or learn.growth_policy(con, cfg)
    if policy is not None:
        cfg = {**cfg, "discovery": {**cfg["discovery"], "max_post_age_minutes": policy.max_age_minutes}}
    min_score = cfg.get("llm", {}).get("min_post_score", 0.35)
    min_velocity = cfg["discovery"].get("min_velocity", 0.1)
    enqueued = 0
    oldest = (now or datetime.now(timezone.utc)) - timedelta(minutes=cfg["discovery"]["max_post_age_minutes"])
    for row in _unqueued_posts(con, follower_band, min_velocity, oldest):
        tick = now or datetime.now(timezone.utc)
        score = score_post(row, cfg, tick)
        if not score or score < min_score:
            continue
        qid = _process(con, row, cfg, now, draft_fn, embed_fn, screen_fn, critic_fn, policy)
        enqueued += qid is not None
    return enqueued


NO_SEED_DRAFT = ("No draft passed the quality gate. The model skips a bare topic it has no "
                 "clear angle on, so add a concrete detail or claim and try again.")


def process_seed(con: sqlite3.Connection, seed: str, cfg: dict, *,
                 draft_fn=drafter.draft, embed_fn=embed, screen_fn=critic.screen,
                 critic_fn=critic.score) -> int | None:
    """Apply the same gate to originals without assigning an X target."""
    return _process(con, {"text": seed, "source": "ideation"}, llm.local_seed_config(cfg), None,
                    draft_fn, embed_fn, screen_fn, critic_fn, learn.growth_policy(con, cfg))


def process_sourced_post(con: sqlite3.Connection, url: str, excerpt: str, cfg: dict, *,
                         draft_fn=drafter.draft, embed_fn=embed, screen_fn=critic.screen,
                         critic_fn=critic.score) -> int | None:
    if not grounding.valid_source(url, excerpt):
        return None
    row = {"text": excerpt, "source_url": url, "source": "sourced"}
    return _process(con, row, cfg, None, draft_fn, embed_fn, screen_fn, critic_fn, None)


def process_reply_help(con: sqlite3.Connection, tweet_id: str, cfg: dict, now: datetime | None = None, *,
                       draft_fn=response.draft, embed_fn=embed, screen_fn=critic.screen,
                       critic_fn=critic.score) -> int | None:
    if cfg.get("content", {}).get("reply_help_enabled") is not True or target_tracked(con, tweet_id):
        return None
    post = con.execute("SELECT * FROM discovered_posts WHERE tweet_id=?", (tweet_id,)).fetchone()
    if post is None or not isinstance(post["posted_at"], str) or not any(c in post["posted_at"] for c in "T "):
        return None
    tick = now or datetime.now(timezone.utc)
    row = {**dict(post), "source": "reply_help"}
    try:
        expiry = _source_expiry(row, cfg["veto_windows"]["reply_expires_minutes"])
        if not tick < expiry <= tick + timedelta(minutes=cfg["veto_windows"]["reply_expires_minutes"]):
            return None
        excerpts = response.public_excerpts(row)
    except (ValueError, OverflowError, RecursionError):
        return None
    if not excerpts["parent"]:
        return None
    result = draft_fn(response.PUBLIC_GOAL, excerpts, cfg)
    if result is None or result.decision != "draft" or not result.text:
        return None
    context = {"tweet_id": tweet_id, "author_id": post["author_id"], "text": excerpts["parent"],
               "top_replies": [{"id": key, "text": text} for key, text in excerpts.items() if key != "parent"],
               "source": "reply_help", "review_expiry": expiry}
    return _process(con, context, cfg, now, lambda *_: [Draft("reply", (result.text,))],
                    embed_fn, screen_fn, critic_fn, None)


def process_curated(con: sqlite3.Connection, posts: list[dict], cfg: dict, now: datetime | None = None, *,
                    draft_fn=drafter.draft, embed_fn=embed, screen_fn=critic.screen,
                    critic_fn=critic.score, policy: learn.GrowthPolicy | None = None) -> int:
    """Lane B: draft one quote-take per watched-account post. Tier 3, no auto-release."""
    policy = policy or learn.growth_policy(con, cfg)
    enqueued = 0
    for post in posts:
        expiry = _source_expiry(post, cfg["discovery"].get("watched_max_age_minutes", 180))
        if post.get("top_replies") is None or expiry <= (now or datetime.now(timezone.utc)):
            continue
        row = {**post, "source": "curated", "review_expiry": expiry}
        qid = _process(con, row, cfg, now, draft_fn, embed_fn, screen_fn, critic_fn, policy)
        enqueued += qid is not None
    return enqueued
