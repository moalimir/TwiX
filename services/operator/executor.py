"""Execution backends: dry-run (default) and a live write adapter.

Contract: `executor(row, cfg, con) -> dict` returning one of
  {"dry_run": True}             — logged to audit_log, no ledger, no write
  {"tweet_id": "<id>"}          — a content write was confirmed
  {"ok": True}                 — a non-content action was confirmed
  {"blocked": "<reason>", "trip": bool} — nothing was sent; the item goes back to the queue
  {"error": "<reason>", "uncertain": bool} — failure or unknown outcome

`execution.write_path` picks the adapter: `browser` (the selected engine driving a dedicated
profile, scripts/browser_adapter.py), `extension` (the TwiX Chrome extension in the
operator's own Chrome, scripts/extension_adapter.py). Every adapter is a CLI that prints one JSON confirmation.
Exit 3 means "not sent, try later"; exit 4 means "not sent, pause" (login, challenge, wrong
account). Any other failure leaves the outcome uncertain.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone

from services.common.config import ROOT
from services.common.db import audit_healthy
from services.common.transport import failure_reason
from services.operator.media import post_paths

log = logging.getLogger("twix.operator.executor")
WRITE_TYPES = ("reply", "quote", "post")
BUILTIN_PATHS = {  # write_path -> (adapter script, timeout seconds)
    "browser": ("scripts/browser_adapter.py", 150),
    "extension": ("scripts/extension_adapter.py", 200),
}
NOT_SENT, NOT_SENT_PAUSE = 3, 4


def write_path(cfg: dict) -> str:
    path = cfg["execution"].get("write_path", "browser")
    return path if isinstance(path, str) else ""


def live_enabled(cfg: dict) -> bool:
    return cfg["execution"].get("dry_run") is False


CLAIM_ENV = "TWIX_QUEUE_ID"  # set only by live_execute for the adapter it launches


def claim_problem(con, cfg: dict, action: str, tweet_id: str | None, user_id: str | None,
                  queue_id: str | None) -> str | None:
    """Why a write adapter must not act, or None when the scheduler claimed exactly this action with
    live writes on. Run by hand, an adapter would skip dry run, the caps and the ledger."""
    if not live_enabled(cfg):
        return "dry run is on: nothing is sent"
    if not (queue_id or "").isdecimal():
        return "no scheduler claim: writes go through the scheduler only"
    row = con.execute("SELECT action_type, target_tweet_id, target_user_id FROM action_queue "
                      "WHERE id=? AND status='EXECUTING'", (int(queue_id),)).fetchone()
    if row is None or (row[0], row[1] or "", row[2] or "") != (action, tweet_id or "", user_id or ""):
        return "the scheduler claim does not match this action"
    return None


def media_upload_ready(cfg: dict) -> bool:
    browser = cfg["execution"].get("browser") or {}
    return write_path(cfg) == "browser" and isinstance(browser, dict) and browser.get("media_upload_verified") is True


def claim_can_launch(con, qid: int) -> bool:
    return con.execute(
        """SELECT 1 FROM action_queue WHERE id=? AND status='EXECUTING'
           AND EXISTS (SELECT 1 FROM system_state WHERE id=1 AND mode!='PAUSED')""", (qid,),
    ).fetchone() is not None


def confirmed_tweet_id(value, target_id=None) -> str | None:
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = value.lstrip("0")
        if value and value != str(target_id).lstrip("0"):
            return value
    return None


def dry_run_execute(row: dict, cfg: dict, con) -> dict:
    try:
        paths = post_paths(row.get("media_paths"), row["action_type"], row.get("content"))
    except ValueError:
        return {"error": "invalid_media_post"}
    sample = {"action": row["action_type"], "user_id": row.get("target_user_id"), "content": row.get("content")}
    if paths:
        sample["media_paths"] = paths
    con.execute(
        "INSERT INTO audit_log (kind, tweet_id, result) VALUES ('dry_run', ?, ?)",
        (row.get("target_tweet_id"), json.dumps(sample)),
    )
    log.info("DRY-RUN %s -> %r", row["action_type"], (row.get("content") or "")[:80])
    return {"dry_run": True}


def live_execute(row: dict, cfg: dict, con) -> dict:
    """Invoke an selected built-in adapter that prints one JSON confirmation object."""
    try:
        paths = post_paths(row.get("media_paths"), row["action_type"], row.get("content"))
    except ValueError:
        return {"error": "invalid_media_post"}
    adapter = BUILTIN_PATHS.get(write_path(cfg))
    if adapter is None:
        return {"error": "unsupported_write_path"}
    if paths and not media_upload_ready(cfg):
        return {"blocked": "media_upload_unverified"}
    user_id, tweet_id = row.get("target_user_id"), row.get("target_tweet_id")
    if row["action_type"] in ("follow", "unfollow") and (not user_id or confirmed_tweet_id(user_id) != user_id):
        return {"error": "invalid_target"}
    script, timeout = adapter
    cmd = [sys.executable, str(ROOT / script), row["action_type"], tweet_id or "", user_id or "",
           row.get("content") or "", *paths]
    try:
        with con:
            # Order process creation against every SQLite pause, even from another service.
            con.execute("BEGIN IMMEDIATE")
            if not claim_can_launch(con, row["id"]):
                return {"blocked": "paused"}
            if not audit_healthy(con, datetime.now(timezone.utc)):
                return {"blocked": "audit_stale"}
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                       env={**os.environ, CLAIM_ENV: str(row["id"])})
    except FileNotFoundError:
        return {"error": "adapter_not_installed"}
    with process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            return {"error": "adapter_timeout", "uncertain": True}
    if process.returncode in (NOT_SENT, NOT_SENT_PAUSE):
        pause = process.returncode == NOT_SENT_PAUSE
        return {"blocked": (failure_reason(stderr or stdout) or "write_refused") if pause else "write_path_unavailable",
                "trip": pause}
    if process.returncode != 0:
        return {"error": failure_reason(stderr or stdout) or "adapter_error", "uncertain": True}
    try:
        confirmation = json.loads(stdout)
    except (TypeError, ValueError):
        return {"error": "adapter_unconfirmed", "uncertain": True}
    if not isinstance(confirmation, dict) or confirmation.get("ok") is False or confirmation.get("error"):
        return {"error": "adapter_unconfirmed", "uncertain": True}
    if row["action_type"] in WRITE_TYPES:
        tid = confirmed_tweet_id(confirmation.get("tweet_id"), row.get("target_tweet_id"))
        if tid:
            return {"tweet_id": tid}
    elif confirmation.get("ok") is True:
        return {"ok": True}
    return {"error": "adapter_unconfirmed", "uncertain": True}


def make_executor(cfg: dict):
    """dry-run by default; the live write adapter only when execution.dry_run is false."""
    return live_execute if live_enabled(cfg) else dry_run_execute
