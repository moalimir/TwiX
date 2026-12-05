"""Phase 1 ingestion: twscrape read pipeline into state.db.

Read-only — burner identities only, zero outbound writes. twscrape is imported
lazily by make_api so the pipeline can be tested with an injected API.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from asyncio import TimeoutError as AsyncTimeoutError
from datetime import datetime, timedelta, timezone
from pathlib import Path

from services.common.db import target_tracked
from services.operator.queue_ops import enqueue_reaction

log = logging.getLogger("twix.worker.ingest")

ACCOUNTS_DB = Path(__file__).resolve().parents[2] / "data" / "accounts.db"
SMALL_ACCOUNT = 5000  # "engages down" threshold for the reciprocity signal


# ---- pure helpers (no network, no twscrape) --------------------------------

def post_age_minutes(date: datetime, now: datetime) -> float:
    return (now - _utc(date)).total_seconds() / 60.0


def _utc(date: datetime) -> datetime:
    return date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date.astimezone(timezone.utc)


def normalize_post(t, now: datetime) -> dict:
    """Map a twscrape Tweet to a discovered_posts row (top_replies filled on enrich)."""
    age = post_age_minutes(t.date, now)
    eng = (t.likeCount or 0) + (t.replyCount or 0) + 2 * (t.bookmarkedCount or 0)
    return {
        "tweet_id": t.id_str,
        "author_id": t.user.id_str,
        "author_handle": t.user.username,
        "author_bio": t.user.rawDescription,
        "author_follower_count": t.user.followersCount,
        "text": t.rawContent,
        "top_replies": None,
        "velocity": round(eng / max(age, 1.0), 3),
        "posted_at": _utc(t.date).isoformat(),
    }


def fit_score(followers: int, ff_ratio: float, reciprocity: int,
              band=(300, 15000), ratio=(0.5, 1.8)) -> float:
    """0-1 follow-back fit: in follower band, healthy ratio, engages down."""
    if band is None or not band[0] <= followers <= band[1]:
        return 0.0
    in_ratio = ratio[0] <= ff_ratio <= ratio[1]
    return round(0.4 + 0.3 * in_ratio + 0.3 * bool(reciprocity), 3)


def normalize_candidate(u, reciprocity: int, cfg: dict, *,
                        last_posted_at: datetime | None = None,
                        last_reply_tweet_id: str | None = None,
                        band: tuple[int, int] | None = None) -> dict:
    followers = u.followersCount or 0
    following = u.friendsCount or 0
    ratio = round(following / followers, 3) if followers else 0.0
    band = band if band is not None else cfg["candidates"]["follower_band"]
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
        "last_posted_at": (_utc(last_posted_at).isoformat(timespec="microseconds")
                           if last_posted_at is not None else None),
        "last_reply_tweet_id": last_reply_tweet_id,
    }


# ---- persistence (idempotent upserts) --------------------------------------

def upsert_post(con: sqlite3.Connection, row: dict) -> None:
    con.execute(
        """INSERT INTO discovered_posts
             (tweet_id, author_id, author_handle, author_bio, author_follower_count,
              text, top_replies, velocity, posted_at)
           VALUES (:tweet_id, :author_id, :author_handle, :author_bio, :author_follower_count,
                   :text, :top_replies, :velocity, :posted_at)
           ON CONFLICT(tweet_id) DO UPDATE SET
             author_bio=COALESCE(excluded.author_bio, discovered_posts.author_bio),
             author_follower_count=COALESCE(excluded.author_follower_count, discovered_posts.author_follower_count),
             velocity=excluded.velocity,
             top_replies=COALESCE(excluded.top_replies, discovered_posts.top_replies)""",
        row,
    )


def upsert_candidate(con: sqlite3.Connection, row: dict) -> None:
    con.execute(
        """INSERT INTO candidates
             (user_id, handle, follower_count, following_count, ff_ratio,
              reciprocity_signal, fit_score, warmup_status, last_posted_at, last_reply_tweet_id)
           VALUES (:user_id, :handle, :follower_count, :following_count, :ff_ratio,
                   :reciprocity_signal, :fit_score, :warmup_status, :last_posted_at, :last_reply_tweet_id)
           ON CONFLICT(user_id) DO UPDATE SET
             handle=excluded.handle,
             follower_count=excluded.follower_count,
             following_count=excluded.following_count,
             ff_ratio=excluded.ff_ratio,
             reciprocity_signal=excluded.reciprocity_signal,
             fit_score=excluded.fit_score,
             last_reply_tweet_id=CASE WHEN candidates.last_posted_at IS NULL
                                      OR excluded.last_posted_at>=candidates.last_posted_at
                                      THEN COALESCE(excluded.last_reply_tweet_id, candidates.last_reply_tweet_id)
                                      ELSE candidates.last_reply_tweet_id END,
             last_posted_at=CASE WHEN candidates.last_posted_at IS NULL
                                OR excluded.last_posted_at > candidates.last_posted_at
                                 THEN excluded.last_posted_at ELSE candidates.last_posted_at END""",
        row,
    )


# ---- twscrape-backed async pipeline (read-only) ----------------------------

def make_api():
    from twscrape import API
    return API(str(ACCOUNTS_DB), raise_when_no_account=True, wait_timeout=15)


def _fresh_original(t, now: datetime, max_age: int) -> bool:
    return (t.inReplyToTweetId is None and not getattr(t, "retweetedTweet", None)
            and t.lang == "en" and 0 <= post_age_minutes(t.date, now) <= max_age)


async def poll_list(api, cfg):
    list_id = cfg["discovery"].get("list_id")
    if not list_id:
        log.warning("no discovery.list_id configured — skipping list poll")
        return []
    limit = cfg["discovery"].get("list_limit", 40)
    return [t async for t in api.list_timeline(int(list_id), limit=limit)]


async def run_search(api, cfg):
    limit = cfg["discovery"].get("search_limit", 20)
    posts = []
    for term in cfg["discovery"].get("search_terms", []):
        query = f"{term} lang:en -filter:replies"
        posts.extend([t async for t in api.search(query, limit=limit)])
    return posts


async def fetch_watched(api, cfg):
    """Lane B: recent original posts from configured watched handles (read-only search)."""
    limit = cfg["discovery"].get("watched_limit", 10)
    posts = []
    for handle in cfg["discovery"].get("watched_accounts", []):
        query = f"from:{handle.lstrip('@')} lang:en -filter:replies"
        posts.extend([t async for t in api.search(query, limit=limit)])
    return posts


async def curated_posts(api, con, tweets, now: datetime, cfg: dict) -> list[dict]:
    """Capture thread context for fresh watched originals still eligible for review."""
    max_age = cfg["discovery"].get("watched_max_age_minutes", 180)
    seen, rows = set(), []
    for t in tweets:
        if t.id_str in seen or not _fresh_original(t, now, max_age):
            continue
        seen.add(t.id_str)
        if target_tracked(con, t.id_str):
            continue
        post = normalize_post(t, now)
        await capture_replies(api, post, cfg)
        rows.append(post)
    return rows


async def _refresh_primary_sample(api, con, handle, clock) -> int | None:
    try:
        primary = await api.user_by_login(handle.lstrip("@"))
    except (ConnectionError, TimeoutError, AsyncTimeoutError) as exc:
        log.warning("Primary profile lookup failed (%s). Collecting posts without targeting.", type(exc).__name__)
        return None
    count = primary.followersCount if primary is not None else None
    if type(count) is not int or count < 0:
        log.warning("Primary follower count unavailable. Collecting posts without targeting.")
        return None
    with con:
        con.execute(
            """UPDATE system_state SET primary_follower_count=?, primary_follower_sampled_at=?
               WHERE id=1""",
            (count, _utc(clock()).isoformat()),
        )
    return count


def target_follower_band(cfg, primary_count: int | None) -> tuple[int, int] | None:
    lo, hi = cfg["candidates"]["follower_band"]
    if cfg["discovery"].get("primary_handle"):
        if primary_count is None:
            return None
        low_multiplier, high_multiplier = cfg["candidates"].get("target_follower_multiplier", (2, 20))
        lo, hi = max(lo, primary_count * low_multiplier), min(hi, primary_count * high_multiplier)
    return (lo, hi) if lo <= hi else None


def _rescore_candidates(con, cfg, band) -> None:
    ratio = cfg["candidates"]["ff_ratio_range"]
    changes = []
    for user_id, followers, ff_ratio, reciprocity, old_score in con.execute(
        "SELECT user_id, follower_count, ff_ratio, reciprocity_signal, fit_score FROM candidates"
    ):
        score = fit_score(followers or 0, ff_ratio or 0.0, reciprocity, band, ratio)
        if score != old_score:
            changes.append((score, user_id))
    if changes:
        with con:
            con.executemany("UPDATE candidates SET fit_score=? WHERE user_id=?", changes)


async def capture_replies(api, post, cfg) -> list:
    n = cfg["discovery"].get("context_reply_count", 5)
    replies = [r async for r in api.tweet_replies(int(post["tweet_id"]), limit=n)][:n]
    post["top_replies"] = json.dumps([{"id": r.id_str, "handle": r.user.username, "text": r.rawContent}
                                      for r in replies])
    return replies


async def enrich_context(api, con, parent, post, cfg, band, *, enqueue_warmups=True) -> int:
    replies = await capture_replies(api, post, cfg)
    reciprocity = int(post["author_follower_count"] < SMALL_ACCOUNT)
    candidates = [
        normalize_candidate(r.user, reciprocity, cfg, last_posted_at=r.date, last_reply_tweet_id=r.id_str, band=band)
        for r in replies
    ]
    with con:
        upsert_post(con, post)
        for candidate in candidates:
            upsert_candidate(con, candidate)
            if enqueue_warmups and cfg.get("content", {}).get("auto_warmup_likes") and candidate["fit_score"] > 0:
                queued = con.execute(
                    "SELECT 1 FROM action_queue WHERE action_type='like' AND target_user_id=? "
                    "AND status NOT IN ('EXPIRED','REJECTED','FAILED') LIMIT 1", (candidate["user_id"],),
                ).fetchone()
                if not queued:
                    expiry = _utc(parent.date) + timedelta(minutes=cfg["discovery"]["max_post_age_minutes"])
                    enqueue_reaction(con, "like", candidate["last_reply_tweet_id"], candidate["user_id"],
                                     expiry.isoformat())
    return len(candidates)


async def run_cycle(api, con, cfg, *, clock=lambda: datetime.now(timezone.utc),
                    enqueue_warmups=True) -> tuple[int, int, tuple[int, int] | None]:
    """Collect posts and return counts of enrichments and candidates with the current target band."""
    discovery = cfg["discovery"]
    handle = discovery.get("primary_handle")
    primary_count = await _refresh_primary_sample(api, con, handle, clock) if handle else None
    band = target_follower_band(cfg, primary_count)
    if primary_count is not None or not handle:
        _rescore_candidates(con, cfg, band)
    parents = {t.id_str: t for t in await poll_list(api, cfg) + await run_search(api, cfg)}
    n_posts = n_candidates = 0
    raw_posts = []
    try:
        for parent in parents.values():
            now = clock()
            if not _fresh_original(parent, now, discovery["max_post_age_minutes"]):
                continue
            post = normalize_post(parent, now)
            followers = post["author_follower_count"]
            if (band is None or followers is None or not band[0] <= followers <= band[1]
                    or post["velocity"] < discovery.get("min_velocity", 0.1)):
                raw_posts.append(post)
                continue
            n_candidates += await enrich_context(api, con, parent, post, cfg, band, enqueue_warmups=enqueue_warmups)
            n_posts += 1
    finally:
        if raw_posts:
            with con:
                for post in raw_posts:
                    upsert_post(con, post)
    return n_posts, n_candidates, band
