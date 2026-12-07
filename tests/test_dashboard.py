"""Offline checks for the desktop dashboard: auth guards, bot parity, media, reports."""
from __future__ import annotations

import base64
import json
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import init_db
from services.common import config
from services.dashboard import editable, jobs, main as dashboard, read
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
    # Repo defaults only: the operator's settings.local.yaml must not change test outcomes.
    server = dashboard.make_server(0, TOKEN, config.base_settings(), db)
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
    r = read.reports(con, config.base_settings(), datetime.now(timezone.utc))
    assert r["daily"]["dry_runs"][-1]["value"] == 1 and len(r["daily"]["drafted"]) == 14
    lanes = {g["name"]: g for g in r["lanes"]}
    assert lanes["discovered"]["acceptance_pct"] == 50.0 and lanes["curated"]["expired"] == 1
    assert "manual" not in lanes  # Tier 1 reactions are not human decisions
    assert {f["name"] for f in r["gate_failures"]} == {"length", "emoji"}
    assert r["breakers"][0]["name"] == "burner_unavailable"
    results = health.check(con, config.base_settings(), probes=False)
    assert {r["name"] for r in results} >= {"Telegram bot", "Worker · last discovery write"}
    assert "Worker" in health.format_health(results)
    con.close()


def test_settings_runs_and_private_tools(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    init_db.init(db)
    local = tmp_path / "settings.local.yaml"
    commands = {"echo": ("Echo", ["-c", "print('hello from job')"])}
    with patch.object(config, "LOCAL_PATH", local), patch.object(jobs, "COMMANDS", commands):
        config.settings.cache_clear()
        server, port = _serve(db)
        try:
            view = _call(port, "/api/settings")[1]
            paths = {f["path"] for g in view["groups"] for f in g["fields"]}
            assert "discovery.primary_handle" in paths and "execution.dry_run" not in paths
            assert {l["path"] for l in view["locked"]} >= {"execution.dry_run", "execution.live_without_telegram"}

            # Locked and unknown keys are refused; values are validated at the boundary.
            assert _call(port, "/api/settings", {"set": {"execution.dry_run": False}})[0] == 400
            assert _call(port, "/api/settings", {"set": {"budgets.active.writes_per_day": 999}})[0] == 400
            assert _call(port, "/api/settings", {"set": {"growth.reply_post_ratio": [60, 30]}})[0] == 400
            assert _call(port, "/api/settings", {"set": {"mode.timezone": "Mars/Base"}})[0] == 400
            assert _call(port, "/api/settings", {"set": {"discovery.list_id": "12a"}})[0] == 400
            assert _call(port, "/api/settings", {"set": {"mode.waking_hours": [24, 24]}})[0] == 400
            assert _call(port, "/api/settings", {"set": {"execution.scheduler_tick_minutes": [22, 6]}})[0] == 400
            assert not local.exists()
            for hours in ([22, 6], [0, 24], [8, 8]):
                assert _call(port, "/api/settings", {"set": {"mode.waking_hours": hours}})[0] == 200
                assert config.local_overrides()["mode"]["waking_hours"] == hours

            status, res = _call(port, "/api/settings", {"set": {
                "discovery.primary_handle": "@Example_1", "discovery.search_terms": ["a b", "c"],
                "content.reply_help_enabled": True, "budgets.active.writes_per_day": "8"}})
            assert status == 200 and stat.S_IMODE(local.stat().st_mode) == 0o600
            saved = config.local_overrides()
            assert saved["discovery"]["primary_handle"] == "Example_1"
            assert saved["budgets"]["active"]["writes_per_day"] == 8
            # The running dashboard applies saved settings at once.
            assert not any("primary_handle is unset" in n for n in _call(port, "/api/overview")[1]["notices"])
            assert _call(port, "/api/compose/reply_help", {"tweet_id": "123"})[0] == 422  # enabled; unknown post
            field = next(f for g in _call(port, "/api/settings")[1]["groups"] for f in g["fields"]
                         if f["path"] == "budgets.active.writes_per_day")
            assert field["value"] == 8 and field["overridden"]
            assert _call(port, "/api/settings", {"reset": ["budgets.active.writes_per_day"]})[0] == 200
            assert "budgets" not in config.local_overrides()

            # Private replies: validated, never stored.
            assert _call(port, "/api/private_reply", {"goal": "g", "excerpt": "e"})[0] == 400
            assert _call(port, "/api/private_reply", {"goal": "", "excerpt": "e", "hosted": False})[0] == 400

            for endpoint in ("paste", "push", "assign", "check"):
                assert _call(port, f"/api/sessions/{endpoint}", {})[0] == 404

            # One-shot jobs run as child processes and report their output.
            assert _call(port, "/api/jobs/nope", {})[0] == 404
            assert _call(port, "/api/jobs/echo", {})[0] == 200
            for _ in range(100):
                job = _call(port, "/api/jobs")[1][0]
                if not job["running"]:
                    break
                time.sleep(0.05)
            assert job["exit_code"] == 0 and "hello from job" in job["output"] and job["outcome"] == "Done."
            assert _call(port, "/api/jobs/echo/stop", {})[0] == 409
        finally:
            server.shutdown()
            server.server_close()
            config.settings.cache_clear()
    # Every real job explains itself; sign-in jobs ask before Stop; exit codes read in plain words.
    assert set(jobs.HELP) == set(jobs.COMMANDS) and jobs.INTERACTIVE <= set(jobs.COMMANDS)
    assert jobs.status("burner_login")["interactive"] and "empty Chrome window" in jobs.status("burner_login")["help"]
    assert jobs.outcome(-15).startswith("Stopped") and jobs.outcome(4).startswith("Paused") and jobs.outcome(None) == ""
    assert jobs.outcome(1).startswith("Failed")
    # A primary account that is also a burner is flagged.
    cfg = {"discovery": {"primary_handle": "@Burner_1"}}
    assert health.identity_overlap(cfg, {"burner_1"}) and not health.identity_overlap(cfg, {"other"})
    cfg = {"discovery": {"primary_handle": "primary"}, "execution": {"dry_run": False}}
    assert health.live_probe(cfg, telegram=True)["ok"] is True
    assert health.live_probe(cfg, telegram=False)["ok"] is False
    assert health.live_probe({"execution": cfg["execution"]}, telegram=True)["ok"] is False
    cfg["execution"]["write_path"] = "unused"
    assert health.live_probe(cfg, telegram=True)["ok"] is False
    assert editable.clean("candidates.follower_band", [10, 20]) == [10, 20]


def test_setup_checklist_and_primary_handle(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    init_db.init(db)
    local = tmp_path / "settings.local.yaml"
    chat = {"name": "Chat", "ok": True, "detail": "9Router answers"}
    burners = {"name": "Discovery burners", "ok": False, "detail": "No discovery burner"}
    seen = tmp_path / "primary-status.json"
    with (patch.object(config, "LOCAL_PATH", local), patch.object(health, "_chat_probe", lambda cfg: chat),
          patch.object(read, "PRIMARY_STATUS", seen),
          patch.object(health, "_burner_probe", lambda: burners), patch.object(health, "burner_handles", lambda: {"reader1"})):
        config.settings.cache_clear()
        server, port = _serve(db)
        try:
            status, steps = _call(port, "/api/setup")
            assert status == 200 and [s["title"] for s in steps][:3] == [
                "Connect the model gateway", "Sign in the primary account", "Sign in a discovery burner"]
            done = {s["title"]: s["ok"] for s in steps}
            assert done["Connect the model gateway"] and done["Choose what to discover"]  # repo search terms
            assert done["Sign in the primary account"] is False and done["Run a dry-run discovery"] is False
            assert steps[1]["jobs"] == ["browser_login", "browser_check"] and steps[-1]["commands"]

            # a sign-in job's JSON result saves the handle once; a burner never becomes the primary
            output = ["DevTools listening", '{"ok": true, "username": "reader1"}']
            jobs.remember_primary(output)
            assert "discovery burner" in output[-1] and not config.local_overrides()
            output = ["noise {", '{"ok": true, "username": "Main_1"}']
            jobs.remember_primary(output)
            assert config.local_overrides()["discovery"]["primary_handle"] == "Main_1"
            jobs.remember_primary(['{"ok": true, "username": "other"}'])  # already set: kept
            assert config.settings()["discovery"]["primary_handle"] == "Main_1"
            assert _call(port, "/api/setup")[1][1]["ok"] is True

            # the primary's last check shows which X app it gets; a missing write hook undoes the step
            seen.write_text('{"handle": "main_1", "app": "new web app", "write_hooks": "ok", "at": "2026-12-06T10:00:00+00:00"}')
            step = _call(port, "/api/setup")[1][1]
            assert step["ok"] is True and "X's new web app, write hooks ok (checked" in step["detail"]
            seen.write_text('{"handle": "Main_1", "app": "classic layout", "write_hooks": "missing: like"}')
            assert _call(port, "/api/setup")[1][1]["ok"] is False
        finally:
            server.shutdown()
            config.settings.cache_clear()


def test_token_persists_privately(tmp_path: Path) -> None:
    path = tmp_path / "token"
    first = dashboard.load_token(path)
    assert len(first) >= 32 and dashboard.load_token(path) == first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert dashboard.load_token(path, rotate=True) != first


def test_service_start_keeps_token_out_of_logs(tmp_path: Path) -> None:
    import io

    class Server:
        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    out = io.StringIO()  # not a terminal, like systemd or launchd
    with patch.object(dashboard, "load_token", return_value=TOKEN), \
            patch.object(dashboard, "make_server", return_value=Server()), \
            patch.object(sys, "argv", ["dashboard"]), patch.object(sys, "stdout", out):
        dashboard.main()
    assert TOKEN not in out.getvalue() and "http://127.0.0.1:8787 (token in data/dashboard_token)" in out.getvalue()


if __name__ == "__main__":
    for test in (test_guards_and_review_flow, test_media_upload_and_preview, test_reports_and_health,
                 test_settings_runs_and_private_tools, test_setup_checklist_and_primary_handle,
                 test_token_persists_privately,
                 test_service_start_keeps_token_out_of_logs):
        with tempfile.TemporaryDirectory() as d:
            test(Path(d))
    print("dashboard tests passed")
