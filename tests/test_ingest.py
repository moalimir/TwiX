"""Assert-based tests for the ingestion helpers — no network, no twscrape.

Run standalone:  python tests/test_ingest.py   (also works under pytest)
"""
from __future__ import annotations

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

CFG = {"candidates": {"follower_band": [300, 15000], "ff_ratio_range": [0.5, 1.8]}}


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
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    base = dict(id=10, id_str="10", user=_user(), lang="en", rawContent="hello world",
                likeCount=5, replyCount=2, bookmarkedCount=1,
                date=now - timedelta(minutes=10), inReplyToTweetId=None)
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
    # enrich-style update writes top_replies without touching ingested_at
    ingest.set_top_replies(con, "10", '[{"handle":"bob"}]')
    con.commit()
    assert con.execute("SELECT top_replies FROM discovered_posts").fetchone()[0] == '[{"handle":"bob"}]'


def test_normalize_candidate_and_fit(tmp_path: Path) -> None:
    con = _con(tmp_path)
    c = ingest.normalize_candidate(_user(followersCount=1000, friendsCount=800), 1, CFG)
    assert c["ff_ratio"] == 0.8              # following/follower
    assert c["fit_score"] == 1.0             # in band, healthy ratio, engages down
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


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        test_normalize_post_and_idempotent_upsert(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_normalize_candidate_and_fit(Path(d))
    test_freshness_filter()
    print("all ingest tests passed")
