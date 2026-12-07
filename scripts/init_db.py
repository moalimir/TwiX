#!/usr/bin/env python3
"""Initialize TwiX state.db: schema, WAL pragmas, indexes, singleton state row.

Idempotent — safe to re-run. Run from the repo root:  python scripts/init_db.py
Standalone by design (stdlib only) so the DB can be created before deps install.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[1] / "data" / "state.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS discovered_posts (
    tweet_id        TEXT PRIMARY KEY,
    author_id       TEXT,
    author_handle   TEXT,
    author_bio      TEXT,
    author_follower_count INTEGER,
    text            TEXT,
    top_replies     TEXT,          -- JSON array of top-5 reply snapshots
    velocity        REAL,          -- reply/bookmark velocity metric
    posted_at       TEXT,
    ingested_at     TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS candidates (
    user_id               TEXT PRIMARY KEY,
    handle                TEXT,
    follower_count        INTEGER,
    following_count       INTEGER,
    ff_ratio              REAL,     -- following / follower
    reciprocity_signal    INTEGER,  -- recently replied to sub-5k account (0/1)
    fit_score             REAL,
    warmup_status         TEXT,     -- none|liked|replied
    warmup_at             TEXT,
    followed_at           TEXT,
    followback_checked_at TEXT,
    followed_back         INTEGER,
    last_posted_at        TEXT,     -- latest observed original/reply, UTC
    last_reply_tweet_id   TEXT
);

CREATE TABLE IF NOT EXISTS action_queue (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    action_type       TEXT NOT NULL,           -- reply|quote|follow|like|post|thread (review only)
    target_tweet_id   TEXT,                    -- nullable for original posts
    target_user_id    TEXT,
    content           TEXT,                    -- draft text (nullable for like/follow)
    autonomy_tier     INTEGER NOT NULL,        -- 1|2|3
    critic_score      REAL,                    -- nullable when critic disabled
    linter_flags      TEXT,                    -- JSON
    injection_flag    INTEGER NOT NULL DEFAULT 0,  -- set blocks auto-release
    status            TEXT NOT NULL DEFAULT 'PENDING_REVIEW',
    created_at        TEXT DEFAULT (datetime('now')),
    auto_release_at   TEXT,
    expires_at        TEXT,
    executed_tweet_id TEXT,
    source            TEXT NOT NULL DEFAULT 'discovered',
    source_url        TEXT,                    -- citation on a sourced original
    source_excerpt    TEXT,                    -- public evidence for draft and edit grounding
    media_paths       TEXT,                    -- JSON array of local media paths
    scheduled_for     TEXT,                    -- manual/evergreen posts: earliest run time
    strategy          TEXT,                    -- growth play this action belongs to (bandit arm)
    algo_score        REAL,                    -- TwiX estimate weighted using pinned xAI defaults
    UNIQUE(action_type, target_tweet_id)
);

CREATE TABLE IF NOT EXISTS execution_ledger (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    action_type       TEXT NOT NULL,
    target_tweet_id   TEXT,
    target_user_id    TEXT,
    executed_tweet_id TEXT,
    account           TEXT,
    executed_at       TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS system_state (
    id                        INTEGER PRIMARY KEY CHECK (id = 1),
    mode                      TEXT NOT NULL DEFAULT 'ACTIVE',  -- ACTIVE|AWAY|PAUSED
    last_human_interaction_at  TEXT,
    breaker_reason             TEXT,
    auto_release_enabled       INTEGER NOT NULL DEFAULT 0,      -- OFF on fresh install
    primary_follower_count     INTEGER,
    primary_follower_sampled_at TEXT,
    away_automatic             INTEGER NOT NULL DEFAULT 0,
    next_dispatch_at            TEXT,
    last_evergreen_at            TEXT,
    updated_at                 TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS review_cards (
    action_id    INTEGER NOT NULL REFERENCES action_queue(id),
    chat_id      TEXT NOT NULL,
    message_id   INTEGER,
    delivered_at TEXT NOT NULL,
    rendered     TEXT,
    closed       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (action_id, chat_id)
);

CREATE TABLE IF NOT EXISTS warmup_responses (
    user_id          TEXT NOT NULL REFERENCES candidates(user_id),
    warmup_ledger_id INTEGER NOT NULL REFERENCES execution_ledger(id),
    response_kind    TEXT NOT NULL CHECK (response_kind IN ('like','reply')),
    evidence_id      TEXT NOT NULL,
    recorded_at      TEXT NOT NULL,
    PRIMARY KEY (user_id, warmup_ledger_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,           -- visibility|reach|dry_run
    tweet_id   TEXT,
    result     TEXT,                    -- JSON
    sampled_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS outcomes (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    executed_tweet_id  TEXT NOT NULL,
    action_type        TEXT,
    likes              INTEGER,
    replies            INTEGER,
    reposts            INTEGER,
    profile_visits     INTEGER,
    follows_attributed INTEGER,
    sample_stage       TEXT,            -- '1h' | '24h'
    sampled_at         TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS follower_snapshots (
    primary_user_id TEXT NOT NULL,
    sampled_at      TEXT NOT NULL,
    follower_count  INTEGER NOT NULL CHECK (follower_count>=0),
    PRIMARY KEY (primary_user_id, sampled_at)
);

CREATE TABLE IF NOT EXISTS breaker_alerts (
    event_id INTEGER NOT NULL REFERENCES audit_log(id),
    chat_id  TEXT NOT NULL,
    PRIMARY KEY (event_id, chat_id)
);

-- Accounts seen following the primary, and what follow-back decided for each.
CREATE TABLE IF NOT EXISTS followers_seen (
    user_id  TEXT PRIMARY KEY,
    handle   TEXT,
    seen_at  TEXT NOT NULL,                -- UTC ISO
    decision TEXT NOT NULL                 -- baseline|queued|known|off_topic|spam:<reasons>
);

-- Actions the scheduler hands to the TwiX Chrome extension (execution.write_path: extension).
-- The extension may run only a WAITING job it claims in time; the adapter withdraws late ones.
CREATE TABLE IF NOT EXISTS browser_jobs (
    id              INTEGER PRIMARY KEY,
    action          TEXT NOT NULL,
    target_tweet_id TEXT,
    target_user_id  TEXT,
    content         TEXT,
    status          TEXT NOT NULL DEFAULT 'WAITING'
                    CHECK (status IN ('WAITING','CLAIMED','DONE','FAILED','WITHDRAWN')),
    created_at      TEXT NOT NULL,          -- UTC ISO
    claimed_at      TEXT,
    finished_at     TEXT,
    result          TEXT                    -- JSON confirmation or short error
);

-- Plain-words operator commands: the model's proposal, the confirmation, and each step's outcome.
CREATE TABLE IF NOT EXISTS command_plans (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL CHECK (source IN ('dashboard','telegram')),
    request     TEXT NOT NULL,
    reply       TEXT,
    steps       TEXT NOT NULL DEFAULT '[]',
    alerts      TEXT NOT NULL DEFAULT '[]',
    results     TEXT NOT NULL DEFAULT '[]',
    status      TEXT NOT NULL CHECK (status IN ('PROPOSED','RUNNING','DONE','PARTIAL','FAILED',
                                                'CANCELLED','EXPIRED','CLARIFY','REFUSED','INTERRUPTED')),
    model       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),   -- UTC, 'YYYY-MM-DD HH:MM:SS'
    expires_at  TEXT,                                      -- UTC, same format
    started_at  TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_queue_status   ON action_queue(status);
CREATE INDEX IF NOT EXISTS idx_plans_status   ON command_plans(status, created_at);
CREATE INDEX IF NOT EXISTS idx_queue_release  ON action_queue(status, auto_release_at);
CREATE INDEX IF NOT EXISTS idx_ledger_time    ON execution_ledger(executed_at);
CREATE INDEX IF NOT EXISTS idx_ledger_target ON execution_ledger(target_tweet_id);
CREATE INDEX IF NOT EXISTS idx_queue_target ON action_queue(target_tweet_id);
CREATE INDEX IF NOT EXISTS idx_audit_sampled ON audit_log(sampled_at);
CREATE INDEX IF NOT EXISTS idx_audit_kind_id ON audit_log(kind, id);
CREATE INDEX IF NOT EXISTS idx_posts_posted ON discovered_posts(datetime(posted_at));
CREATE INDEX IF NOT EXISTS idx_posts_ingested ON discovered_posts(ingested_at);
CREATE INDEX IF NOT EXISTS idx_queue_sched    ON action_queue(status, scheduled_for);
CREATE INDEX IF NOT EXISTS idx_queue_strategy ON action_queue(strategy);
CREATE INDEX IF NOT EXISTS idx_outcomes_tweet ON outcomes(executed_tweet_id);
CREATE INDEX IF NOT EXISTS idx_audit_kind_time ON audit_log(kind, sampled_at);
"""

PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA busy_timeout=5000;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
)
ADDITIONAL_COLUMNS = {
    "action_queue": {"source_url": "TEXT", "source_excerpt": "TEXT", "media_paths": "TEXT"},
    "discovered_posts": {"author_follower_count": "INTEGER"},
    "candidates": {"last_posted_at": "TEXT", "last_reply_tweet_id": "TEXT", "interest_score": "REAL",
                   "mutual_ratio": "REAL", "mutual_checked_at": "TEXT", "found_via": "TEXT",
                   "posts_checked_at": "TEXT", "follows_us_at": "TEXT"},
    "execution_ledger": {"target_user_id": "TEXT"},
    "system_state": {
        "primary_follower_count": "INTEGER", "primary_follower_sampled_at": "TEXT",
        "away_automatic": "INTEGER NOT NULL DEFAULT 0", "next_dispatch_at": "TEXT", "last_evergreen_at": "TEXT",
    },
}


def init(db_path: Path = DB_PATH) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        for p in PRAGMAS:
            con.execute(p)
        con.executescript(SCHEMA)
        con.execute("BEGIN IMMEDIATE")
        for table, columns in ADDITIONAL_COLUMNS.items():
            existing = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            for column, kind in columns.items():
                if column not in existing:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        # Singleton state row; INSERT OR IGNORE keeps re-runs idempotent.
        con.execute(
            "INSERT OR IGNORE INTO system_state (id, mode, auto_release_enabled) "
            "VALUES (1, 'ACTIVE', 0)"
        )
        con.commit()
    finally:
        con.close()


def self_check(db_path: Path = DB_PATH) -> list[str]:
    """Assert the schema is sound. Raises AssertionError on failure."""
    con = sqlite3.connect(db_path)
    try:
        journal = con.execute("PRAGMA journal_mode;").fetchone()[0]
        assert journal.lower() == "wal", f"journal_mode is {journal!r}, expected wal"

        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        expected = {
            "discovered_posts", "candidates", "action_queue",
            "execution_ledger", "system_state", "audit_log", "outcomes", "review_cards", "warmup_responses",
            "follower_snapshots", "breaker_alerts", "command_plans", "followers_seen", "browser_jobs",
        }
        missing = expected - tables
        assert not missing, f"missing tables: {missing}"

        count = con.execute("SELECT COUNT(*) FROM system_state").fetchone()[0]
        assert count == 1, f"system_state has {count} rows, expected singleton 1"
        for table, definitions in ADDITIONAL_COLUMNS.items():
            required = definitions.keys()
            columns = {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
            assert required <= columns, f"{table} missing columns: {required - columns}"

        # UNIQUE(action_type, target_tweet_id) must reject a duplicate.
        con.execute(
            "INSERT INTO action_queue (action_type, target_tweet_id, autonomy_tier) "
            "VALUES ('reply', '__selfcheck__', 3)"
        )
        dup_rejected = False
        try:
            con.execute(
                "INSERT INTO action_queue (action_type, target_tweet_id, autonomy_tier) "
                "VALUES ('reply', '__selfcheck__', 3)"
            )
        except sqlite3.IntegrityError:
            dup_rejected = True
        con.execute("DELETE FROM action_queue WHERE target_tweet_id = '__selfcheck__'")
        con.commit()
        assert dup_rejected, "UNIQUE(action_type, target_tweet_id) not enforced"
        return sorted(t for t in tables if not t.startswith("sqlite_"))
    finally:
        con.close()


if __name__ == "__main__":
    init()
    tables = self_check()
    print(f"OK  state.db ready at {DB_PATH}")
    print("    tables: " + ", ".join(tables))
    print("    WAL on, singleton system_state present, idempotency constraint verified")
