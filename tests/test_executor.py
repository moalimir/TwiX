"""Offline confirmation checks for the live CLI adapter."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.operator.executor import xactions_execute

CFG = {"execution": {"xactions": {"command": ["adapter", "{action}", "{content}", "{target}"]}}}
REPLY = {"action_type": "reply", "content": "specific reply", "target_tweet_id": "123"}


def _execute(row, *, stdout="", stderr="", returncode=0):
    with patch("services.operator.executor.subprocess.run", return_value=SimpleNamespace(
            stdout=stdout, stderr=stderr, returncode=returncode)) as run:
        result = xactions_execute(row, CFG, None)
    run.assert_called_once_with(
        ["adapter", row["action_type"], row.get("content") or "", row.get("target_tweet_id") or ""],
        capture_output=True, text=True, timeout=120,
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
        row = {"action_type": action, "target_tweet_id": "123"}
        assert _execute(row, stdout='{"ok":true}') == {"ok": True}
        assert _execute(row, stdout='{"ok":"true"}') == {"error": "xactions_unconfirmed", "uncertain": True}


def test_failure_classification():
    assert _execute(REPLY, stderr="HTTP 429", returncode=1) == {
        "error": "http_429", "uncertain": True,
    }
    with patch("services.operator.executor.subprocess.run", side_effect=subprocess.TimeoutExpired("adapter", 120)):
        assert xactions_execute(REPLY, CFG, None) == {"error": "xactions_timeout", "uncertain": True}
    with patch("services.operator.executor.subprocess.run", side_effect=FileNotFoundError):
        assert xactions_execute(REPLY, CFG, None) == {"error": "xactions_not_installed"}


def test_invalid_command_rejected_before_launch():
    for command in ("adapter {action}", ["adapter", "{missing}"], ["adapter", "{}"]):
        cfg = {"execution": {"xactions": {"command": command}}}
        with patch("services.operator.executor.subprocess.run") as run:
            assert xactions_execute(REPLY, cfg, None) == {"error": "xactions_invalid_command"}
            run.assert_not_called()


if __name__ == "__main__":
    test_content_confirmation()
    test_non_content_confirmation()
    test_failure_classification()
    test_invalid_command_rejected_before_launch()
    print("all executor tests passed")
