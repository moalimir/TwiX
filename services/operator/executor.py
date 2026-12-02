"""Execution backends: dry-run (default) and XActions browser automation.

Contract: `executor(row, cfg, con) -> dict` returning one of
  {"dry_run": True}             — logged to audit_log, no ledger, no write
  {"tweet_id": "<id>"}          — a content write was confirmed
  {"ok": True}                 — a non-content action was confirmed
  {"blocked": "<reason>"}      — the launch guard refused to start the adapter
  {"error": "<reason>", "uncertain": bool} — failure or unknown outcome

XActions is invoked as a configured CLI (subprocess); its exact command is
operator-set because the tool's invocation is environment-specific.
"""
from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timezone

from services.common.db import audit_healthy
from services.common.transport import failure_reason
from services.operator.media import post_paths

log = logging.getLogger("twix.operator.executor")
WRITE_TYPES = ("reply", "quote", "post")


def live_enabled(cfg: dict) -> bool:
    return cfg["execution"].get("dry_run") is False


def media_upload_ready(cfg: dict) -> bool:
    xa = cfg["execution"].get("xactions")
    if not isinstance(xa, dict) or xa.get("media_upload_verified") is not True:
        return False
    command = xa.get("command")
    return isinstance(command, list) and command.count("{media}") == 1 and command[0] != "{media}"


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


def xactions_execute(row: dict, cfg: dict, con) -> dict:
    """Invoke an operator-configured CLI that prints one JSON confirmation object."""
    try:
        paths = post_paths(row.get("media_paths"), row["action_type"], row.get("content"))
    except ValueError:
        return {"error": "invalid_media_post"}
    if paths and not media_upload_ready(cfg):
        return {"blocked": "media_upload_unverified"}
    xa = cfg["execution"]["xactions"]
    template = xa.get("command")
    if not template:
        return {"error": "xactions_not_configured"}
    if not isinstance(template, list):
        return {"error": "xactions_invalid_command"}
    user_id, tweet_id = row.get("target_user_id"), row.get("target_tweet_id")
    if row["action_type"] in ("follow", "unfollow") and (not user_id or confirmed_tweet_id(user_id) != user_id):
        return {"error": "xactions_invalid_target"}
    if template[0] == "{media}":
        return {"error": "xactions_invalid_command"}
    cmd = []
    try:
        for arg in template:
            if arg == "{media}":
                cmd.extend(paths)
            else:
                cmd.append(str(arg).format(action=row["action_type"], content=row.get("content") or "",
                                           target=(user_id if row["action_type"] in ("follow", "unfollow")
                                                   else tweet_id) or "",
                                           target_user_id=user_id or "", target_tweet_id=tweet_id or ""))
    except (ValueError, KeyError, IndexError, AttributeError):
        return {"error": "xactions_invalid_command"}
    try:
        with con:
            # Order process creation against every SQLite pause, even from another service.
            con.execute("BEGIN IMMEDIATE")
            if not claim_can_launch(con, row["id"]):
                return {"blocked": "paused"}
            if not audit_healthy(con, datetime.now(timezone.utc)):
                return {"blocked": "audit_stale"}
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError:
        return {"error": "xactions_not_installed"}
    with process:
        try:
            stdout, stderr = process.communicate(timeout=xa.get("timeout", 120))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            return {"error": "xactions_timeout", "uncertain": True}
    if process.returncode != 0:
        return {"error": failure_reason(stderr or stdout) or "xactions_error", "uncertain": True}
    try:
        confirmation = json.loads(stdout)
    except (TypeError, ValueError):
        return {"error": "xactions_unconfirmed", "uncertain": True}
    if not isinstance(confirmation, dict) or confirmation.get("ok") is False or confirmation.get("error"):
        return {"error": "xactions_unconfirmed", "uncertain": True}
    if row["action_type"] in WRITE_TYPES:
        tid = confirmed_tweet_id(confirmation.get("tweet_id"), row.get("target_tweet_id"))
        if tid:
            return {"tweet_id": tid}
    elif confirmation.get("ok") is True:
        return {"ok": True}
    return {"error": "xactions_unconfirmed", "uncertain": True}


def make_executor(cfg: dict):
    """dry-run by default; live XActions only when execution.dry_run is false."""
    return xactions_execute if live_enabled(cfg) else dry_run_execute
