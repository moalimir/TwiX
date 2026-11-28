"""Execution backends: dry-run (default) and XActions browser automation.

Contract: `executor(row, cfg, con) -> dict` returning one of
  {"dry_run": True}             — logged to audit_log, no ledger, no write
  {"tweet_id": "<id>"|None}     — a real write succeeded
  {"error": "<reason>"}         — a typed failure the scheduler maps to a breaker

XActions is invoked as a configured CLI (subprocess); its exact command is
operator-set because the tool's invocation is environment-specific.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess

log = logging.getLogger("twix.operator.executor")


def dry_run_execute(row: dict, cfg: dict, con) -> dict:
    con.execute(
        "INSERT INTO audit_log (kind, tweet_id, result) VALUES ('dry_run', ?, ?)",
        (row.get("target_tweet_id"),
         json.dumps({"action": row["action_type"], "content": row.get("content")})),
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


def _parse_tweet_id(out: str) -> str | None:
    m = re.search(r"/status/(\d+)", out) or re.search(r'"id(?:_str)?"\s*:\s*"?(\d+)', out)
    return m.group(1) if m else None


def xactions_execute(row: dict, cfg: dict, con) -> dict:
    """Invoke the configured XActions CLI for one action. Live-only."""
    xa = cfg["execution"]["xactions"]
    template = xa.get("command")  # e.g. ["node","xactions","{action}","--text","{content}","--target","{target}"]
    if not template:
        return {"error": "xactions_not_configured"}
    cmd = [str(p).format(action=row["action_type"],
                         content=row.get("content") or "",
                         target=row.get("target_tweet_id") or "") for p in template]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=xa.get("timeout", 120))
    except subprocess.TimeoutExpired:
        return {"error": "xactions_timeout"}
    except FileNotFoundError:
        return {"error": "xactions_not_installed"}
    if out.returncode != 0:
        return {"error": _classify(out.stderr or out.stdout)}
    return {"tweet_id": _parse_tweet_id(out.stdout)}


def make_executor(cfg: dict):
    """dry-run by default; live XActions only when execution.dry_run is false."""
    return dry_run_execute if cfg["execution"].get("dry_run", True) else xactions_execute
