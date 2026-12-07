"""Offline confirmation checks for the live CLI adapter."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.operator import media
from services.operator.executor import CLAIM_ENV, claim_problem, dry_run_execute, make_executor, live_execute

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = [sys.executable, str(ROOT / "scripts/browser_adapter.py")]
CFG = {"execution": {}}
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


def _execute(row, *, stdout="", stderr="", returncode=0, cfg=CFG, argv=None, expected_timeout=150):
    process = MagicMock(returncode=returncode)
    with closing(_connection()) as con:
        def start(*_args, **_kwargs):
            assert con.in_transaction
            return process

        def communicate(*, timeout):
            assert not con.in_transaction and timeout == expected_timeout
            return stdout, stderr

        process.communicate.side_effect = communicate
        with patch("services.operator.executor.subprocess.Popen", side_effect=start) as popen:
            result = live_execute({"id": 1, **row}, cfg, con)
    popen.assert_called_once_with(
        argv or [*ADAPTER, row["action_type"], row.get("target_tweet_id") or "",
                 row.get("target_user_id") or "", row.get("content") or ""],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=ANY,
    )
    assert popen.call_args.kwargs["env"][CLAIM_ENV] == "1"  # the adapter checks this claim
    return result


def test_content_confirmation():
    assert _execute(REPLY, stdout='{"tweet_id":"456"}') == {"tweet_id": "456"}
    assert _execute(REPLY, stdout='{"tweet_id":456}') == {"tweet_id": "456"}
    for output in ('', '/status/456', '{"id":"456"}', '{"tweet_id":"123"}',
                   '{"tweet_id":"00123"}', '{"tweet_id":null}', '{"tweet_id":true}',
                   '{"tweet_id":"0"}', '{"tweet_id":"456","ok":false}'):
        assert _execute(REPLY, stdout=output) == {"error": "adapter_unconfirmed", "uncertain": True}


def test_non_content_confirmation():
    for action in ("follow", "unfollow", "like", "bookmark"):
        row = {"action_type": action, "target_tweet_id": "123", "target_user_id": "456"}
        assert _execute(row, stdout='{"ok":true}') == {"ok": True}
        assert _execute(row, stdout='{"ok":"true"}') == {"error": "adapter_unconfirmed", "uncertain": True}


def test_failure_classification():
    assert _execute(REPLY, stderr="HTTP 429", returncode=1) == {
        "error": "http_429", "uncertain": True,
    }
    # X answering the click with a 5xx may hide a created post: unknown outcome, never "not sent"
    unknown = "browser_adapter: Unconfirmed: X answered the post with HTTP 503: check X, then reconcile"
    assert _execute(REPLY, stderr=unknown, returncode=1) == {"error": "adapter_error", "uncertain": True}
    process = MagicMock()
    process.communicate.side_effect = subprocess.TimeoutExpired("adapter", 120)
    with closing(_connection()) as con:
        with patch("services.operator.executor.subprocess.Popen", return_value=process):
            assert live_execute(REPLY, CFG, con) == {"error": "adapter_timeout", "uncertain": True}
        process.kill.assert_called_once()
        process.wait.assert_called_once()
        with patch("services.operator.executor.subprocess.Popen", side_effect=FileNotFoundError):
            assert live_execute(REPLY, CFG, con) == {"error": "adapter_not_installed"}


def test_invalid_command_rejected_before_launch():
    for path in ("typo", [], None):
        cfg = {"execution": {"write_path": path}}
        with patch("services.operator.executor.subprocess.Popen") as popen:
            assert live_execute(REPLY, cfg, None) == {"error": "unsupported_write_path"}
            popen.assert_not_called()


def test_launch_rechecks_pause_and_audit_health():
    with closing(_connection()) as con, patch("services.operator.executor.subprocess.Popen") as popen:
        with con:
            con.execute("UPDATE system_state SET mode='PAUSED'")
        assert live_execute(REPLY, CFG, con) == {"blocked": "paused"}
        with con:
            con.execute("UPDATE system_state SET mode='ACTIVE'")
            con.execute("UPDATE audit_log SET sampled_at=datetime('now','-1 hour')")
        assert live_execute(REPLY, CFG, con) == {"blocked": "audit_stale"}
        popen.assert_not_called()


def test_live_exec_requires_boolean_false():
    assert make_executor({"execution": {"dry_run": False}}) is live_execute
    assert make_executor({"execution": {}}) is dry_run_execute
    for value in (None, True, 0, "false", ""):
        assert make_executor({"execution": {"dry_run": value}}) is dry_run_execute


def test_subprocess_adapter_contract():
    with tempfile.TemporaryDirectory() as d:
        script = Path(d) / "adapter.py"
        script.write_text("""import sys
assert sys.argv[1:] == ['follow', '', '456', '']
print('{"ok":true}')
""")
        with patch.dict("services.operator.executor.BUILTIN_PATHS", {"browser": (str(script), 150)}), closing(_connection()) as con:
            assert live_execute({"id": 1, "action_type": "follow", "target_user_id": "456"}, CFG, con) == {"ok": True}
            assert live_execute({"action_type": "follow"}, CFG, con) == {"error": "invalid_target"}


def test_media_adapter(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    paths = [root / "b, $1.png", root / "a.jpg"]
    for path in paths:
        path.write_bytes(b"attachment")
    paths = list(map(str, paths))
    row = {"action_type": "post", "content": "Caption", "media_paths": json.dumps(paths)}
    cfg = {"execution": {"browser": {"media_upload_verified": True}}}
    argv = [*ADAPTER, "post", "", "", "Caption", *paths]
    with patch.object(media, "MEDIA_DIR", root):
        assert _execute(row, cfg=cfg, argv=argv, stdout='{"tweet_id":"456"}') == {"tweet_id": "456"}
        assert _execute(row, cfg=cfg, argv=argv, stdout='{"ok":true}') == {
            "error": "adapter_unconfirmed", "uncertain": True,
        }
        assert _execute(REPLY, cfg=cfg, argv=[*ADAPTER, "reply", "123", "", REPLY["content"]],
                        stdout='{"tweet_id":456}') == {"tweet_id": "456"}
        with patch("services.operator.executor.subprocess.Popen") as popen:
            for value in (None, "true", 1, False):
                assert live_execute(row, {"execution": {"browser": {"media_upload_verified": value}}}, None) == {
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
                assert live_execute(corrupt, cfg, None) == {"error": "invalid_media_post"}
                assert dry_run_execute(corrupt, cfg, None) == {"error": "invalid_media_post"}
            assert live_execute({**row, "action_type": "reply"}, cfg, None) == {"error": "invalid_media_post"}
            assert live_execute({**row, "content": "Caption\0"}, cfg, None) == {"error": "invalid_media_post"}
            popen.assert_not_called()


def test_write_needs_live_scheduler_claim():
    """A write adapter run by hand (no claim) or in dry run does nothing."""
    con = sqlite3.connect(":memory:")
    con.executescript("""CREATE TABLE action_queue (id INTEGER, status TEXT, action_type TEXT,
                         target_tweet_id TEXT, target_user_id TEXT);
                         INSERT INTO action_queue VALUES (7, 'EXECUTING', 'reply', '123', NULL),
                                                         (8, 'APPROVED', 'like', '5', NULL);""")
    live, dry = {"execution": {"dry_run": False}}, {"execution": {"dry_run": True}}
    assert claim_problem(con, live, "reply", "123", "", "7") is None
    assert "dry run" in claim_problem(con, dry, "reply", "123", "", "7")
    assert "dry run" in claim_problem(con, {"execution": {}}, "reply", "123", "", "7")
    assert "no scheduler claim" in claim_problem(con, live, "reply", "123", "", None)
    for args in (("reply", "999", "", "7"), ("post", "", "", "7"), ("like", "5", "", "8"), ("reply", "123", "", "9")):
        assert "does not match" in claim_problem(con, live, *args), args


if __name__ == "__main__":
    test_write_needs_live_scheduler_claim()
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
