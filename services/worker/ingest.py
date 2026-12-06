"""Phase 1 ingestion: twscrape read pipeline into state.db.

Read-only — burner identities only, zero outbound writes. twscrape is imported
lazily by make_api so the pipeline can be tested with an injected API.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from asyncio import TimeoutError as AsyncTimeoutError
from datetime import datetime, timedelta, timezone
from pathlib import Path

from services.auditor.audit import audit_due, record_audit
from services.common.db import target_tracked
from services.operator.queue_ops import enqueue_reaction, enqueue_relationship

log = logging.getLogger("twix.worker.ingest")

ACCOUNTS_DB = Path(__file__).resolve().parents[2] / "data" / "accounts.db"
SMALL_ACCOUNT = 5000  # "engages down" threshold for the reciprocity signal
DEFAULT_INTEREST_TERMS = ("AI", "LLM", "LLMs", "machine learning", "deep learning", "inference", "GPU",
                          "agents", "open source", "Ollama", "vLLM", "PyTorch", "fine-tuning", "RAG")
MUTUAL_FULL = 0.8  # 80% of recent followings follow back: full mutual-follow credit
BALANCED_RATIO = (0.8, 1.25)  # near 1:1 following/follower: the strongest ratio sign of following back
WARMUP_WINDOW = timedelta(hours=12)  # how long a warm-up like on a candidate's own post stays valid
DEFAULT_SPAM_TERMS = ("f4f", "follow4follow", "follow back", "followback", "airdrop", "giveaway", "forex",
                      "onlyfans", "nsfw", "dm for promo", "promo")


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


def _term_hits(text: str | None, terms) -> int:
    return sum(bool(re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text or "", re.IGNORECASE)) for term in terms)


def interest_score(bio: str | None, reply: str | None, terms) -> float:
    """0-1 topic interest: distinct interest terms in the bio count fully, in the reply half."""
    return round(min(1.0, (_term_hits(bio, terms) + 0.5 * _term_hits(reply, terms)) / 2), 3)


def spam_reasons(u, now: datetime, rules: dict) -> list[str]:
    """Bot and follow-spam signs on a profile; any one of them skips a follow-back."""
    followers, following = u.followersCount or 0, u.friendsCount or 0
    created = getattr(u, "created", None)
    signs = {
        "no_avatar": "default_profile" in (u.profileImageUrl or ""),
        "no_bio": not (u.rawDescription or "").strip(),
        "new_account": created is None or now - _utc(created) < timedelta(days=rules.get("min_account_days", 30)),
        "few_posts": (u.statusesCount or 0) < rules.get("min_posts", 20),
        "few_followers": followers < rules.get("min_followers", 10),
        "mass_following": following > rules.get("max_ff_ratio", 5) * max(followers, 1),
        "generated_handle": bool(re.search(r"\d{6,}$", u.username or "")),
        "spam_terms": _term_hits(u.rawDescription, rules.get("spam_terms") or DEFAULT_SPAM_TERMS) > 0,
    }
    return [name for name, hit in signs.items() if hit]


def fit_score(followers: int, ff_ratio: float, reciprocity: int,
              band=(300, 15000), ratio=(0.5, 1.8), interest: float = 0.0, mutual: float | None = None) -> float:
    """0-1 fit: an interested account in the follower band that is likely to follow back.

    Interest is required. Follow-back evidence is the share of recent followings that follow
    back (mutual), a following/follower ratio in range, and replies to small accounts.
    An unchecked mutual rate counts as neutral.
    """
    if band is None or not band[0] <= followers <= band[1] or not interest:
        return 0.0
    mutual_fit = 0.5 if mutual is None else min(1.0, mutual / MUTUAL_FULL)
    ratio_fit = (0.0 if not ratio[0] <= ff_ratio <= ratio[1]
                 else 1.0 if BALANCED_RATIO[0] <= ff_ratio <= BALANCED_RATIO[1] else 0.6)
    return round(0.35 * interest + 0.3 * mutual_fit + 0.2 * ratio_fit + 0.15 * bool(reciprocity), 3)


def follow_band(cfg: dict) -> tuple[int, int]:
    """Follower range for follow-back prospects. Small accounts follow back most, so this is not
    the reply-target band, which is relative to the primary account's size."""
    options = cfg["candidates"]
    return tuple(options.get("follow_band") or options["follower_band"])


def normalize_candidate(u, reciprocity: int, cfg: dict, *,
                        last_posted_at: datetime | None = None,
                        last_reply_tweet_id: str | None = None,
                        reply_text: str | None = None,
                        stored: tuple[float | None, float | None] = (None, None),
                        found_via: str = "reply") -> dict:
    """`stored` is the saved (interest_score, mutual_ratio): interest only rises, mutual is kept."""
    followers = u.followersCount or 0
    following = u.friendsCount or 0
    ratio = round(following / followers, 3) if followers else 0.0
    band = follow_band(cfg)
    rr = cfg["candidates"]["ff_ratio_range"]
    terms = cfg["candidates"].get("interest_terms") or DEFAULT_INTEREST_TERMS
    interest = max(interest_score(u.rawDescription, reply_text, terms), stored[0] or 0.0)
    return {
        "user_id": u.id_str,
        "handle": u.username,
        "follower_count": followers,
        "following_count": following,
        "ff_ratio": ratio,
        "reciprocity_signal": reciprocity,
        "interest_score": interest,
        "fit_score": fit_score(followers, ratio, reciprocity, band, rr, interest, stored[1]),
        "warmup_status": "none",
        "last_posted_at": (_utc(last_posted_at).isoformat(timespec="microseconds")
                           if last_posted_at is not None else None),
        "last_reply_tweet_id": last_reply_tweet_id,
        "found_via": found_via,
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
              reciprocity_signal, interest_score, fit_score, warmup_status, last_posted_at, last_reply_tweet_id,
              found_via)
           VALUES (:user_id, :handle, :follower_count, :following_count, :ff_ratio,
                   :reciprocity_signal, :interest_score, :fit_score, :warmup_status, :last_posted_at,
                   :last_reply_tweet_id, :found_via)
           ON CONFLICT(user_id) DO UPDATE SET
             handle=excluded.handle,
             follower_count=excluded.follower_count,
             following_count=excluded.following_count,
             ff_ratio=excluded.ff_ratio,
             reciprocity_signal=excluded.reciprocity_signal,
             interest_score=excluded.interest_score,
             fit_score=excluded.fit_score,
             found_via=COALESCE(candidates.found_via, excluded.found_via),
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


def _rescore_candidates(con, cfg) -> None:
    ratio, band = cfg["candidates"]["ff_ratio_range"], follow_band(cfg)
    changes = []
    for user_id, followers, ff_ratio, reciprocity, interest, mutual, old_score in con.execute(
        "SELECT user_id, follower_count, ff_ratio, reciprocity_signal, interest_score, mutual_ratio, fit_score "
        "FROM candidates"
    ):
        score = fit_score(followers or 0, ff_ratio or 0.0, reciprocity, band, ratio, interest or 0.0, mutual)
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
    min_fit = cfg["candidates"].get("min_fit_score", 0.55)
    candidates = []
    for r in replies:
        stored = con.execute("SELECT interest_score, mutual_ratio FROM candidates WHERE user_id=?",
                             (r.user.id_str,)).fetchone()
        candidates.append(normalize_candidate(r.user, reciprocity, cfg, last_posted_at=r.date,
                                              last_reply_tweet_id=r.id_str, reply_text=r.rawContent,
                                              stored=tuple(stored) if stored else (None, None)))
    with con:
        upsert_post(con, post)
        for candidate in candidates:
            upsert_candidate(con, candidate)
            if (enqueue_warmups and cfg.get("content", {}).get("auto_warmup_likes")
                    and candidate["fit_score"] >= min_fit):
                expiry = _utc(parent.date) + timedelta(minutes=cfg["discovery"]["max_post_age_minutes"])
                _queue_warmup(con, candidate["user_id"], candidate["last_reply_tweet_id"], expiry)
    return len(candidates)


def _queue_warmup(con, user_id: str, tweet_id: str, expiry: datetime) -> None:
    """Propose one Tier 1 like on the candidate's own post, at most one open per candidate."""
    queued = con.execute(
        "SELECT 1 FROM action_queue WHERE action_type='like' AND target_user_id=? "
        "AND status NOT IN ('EXPIRED','REJECTED','FAILED') LIMIT 1", (user_id,),
    ).fetchone()
    if not queued:
        enqueue_reaction(con, "like", tweet_id, user_id, expiry.isoformat())


async def check_mutuals(api, con, cfg, now: datetime) -> tuple[int, int]:
    """Measure follow-back habit for a few candidates, and grow the pool from hubs.

    Followings and followers both come newest first, so the overlap of the two samples shows how
    often the account follows back recent followers. A hub (an account that followed us back, or one
    that follows back at least `hub_min_mutual` of its followers) has an audience that likely shares
    its interests and habits, so its interested in-band followers become candidates. That reuses the
    follower sample already read: no extra X calls. Returns (accounts checked, candidates found).
    """
    options = cfg["candidates"]
    limit, sample = options.get("mutual_checks_per_cycle", 3), options.get("mutual_sample", 200)
    if limit <= 0:
        return 0, 0
    hub_min, expand = options.get("hub_min_mutual", MUTUAL_FULL), options.get("hub_expand_limit", 40)
    primary = (cfg.get("discovery", {}).get("primary_handle") or "").lstrip("@").lower()
    stale = (now - timedelta(days=options.get("mutual_recheck_days", 30))).isoformat()
    due = con.execute(
        """SELECT user_id, followed_back FROM candidates
           WHERE ((fit_score>0 AND followed_at IS NULL) OR followed_back=1)
             AND (mutual_checked_at IS NULL OR mutual_checked_at<?)
           ORDER BY COALESCE(followed_back, 0) DESC, fit_score DESC, user_id LIMIT ?""", (stale, limit)).fetchall()
    found = 0
    for uid, followed_back in due:
        following = {u.id_str async for u in api.following(int(uid), limit=sample)}
        followers = [u async for u in api.followers(int(uid), limit=sample)]
        mutual = round(len(following & {u.id_str for u in followers}) / len(following), 3) if following else 0.0
        new = []
        if followed_back == 1 or mutual >= hub_min:
            for u in followers:
                if len(new) >= expand:
                    break
                if (u.username or "").lower() == primary:
                    continue
                stored = con.execute("SELECT interest_score, mutual_ratio FROM candidates WHERE user_id=?",
                                     (u.id_str,)).fetchone()
                candidate = normalize_candidate(u, 0, cfg, found_via=f"hub:{uid}",
                                                stored=tuple(stored) if stored else (None, None))
                if candidate["fit_score"] > 0:
                    new.append(candidate)
        with con:
            con.execute("UPDATE candidates SET mutual_ratio=?, mutual_checked_at=? WHERE user_id=?",
                        (mutual, now.isoformat(), uid))
            for candidate in new:
                upsert_candidate(con, candidate)
        found += len(new)
    if due:
        _rescore_candidates(con, cfg)
    return len(due), found


async def prepare_warmups(api, con, cfg, now: datetime, *, enqueue_warmups=True) -> int:
    """Look up a recent original post for top candidates found without one (hub followers).

    A warm-up like needs a post of theirs. Accounts with no original in `active_days` are left
    unwarmed: silent accounts rarely follow back. Each lookup is one capped read.
    """
    options = cfg["candidates"]
    limit = options.get("warmup_lookups_per_cycle", 2)
    if limit <= 0:
        return 0
    due = [uid for (uid,) in con.execute(
        """SELECT user_id FROM candidates WHERE fit_score>=? AND followed_at IS NULL
             AND follows_us_at IS NULL AND last_reply_tweet_id IS NULL AND posts_checked_at IS NULL
           ORDER BY fit_score DESC, user_id LIMIT ?""", (options.get("min_fit_score", 0.55), limit))]
    active_since = now - timedelta(days=options.get("active_days", 14))
    for uid in due:
        latest = None
        async for t in api.user_tweets(int(uid), limit=10):
            if t.inReplyToTweetId is None and not getattr(t, "retweetedTweet", None):
                latest = t if latest is None or t.date > latest.date else latest
        with con:
            con.execute("UPDATE candidates SET posts_checked_at=? WHERE user_id=?", (now.isoformat(), uid))
            if latest is None:
                continue
            posted = _utc(latest.date)
            con.execute("UPDATE candidates SET last_posted_at=?, last_reply_tweet_id=? WHERE user_id=?",
                        (posted.isoformat(timespec="microseconds"), latest.id_str, uid))
            if enqueue_warmups and cfg.get("content", {}).get("auto_warmup_likes") and posted >= active_since:
                _queue_warmup(con, uid, latest.id_str, now + WARMUP_WINDOW)
    return len(due)


async def check_new_followers(api, con, cfg, now: datetime) -> tuple[int, int]:
    """Queue follow-backs for new followers that are real accounts interested in our topics.

    One capped burner read of the primary's newest followers, at most every `poll_minutes`. Each
    follower is decided once: spam signs skip it, a fit below `min_fit_score` is off-topic, and the
    rest become candidates with a follow queued for review, or approved when `auto_approve` is on.
    The first scan only records current followers unless `include_existing`. Returns (new, queued).
    """
    options = cfg.get("followback", {})
    handle = cfg.get("discovery", {}).get("primary_handle")
    if not options.get("enabled") or not handle or not audit_due(
            con, "followback_scan", now, timedelta(minutes=options.get("poll_minutes", 60))):
        return 0, 0
    primary = await api.user_by_login(handle.lstrip("@"))
    if primary is None:
        return 0, 0
    followers = [u async for u in api.followers(primary.id, limit=options.get("scan_limit", 100))]
    baseline = (not options.get("include_existing")
                and con.execute("SELECT 1 FROM followers_seen LIMIT 1").fetchone() is None)
    status = "APPROVED" if options.get("auto_approve") else "PENDING_REVIEW"
    stamp = now.isoformat()
    new = queued = 0
    for u in followers:
        if con.execute("SELECT 1 FROM followers_seen WHERE user_id=?", (u.id_str,)).fetchone():
            continue
        new += 1
        stored = con.execute("SELECT interest_score, mutual_ratio, followed_at FROM candidates WHERE user_id=?",
                             (u.id_str,)).fetchone()
        candidate = None
        if baseline:
            decision = "baseline"
        elif stored and stored[2]:
            decision = "known"
        elif reasons := spam_reasons(u, now, options):
            decision = "spam:" + ",".join(reasons)
        else:
            candidate = normalize_candidate(u, 0, cfg, found_via="follower",
                                            stored=(stored[0], stored[1]) if stored else (None, None))
            fit = candidate["fit_score"]
            decision = "queued" if fit > 0 and fit >= options.get("min_fit_score", 0.4) else "off_topic"
        with con:
            if decision == "queued":
                upsert_candidate(con, candidate)
            con.execute("UPDATE candidates SET follows_us_at=COALESCE(follows_us_at, ?) WHERE user_id=?",
                        (stamp, u.id_str))
            con.execute("INSERT INTO followers_seen (user_id, handle, seen_at, decision) VALUES (?,?,?,?)",
                        (u.id_str, u.username, stamp, decision))
        if decision == "queued" and enqueue_relationship(con, "follow", u.id_str, source="followback",
                                                         status=status):
            queued += 1
    with con:
        record_audit(con, "followback_scan", f"new={new} queued={queued}", now)
    return new, queued


async def run_cycle(api, con, cfg, *, clock=lambda: datetime.now(timezone.utc),
                    enqueue_warmups=True) -> tuple[int, int, tuple[int, int] | None]:
    """Collect posts and return counts of enrichments and candidates with the current target band."""
    discovery = cfg["discovery"]
    handle = discovery.get("primary_handle")
    primary_count = await _refresh_primary_sample(api, con, handle, clock) if handle else None
    band = target_follower_band(cfg, primary_count)
    _rescore_candidates(con, cfg)  # picks up edited targeting settings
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
