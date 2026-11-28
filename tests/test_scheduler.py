"""Assert-based tests for the operator state machine — no Telegram, no XActions.

Run standalone:  python tests/test_scheduler.py   (also works under pytest)
"""
from __future__ import annotations

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import init_db
from services.operator import queue_ops, scheduler, stats
from services.operator.executor import make_executor
from services.operator.scheduler import LEDGER_FMT

CFG = {
    "budgets": {"active": {"writes_per_day": 12, "follows_per_day": 20, "cooldown_minutes": [3, 12]},
                "away": {"writes_per_day": 6, "follows_per_day": 0, "cooldown_minutes": [8, 20]}},
    "execution": {"dry_run": True, "scheduler_tick_minutes": [3, 5], "xactions": {}},
}
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
PAST = (NOW - timedelta(minutes=5)).isoformat()
FUTURE = (NOW + timedelta(hours=1)).isoformat()


def _con(tmp: Path) -> sqlite3.Connection:
    db = tmp / "state.db"
    init_db.init(db)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    return con


def _add(con, **o) -> int:
    d = dict(action_type="reply", target_tweet_id=None, content="a grounded point about things",
             autonomy_tier=3, status="APPROVED", injection_flag=0,
             auto_release_at=None, expires_at=None, scheduled_for=None, source="discovered")
    d.update(o)
    cur = con.execute(
        """INSERT INTO action_queue (action_type,target_tweet_id,content,autonomy_tier,status,
             injection_flag,auto_release_at,expires_at,scheduled_for,source)
           VALUES (:action_type,:target_tweet_id,:content,:autonomy_tier,:status,
             :injection_flag,:auto_release_at,:expires_at,:scheduled_for,:source)""", d)
    con.commit()
    return cur.lastrowid


def _ledger(con, action_type, mins_ago):
    ts = (NOW - timedelta(minutes=mins_ago)).strftime(LEDGER_FMT)
    con.execute("INSERT INTO execution_ledger (action_type, executed_at) VALUES (?, ?)", (action_type, ts))
    con.commit()


def test_expire_overdue(tmp_path: Path):
    con = _con(tmp_path)
    _add(con, status="PENDING_REVIEW", expires_at=PAST)
    _add(con, status="PENDING_REVIEW", expires_at=FUTURE)
    assert scheduler.expire_overdue(con, NOW) == 1
    assert con.execute("SELECT COUNT(*) FROM action_queue WHERE status='EXPIRED'").fetchone()[0] == 1


def test_promote_tier2_gated(tmp_path: Path):
    con = _con(tmp_path)
    qid = _add(con, status="PENDING_REVIEW", autonomy_tier=2, auto_release_at=PAST, expires_at=FUTURE)
    assert scheduler.promote_tier2(con, NOW) == 0          # auto-release disabled by default
    con.execute("UPDATE system_state SET auto_release_enabled=1 WHERE id=1"); con.commit()
    assert scheduler.promote_tier2(con, NOW) == 1
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "AUTO_RELEASED"
    # injection-flagged item is never auto-released
    f = _add(con, status="PENDING_REVIEW", autonomy_tier=2, auto_release_at=PAST, expires_at=FUTURE, injection_flag=1)
    assert scheduler.promote_tier2(con, NOW) == 0
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (f,)).fetchone()[0] == "PENDING_REVIEW"


def test_caps(tmp_path: Path):
    con = _con(tmp_path)
    for _ in range(11):
        _ledger(con, "reply", 60)
    assert scheduler.caps_ok(con, "reply", NOW, CFG, away=False) is True   # 11 < 12
    _ledger(con, "quote", 60)
    assert scheduler.caps_ok(con, "post", NOW, CFG, away=False) is False   # 12 writes, cap hit
    assert scheduler.caps_ok(con, "follow", NOW, CFG, away=False) is True  # separate budget
    assert scheduler.caps_ok(con, "like", NOW, CFG, away=False) is True    # uncapped


def test_dispatch_dry_run(tmp_path: Path):
    con = _con(tmp_path)
    qid = _add(con, status="APPROVED")
    res = scheduler.dispatch_one(con, CFG, make_executor(CFG), NOW)
    assert res["status"] == "dry_run"
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "DRY_RUN"
    assert con.execute("SELECT COUNT(*) FROM audit_log WHERE kind='dry_run'").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 0  # dry-run never ledgers


def test_dispatch_live_success(tmp_path: Path):
    con = _con(tmp_path)
    qid = _add(con, status="APPROVED")
    res = scheduler.dispatch_one(con, CFG, lambda row, cfg, c: {"tweet_id": "555"}, NOW)
    assert res["status"] == "executed" and res["tweet_id"] == "555"
    assert con.execute("SELECT status, executed_tweet_id FROM action_queue WHERE id=?", (qid,)).fetchone()[1] == "555"
    assert con.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 1


def test_dispatch_error_trips_breaker(tmp_path: Path):
    con = _con(tmp_path)
    _add(con, status="APPROVED")
    res = scheduler.dispatch_one(con, CFG, lambda row, cfg, c: {"error": "http_429"}, NOW)
    assert res["status"] == "failed"
    assert con.execute("SELECT mode, breaker_reason FROM system_state WHERE id=1").fetchone()[0] == "PAUSED"
    # paused halts the next tick
    assert scheduler.dispatch_one(con, CFG, lambda row, cfg, c: {"tweet_id": "x"}, NOW)["status"] == "paused"


def test_cap_blocks_dispatch(tmp_path: Path):
    con = _con(tmp_path)
    for _ in range(12):
        _ledger(con, "reply", 60)
    qid = _add(con, status="APPROVED")
    res = scheduler.dispatch_one(con, CFG, lambda row, cfg, c: {"tweet_id": "x"}, NOW)
    assert res["status"] == "cap_reached"
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "APPROVED"


def test_queue_ops(tmp_path: Path):
    con = _con(tmp_path)
    qid = queue_ops.enqueue_manual(con, "an original take worth posting here")
    assert con.execute("SELECT status, source FROM action_queue WHERE id=?", (qid,)).fetchone()[1] == "manual"
    assert len(queue_ops.list_pending(con)) == 1
    assert queue_ops.approve(con, qid) is True
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "APPROVED"
    assert queue_ops.approve(con, qid) is False      # no longer PENDING/HELD
    queue_ops.set_mode(con, "AWAY")
    assert con.execute("SELECT mode FROM system_state WHERE id=1").fetchone()[0] == "AWAY"


def test_stats(tmp_path: Path):
    con = _con(tmp_path)
    _ledger(con, "reply", 60); _ledger(con, "follow", 60)
    con.execute("INSERT INTO candidates (user_id, followback_checked_at, followed_back) VALUES ('1', datetime('now'), 1)")
    con.execute("INSERT INTO candidates (user_id, followback_checked_at, followed_back) VALUES ('2', datetime('now'), 0)")
    con.execute("INSERT INTO outcomes (executed_tweet_id, likes, replies, reposts) VALUES ('a', 3, 0, 0)")
    con.execute("INSERT INTO outcomes (executed_tweet_id, likes, replies, reposts) VALUES ('b', 0, 0, 0)")
    con.commit()
    s = stats.compute(con, NOW)
    assert s["writes_24h"] == 1 and s["follows_24h"] == 1
    assert s["followback_pct"] == 50.0 and s["engagement_rate_pct"] == 50.0


if __name__ == "__main__":
    import tempfile
    for fn in (test_expire_overdue, test_promote_tier2_gated, test_caps, test_dispatch_dry_run,
               test_dispatch_live_success, test_dispatch_error_trips_breaker, test_cap_blocks_dispatch,
               test_queue_ops, test_stats):
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d))
    print("all scheduler tests passed")
