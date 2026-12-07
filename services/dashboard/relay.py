"""Relay between the scheduler's extension adapter and the TwiX Chrome extension.

The dashboard never creates jobs: scripts/extension_adapter.py (launched by the scheduler, the
only dispatcher) writes them. The extension claims one through here only when the Chrome profile
it runs in is signed in to the primary account, and only while the job is still WAITING, so a
withdrawn or late job can never run.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from services.common.config import extension_primary_id
from services.dashboard.read import ApiError

CLAIM_WINDOW = timedelta(seconds=75)  # matches the adapter's claim wait
RESULT_FIELDS = ("tweet_id", "ok")


def claim(con, cfg: dict, body: dict) -> dict:
    match = re.fullmatch(r'"?u(?:%3D|=)([1-9][0-9]{0,19})"?', str(body.get("twid", "")))
    uid = match[1] if match else None
    if not uid or uid != extension_primary_id(cfg) or not cfg.get("discovery", {}).get("primary_handle"):
        raise ApiError(403, "This Chrome profile is not signed in to the primary account")
    now = datetime.now(timezone.utc)
    with con:
        row = con.execute(
            """UPDATE browser_jobs SET status='CLAIMED', claimed_at=?
               WHERE id=(SELECT id FROM browser_jobs WHERE status='WAITING' AND created_at>=?
                         ORDER BY id LIMIT 1)
               RETURNING id, action, target_tweet_id, target_user_id, content""",
            (now.isoformat(), (now - CLAIM_WINDOW).isoformat()),
        ).fetchone()
    if row is None:
        return {"job": None}
    handle = (cfg.get("discovery", {}).get("primary_handle") or "").lstrip("@")
    return {"job": {**dict(row), "handle": handle, "user_id": uid}}


def result(con, body: dict) -> dict:
    jid = body.get("id")
    if type(jid) is not int:
        raise ApiError(400, "Give the job id")
    error = body.get("error")
    if error is not None:  # not_sent: nothing was clicked; pause: X showed a login, challenge, or wrong account
        status, text = "FAILED", json.dumps({"error": str(error)[:200], "not_sent": body.get("not_sent") is True,
                                             "pause": body.get("pause") is True})
    else:
        confirmation = {k: body[k] for k in RESULT_FIELDS if k in body}
        if confirmation.get("ok") is not True and not str(confirmation.get("tweet_id") or "").isdecimal():
            raise ApiError(400, "Give tweet_id, ok: true, or error")
        status, text = "DONE", json.dumps(confirmation)
    with con:
        changed = con.execute("UPDATE browser_jobs SET status=?, result=?, finished_at=? "
                              "WHERE id=? AND status='CLAIMED'",
                              (status, text, datetime.now(timezone.utc).isoformat(), jid)).rowcount
    if not changed:
        raise ApiError(409, "That job is not waiting for a result")
    return {"message": "Recorded"}
