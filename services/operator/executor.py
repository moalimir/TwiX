"""Execution backends: dry-run (default) and XActions browser automation.

Contract: `executor(row, cfg, con) -> dict` returning one of
  {"dry_run": True}             — logged to audit_log, no ledger, no write
  {"tweet_id": "<id>"}          — a content write was confirmed
  {"ok": True}                 — a non-content action was confirmed
  {"error": "<reason>", "uncertain": bool} — failure or unknown outcome

XActions is invoked as a configured CLI (subprocess); its exact command is
operator-set because the tool's invocation is environment-specific.
"""
from __future__ import annotations

import json
import logging
import subprocess

log = logging.getLogger("twix.operator.executor")
WRITE_TYPES = ("reply", "quote", "post")


def confirmed_tweet_id(value, target_id=None) -> str | None:
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = value.lstrip("0")
        if value and value != str(target_id).lstrip("0"):
            return value
    return None


def dry_run_execute(row: dict, cfg: dict, con) -> dict:
    con.execute(
        "INSERT INTO audit_log (kind, tweet_id, result) VALUES ('dry_run', ?, ?)",
        (row.get("target_tweet_id"),
         json.dumps({"action": row["action_type"], "user_id": row.get("target_user_id"), "content": row.get("content")})),
    )
    log.info("DRY-RUN %s -> %r", row["action_type"], (row.get("content") or "")[:80])
    return {"dry_run": True}


def _classify(text: str) -> str:
    t = (text or "").lower()
    if "cloudflare" in t or "challenge" in t:
        return "challenge"
    if "429" in t:
        return "http_429"
    if "403" in t:
        return "http_403"
    if "cookie" in t or "auth" in t or "login" in t:
        return "expired_cookie"
    return "xactions_error"


def xactions_execute(row: dict, cfg: dict, con) -> dict:
    """Invoke an operator-configured CLI that prints one JSON confirmation object."""
    xa = cfg["execution"]["xactions"]
    template = xa.get("command")
    if not template:
        return {"error": "xactions_not_configured"}
    if not isinstance(template, list):
        return {"error": "xactions_invalid_command"}
    user_id, tweet_id = row.get("target_user_id"), row.get("target_tweet_id")
    if row["action_type"] in ("follow", "unfollow") and (not user_id or confirmed_tweet_id(user_id) != user_id):
        return {"error": "xactions_invalid_target"}
    try:
        cmd = [str(p).format(action=row["action_type"],
                             content=row.get("content") or "",
                             target=(user_id if row["action_type"] in ("follow", "unfollow") else tweet_id) or "",
                             target_user_id=user_id or "", target_tweet_id=tweet_id or "") for p in template]
    except (ValueError, KeyError, IndexError, AttributeError):
        return {"error": "xactions_invalid_command"}
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=xa.get("timeout", 120))
    except subprocess.TimeoutExpired:
        return {"error": "xactions_timeout", "uncertain": True}
    except FileNotFoundError:
        return {"error": "xactions_not_installed"}
    if out.returncode != 0:
        return {"error": _classify(out.stderr or out.stdout), "uncertain": True}
    try:
        confirmation = json.loads(out.stdout)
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
    return dry_run_execute if cfg["execution"].get("dry_run", True) else xactions_execute
