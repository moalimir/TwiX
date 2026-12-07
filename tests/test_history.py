"""Retention preserves active state, audit evidence and plan IDs."""
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from test_scheduler import _con, _add
from services.auditor.history import prune
from services.intelligence import gate


def test_pruning(tmp):
    now = datetime.now(timezone.utc)
    with closing(_con(tmp)) as con:
        for i in ("unused", "queued", "sent", "recent"):
            stamp = "2001-01-01" if i != "recent" else now.isoformat()
            con.execute("INSERT INTO discovered_posts(tweet_id,ingested_at,posted_at) VALUES (?,?,?)", (i, stamp, stamp))
        _add(con, target_tweet_id="queued")
        con.execute("INSERT INTO execution_ledger(action_type,target_tweet_id) VALUES ('reply','sent')")
        for status in ("DONE", "PROPOSED", "RUNNING", "DONE"):
            con.execute("INSERT INTO command_plans(source, request, status, created_at) VALUES ('dashboard','test',?,'2001-01-01')", (status,))
        for kind in ("gate", "gate", "breaker", "breaker"):
            con.execute("INSERT INTO audit_log(kind, sampled_at) VALUES (?,'2001-01-01')", (kind,))
        con.commit()

        prune(con, None, now)
        assert con.execute("SELECT COUNT(*) FROM discovered_posts").fetchone()[0] == 4
        prune(con, 90, now)
        assert {r[0] for r in con.execute("SELECT tweet_id FROM discovered_posts")} == {"queued", "sent", "recent"}
        assert [r[0] for r in con.execute("SELECT id FROM command_plans ORDER BY id")] == [2, 3, 4]
        assert [r[0] for r in con.execute("SELECT id FROM audit_log ORDER BY id")] == [2, 3, 4]

        sql = []
        con.set_trace_callback(sql.append)
        rows = gate._unqueued_posts(con, None, 0, now)
        con.set_trace_callback(None)
        assert [row["tweet_id"] for row in rows] == ["recent"]
        plan = con.execute("EXPLAIN QUERY PLAN " + sql[0])
        assert any("idx_posts_posted" in r[3] for r in plan)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        test_pruning(Path(d))
    print("history tests passed")
