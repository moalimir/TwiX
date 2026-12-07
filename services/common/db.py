"""Shared SQLite connection helper. Schema is owned by scripts/init_db.py."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "state.db"

# WAL is set once at init and persists in the file header; only per-connection
# pragmas are re-applied here.
_PRAGMAS = (
    "PRAGMA busy_timeout=5000;",
    "PRAGMA foreign_keys=ON;",
)


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    """Open state.db with row access by name. Fails closed if the DB is absent."""
    if not db_path.exists():
        raise RuntimeError(
            f"state.db not found at {db_path}; run scripts/init_db.py first"
        )
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    for p in _PRAGMAS:
        con.execute(p)
    return con


def mode(con: sqlite3.Connection) -> str:
    """Current operating mode: ACTIVE | AWAY | PAUSED."""
    return con.execute("SELECT mode FROM system_state WHERE id = 1").fetchone()["mode"]


def target_tracked(con: sqlite3.Connection, tweet_id: str) -> bool:
    return con.execute(
        "SELECT 1 FROM action_queue WHERE action_type IN ('reply','quote') AND target_tweet_id=?",
        (tweet_id,),
    ).fetchone() is not None


def audit_healthy(con: sqlite3.Connection, now: datetime) -> bool:
    stamp = now.isoformat()
    row = con.execute(
        """SELECT result='ok' AND datetime(sampled_at) BETWEEN datetime(?, '-30 minutes') AND datetime(?)
           FROM audit_log WHERE kind='audit_health' ORDER BY id DESC LIMIT 1""", (stamp, stamp),
    ).fetchone()
    return bool(row and row[0])
