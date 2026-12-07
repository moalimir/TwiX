"""Fresh and existing state databases retain candidate and follower history."""
from __future__ import annotations

import sqlite3
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import init_db


def test_fresh_schema(tmp: Path) -> None:
    path = tmp / "state.db"
    init_db.init(path)
    init_db.self_check(path)
    con = sqlite3.connect(path)
    assert {"author_follower_count"} <= {
        row[1] for row in con.execute("PRAGMA table_info(discovered_posts)")
    }
    assert {"last_posted_at"} <= {row[1] for row in con.execute("PRAGMA table_info(candidates)")}
    assert {"primary_follower_count", "primary_follower_sampled_at"} <= {
        row[1] for row in con.execute("PRAGMA table_info(system_state)")
    }
    assert [row[2:5] for row in con.execute("PRAGMA table_info(action_queue)") if row[1] == "media_paths"] == [
        ("TEXT", 0, None)
    ]
    con.close()


def test_existing_schema(tmp: Path) -> None:
    path = tmp / "state.db"
    old_schema = init_db.SCHEMA.replace(
        "    author_follower_count INTEGER,\n", ""
    ).replace(
        "    followed_back         INTEGER,\n    last_posted_at        TEXT,     -- latest observed original/reply, UTC\n"
        "    last_reply_tweet_id   TEXT", "    followed_back         INTEGER",
    ).replace(
        "    primary_follower_count     INTEGER,\n    primary_follower_sampled_at TEXT,\n"
        "    away_automatic             INTEGER NOT NULL DEFAULT 0,\n    next_dispatch_at            TEXT,\n"
        "    last_evergreen_at            TEXT,\n", ""
    ).replace("    target_tweet_id   TEXT,\n    target_user_id    TEXT,\n", "    target_tweet_id   TEXT,\n")
    old_schema = re.sub(r"^    (?:source_(?:url|excerpt)|media_paths) .*\n", "", old_schema, flags=re.MULTILINE)
    old_schema = re.sub(
        r"CREATE TABLE IF NOT EXISTS (?:review_cards|warmup_responses|follower_snapshots|breaker_alerts) \(.*?\n\);\n",
        "", old_schema, flags=re.DOTALL,
    )
    con = sqlite3.connect(path)
    con.executescript(old_schema)
    assert "media_paths" not in {row[1] for row in con.execute("PRAGMA table_info(action_queue)")}
    assert "last_posted_at" not in {row[1] for row in con.execute("PRAGMA table_info(candidates)")}
    assert "next_dispatch_at" not in {row[1] for row in con.execute("PRAGMA table_info(system_state)")}
    assert not con.execute("SELECT 1 FROM sqlite_master WHERE name IN ('follower_snapshots','breaker_alerts')").fetchall()
    con.execute("INSERT INTO discovered_posts (tweet_id, author_id, text) VALUES ('3', '9', 'old post')")
    con.execute("INSERT INTO candidates (user_id, handle) VALUES ('9', 'alice')")
    con.execute("INSERT INTO action_queue (action_type, content, autonomy_tier) VALUES ('post', 'old draft', 3)")
    con.execute("INSERT INTO system_state (id, mode, auto_release_enabled) VALUES (1, 'AWAY', 0)")
    con.commit()
    con.close()

    init_db.init(path)
    init_db.init(path)
    init_db.self_check(path)
    con = sqlite3.connect(path)
    assert con.execute("SELECT text, author_follower_count FROM discovered_posts "
                       "WHERE tweet_id='3'").fetchone() == ("old post", None)
    assert con.execute("SELECT handle, last_posted_at FROM candidates WHERE user_id='9'").fetchone() == ("alice", None)
    assert con.execute("SELECT content, source_url, source_excerpt, media_paths FROM action_queue").fetchone() == (
        "old draft", None, None, None)
    assert con.execute("SELECT mode, primary_follower_count, primary_follower_sampled_at "
                       "FROM system_state WHERE id=1").fetchone() == ("AWAY", None, None)
    assert tuple(con.execute("SELECT away_automatic,next_dispatch_at,last_evergreen_at FROM system_state").fetchone()) == (
        0, None, None)
    con.close()


def test_self_check_rejects_missing_unique(tmp: Path) -> None:
    path = tmp / "state.db"
    init_db.init(path)
    con = sqlite3.connect(path)
    # CREATE TABLE ... AS SELECT keeps the columns but drops the UNIQUE constraint.
    con.executescript("ALTER TABLE action_queue RENAME TO old_queue;"
                      "CREATE TABLE action_queue AS SELECT * FROM old_queue;"
                      "DROP TABLE old_queue;")
    con.close()
    try:
        init_db.self_check(path)
    except AssertionError as exc:
        assert "not enforced" in str(exc)
    else:
        raise AssertionError("self_check accepted a queue without UNIQUE(action_type, target_tweet_id)")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        test_fresh_schema(Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        test_self_check_rejects_missing_unique(Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        test_existing_schema(Path(directory))
    print("phase 1 schema tests passed")
