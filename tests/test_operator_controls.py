"""Offline checks for operator schedule and mode commands."""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import init_db
from services.operator import queue_ops


def test_schedule_and_expiry(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    init_db.init(db)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    qid = queue_ops.enqueue_manual(con, "future original", scheduled_for="2026-01-01T10:00:00-04:00")
    assert con.execute("SELECT scheduled_for FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "2026-01-01T14:00:00+00:00"
    for bad in ("2026-01-01T14:00:00", "2026-01-01", "nonsense", "0001-01-01T00:00:00+01:00"):
        try:
            queue_ops.enqueue_manual(con, "invalid schedule", scheduled_for=bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid schedule {bad!r}")
    assert con.execute("SELECT COUNT(*) FROM action_queue").fetchone()[0] == 1

    con.execute("UPDATE action_queue SET expires_at='2026-01-01T13:59:00Z' WHERE id=?", (qid,))
    con.commit()
    now = datetime(2026, 1, 1, 14, tzinfo=timezone.utc)
    assert not queue_ops.approve(con, qid, now)
    con.execute("UPDATE action_queue SET expires_at='2026-01-01T14:01:00Z' WHERE id=?", (qid,))
    con.commit()
    assert queue_ops.approve(con, qid, now)
    con.close()


def test_mode_guard(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    init_db.init(db)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    assert queue_ops.set_mode(con, "AWAY")
    assert queue_ops.set_mode(con, "PAUSED")
    assert not queue_ops.set_mode(con, "ACTIVE")
    con.execute("UPDATE system_state SET mode='ACTIVE' WHERE id=1")
    con.execute("INSERT INTO action_queue (action_type, autonomy_tier, status) VALUES ('post', 3, 'EXECUTION_UNKNOWN')")
    con.commit()
    assert not queue_ops.set_mode(con, "AWAY")
    assert con.execute("SELECT mode FROM system_state WHERE id=1").fetchone()[0] == "ACTIVE"
    con.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as path:
        test_schedule_and_expiry(Path(path))
    with tempfile.TemporaryDirectory() as path:
        test_mode_guard(Path(path))
    print("operator controls tests passed")
