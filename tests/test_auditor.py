"""Assert-based tests for the auditor + learning — no twscrape, no network.

Run standalone:  python tests/test_auditor.py   (also works under pytest)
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
from services.auditor import audit, learn

CFG = {
    "budgets": {"active": {"writes_per_day": 12}},
    "breakers": {"critic_reject_rate_max": 0.60, "injection_spike_max": 3},
    "audit": {"reach_zero_run": 3},
    "learning": {"persona_top_n": 5},
    "growth": {"strategies": ["a", "b"], "bandit_enabled": True, "bandit_explore_rate": 0.2},
}
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _con(tmp: Path) -> sqlite3.Connection:
    db = tmp / "state.db"
    init_db.init(db)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    return con


def _led(con, tid, atype, mins_ago):
    ts = (NOW - timedelta(minutes=mins_ago)).strftime(audit.LEDGER_FMT)
    con.execute("INSERT INTO execution_ledger (action_type, executed_tweet_id, executed_at) VALUES (?,?,?)",
                (atype, tid, ts))
    con.commit()


def test_pure_helpers() -> None:
    assert audit.visibility_ok("5", ["1", "5", "9"]) is True
    assert audit.visibility_ok("5", ["1", "2"]) is False
    assert audit.reach_decayed([1, 0, 0, 0], 3) is True
    assert audit.reach_decayed([1, 1, 0], 3) is False
    assert audit.reach_decayed([0, 0], 3) is False          # not enough samples
    assert audit.reach_decayed([0, None, 0], 3) is False


def test_due_and_record(tmp_path: Path) -> None:
    con = _con(tmp_path)
    _led(con, "t1", "reply", 70)
    due = audit.due_for_sampling(con, NOW)
    assert ("t1", "reply", "1h") in due and ("t1", "reply", "24h") not in due
    audit.record_outcome(con, "t1", "reply", {"likes": 3, "replies": 1, "reposts": 0}, "1h")
    con.commit()
    assert audit.due_for_sampling(con, NOW) == []            # 1h taken, 24h not yet due


def test_breakers(tmp_path: Path) -> None:
    con = _con(tmp_path)
    with con:
        for _ in range(3):
            audit.record_audit(con, "gate", "rejected", NOW)
        audit.record_audit(con, "gate", "enqueued", NOW)
    assert audit.critic_reject_rate(con, NOW) == 0.0
    assert audit.evaluate_breakers(con, CFG, NOW) is None

    with con:
        for _ in range(3):
            audit.record_audit(con, "critic_decision", "rejected", NOW)
        audit.record_audit(con, "critic_decision", "accepted", NOW - timedelta(hours=24))
        audit.record_audit(con, "critic_decision", "rejected", NOW - timedelta(hours=25))
        audit.record_audit(con, "critic_decision", "rejected", NOW + timedelta(hours=1))
        audit.record_audit(con, "critic_decision", "unavailable", NOW)
    assert audit.critic_reject_rate(con, NOW) == 0.75
    assert audit.evaluate_breakers(con, CFG, NOW) == "critic_reject_rate"
    for _ in range(4):
        con.execute("INSERT INTO action_queue (action_type, autonomy_tier, injection_flag) VALUES ('reply',3,1)")
    con.commit()
    assert audit.injection_count(con, NOW) == 4
    for _ in range(13):
        _led(con, None, "reply", 60)
    assert audit.ledger_anomaly(con, NOW, CFG) is True
    assert audit.evaluate_breakers(con, CFG, NOW) in ("critic_reject_rate", "injection_spike", "ledger_anomaly")


def test_injection_breaker_counts_gate_events_and_flagged_rows(tmp_path: Path) -> None:
    con = _con(tmp_path)
    boundary = NOW - timedelta(hours=24)
    recent = boundary.strftime(audit.LEDGER_FMT)
    stale = (boundary - timedelta(seconds=1)).strftime(audit.LEDGER_FMT)
    with con:
        con.executemany(
            """INSERT INTO action_queue
               (action_type, target_tweet_id, autonomy_tier, injection_flag, status, created_at)
               VALUES ('reply', ?, 3, ?, ?, ?)""",
            [("legacy", 1, "PENDING_REVIEW", recent), ("rejected", 1, "REJECTED", recent),
             ("survivor", 0, "PENDING_REVIEW", recent), ("stale", 1, "REJECTED", stale)],
        )
        con.executemany(
            "INSERT INTO audit_log (kind, tweet_id, sampled_at) VALUES (?, ?, ?)",
            [("gate_rejection", "rejected", recent), ("gate_injection", "stale", stale)],
        )
    assert audit.injection_count(con, NOW) == 2
    assert audit.evaluate_breakers(con, CFG, NOW) is None

    with con:
        con.execute("INSERT INTO audit_log (kind, tweet_id, sampled_at) VALUES ('gate_injection', ?, ?)",
                    ("survivor", recent))
    assert audit.injection_count(con, NOW) == 3
    assert audit.evaluate_breakers(con, CFG, NOW) == "injection_spike"
    con.close()


def test_evaluate_clean(tmp_path: Path) -> None:
    con = _con(tmp_path)
    assert audit.evaluate_breakers(con, CFG, NOW) is None


def test_repeat_duplicate_breaker(tmp_path: Path) -> None:
    con = _con(tmp_path)
    for offset in (1, 2, 25):
        audit.record_audit(con, "gate_rejection", '[{"flags":["dup_self"]}]', NOW - timedelta(hours=offset))
    assert audit.evaluate_breakers(con, CFG, NOW) is None
    audit.record_audit(con, "gate_rejection", '[{"flags":["dup_thread"]}]', NOW)
    assert audit.evaluate_breakers(con, CFG, NOW) == "duplicate_spike"
    con.close()


def test_learn(tmp_path: Path) -> None:
    con = _con(tmp_path)
    con.execute("INSERT INTO action_queue (action_type, autonomy_tier, content, strategy, executed_tweet_id, status) "
                "VALUES ('reply',3,'winning take','a','t1','EXECUTED')")
    con.execute("INSERT INTO action_queue (action_type, autonomy_tier, content, strategy, executed_tweet_id, status) "
                "VALUES ('quote',3,'weak take','b','t2','EXECUTED')")
    _led(con, "t1", "reply", 1500)
    _led(con, "t2", "quote", 1500)
    con.execute("INSERT INTO outcomes (executed_tweet_id, action_type, likes, replies, reposts, sample_stage) "
                "VALUES ('t1','reply',10,2,1,'24h')")
    con.execute("INSERT INTO outcomes (executed_tweet_id, action_type, likes, replies, reposts, sample_stage) "
                "VALUES ('t2','reply',0,0,0,'24h')")
    con.commit()
    assert learn.top_performers(con)[0] == "winning take"
    scores = learn.strategy_scores(con)
    assert scores["early_reply_mid_tier"] > scores["quote_amplify"]
    w = learn.allocate({"a": 5, "b": 1}, ["a", "b"], 0.2)
    assert w["a"] == 0.9 and w["b"] == 0.1                   # best gets 1-explore + share
    path = tmp_path / "persona_learned.md"
    assert learn.refresh_persona(con, CFG, path=path, now=NOW) == 1
    assert "winning take" in path.read_text() and "weak take" not in path.read_text()
    assert learn.refresh_persona(con, CFG, path=path, now=NOW + timedelta(days=6)) == 0
    assert learn.refresh_persona(con, CFG, path=path, now=NOW + timedelta(days=7)) == 1


if __name__ == "__main__":
    import tempfile
    test_pure_helpers()
    for fn in (test_due_and_record, test_breakers, test_injection_breaker_counts_gate_events_and_flagged_rows,
               test_evaluate_clean, test_repeat_duplicate_breaker, test_learn):
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d))
    print("all auditor tests passed")
