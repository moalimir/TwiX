#!/usr/bin/env python3
"""TwiX live-write adapter: hands one action to the TwiX Chrome extension in the operator's Chrome.

Usage: extension_adapter.py <action> <target_tweet_id> <target_user_id> <content>

The scheduler runs this like any adapter. It writes a WAITING row to browser_jobs; the extension
in the primary account's Chrome profile claims it through the dashboard, performs it in that
profile, and reports back. Prints one JSON object on success ({"tweet_id": ...} or {"ok": true}).
Exit 3 when nothing was sent and TwiX should retry later: no extension claimed the job in time (it
is withdrawn first, so it can never run late) or the target was not shown. Exit 4 when nothing was
sent and TwiX should pause: signed out, a challenge, the wrong account, or a changed page. Any other
failure leaves the outcome unknown.
Media is not supported on this path.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ACTIONS = ("post", "reply", "quote", "like", "bookmark", "follow", "unfollow")
NUMERIC = re.compile(r"^[1-9][0-9]{0,19}$")
CLAIM_WAIT = timedelta(seconds=75)    # the extension polls every 30 s while Chrome is open
RESULT_WAIT = timedelta(seconds=100)  # one action in a background window
NOT_SENT, PAUSE = 3, 4


def parse_args(argv: list[str]) -> dict:
    if len(argv) > 4:
        raise ValueError("the extension path cannot upload media")
    action, tweet_id, user_id, content = [*argv, "", "", "", ""][:4]
    if action not in ACTIONS:
        raise ValueError(f"unsupported action {action[:20]!r}")
    if action in ("reply", "quote", "like", "bookmark") and not NUMERIC.match(tweet_id):
        raise ValueError(f"{action} needs a numeric tweet ID")
    if action in ("follow", "unfollow") and not NUMERIC.match(user_id):
        raise ValueError(f"{action} needs a numeric user ID")
    if action in ("post", "reply", "quote") and not content.strip():
        raise ValueError(f"{action} needs text")
    return {"action": action, "target_tweet_id": tweet_id or None, "target_user_id": user_id or None,
            "content": content or None}


def run(con, job: dict, *, clock=lambda: datetime.now(timezone.utc), sleep=time.sleep) -> tuple[int, str]:
    """Return (exit code, stdout or stderr text)."""
    with con:
        jid = con.execute(
            """INSERT INTO browser_jobs (action, target_tweet_id, target_user_id, content, created_at)
               VALUES (?,?,?,?,?)""",
            (job["action"], job["target_tweet_id"], job["target_user_id"], job["content"], clock().isoformat()),
        ).lastrowid
    started = clock()
    while True:
        status, claimed_at, result = con.execute(
            "SELECT status, claimed_at, result FROM browser_jobs WHERE id=?", (jid,)).fetchone()
        if status == "DONE":
            return 0, result
        if status == "FAILED":
            failure = json.loads(result)
            code = (PAUSE if failure["pause"] else NOT_SENT) if failure["not_sent"] else 1
            return code, f"extension: {failure['error']}"
        now = clock()
        if status == "WAITING" and now - started > CLAIM_WAIT:
            with con:
                withdrawn = con.execute("UPDATE browser_jobs SET status='WITHDRAWN', finished_at=? "
                                        "WHERE id=? AND status='WAITING'", (now.isoformat(), jid)).rowcount
            if withdrawn:
                return NOT_SENT, "extension: no TwiX extension took the action (is Chrome open with it on?)"
            continue  # claimed at the last moment
        if status == "CLAIMED" and now - datetime.fromisoformat(claimed_at) > RESULT_WAIT:
            return 1, "extension: claimed but no result"
        sleep(1)


def main(argv: list[str]) -> int:
    try:
        job = parse_args(argv)
    except ValueError as exc:
        print(f"extension_adapter: bad input: {exc}", file=sys.stderr)
        return PAUSE
    from services.common.config import settings
    from services.common.db import connect
    from services.operator.executor import CLAIM_ENV, claim_problem

    con = connect()
    try:
        problem = claim_problem(con, settings(), job["action"], job["target_tweet_id"], job["target_user_id"],
                                os.environ.get(CLAIM_ENV))
        code, text = (NOT_SENT, f"extension_adapter: {problem}") if problem else run(con, job)
    finally:
        con.close()
    print(text, file=sys.stdout if code == 0 else sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
