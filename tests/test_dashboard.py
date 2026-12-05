"""Offline checks for the desktop dashboard: auth guards, bot parity, media, reports."""
from __future__ import annotations

import base64
import json
import sqlite3
import stat
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import init_db
from services.common.config import settings
from services.dashboard import main as dashboard
from services.operator import health, media

TOKEN = "test-token-" + "x" * 32
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _call(port, path, body=None, *, token=TOKEN, host=None, ctype="application/json", raw=None):
    data = raw if raw is not None else None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data)
    if token:
        req.add_header("X-TwiX-Token", token)
    if data is not None:
        req.add_header("Content-Type", ctype)
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            payload = r.read()
            return r.status, json.loads(payload) if r.headers.get_content_type() == "application/json" else payload
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _serve(db):
    server = dashboard.make_server(0, TOKEN, settings(), db)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def test_guards_and_review_flow(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    init_db.init(db)
    server, port = _serve(db)
    try:
        # Static shell is public and locked down; data needs the token and a loopback Host.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as r:
            assert r.status == 200 and "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
        assert _call(port, "/api/overview", token=None)[0] == 401
        assert _call(port, "/api/overview", token="wrong")[0] == 401
        assert _call(port, "/api/overview", host="evil.example:80")[0] == 403
        assert _call(port, "/api/compose/post", {"text": "x"}, ctype="text/plain")[0] == 415
        assert _call(port, "/api/compose/post", raw=b"x" * (dashboard.MAX_BODY + 1))[0] == 413
        assert _call(port, "/api/compose/post", raw=b"[1]")[0] == 400

        status, o = _call(port, "/api/overview")
        assert status == 200 and o["mode"] == "ACTIVE" and o["dry_run"] is True and not o["live"]
        assert any("list_id" in n for n in o["notices"])

        status, res = _call(port, "/api/compose/post", {"text": "A sharp original about prefix caching."})
        assert status == 200
        qid = res["id"]
        row = next(r for r in _call(port, "/api/queue")[1] if r["id"] == qid)
        assert row["status"] == "PENDING_REVIEW" and row["can_approve"]

        # A stale revision cannot approve; an edit changes the revision.
        assert _call(port, f"/api/queue/{qid}/approve", {"revision": "stale"})[0] == 409
        assert _call(port, f"/api/queue/{qid}/hold", {})[0] == 200  # the editor holds before editing
        assert _call(port, f"/api/queue/{qid}/edit", {"text": "Edited original about prefix caching."})[0] == 200
        assert _call(port, f"/api/queue/{qid}/approve", {"revision": row["revision"]})[0] == 409
        row = _call(port, f"/api/queue/{qid}")[1]
        assert row["status"] == "HELD" and row["content"].startswith("Edited")
        assert _call(port, f"/api/queue/{qid}/approve", {"revision": row["revision"]})[0] == 200
        assert all(r["id"] != qid for r in _call(port, "/api/queue")[1])
        assert any(r["id"] == qid for r in _call(port, "/api/queue?scope=recent")[1])
        assert _call(port, "/api/queue/999999")[0] == 404

        # Controls reuse the bot's guards.
        assert "PAUSED" in _call(port, "/api/control/killswitch", {})[1]["message"]
        assert _call(port, "/api/overview")[1]["mode"] == "PAUSED"
        assert _call(port, "/api/control/mode", {"mode": "AWAY"})[0] == 409
        assert _call(port, "/api/control/resume", {})[1]["message"] == "resumed (ACTIVE)"
        assert _call(port, "/api/control/mode", {"mode": "AWAY"})[0] == 200
        assert _call(port, "/api/overview")[1]["mode"] == "AWAY"
        assert _call(port, "/api/control/pause", {})[1]["message"] == "PAUSED"
        assert _call(port, "/api/control/reconcile", {"id": True, "outcome": "sent"})[0] == 400
        assert _call(port, "/api/control/reconcile", {"id": qid, "outcome": "unsent", "tweet_id": "5"})[0] == 400
        assert _call(port, "/api/control/reconcile", {"id": qid, "outcome": "unsent"})[0] == 409

        # Remaining bot commands and input validation at the boundary.
        assert _call(port, "/api/compose/post", {"text": "  "})[0] == 400
        assert _call(port, "/api/compose/post", {"text": "later", "scheduled_for": "2026-01-01T10:00:00"})[0] == 400
        assert _call(port, "/api/compose/like", {"target": "abc"})[0] == 400
        assert _call(port, "/api/compose/like", {"target": "1234"})[0] == 200
        assert _call(port, "/api/compose/like", {"target": "1234"})[0] == 409
        assert _call(port, "/api/compose/response", {"user_id": "7", "response_kind": "like", "evidence_id": "8"})[0] == 409
        assert _call(port, "/api/compose/response", {"user_id": "7", "response_kind": "boost", "evidence_id": "8"})[0] == 400
        assert _call(port, "/api/compose/reply_help", {"tweet_id": "123"})[0] == 403
        assert _call(port, "/api/queue/999/drop", {})[0] == 409
        assert _call(port, "/api/nope")[0] == 404
    finally:
        server.shutdown()
        server.server_close()

    con = sqlite3.connect(db)
    assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "APPROVED"
    # The dashboard never dispatches: nothing reaches the ledger.
    assert con.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 0
    con.close()


def test_media_upload_and_preview(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    init_db.init(db)
    folder = tmp_path / "media"
    with patch.object(media, "MEDIA_DIR", folder):
        server, port = _serve(db)
        try:
            data = base64.b64encode(PNG).decode()
            assert _call(port, "/api/compose/media", {"caption": "A chart", "data": "not base64!"})[0] == 400
            assert _call(port, "/api/compose/media", {"caption": "A chart",
                                                      "data": base64.b64encode(b"MZ" * 40).decode()})[0] == 415
            assert _call(port, "/api/compose/media", {"caption": "see https://x.y", "data": data})[0] == 400
            status, res = _call(port, "/api/compose/media", {"caption": "A chart worth reading", "data": data})
            assert status == 200
            # Re-uploading the same image reuses the queue item, like a Telegram retry.
            assert _call(port, "/api/compose/media", {"caption": "A chart worth reading", "data": data})[1]["id"] == res["id"]
            item = _call(port, f"/api/queue/{res['id']}")[1]
            assert item["media_count"] == 1 and item["revision"]
            status, body = _call(port, f"/api/queue/{res['id']}/media/0")
            assert status == 200 and body == PNG
            assert _call(port, f"/api/queue/{res['id']}/media/1")[0] == 404
            assert _call(port, f"/api/queue/{res['id']}/approve", {"revision": item["revision"]})[0] == 200
        finally:
            server.shutdown()
            server.server_close()
    assert [p.name.startswith("desktop-") for p in folder.iterdir()] == [True]


def test_reports_and_health(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    init_db.init(db)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    with con:
        con.executemany("INSERT INTO action_queue (action_type, content, autonomy_tier, status, source) VALUES (?,?,?,?,?)",
                        [("reply", "a", 3, "DRY_RUN", "discovered"), ("reply", "b", 3, "REJECTED", "discovered"),
                         ("quote", "c", 3, "EXPIRED", "curated"), ("like", None, 1, "APPROVED", "manual")])
        con.execute("INSERT INTO audit_log (kind, result) VALUES ('dry_run', '{}')")
        con.execute("INSERT INTO audit_log (kind, result) VALUES ('gate_rejection', ?)", (json.dumps(["length", "emoji"]),))
        con.execute("INSERT INTO audit_log (kind, result) VALUES ('breaker', 'burner_unavailable')")
    from datetime import datetime, timezone
    r = dashboard.reports(con, settings(), datetime.now(timezone.utc))
    assert r["daily"]["dry_runs"][-1]["value"] == 1 and len(r["daily"]["drafted"]) == 14
    lanes = {g["name"]: g for g in r["lanes"]}
    assert lanes["discovered"]["acceptance_pct"] == 50.0 and lanes["curated"]["expired"] == 1
    assert "manual" not in lanes  # Tier 1 reactions are not human decisions
    assert {f["name"] for f in r["gate_failures"]} == {"length", "emoji"}
    assert r["breakers"][0]["name"] == "burner_unavailable"
    results = health.check(con, settings(), probes=False)
    assert {r["name"] for r in results} >= {"Telegram bot", "Worker · last discovery write"}
    assert "Worker" in health.format_health(results)
    con.close()


def test_token_persists_privately(tmp_path: Path) -> None:
    path = tmp_path / "token"
    first = dashboard.load_token(path)
    assert len(first) >= 32 and dashboard.load_token(path) == first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert dashboard.load_token(path, rotate=True) != first


if __name__ == "__main__":
    for test in (test_guards_and_review_flow, test_media_upload_and_preview, test_reports_and_health,
                 test_token_persists_privately):
        with tempfile.TemporaryDirectory() as d:
            test(Path(d))
    print("dashboard tests passed")
