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
    "budgets": {"active": {"writes_per_day": 12, "follows_per_day": 20, "warmups_per_day": 1,
                          "unfollows_per_day": 1, "cooldown_minutes": [0, 0]},
                "away": {"writes_per_day": 6, "follows_per_day": 0, "warmups_per_day": 1,
                         "cooldown_minutes": [0, 0]}},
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


def test_invalid_saved_hours_pause_dispatch(tmp_path):
    con = _con(tmp_path)
    _add(con)
    cfg = {**CFG, "mode": {"waking_hours": [24, 24]}}
    assert scheduler.dispatch_one(con, cfg, None, NOW)["status"] == "invalid_waking_hours"
    assert tuple(con.execute("SELECT mode, breaker_reason FROM system_state").fetchone()) == ("PAUSED", "invalid_waking_hours")
    assert con.execute("SELECT status FROM action_queue").fetchone()[0] == "APPROVED"
    assert con.execute("SELECT result FROM audit_log WHERE kind='breaker'").fetchone()[0] == "invalid_waking_hours"


def test_expire_overdue(tmp_path: Path):
    con = _con(tmp_path)
    _add(con, status="PENDING_REVIEW", expires_at=PAST)
    _add(con, status="PENDING_REVIEW", expires_at=FUTURE)
    for status in ("HELD", "APPROVED", "AUTO_RELEASED"):
        _add(con, status=status, expires_at="2026-01-01T08:00:00-04:00")
    assert scheduler.expire_overdue(con, NOW) == 4
    assert con.execute("SELECT COUNT(*) FROM action_queue WHERE status='EXPIRED'").fetchone()[0] == 4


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
    assert scheduler.caps_ok(con, "like", NOW, CFG, away=False) is True
    _ledger(con, "like", 60)
    assert not scheduler.caps_ok(con, "bookmark", NOW, CFG, away=False)


def test_auto_release_rechecks_away_threshold_and_switch(tmp_path: Path):
    con = _con(tmp_path)
    earlier = _add(con, status="AUTO_RELEASED", autonomy_tier=2, auto_release_at=PAST, expires_at=FUTURE)
    eligible = _add(con, status="PENDING_REVIEW", autonomy_tier=2, auto_release_at=PAST, expires_at=FUTURE)
    with con:
        con.execute("UPDATE system_state SET mode='AWAY', auto_release_enabled=1 WHERE id=1")
        con.execute("UPDATE action_queue SET critic_score=8.8 WHERE id=?", (earlier,))
        con.execute("UPDATE action_queue SET critic_score=9.1 WHERE id=?", (eligible,))
    assert scheduler.promote_tier2(con, NOW) == 1
    assert scheduler.pop_ready(con, NOW)["id"] == eligible
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (earlier,)).fetchone()[0] == "PENDING_REVIEW"
    con.execute("UPDATE system_state SET auto_release_enabled=0 WHERE id=1")
    assert scheduler.promote_tier2(con, NOW) == 0
    assert scheduler.pop_ready(con, NOW) is None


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
    qid = _add(con, status="APPROVED")
    res = scheduler.dispatch_one(con, CFG, lambda row, cfg, c: {"error": "xactions_not_installed"}, NOW)
    assert res["status"] == "failed"
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "FAILED"
    assert con.execute("SELECT mode, breaker_reason FROM system_state WHERE id=1").fetchone()[0] == "PAUSED"
    # paused halts the next tick
    assert scheduler.dispatch_one(con, CFG, lambda row, cfg, c: {"tweet_id": "x"}, NOW)["status"] == "paused"


def test_failed_ledger_commit_never_replays_send(tmp_path: Path):
    con = _con(tmp_path)
    qid = _add(con)
    con.execute("""CREATE TEMP TRIGGER fail_record BEFORE INSERT ON execution_ledger
                   BEGIN SELECT RAISE(ABORT, 'simulated ledger failure'); END""")
    calls = []

    def execute(row, cfg, db):
        assert not db.in_transaction
        calls.append(row["id"])
        return {"tweet_id": "555"}

    assert scheduler.dispatch_one(con, CFG, execute, NOW)["status"] == "execution_unknown"
    con.close()
    con = _con(tmp_path)
    assert tuple(con.execute("SELECT mode, breaker_reason FROM system_state").fetchone()) == (
        "PAUSED", "execution_interrupted")
    assert scheduler.dispatch_one(con, CFG, execute, NOW)["status"] == "paused"
    assert calls == [qid]
    assert not scheduler.clear(con)
    con.commit()
    assert scheduler.reconcile(con, qid, "sent", "555")
    assert not scheduler.reconcile(con, qid, "sent", "555")
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "EXECUTED"
    assert [r[0] for r in con.execute("SELECT executed_tweet_id FROM execution_ledger")] == ["555"]
    assert con.execute("SELECT mode FROM system_state").fetchone()[0] == "PAUSED"


def test_restart_recovers_claim_and_serializes_dispatch(tmp_path: Path):
    con = _con(tmp_path)
    qid = _add(con)
    _add(con)
    other = _con(tmp_path)

    class SimulatedProcessExit(BaseException):
        pass

    def execute(row, cfg, db):
        assert other.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "EXECUTING"
        assert scheduler.dispatch_one(other, CFG, execute, NOW)["status"] == "execution_pending"
        scheduler.trip(other, "killswitch")
        other.commit()
        assert not scheduler.reconcile(other, qid, "unsent")
        raise SimulatedProcessExit

    try:
        scheduler.dispatch_one(con, CFG, execute, NOW)
    except SimulatedProcessExit:
        pass
    else:
        raise AssertionError("dispatch should have been interrupted")
    con.close()
    assert scheduler.recover_execution(other)
    assert scheduler.reconcile(other, qid, "unsent")
    assert not scheduler.reconcile(other, qid, "unsent")
    assert other.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 0
    assert scheduler.clear(other)
    other.commit()
    assert scheduler.dispatch_one(other, CFG, lambda *_: {"tweet_id": "700"}, NOW)["status"] == "executed"


def test_ambiguous_results_pause_for_reconciliation(tmp_path: Path):
    con = _con(tmp_path)
    for result, reason in (({}, "execution_unconfirmed"),
                           ({"error": "xactions_timeout", "uncertain": True}, "xactions_timeout"),
                           ({"error": "http_429", "uncertain": True}, "http_429")):
        qid = _add(con)
        res = scheduler.dispatch_one(con, CFG, lambda *_: result, NOW)
        assert res == {"status": "execution_unknown", "id": qid, "reason": reason}
        assert tuple(con.execute("SELECT mode, breaker_reason FROM system_state").fetchone()) == ("PAUSED", reason)
        assert not queue_ops.set_mode(con, "ACTIVE")
        assert scheduler.reconcile(con, qid, "unsent")
        assert scheduler.clear(con)
        con.commit()
    assert con.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 0


def test_dispatch_compares_schedule_and_expiry_as_instants(tmp_path: Path):
    con = _con(tmp_path)
    bad_id = _add(con, action_type="post", scheduled_for="not a timestamp")
    original_id = _add(con, action_type="post", scheduled_for="2026-01-01T10:00:00-04:00")
    stale_id = _add(con, status="PENDING_REVIEW", expires_at="2026-01-01T12:00:00.000001Z")
    assert queue_ops.approve(con, stale_id, NOW)
    execute = make_executor(CFG)
    assert scheduler.dispatch_one(con, CFG, execute, NOW + timedelta(microseconds=1))["status"] == "idle"
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (stale_id,)).fetchone()[0] == "EXPIRED"
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (bad_id,)).fetchone()[0] == "HELD"
    assert not queue_ops.approve(con, bad_id, NOW)
    later = NOW + timedelta(hours=2)
    assert scheduler.dispatch_one(con, CFG, execute, later - timedelta(microseconds=1))["status"] == "idle"
    assert scheduler.dispatch_one(con, CFG, execute, later) == {"status": "dry_run", "id": original_id}
    naive_id = _add(con, action_type="post", scheduled_for="2026-01-01T14:00:00")
    assert scheduler.dispatch_one(con, CFG, execute, later) == {"status": "dry_run", "id": naive_id}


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
    stamp = NOW.strftime(LEDGER_FMT)
    mature = (NOW - timedelta(days=15)).strftime(LEDGER_FMT)
    for uid, followed_back in (("1", 1), ("2", 0)):
        con.execute("INSERT INTO candidates (user_id,followed_at,followback_checked_at,followed_back) VALUES (?,?,?,?)",
                    (uid, mature, stamp, followed_back))
        con.execute("INSERT INTO execution_ledger (action_type,target_user_id,executed_at) VALUES ('follow',?,?)",
                    (uid, mature))
    for tid, action, engagement in (("a", "reply", 3), ("b", "reply", 0), ("c", "post", 9)):
        con.execute("INSERT INTO execution_ledger (action_type,executed_tweet_id,executed_at) VALUES (?,?,?)",
                    (action, tid, mature))
        con.execute("INSERT INTO outcomes (executed_tweet_id,likes,replies,reposts,sample_stage,sampled_at) "
                    "VALUES (?,?,0,0,'24h',?)", (tid, engagement, stamp))
    con.execute("INSERT INTO outcomes (executed_tweet_id,likes,replies,reposts,sample_stage,sampled_at) "
                "VALUES ('b',2,0,0,'1h',?)", (stamp,))
    con.executemany("INSERT INTO follower_snapshots VALUES (?,?,?)",
                    [("7", mature, 100), ("7", stamp, 110), ("99", mature, 820)])
    con.commit()
    s = stats.compute(con, NOW)
    assert s["writes_24h"] == 1 and s["follows_24h"] == 1
    assert s["followback_pct"] == 50.0 and s["engagement_rate_pct"] == 50.0
    assert s["replies_sampled"] == 2 and s["followback_checked"] == 2 and s["follower_delta"] == 10


if __name__ == "__main__":
    import tempfile
    for fn in (test_invalid_saved_hours_pause_dispatch, test_expire_overdue, test_promote_tier2_gated, test_caps,
               test_auto_release_rechecks_away_threshold_and_switch, test_dispatch_dry_run,
               test_dispatch_live_success, test_dispatch_error_trips_breaker, test_failed_ledger_commit_never_replays_send,
               test_restart_recovers_claim_and_serializes_dispatch, test_ambiguous_results_pause_for_reconciliation,
               test_dispatch_compares_schedule_and_expiry_as_instants, test_cap_blocks_dispatch,
               test_queue_ops, test_stats):
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d))
    print("all scheduler tests passed")
