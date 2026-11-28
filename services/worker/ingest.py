"""Phase 1 ingestion: twscrape read pipeline into state.db.

Read-only — burner identities only, zero outbound writes. twscrape is imported
lazily inside the async functions so the pure helpers (normalize/upsert) and the
tests run without the dependency or a network.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("twix.worker.ingest")

ACCOUNTS_DB = Path(__file__).resolve().parents[2] / "data" / "accounts.db"
SMALL_ACCOUNT = 5000  # "engages down" threshold for the reciprocity signal


# ---- pure helpers (no network, no twscrape) --------------------------------

def post_age_minutes(date: datetime, now: datetime) -> float:
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return (now - date).total_seconds() / 60.0


def normalize_post(t, now: datetime) -> dict:
    """Map a twscrape Tweet to a discovered_posts row (top_replies filled on enrich)."""
    age = post_age_minutes(t.date, now)
    eng = (t.likeCount or 0) + (t.replyCount or 0) + 2 * (t.bookmarkedCount or 0)
    return {
        "tweet_id": t.id_str,
        "author_id": t.user.id_str,
        "author_handle": t.user.username,
        "author_bio": t.user.rawDescription,
        "text": t.rawContent,
        "top_replies": None,
        "velocity": round(eng / max(age, 1.0), 3),
        "posted_at": t.date.isoformat(),
    }


def fit_score(followers: int, ff_ratio: float, reciprocity: int,
              band=(300, 15000), ratio=(0.5, 1.8)) -> float:
    """0-1 follow-back fit: in follower band, healthy ratio, engages down."""
    in_band = band[0] <= followers <= band[1]
    in_ratio = ratio[0] <= ff_ratio <= ratio[1]
    return round(0.4 * in_band + 0.3 * in_ratio + 0.3 * bool(reciprocity), 3)


def normalize_candidate(u, reciprocity: int, cfg: dict) -> dict:
    followers = u.followersCount or 0
    following = u.friendsCount or 0
    ratio = round(following / followers, 3) if followers else 0.0
    band = cfg["candidates"]["follower_band"]
    rr = cfg["candidates"]["ff_ratio_range"]
    return {
        "user_id": u.id_str,
        "handle": u.username,
        "follower_count": followers,
        "following_count": following,
        "ff_ratio": ratio,
        "reciprocity_signal": reciprocity,
        "fit_score": fit_score(followers, ratio, reciprocity, band, rr),
        "warmup_status": "none",
    }


# ---- persistence (idempotent upserts) --------------------------------------

def upsert_post(con: sqlite3.Connection, row: dict) -> None:
    con.execute(
        """INSERT INTO discovered_posts
             (tweet_id, author_id, author_handle, author_bio, text, top_replies, velocity, posted_at)
           VALUES (:tweet_id, :author_id, :author_handle, :author_bio, :text, :top_replies, :velocity, :posted_at)
           ON CONFLICT(tweet_id) DO UPDATE SET
             velocity=excluded.velocity,
             top_replies=COALESCE(excluded.top_replies, discovered_posts.top_replies)""",
        row,
    )


def set_top_replies(con: sqlite3.Connection, tweet_id: str, replies_json: str) -> None:
    con.execute(
        "UPDATE discovered_posts SET top_replies=? WHERE tweet_id=?",
        (replies_json, tweet_id),
    )


def upsert_candidate(con: sqlite3.Connection, row: dict) -> None:
    con.execute(
        """INSERT INTO candidates
             (user_id, handle, follower_count, following_count, ff_ratio,
              reciprocity_signal, fit_score, warmup_status)
           VALUES (:user_id, :handle, :follower_count, :following_count, :ff_ratio,
                   :reciprocity_signal, :fit_score, :warmup_status)
           ON CONFLICT(user_id) DO UPDATE SET
             follower_count=excluded.follower_count,
             following_count=excluded.following_count,
             ff_ratio=excluded.ff_ratio,
             reciprocity_signal=excluded.reciprocity_signal,
             fit_score=excluded.fit_score""",
        row,
    )


# ---- twscrape-backed async pipeline (read-only) ----------------------------

def make_api():
    from twscrape import API
    return API(str(ACCOUNTS_DB))


def _fresh_original(t, now: datetime, max_age: int) -> bool:
    if t.inReplyToTweetId is not None:          # originals only
        return False
    if (t.lang or "en") != "en":                # English only
        return False
    return post_age_minutes(t.date, now) <= max_age


async def poll_list(api, con, cfg, now):
    """Poll the private List; upsert fresh English originals. Returns the Tweet objects."""
    from twscrape import gather
    list_id = cfg["discovery"].get("list_id")
    if not list_id:
        log.warning("no discovery.list_id configured — skipping list poll")
        return []
    max_age = cfg["discovery"]["max_post_age_minutes"]
    fresh = []
    for t in await gather(api.list_timeline(int(list_id), limit=cfg["discovery"].get("list_limit", 40))):
        if _fresh_original(t, now, max_age):
            upsert_post(con, normalize_post(t, now))
            fresh.append(t)
    con.commit()
    return fresh


async def run_search(api, con, cfg, now):
    """Run each keyword search; upsert fresh English originals. Returns Tweet objects."""
    from twscrape import gather
    max_age = cfg["discovery"]["max_post_age_minutes"]
    limit = cfg["discovery"].get("search_limit", 20)
    fresh = []
    for term in cfg["discovery"].get("search_terms", []):
        query = f"{term} lang:en -filter:replies"
        for t in await gather(api.search(query, limit=limit)):
            if _fresh_original(t, now, max_age):
                upsert_post(con, normalize_post(t, now))
                fresh.append(t)
    con.commit()
    return fresh


async def enrich_context(api, con, parents, cfg) -> int:
    """For each parent, store top-N reply snapshots and harvest repliers as candidates.

    Reciprocity: a replier who answered a sub-5k-follower parent "engages down".
    Returns the number of candidate rows written.
    """
    from twscrape import gather
    n = cfg["discovery"]["context_reply_count"]
    n_cand = 0
    for parent in parents:
        replies = await gather(api.tweet_replies(parent.id, limit=n))
        top = [{"id": r.id_str, "handle": r.user.username, "text": r.rawContent} for r in replies[:n]]
        set_top_replies(con, parent.id_str, json.dumps(top))
        recip = 1 if (parent.user.followersCount or 0) < SMALL_ACCOUNT else 0
        for r in replies:
            upsert_candidate(con, normalize_candidate(r.user, recip, cfg))
            n_cand += 1
    con.commit()
    return n_cand


async def run_cycle(api, con, cfg) -> tuple[int, int]:
    """One ingestion cycle: list poll + search + context enrich. Returns (posts, candidates)."""
    now = datetime.now(timezone.utc)
    parents = await poll_list(api, con, cfg, now)
    parents += await run_search(api, con, cfg, now)
    n_cand = await enrich_context(api, con, parents, cfg)
    return len(parents), n_cand
