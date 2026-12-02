"""Offline confirmation checks for the live CLI adapter."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.operator import media
from services.operator.executor import dry_run_execute, make_executor, xactions_execute

CFG = {"execution": {"xactions": {"command": ["adapter", "{action}", "{content}", "{target}"]}}}
REPLY = {"id": 1, "action_type": "reply", "content": "specific reply", "target_tweet_id": "123"}


def _connection():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE system_state (id INTEGER, mode TEXT);
        CREATE TABLE action_queue (id INTEGER, status TEXT);
        CREATE TABLE audit_log (id INTEGER, kind TEXT, result TEXT, sampled_at TEXT);
        INSERT INTO system_state VALUES (1, 'ACTIVE');
        INSERT INTO action_queue VALUES (1, 'EXECUTING');
        INSERT INTO audit_log VALUES (1, 'audit_health', 'ok', datetime('now'));
    """)
    return con


def _execute(row, *, stdout="", stderr="", returncode=0, cfg=CFG, argv=None):
    process = MagicMock(returncode=returncode)
    with closing(_connection()) as con:
        def start(*_args, **_kwargs):
            assert con.in_transaction
            return process

        def communicate(*, timeout):
            assert not con.in_transaction and timeout == 120
            return stdout, stderr

        process.communicate.side_effect = communicate
        with patch("services.operator.executor.subprocess.Popen", side_effect=start) as popen:
            result = xactions_execute({"id": 1, **row}, cfg, con)
    target_key = "target_user_id" if row["action_type"] in ("follow", "unfollow") else "target_tweet_id"
    popen.assert_called_once_with(
        argv or ["adapter", row["action_type"], row.get("content") or "", row.get(target_key) or ""],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return result


def test_content_confirmation():
    assert _execute(REPLY, stdout='{"tweet_id":"456"}') == {"tweet_id": "456"}
    assert _execute(REPLY, stdout='{"tweet_id":456}') == {"tweet_id": "456"}
    for output in ('', '/status/456', '{"id":"456"}', '{"tweet_id":"123"}',
                   '{"tweet_id":"00123"}', '{"tweet_id":null}', '{"tweet_id":true}',
                   '{"tweet_id":"0"}', '{"tweet_id":"456","ok":false}'):
        assert _execute(REPLY, stdout=output) == {"error": "xactions_unconfirmed", "uncertain": True}


def test_non_content_confirmation():
    for action in ("follow", "unfollow", "like", "bookmark"):
        row = {"action_type": action, "target_tweet_id": "123", "target_user_id": "456"}
        assert _execute(row, stdout='{"ok":true}') == {"ok": True}
        assert _execute(row, stdout='{"ok":"true"}') == {"error": "xactions_unconfirmed", "uncertain": True}


def test_failure_classification():
    assert _execute(REPLY, stderr="HTTP 429", returncode=1) == {
        "error": "http_429", "uncertain": True,
    }
    process = MagicMock()
    process.communicate.side_effect = subprocess.TimeoutExpired("adapter", 120)
    with closing(_connection()) as con:
        with patch("services.operator.executor.subprocess.Popen", return_value=process):
            assert xactions_execute(REPLY, CFG, con) == {"error": "xactions_timeout", "uncertain": True}
        process.kill.assert_called_once()
        process.wait.assert_called_once()
        with patch("services.operator.executor.subprocess.Popen", side_effect=FileNotFoundError):
            assert xactions_execute(REPLY, CFG, con) == {"error": "xactions_not_installed"}


def test_invalid_command_rejected_before_launch():
    for command in ("adapter {action}", ["adapter", "{missing}"], ["adapter", "{}"]):
        cfg = {"execution": {"xactions": {"command": command}}}
        with patch("services.operator.executor.subprocess.Popen") as popen:
            assert xactions_execute(REPLY, cfg, None) == {"error": "xactions_invalid_command"}
            popen.assert_not_called()


def test_launch_rechecks_pause_and_audit_health():
    with closing(_connection()) as con, patch("services.operator.executor.subprocess.Popen") as popen:
        with con:
            con.execute("UPDATE system_state SET mode='PAUSED'")
        assert xactions_execute(REPLY, CFG, con) == {"blocked": "paused"}
        with con:
            con.execute("UPDATE system_state SET mode='ACTIVE'")
            con.execute("UPDATE audit_log SET sampled_at=datetime('now','-1 hour')")
        assert xactions_execute(REPLY, CFG, con) == {"blocked": "audit_stale"}
        popen.assert_not_called()


def test_live_exec_requires_boolean_false():
    assert make_executor({"execution": {"dry_run": False}}) is xactions_execute
    assert make_executor({"execution": {}}) is dry_run_execute
    for value in (None, True, 0, "false", ""):
        assert make_executor({"execution": {"dry_run": value}}) is dry_run_execute


def test_subprocess_adapter_contract():
    script = "import json, sys\nassert sys.argv[1:] == ['follow', '456']\nprint(json.dumps(dict(ok=True)))"
    cfg = {"execution": {"xactions": {"command": [sys.executable, "-c", script, "{action}", "{target}"]}}}
    with closing(_connection()) as con:
        assert xactions_execute({"id": 1, "action_type": "follow", "target_user_id": "456"}, cfg, con) == {"ok": True}
        with patch("services.operator.executor.subprocess.Popen") as popen:
            assert xactions_execute({"action_type": "follow"}, cfg, con) == {"error": "xactions_invalid_target"}
            popen.assert_not_called()


def test_media_adapter(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    paths = [root / "b, $1.png", root / "a.jpg"]
    for path in paths:
        path.write_bytes(b"attachment")
    paths = list(map(str, paths))
    row = {"action_type": "post", "content": "Caption", "media_paths": json.dumps(paths)}
    xa = {"command": ["adapter", "{action}", "{media}", "{content}"], "media_upload_verified": True}
    cfg = {"execution": {"xactions": xa}}
    argv = ["adapter", "post", *paths, "Caption"]
    with patch.object(media, "MEDIA_DIR", root):
        assert _execute(row, cfg=cfg, argv=argv, stdout='{"tweet_id":"456"}') == {"tweet_id": "456"}
        assert _execute(row, cfg=cfg, argv=argv, stdout='{"ok":true}') == {
            "error": "xactions_unconfirmed", "uncertain": True,
        }
        assert _execute(REPLY, cfg=cfg, argv=["adapter", "reply", REPLY["content"]],
                        stdout='{"tweet_id":456}') == {"tweet_id": "456"}
        with patch("services.operator.executor.subprocess.Popen") as popen:
            for overrides in ({"media_upload_verified": None}, {"media_upload_verified": "true"},
                              {"media_upload_verified": 1}, {"command": ["adapter", "--media={media}"]},
                              {"command": ["{media}", "{content}"]}, {"command": ["adapter", "{media}", "{media}"]}):
                assert xactions_execute(row, {"execution": {"xactions": {**xa, **overrides}}}, None) == {
                    "blocked": "media_upload_unverified",
                }
            outside = tmp_path / "outside.png"
            outside.write_bytes(b"outside")
            symlink = root / "linked.png"
            symlink.symlink_to(outside)
            for bad in ("", "not json", "null", "{}", "[]", '[null]', '[1]', '["relative.png"]',
                        json.dumps([str(outside)]), json.dumps([str(symlink)]),
                        json.dumps([str(root / "missing.png")])):
                corrupt = {**row, "media_paths": bad}
                assert xactions_execute(corrupt, cfg, None) == {"error": "invalid_media_post"}
                assert dry_run_execute(corrupt, cfg, None) == {"error": "invalid_media_post"}
            assert xactions_execute({**row, "action_type": "reply"}, cfg, None) == {"error": "invalid_media_post"}
            assert xactions_execute({**row, "content": "Caption\0"}, cfg, None) == {"error": "invalid_media_post"}
            popen.assert_not_called()


if __name__ == "__main__":
    test_content_confirmation()
    test_non_content_confirmation()
    test_failure_classification()
    test_invalid_command_rejected_before_launch()
    test_launch_rechecks_pause_and_audit_health()
    test_live_exec_requires_boolean_false()
    test_subprocess_adapter_contract()
    with tempfile.TemporaryDirectory() as directory:
        test_media_adapter(Path(directory))
    print("all executor tests passed")
