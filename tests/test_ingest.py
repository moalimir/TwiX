"""Assert-based tests for the ingestion helpers — no network, no twscrape.

Run standalone:  python tests/test_ingest.py   (also works under pytest)
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import init_db  # schema owner (scripts/init_db.py)
from services.worker import ingest

CFG = {"candidates": {"follower_band": [300, 15000], "follow_band": [100, 15000], "ff_ratio_range": [0.5, 1.8],
                      "interest_terms": ["builder"]}}
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _con(tmp: Path) -> sqlite3.Connection:
    db = tmp / "state.db"
    init_db.init(db)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    return con


def _user(**kw):
    base = dict(id=1, id_str="1", username="alice", displayname="Alice",
                rawDescription="builder", followersCount=1000, friendsCount=800)
    base.update(kw)
    return SimpleNamespace(**base)


def _tweet(**kw):
    base = dict(id=10, id_str="10", user=_user(), lang="en", rawContent="hello world",
                likeCount=5, replyCount=2, bookmarkedCount=1,
                date=NOW - timedelta(minutes=10), inReplyToTweetId=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_normalize_post_and_idempotent_upsert(tmp_path: Path) -> None:
    con = _con(tmp_path)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    row = ingest.normalize_post(_tweet(), now)
    assert row["tweet_id"] == "10"
    assert row["velocity"] == round((5 + 2 + 2 * 1) / 10.0, 3)  # 0.9
    ingest.upsert_post(con, row)
    ingest.upsert_post(con, row)  # second insert must not duplicate
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM discovered_posts").fetchone()[0] == 1
    ingest.upsert_post(con, dict(row, top_replies='[{"handle":"bob"}]'))
    ingest.upsert_post(con, dict(row, author_bio=None, author_follower_count=None))
    con.commit()
    saved = con.execute("SELECT author_bio, author_follower_count, top_replies FROM discovered_posts").fetchone()
    assert tuple(saved) == ("builder", 1000, '[{"handle":"bob"}]')


def test_normalize_candidate_and_fit(tmp_path: Path) -> None:
    con = _con(tmp_path)
    c = ingest.normalize_candidate(_user(followersCount=1000, friendsCount=800), 1, CFG)
    assert c["ff_ratio"] == 0.8              # following/follower
    # one bio term (0.5 interest), unchecked mutual rate, ratio in range, engages down
    assert c["interest_score"] == 0.5 and c["fit_score"] == 0.675
    # small balanced accounts (250/252) are prime follow-back prospects; a lopsided ratio scores less
    small = ingest.normalize_candidate(_user(followersCount=252, friendsCount=250), 1, CFG)
    lopsided = ingest.normalize_candidate(_user(followersCount=1000, friendsCount=1700), 1, CFG)
    assert small["fit_score"] == 0.675 and lopsided["fit_score"] == round(0.675 - 0.2 * 0.4, 3)
    tiny = ingest.normalize_candidate(_user(followersCount=40, friendsCount=40), 1, CFG)
    assert tiny["fit_score"] == 0.0
    uninterested = ingest.normalize_candidate(_user(rawDescription="chef"), 1, CFG, reply_text="nice")
    assert uninterested["interest_score"] == 0 and uninterested["fit_score"] == 0.0
    # interest is sticky and a measured mutual rate replaces the neutral guess
    kept = ingest.normalize_candidate(_user(rawDescription="chef"), 0, CFG, stored=(0.5, 0.8))
    assert kept["interest_score"] == 0.5 and kept["fit_score"] == 0.175 + 0.3 + 0.2
    ingest.upsert_candidate(con, c)
    ingest.upsert_candidate(con, c)          # idempotent on user_id
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 1
    # out-of-band whale scores lower
    whale = ingest.normalize_candidate(_user(id_str="2", followersCount=5_000_000, friendsCount=10), 0, CFG)
    assert whale["fit_score"] < c["fit_score"]


def test_freshness_filter() -> None:
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert ingest._fresh_original(_tweet(), now, 45) is True
    assert ingest._fresh_original(_tweet(inReplyToTweetId=99), now, 45) is False   # reply
    assert ingest._fresh_original(_tweet(lang="fr"), now, 45) is False             # non-English
    old = _tweet(date=now - timedelta(minutes=90))
    assert ingest._fresh_original(old, now, 45) is False                            # stale


def test_fetch_watched_queries_each_handle() -> None:
    cfg = {"discovery": {"watched_accounts": ["@karpathy", "simonw"], "watched_limit": 5}}
    seen = []

    class FakeAPI:
        async def search(self, query, limit):
            seen.append((query, limit))
            yield _tweet(id_str="40")

    got = asyncio.run(ingest.fetch_watched(FakeAPI(), cfg))
    assert len(got) == 2
    assert seen == [("from:karpathy lang:en -filter:replies", 5),
                    ("from:simonw lang:en -filter:replies", 5)]


def test_curated_posts_filters_and_normalizes(tmp_path: Path) -> None:
    cfg = {"discovery": {"watched_max_age_minutes": 180, "context_reply_count": 1}}
    con = _con(tmp_path)
    fresh = _tweet(id_str="30", date=NOW - timedelta(minutes=30))
    dup = _tweet(id_str="30", date=NOW - timedelta(minutes=30))
    reply = _tweet(id_str="31", inReplyToTweetId=9)
    old = _tweet(id_str="32", date=NOW - timedelta(minutes=200))
    with con:
        con.execute("INSERT INTO action_queue(action_type, target_tweet_id, autonomy_tier) VALUES ('quote','33',3)")
    calls = []

    class FakeAPI:
        async def tweet_replies(self, parent, limit):
            assert not con.in_transaction
            calls.append((parent, limit))
            yield _tweet(id_str="99", rawContent="A point already made in the thread")

    rows = asyncio.run(ingest.curated_posts(FakeAPI(), con, [fresh, dup, reply, old, _tweet(id_str="33")], NOW, cfg))
    assert calls == [(30, 1)]
    assert [r["tweet_id"] for r in rows] == ["30"]
    assert rows[0]["text"] == "hello world"
    assert json.loads(rows[0]["top_replies"]) == [
        {"id": "99", "handle": "alice", "text": "A point already made in the thread"}
    ]
    con.close()


def test_read_cycle_filters_before_enrichment_and_resizes_targets(tmp_path: Path) -> None:
    con = _con(tmp_path)
    cfg = {
        "discovery": {"list_id": 7, "search_terms": ["python", "sqlite"], "primary_handle": "@primary",
                      "max_post_age_minutes": 45, "min_velocity": 0.1},
        "candidates": dict(CFG["candidates"], target_follower_multiplier=[2, 20]),
    }
    smaller = _user(followersCount=1000)
    larger = _user(id_str="2", followersCount=10000)
    first = _tweet(user=smaller)
    second = _tweet(id=11, id_str="11", user=larger)
    low = _tweet(id=12, id_str="12", user=smaller, likeCount=0, replyCount=0, bookmarkedCount=0)
    out_of_band = _tweet(id=13, id_str="13", user=_user(followersCount=999))
    above_band = _tweet(id=18, id_str="18", user=_user(followersCount=10001))
    stale = _tweet(id=14, id_str="14", user=smaller, date=NOW - timedelta(minutes=46))
    retweet = _tweet(id=15, id_str="15", user=smaller, retweetedTweet=stale)
    future = _tweet(id=16, id_str="16", user=smaller, date=NOW + timedelta(minutes=1))
    unknown_language = _tweet(id=17, id_str="17", user=smaller, lang=None)
    recent = NOW - timedelta(minutes=2)
    replies = [
        _tweet(id=i, id_str=str(i), user=_user(id_str=str(i), followersCount=1000),
               date=recent.astimezone(timezone(timedelta(hours=1))))
        for i in range(20, 26)
    ]

    class FakeAPI:
        def __init__(self):
            self.count = 500
            self.reply_calls = []
            self.lookup_error = None

        async def user_by_login(self, login):
            assert not con.in_transaction
            assert login == "primary"
            if self.lookup_error is not None:
                raise self.lookup_error
            return _user(followersCount=self.count) if self.count is not None else None

        async def list_timeline(self, list_id, limit):
            assert not con.in_transaction
            assert list_id == 7 and limit == 40
            for post in (first, low, stale, retweet, future, unknown_language, above_band):
                yield post

        async def search(self, query, limit):
            assert not con.in_transaction
            assert query in ("python lang:en -filter:replies", "sqlite lang:en -filter:replies")
            assert limit == 20
            for post in (first, second, out_of_band):
                yield post

        async def tweet_replies(self, post_id, limit):
            assert not con.in_transaction
            assert limit == 5
            self.reply_calls.append(post_id)
            if post_id == 10:
                for reply in replies:
                    yield reply
            else:
                yield _tweet(id=26, id_str="26", user=replies[0].user, date=recent - timedelta(minutes=1))

    api = FakeAPI()
    assert asyncio.run(ingest.run_cycle(api, con, cfg, clock=lambda: NOW)) == (2, 6, (1000, 10000))
    assert api.reply_calls == [10, 11]
    state = con.execute("SELECT primary_follower_count, primary_follower_sampled_at FROM system_state").fetchone()
    assert tuple(state) == (500, NOW.isoformat())
    posts = {r["tweet_id"]: r for r in con.execute("SELECT * FROM discovered_posts")}
    assert set(posts) == {"10", "11", "12", "13", "18"}
    assert posts["10"]["author_bio"] == "builder"
    assert posts["10"]["author_follower_count"] == 1000
    assert [reply["id"] for reply in json.loads(posts["10"]["top_replies"])] == ["20", "21", "22", "23", "24"]
    assert all(posts[tid]["top_replies"] is None for tid in ("12", "13", "18"))
    candidate = con.execute("SELECT * FROM candidates WHERE user_id='20'").fetchone()
    assert candidate["last_posted_at"] == recent.isoformat(timespec="microseconds")
    assert candidate["fit_score"] > 0
    assert con.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 5
    assert con.execute("SELECT COUNT(*) FROM action_queue").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 0

    api.count = 1000
    assert asyncio.run(ingest.run_cycle(api, con, cfg, clock=lambda: NOW)) == (2, 2, (2000, 15000))
    assert api.reply_calls == [10, 11, 18, 11]
    # reply targets moved with the primary count; follow-back prospects keep their own band
    assert con.execute("SELECT MIN(fit_score) FROM candidates").fetchone()[0] > 0

    api.count = 9000
    assert asyncio.run(ingest.run_cycle(api, con, cfg, clock=lambda: NOW)) == (0, 0, None)
    assert api.reply_calls == [10, 11, 18, 11]

    api.count = None
    smaller.rawDescription = "refreshed without target eligibility"
    statements = []
    con.set_trace_callback(statements.append)
    try:
        assert asyncio.run(ingest.run_cycle(api, con, cfg, clock=lambda: NOW)) == (0, 0, None)
    finally:
        con.set_trace_callback(None)
    assert statements.count("COMMIT") == 1
    assert con.execute("SELECT author_bio FROM discovered_posts WHERE tweet_id='10'").fetchone()[0] == smaller.rawDescription
    api.lookup_error = TimeoutError()
    assert asyncio.run(ingest.run_cycle(api, con, cfg, clock=lambda: NOW)) == (0, 0, None)
    assert api.reply_calls == [10, 11, 18, 11]
    assert con.execute("SELECT primary_follower_count FROM system_state").fetchone()[0] == 9000
    api.count, api.lookup_error = 500, None
    cfg["content"] = {"auto_warmup_likes": True}
    asyncio.run(ingest.run_cycle(api, con, cfg, clock=lambda: NOW, enqueue_warmups=False))
    assert con.execute("SELECT COUNT(*) FROM action_queue").fetchone()[0] == 0
    for _ in range(2):
        asyncio.run(ingest.run_cycle(api, con, cfg, clock=lambda: NOW))
    assert [tuple(row) for row in con.execute(
        "SELECT action_type, autonomy_tier, status, target_user_id FROM action_queue ORDER BY id"
    )] == [("like", 1, "APPROVED", str(user_id)) for user_id in range(20, 25)]
    con.close()


def test_mutual_checks_measure_follow_back_and_expand_hubs(tmp_path: Path) -> None:
    con = _con(tmp_path)
    for uid, bio in (("1", "builder"), ("2", "builder"), ("3", "chef")):  # reply candidates that engage down
        ingest.upsert_candidate(con, ingest.normalize_candidate(_user(id_str=uid, rawDescription=bio), 1, CFG))
    con.commit()

    class FakeAPI:
        def __init__(self):
            self.calls = []

        async def following(self, uid, limit):
            self.calls.append(("following", uid, limit))
            for i in range(10):
                yield _user(id_str=f"{uid}0{i}")

        async def followers(self, uid, limit):
            self.calls.append(("followers", uid, limit))
            # hub "1" follows back 8 of its 10 recent followings; "2" follows back 1
            for i in range(8 if uid == 1 else 1):
                yield _user(id_str=f"{uid}0{i}", username=f"fan{uid}{i}")
            yield _user(id_str=f"{uid}97", rawDescription="chef")          # not interested
            yield _user(id_str=f"{uid}98", followersCount=5_000_000)       # outside the band
            yield _user(id_str=f"{uid}99", username="Primary")             # our own account

    cfg = {"discovery": {"primary_handle": "@primary"},
           "candidates": dict(CFG["candidates"], mutual_checks_per_cycle=1, mutual_sample=50, hub_expand_limit=4)}
    api = FakeAPI()
    assert asyncio.run(ingest.check_mutuals(api, con, cfg, NOW)) == (1, 4)
    assert asyncio.run(ingest.check_mutuals(api, con, cfg, NOW)) == (1, 0)
    # interested candidates only, best fit first, one per cycle
    assert api.calls == [("following", 1, 50), ("followers", 1, 50), ("following", 2, 50), ("followers", 2, 50)]
    rows = {r["user_id"]: r for r in con.execute("SELECT * FROM candidates")}
    assert rows["1"]["mutual_ratio"] == 0.8 and rows["1"]["fit_score"] == round(0.35 * 0.5 + 0.3 + 0.2 + 0.15, 3)
    assert rows["2"]["mutual_ratio"] == 0.1 and rows["2"]["found_via"] == "reply"
    assert rows["3"]["mutual_ratio"] is None and rows["3"]["fit_score"] == 0.0
    # hub "1" (mutual 0.8) added its first 4 interested in-band followers; "2" (0.1) is no hub
    assert sorted(u for u, r in rows.items() if r["found_via"] == "hub:1") == ["100", "101", "102", "103"]
    assert not {"197", "198", "199", "200"} & set(rows)
    # a fresh reply keeps the measured mutual rate and the original source
    ingest.upsert_candidate(con, ingest.normalize_candidate(_user(id_str="1"), 1, CFG, stored=(0.5, 0.8)))
    assert con.execute("SELECT fit_score FROM candidates WHERE user_id='1'").fetchone()[0] == rows["1"]["fit_score"]
    ingest.upsert_candidate(con, ingest.normalize_candidate(_user(id_str="100"), 0, CFG))
    assert con.execute("SELECT found_via FROM candidates WHERE user_id='100'").fetchone()[0] == "hub:1"
    # an account that followed us back is a hub even with a low mutual rate, and checked first
    con.execute("UPDATE candidates SET followed_at=?, followed_back=1, mutual_checked_at=NULL WHERE user_id='2'",
                (NOW.isoformat(),))
    con.commit()
    later = NOW + timedelta(days=31)
    assert asyncio.run(ingest.check_mutuals(api, con, cfg, later)) == (1, 1)
    assert con.execute("SELECT found_via FROM candidates WHERE user_id='200'").fetchone()[0] == "hub:2"
    con.close()


def test_warmup_lookups_find_recent_posts(tmp_path: Path) -> None:
    con = _con(tmp_path)
    for uid in ("1", "2", "3"):
        candidate = ingest.normalize_candidate(_user(id_str=uid), 1, CFG, found_via="hub:9", stored=(1.0, 0.6))
        ingest.upsert_candidate(con, candidate)
    con.commit()
    posts = {
        1: [_tweet(id_str="11", date=NOW - timedelta(days=2)), _tweet(id_str="12", date=NOW - timedelta(hours=3)),
            _tweet(id_str="13", date=NOW - timedelta(hours=1), inReplyToTweetId=5)],
        2: [_tweet(id_str="21", date=NOW - timedelta(days=40))],
        3: [],
    }

    class FakeAPI:
        def __init__(self):
            self.calls = []

        async def user_tweets(self, uid, limit):
            self.calls.append(uid)
            for t in posts[uid]:
                yield t

    cfg = {"content": {"auto_warmup_likes": True},
           "candidates": dict(CFG["candidates"], warmup_lookups_per_cycle=3, active_days=14)}
    api = FakeAPI()
    assert asyncio.run(ingest.prepare_warmups(api, con, cfg, NOW)) == 3
    assert asyncio.run(ingest.prepare_warmups(api, con, cfg, NOW)) == 0  # each account is looked up once
    assert api.calls == [1, 2, 3]
    rows = {r["user_id"]: r for r in con.execute("SELECT * FROM candidates")}
    assert rows["1"]["last_reply_tweet_id"] == "12"    # newest original, not the reply
    assert rows["2"]["last_reply_tweet_id"] == "21" and rows["3"]["last_reply_tweet_id"] is None
    # only the active account gets a warm-up like on its own post
    assert [tuple(r) for r in con.execute("SELECT action_type, target_tweet_id, target_user_id FROM action_queue")] == [
        ("like", "12", "1")]
    con.close()


def _real(**kw):
    """A follower that passes every spam check."""
    base = dict(created=NOW - timedelta(days=400), statusesCount=500, username="realdev",
                profileImageUrl="https://pbs.twimg.com/profile_images/1/a.jpg")
    base.update(kw)
    return _user(**base)


def test_spam_reasons_flag_bot_signs() -> None:
    rules = {"spam_terms": ["airdrop"]}
    assert ingest.spam_reasons(_real(), NOW, rules) == []
    bot = _real(profileImageUrl="https://abs.twimg.com/sticky/default_profile_images/x.png", rawDescription=" ",
                created=NOW - timedelta(days=3), statusesCount=2, followersCount=4, friendsCount=900,
                username="user48213377")
    assert ingest.spam_reasons(bot, NOW, rules) == ["no_avatar", "no_bio", "new_account", "few_posts",
                                                    "few_followers", "mass_following", "generated_handle"]
    assert ingest.spam_reasons(_real(rawDescription="builder | AIRDROP hunter"), NOW, rules) == ["spam_terms"]


def test_followback_scan_queues_real_interested_followers(tmp_path: Path) -> None:
    from services.operator.queue_ops import relationship_ready
    con = _con(tmp_path)
    ingest.upsert_candidate(con, ingest.normalize_candidate(_real(id_str="9"), 1, CFG))  # we already follow 9
    con.execute("UPDATE candidates SET followed_at='2025-12-01 00:00:00' WHERE user_id='9'")
    con.commit()
    followers = [_real(id_str="1", username="old")]

    class FakeAPI:
        reads = 0

        async def user_by_login(self, login):
            assert login == "primary"
            return SimpleNamespace(id=77)

        async def followers(self, uid, limit):
            assert (uid, limit) == (77, 100)
            FakeAPI.reads += 1
            for u in list(followers):
                yield u

    cfg = {"discovery": {"primary_handle": "@primary"}, "candidates": CFG["candidates"],
           "followback": {"enabled": True, "poll_minutes": 60, "scan_limit": 100, "min_fit_score": 0.4}}
    api = FakeAPI()
    assert asyncio.run(ingest.check_new_followers(api, con, cfg, NOW)) == (1, 0)  # first scan: baseline only
    assert asyncio.run(ingest.check_new_followers(api, con, cfg, NOW + timedelta(minutes=30))) == (0, 0)
    assert FakeAPI.reads == 1  # not due yet

    followers[:0] = [_real(id_str="2", username="fan"), _real(id_str="3", username="bot", statusesCount=1),
                     _real(id_str="4", username="chef", rawDescription="chef"), _real(id_str="9")]
    assert asyncio.run(ingest.check_new_followers(api, con, cfg, NOW + timedelta(hours=2))) == (4, 1)
    decisions = dict(con.execute("SELECT user_id, decision FROM followers_seen").fetchall())
    assert decisions == {"1": "baseline", "2": "queued", "3": "spam:few_posts", "4": "off_topic", "9": "known"}
    assert [tuple(r) for r in con.execute(
        "SELECT action_type, target_user_id, status, source, strategy FROM action_queue")] == [
        ("follow", "2", "PENDING_REVIEW", "followback", None)]
    row = con.execute("SELECT found_via, follows_us_at FROM candidates WHERE user_id='2'").fetchone()
    assert row["found_via"] == "follower" and row["follows_us_at"]
    # a follower needs no warm-up; spam and off-topic followers never become candidates
    assert relationship_ready(con, "follow", "2")
    assert con.execute("SELECT COUNT(*) FROM candidates WHERE user_id IN ('3','4')").fetchone()[0] == 0

    # auto-approve sends straight to the scheduler
    followers.insert(0, _real(id_str="5", username="fan2"))
    cfg["followback"]["auto_approve"] = True
    assert asyncio.run(ingest.check_new_followers(api, con, cfg, NOW + timedelta(hours=4))) == (1, 1)
    assert con.execute("SELECT status FROM action_queue WHERE target_user_id='5'").fetchone()[0] == "APPROVED"
    cfg["followback"]["enabled"] = False
    assert asyncio.run(ingest.check_new_followers(api, con, cfg, NOW + timedelta(hours=8))) == (0, 0)
    con.close()


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        test_normalize_post_and_idempotent_upsert(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_normalize_candidate_and_fit(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_mutual_checks_measure_follow_back_and_expand_hubs(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_warmup_lookups_find_recent_posts(Path(d))
    test_spam_reasons_flag_bot_signs()
    with tempfile.TemporaryDirectory() as d:
        test_followback_scan_queues_real_interested_followers(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_read_cycle_filters_before_enrichment_and_resizes_targets(Path(d))
    test_freshness_filter()
    test_fetch_watched_queries_each_handle()
    with tempfile.TemporaryDirectory() as d:
        test_curated_posts_filters_and_normalizes(Path(d))
    print("all ingest tests passed")
